"""Windows-only credential storage. Never rely on POSIX mode bits on NTFS."""
import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
from pathlib import Path
import os
import secrets
import shutil

_kernel = c.WinDLL('kernel32', use_last_error=True)
_adv = c.WinDLL('advapi32', use_last_error=True)
P = c.c_void_p
OUT = c.POINTER(P)
D = w.DWORD


def _api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


class _Attributes(c.Structure):
    _fields_ = [('length', D), ('descriptor', P), ('inherit', w.BOOL)]


_open = _api(_kernel, 'CreateFileW', P, w.LPCWSTR, D, D, P, D, D, P)
_close = _api(_kernel, 'CloseHandle', w.BOOL, P)
_free = _api(_kernel, 'LocalFree', P, P)
_mkdir = _api(_kernel, 'CreateDirectoryW', w.BOOL, w.LPCWSTR, P)
_info = _api(_kernel, 'GetFileInformationByHandleEx', w.BOOL, P, D, P, D)
_read = _api(_kernel, 'ReadFile', w.BOOL, P, P, D, P, P)
_security = _api(_adv, 'GetSecurityInfo', D, P, D, D, OUT, P, OUT, P, OUT)
_ace = _api(_adv, 'GetAce', w.BOOL, P, D, OUT)
_descriptor = _api(_adv, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', w.BOOL,
                   w.LPCWSTR, D, OUT, P)
_sid_string = _api(_adv, 'ConvertSidToStringSidW', w.BOOL, P, OUT)
_token_info = _api(_adv, 'GetTokenInformation', w.BOOL, P, D, P, D, P)


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _sid(pointer):
    text = P()
    _check(_sid_string(pointer, c.byref(text)))
    try:
        return c.wstring_at(text)
    finally:
        _free(text)


def _user():
    # GetCurrentProcessToken pseudo-handle, TokenUser (SID_AND_ATTRIBUTES).
    buf = c.create_string_buffer(128)
    _check(_token_info(P(-4), 1, buf, len(buf), c.byref(D())))
    return _sid(P.from_buffer(buf))


def _private_directory(path, user):
    # Protected DACL; children inherit only this user's full access.
    sd = P()
    _check(_descriptor(f'O:{user}D:P(A;OICI;FA;;;{user})', 1, c.byref(sd), None))
    try:
        attributes = _Attributes(c.sizeof(_Attributes), sd, False)
        _check(_mkdir(str(path), c.byref(attributes)))
    finally:
        _free(sd)


def _check_acl(handle, user, path):
    owner, acl, sd = P(), P(), P()
    error = _security(handle, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(sd))
    if error:
        raise c.WinError(error)
    try:
        if not owner or _sid(owner) != user or not acl:
            raise RuntimeError(f'模型引用凭据必须归当前用户所有且具有私有 ACL: {path.name}')
        # Only the owner, OWNER RIGHTS, SYSTEM and local Administrators are trusted.
        trusted = {user, 'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544'}
        count = w.WORD.from_address(acl.value + 4).value
        for index in range(count):
            entry = P()
            _check(_ace(acl, index, c.byref(entry)))
            kind = w.BYTE.from_address(entry.value).value
            if kind == 1:  # ACCESS_DENIED_ACE
                continue
            # ACCESS_ALLOWED_ACE contains a four-byte header and four-byte mask.
            if kind != 0 or _sid(entry.value + 8) not in trusted:
                raise RuntimeError(f'模型引用凭据 ACL 非私有: {path.name}')
    finally:
        _free(sd)


@contextmanager
def _checked(path, user, *, directory):
    # OPEN_REPARSE_POINT | BACKUP_SEMANTICS; deny rename while checking/reading.
    handle = _open(str(path), 0x20080 if directory else 0x80000000,
                   3 if directory else 1, None, 3, 0x02200000, None)
    if handle == P(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        attrs = (D * 2)()  # FileAttributeTagInfo
        _check(_info(handle, 9, attrs, c.sizeof(attrs)))
        if attrs[0] & 0x400 or bool(attrs[0] & 0x10) != directory:
            raise RuntimeError(f'模型引用凭据类型错误或包含重解析点: {path.name}')
        _check_acl(handle, user, path)
        yield handle
    finally:
        _close(handle)


def initialize(directory: Path, actions):
    user = _user()
    try:
        _private_directory(directory.parent, user)
    except FileExistsError:
        pass
    with _checked(directory.parent, user, directory=True):
        if not directory.exists():
            stage = directory.parent / ('.references-' + secrets.token_hex(16))
            _private_directory(stage, user)
            try:
                for source, target in actions:
                    with (stage / f'{source}-to-{target}').open('x', encoding='ascii') as file:
                        file.write(secrets.token_hex(32))
                try:
                    stage.rename(directory)
                except FileExistsError:
                    pass  # Another host published the complete set first.
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        with _checked(directory, user, directory=True):
            pass


def read_token(path: Path) -> bytes:
    user = _user()
    with _checked(path.parent, user, directory=True), _checked(path, user, directory=False) as handle:
        buf, size = c.create_string_buffer(257), D()
        _check(_read(handle, buf, len(buf), c.byref(size), None))
        if size.value > 256:
            raise RuntimeError(f'模型引用凭据过长: {path.name}')
        return buf.raw[:size.value].strip()
