from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from mem_storage import (
    LocalStorage,
    LocalStorageConfig,
    ObjectKeyError,
    ObjectKeyInvalid,
    ObjectKeyMissing,
    StorageUploadError,
    UnsafeStorageKey,
    normalise_object_key,
)
from mem_storage.local import atomic_write


def _make_storage(root: Path) -> LocalStorage:
    return LocalStorage(LocalStorageConfig(root_path=root))


async def _chunks(*items: bytes) -> AsyncIterator[bytes]:
    for item in items:
        yield item


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    out = bytearray()
    async for chunk in stream:
        out.extend(chunk)
    return bytes(out)


def test_local_storage_roundtrip_crud_and_streaming(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path / "store")

    async def scenario() -> None:
        for key in (
            "kb/tenant-1/doc.txt",
            "kb/.hidden",
            "kb/v1..v2.bin",
            "kb/my report 1.txt",
        ):
            payload = f"content-for-{key}".encode()
            uploaded_path = await storage.upload(key, payload, content_type="text/plain")
            assert await asyncio.to_thread(Path(uploaded_path).is_file)
            assert await storage.exists(key) is True
            assert await storage.download(key) == payload
            assert await _collect(storage.download_stream(key, chunk_size=4)) == payload
            assert await storage.get_signed_url(key) is None
            assert await storage.delete(key) is True
            assert await storage.delete(key) is False
            assert await storage.exists(key) is False

        written = await storage.upload_stream("streams/chunked.bin", _chunks(b"abc", b"", b"defg"))
        assert written == 7
        assert await storage.download("streams/chunked.bin") == b"abcdefg"

        empty_written = await storage.upload_stream("streams/empty.bin", _chunks())
        assert empty_written == 0
        assert await storage.download("streams/empty.bin") == b""

        with pytest.raises(FileNotFoundError):
            await storage.download("missing/file.txt")
        with pytest.raises(FileNotFoundError):
            await _collect(storage.download_stream("missing/file.txt"))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "\x00",
        "dir/file\x00.txt",
        "dir/file\n.txt",
        "dir/file\r.txt",
        "dir/file\t.txt",
        "dir/file\x1f.txt",
        "dir/file\x7f.txt",
    ],
)
def test_local_storage_rejects_empty_and_control_character_keys(
    tmp_path: Path, bad_key: str
) -> None:
    root = tmp_path / "fresh-store"
    storage = _make_storage(root)

    async def scenario() -> None:
        with pytest.raises(ObjectKeyMissing):
            await storage.upload(bad_key, b"data")
        with pytest.raises(ObjectKeyMissing):
            await storage.upload_stream(bad_key, _chunks(b"data"))
        with pytest.raises(ObjectKeyMissing):
            await storage.download(bad_key)
        with pytest.raises(ObjectKeyMissing):
            await _collect(storage.download_stream(bad_key))
        with pytest.raises(ObjectKeyMissing):
            await storage.delete(bad_key)
        with pytest.raises(ObjectKeyMissing):
            await storage.exists(bad_key)

    asyncio.run(scenario())
    assert not root.exists()


@pytest.mark.parametrize(
    "bad_key",
    [
        "/etc/passwd",
        "\\etc\\passwd",
        "../outside.txt",
        "sub/../../outside.txt",
        "sub/../ok.txt",
        "sub\\..\\outside.txt",
        "sub\\nested.txt",
        "C:/Windows/win.ini",
        "C:relative.txt",
        "report.txt:private",
        "dir/file.txt:ads",
        ".",
        "./file.txt",
        "dir/.",
        "dir/",
        "a//b.txt",
    ],
)
def test_local_storage_rejects_absolute_traversal_and_malformed_keys(
    tmp_path: Path, bad_key: str
) -> None:
    root = tmp_path / "store"
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret-outside")
    storage = _make_storage(root)

    async def scenario() -> None:
        for candidate in (bad_key, str(outside)):
            with pytest.raises(ObjectKeyInvalid):
                await storage.upload(candidate, b"overwrite")
            with pytest.raises(ObjectKeyInvalid):
                await storage.upload_stream(candidate, _chunks(b"overwrite"))
            with pytest.raises(ObjectKeyInvalid):
                await storage.download(candidate)
            with pytest.raises(ObjectKeyInvalid):
                await _collect(storage.download_stream(candidate))
            with pytest.raises(ObjectKeyInvalid):
                await storage.delete(candidate)
            with pytest.raises(ObjectKeyInvalid):
                await storage.exists(candidate)

    asyncio.run(scenario())
    assert outside.read_bytes() == b"secret-outside"


def test_local_storage_rejects_symlink_escapes_and_loops(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.txt"
    outside_secret.write_bytes(b"top-secret")

    (root / "escape_dir").symlink_to(outside_dir, target_is_directory=True)
    (root / "escape_file.txt").symlink_to(outside_secret)
    (root / "dangling_escape.txt").symlink_to(outside_dir / "created.txt")
    (root / "loop_a").symlink_to(root / "loop_b")
    (root / "loop_b").symlink_to(root / "loop_a")

    storage = _make_storage(root)

    async def scenario() -> None:
        for key in (
            "escape_dir/secret.txt",
            "escape_dir/new.txt",
            "escape_file.txt",
            "dangling_escape.txt",
            "loop_a",
        ):
            with pytest.raises(ObjectKeyInvalid):
                await storage.upload(key, b"pwned")
            with pytest.raises(ObjectKeyInvalid):
                await storage.upload_stream(key, _chunks(b"pwned"))
            with pytest.raises(ObjectKeyInvalid):
                await storage.download(key)
            with pytest.raises(ObjectKeyInvalid):
                await _collect(storage.download_stream(key))
            with pytest.raises(ObjectKeyInvalid):
                await storage.delete(key)
            with pytest.raises(ObjectKeyInvalid):
                await storage.exists(key)

    asyncio.run(scenario())
    assert outside_secret.read_bytes() == b"top-secret"
    assert not (outside_dir / "new.txt").exists()
    assert not (outside_dir / "created.txt").exists()


def test_upload_atomic_preserves_existing_file_and_cleans_temp_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def scenario() -> None:
        await storage.upload("docs/report.bin", b"original-good-payload")

        def failing_replace(*args: object, **kwargs: object) -> None:
            raise OSError("simulated disk full")

        monkeypatch.setattr(os, "replace", failing_replace)

        with pytest.raises(StorageUploadError):
            await storage.upload("docs/report.bin", b"corrupted-replacement")

        assert await storage.download("docs/report.bin") == b"original-good-payload"
        entries = sorted(p.name for p in (root / "docs").iterdir())
        assert entries == ["report.bin"]

    asyncio.run(scenario())


def test_upload_stream_atomic_preserves_existing_file_on_stream_error(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def failing_stream() -> AsyncIterator[bytes]:
        yield b"partial-v2-chunk"
        raise RuntimeError("upstream stream reset")

    async def scenario() -> None:
        await storage.upload("docs/stream.bin", b"stable-v1")

        with pytest.raises(StorageUploadError) as exc_info:
            await storage.upload_stream("docs/stream.bin", failing_stream())
        assert isinstance(exc_info.value.__cause__, RuntimeError)
        assert exc_info.value.cause is None
        assert "upstream stream reset" not in str(exc_info.value)

        assert await storage.download("docs/stream.bin") == b"stable-v1"
        entries = sorted(p.name for p in (root / "docs").iterdir())
        assert entries == ["stream.bin"]

    asyncio.run(scenario())


def test_upload_stream_atomic_preserves_existing_file_and_cleans_temp_on_cancel(
    tmp_path: Path,
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def scenario() -> None:
        await storage.upload("docs/cancel.bin", b"stable-before-cancel")
        wrote_first_chunk = asyncio.Event()
        never_finish = asyncio.Event()

        async def hanging_stream() -> AsyncIterator[bytes]:
            yield b"half-written-payload"
            wrote_first_chunk.set()
            await never_finish.wait()

        task = asyncio.create_task(storage.upload_stream("docs/cancel.bin", hanging_stream()))
        await wrote_first_chunk.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await storage.download("docs/cancel.bin") == b"stable-before-cancel"
        entries = sorted(p.name for p in (root / "docs").iterdir())
        assert entries == ["cancel.bin"]

    asyncio.run(scenario())


def test_concurrent_uploads_produce_complete_non_interleaved_payload(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)
    payloads = [bytes([ord("A") + idx]) * 65536 for idx in range(6)]

    async def scenario() -> None:
        await asyncio.gather(*(storage.upload("shared/blob.bin", body) for body in payloads))
        final = await storage.download("shared/blob.bin")
        assert final in payloads
        entries = sorted(p.name for p in (root / "shared").iterdir())
        assert entries == ["blob.bin"]

    asyncio.run(scenario())


def test_normalise_object_key_contract_and_del_control_char() -> None:
    assert normalise_object_key("a/b.txt") == "a/b.txt"
    assert normalise_object_key("/leading/slash.txt") == "leading/slash.txt"
    assert normalise_object_key("win\\path\\file.txt") == "win/path/file.txt"

    for missing in ("", None, "a\x00b", "a\x1fb", "a\x7fb"):
        with pytest.raises(ObjectKeyMissing):
            normalise_object_key(missing)

    for invalid in ("..", "../secret", "a/../../secret", ".", "///"):
        with pytest.raises(ObjectKeyInvalid):
            normalise_object_key(invalid)

    assert issubclass(ObjectKeyMissing, ObjectKeyError)
    assert issubclass(ObjectKeyInvalid, ObjectKeyError)
    assert issubclass(ObjectKeyError, ValueError)


def test_upload_supports_long_filename_without_temp_name_overflow(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)
    long_key = f"docs/{'a' * 235}.bin"

    async def scenario() -> None:
        await storage.upload(long_key, b"long-name-ok")
        assert await storage.download(long_key) == b"long-name-ok"

    asyncio.run(scenario())


def test_upload_stream_blocks_toctou_symlink_swap_before_commit(tmp_path: Path) -> None:
    root = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_target = outside / "victim.txt"
    outside_target.write_bytes(b"untouched")
    storage = _make_storage(root)

    async def swapping_stream() -> AsyncIterator[bytes]:
        yield b"chunk-1"
        (root / "docs" / "target.txt").symlink_to(outside_target)
        yield b"chunk-2"

    async def scenario() -> None:
        with pytest.raises(ObjectKeyInvalid):
            await storage.upload_stream("docs/target.txt", swapping_stream())
        assert outside_target.read_bytes() == b"untouched"
        leftovers = [p.name for p in (root / "docs").iterdir() if p.name.startswith(".tmp-")]
        assert leftovers == []

    asyncio.run(scenario())


def test_delete_in_root_symlink_removes_link_only_preserving_target(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def scenario() -> None:
        await storage.upload("docs/original.txt", b"keep-me")
        (root / "docs" / "alias.txt").symlink_to(root / "docs" / "original.txt")

        assert await storage.exists("docs/alias.txt") is True
        assert await storage.download("docs/alias.txt") == b"keep-me"
        assert await storage.delete("docs/alias.txt") is True
        assert await storage.exists("docs/alias.txt") is False
        assert await storage.exists("docs/original.txt") is True
        assert await storage.download("docs/original.txt") == b"keep-me"

    asyncio.run(scenario())


def test_upload_preserves_restrictive_existing_permissions(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def scenario() -> None:
        await storage.upload("secrets/key.bin", b"v1")
        target = root / "secrets" / "key.bin"
        os.chmod(target, 0o600)

        await storage.upload("secrets/key.bin", b"v2")
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert await storage.download("secrets/key.bin") == b"v2"

        await storage.upload_stream("secrets/key.bin", _chunks(b"v3"))
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert await storage.download("secrets/key.bin") == b"v3"

    asyncio.run(scenario())


def test_upload_cancellation_during_staging_open_cleans_up_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)
    entered = threading.Event()
    release = threading.Event()
    real_open_staging = storage._open_staging

    def slow_open_staging(parts: tuple[str, ...], lexical_path: Path):
        entered.set()
        release.wait(timeout=5)
        return real_open_staging(parts, lexical_path)

    monkeypatch.setattr(storage, "_open_staging", slow_open_staging)

    async def scenario() -> None:
        task = asyncio.create_task(storage.upload("docs/open-cancel.bin", b"payload"))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        leftovers = (
            [p.name for p in (root / "docs").iterdir()]
            if (root / "docs").exists()
            else []
        )
        assert leftovers == []

    asyncio.run(scenario())


def test_upload_cancellation_during_commit_does_not_mask_completed_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)
    entered = threading.Event()
    release = threading.Event()
    real_commit = storage._commit_staging

    def slow_commit(*args: object, **kwargs: object) -> None:
        entered.set()
        release.wait(timeout=5)
        real_commit(*args, **kwargs)

    async def scenario() -> None:
        await storage.upload("docs/commit-cancel.bin", b"v1")
        monkeypatch.setattr(storage, "_commit_staging", slow_commit)
        task = asyncio.create_task(storage.upload("docs/commit-cancel.bin", b"v2"))
        assert await asyncio.to_thread(entered.wait, 5) is True
        task.cancel()
        release.set()

        result_path = await task
        assert result_path.endswith("docs/commit-cancel.bin")
        assert await storage.download("docs/commit-cancel.bin") == b"v2"
        entries = sorted(p.name for p in (root / "docs").iterdir())
        assert entries == ["commit-cancel.bin"]

    asyncio.run(scenario())


def test_upload_enospc_preserves_cause_without_leaking_os_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    def enospc_replace(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", enospc_replace)

    async def scenario() -> None:
        with pytest.raises(StorageUploadError) as exc_info:
            await storage.upload("docs/big.bin", b"payload")
        assert isinstance(exc_info.value.__cause__, OSError)
        assert exc_info.value.__cause__.errno == errno.ENOSPC
        assert "No space left on device" not in str(exc_info.value)
        leftovers = [p.name for p in (root / "docs").iterdir() if p.name.startswith(".tmp-")]
        assert leftovers == []

    asyncio.run(scenario())


def test_parent_dir_symlink_swap_mid_stream_cannot_write_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    storage = _make_storage(root)

    async def swapping_parent_stream() -> AsyncIterator[bytes]:
        yield b"chunk-1"
        (root / "docs").rename(tmp_path / "docs-moved")
        (root / "docs").symlink_to(outside, target_is_directory=True)
        yield b"chunk-2"

    async def scenario() -> None:
        with pytest.raises(ObjectKeyInvalid):
            await storage.upload_stream("docs/victim.txt", swapping_parent_stream())
        assert not (outside / "victim.txt").exists()

    asyncio.run(scenario())


def test_commit_staging_dir_fd_rejects_renamed_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mem_storage.local as local_mod

    root = tmp_path / "store"
    docs = root / "docs"
    docs.mkdir(parents=True)
    moved = tmp_path / "docs-moved"
    storage = _make_storage(root)

    replaced = False

    def spy_replace(*args: object, **kwargs: object) -> None:
        nonlocal replaced
        replaced = True

    monkeypatch.setattr(local_mod, "_SUPPORTS_DIR_FD", True)
    monkeypatch.setattr(os, "replace", spy_replace)

    dir_fd = storage._open_parent_dir_fd(("docs",), create=False)
    try:
        tmp_name = ".tmp-stage"
        tmp_fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        os.write(tmp_fd, b"secret")
        os.close(tmp_fd)
        # Simulate moving the parent directory out of root between staging and commit.
        docs.rename(moved)
        with pytest.raises(ObjectKeyInvalid):
            storage._commit_staging(
                dir_fd,
                tmp_name,
                ("docs", "victim.txt"),
                root / "docs" / "victim.txt",
                None,
            )
        assert replaced is False
        assert not (moved / "victim.txt").exists()
    finally:
        os.close(dir_fd)


def test_dir_fd_enotdir_matches_legacy_not_found_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mem_storage.local as local_mod

    root = tmp_path / "store"
    root.mkdir()
    (root / "a.txt").write_bytes(b"not a directory")
    storage = _make_storage(root)
    monkeypatch.setattr(local_mod, "_SUPPORTS_DIR_FD", True)

    async def scenario() -> None:
        assert await storage.exists("a.txt/child") is False
        assert await storage.delete("a.txt/child") is False
        with pytest.raises(FileNotFoundError):
            await storage.download("a.txt/child")

    asyncio.run(scenario())


def test_await_uninterruptible_terminates_when_inner_task_is_cancelled() -> None:
    from mem_storage.local import _await_uninterruptible

    async def cancel_self() -> None:
        raise asyncio.CancelledError("inner cancelled")

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(_await_uninterruptible(cancel_self()), timeout=1.0)

    asyncio.run(scenario())


def test_open_aiofile_owned_closes_fd_when_aiofiles_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mem_storage.local as local_mod

    target = tmp_path / "sample.bin"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    async def failing_open(*args: object, **kwargs: object) -> object:
        raise RuntimeError("boom during open")

    monkeypatch.setattr(local_mod.aiofiles, "open", failing_open)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="boom during open"):
            await local_mod._open_aiofile_owned(fd, "wb")

    asyncio.run(scenario())
    with pytest.raises(OSError) as exc_info:
        os.fstat(fd)
    assert exc_info.value.errno == errno.EBADF


def test_cleanup_staging_fallback_does_not_unlink_swapped_parent(tmp_path: Path) -> None:
    from mem_storage.local import _cleanup_staging

    real_parent = tmp_path / "real"
    real_parent.mkdir()
    real_st = os.stat(real_parent)
    decoy_parent = tmp_path / "decoy"
    decoy_parent.mkdir()
    decoy_file = decoy_parent / ".tmp-target"
    decoy_file.write_bytes(b"do-not-delete")

    # Swap parent path before cleanup runs.
    moved = tmp_path / "real-moved"
    real_parent.rename(moved)
    decoy_parent.rename(real_parent)

    _cleanup_staging(
        None,
        ".tmp-target",
        real_parent / ".tmp-target",
        fallback_parent_id=(real_st.st_dev, real_st.st_ino),
    )
    assert (real_parent / ".tmp-target").exists()
    assert (real_parent / ".tmp-target").read_bytes() == b"do-not-delete"


def test_root_symlink_swap_after_init_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"outside-secret")
    storage = _make_storage(root)

    async def scenario() -> None:
        await storage.upload("docs/initial.txt", b"ok")
        root.rename(tmp_path / "store-moved")
        root.symlink_to(outside, target_is_directory=True)

        with pytest.raises(ObjectKeyInvalid):
            await storage.upload("secret.txt", b"overwrite")
        with pytest.raises(ObjectKeyInvalid):
            await storage.download("secret.txt")
        with pytest.raises(ObjectKeyInvalid):
            await storage.delete("secret.txt")
        with pytest.raises(ObjectKeyInvalid):
            await storage.exists("secret.txt")

    asyncio.run(scenario())
    assert (outside / "secret.txt").read_bytes() == b"outside-secret"


def test_upload_strips_special_permission_bits_when_replacing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)
    fchmod_modes: list[int] = []
    real_fchmod = os.fchmod
    real_lstat = os.lstat
    real_path_lstat = Path.lstat

    def spy_fchmod(fd: int, mode: int) -> None:
        fchmod_modes.append(mode)
        real_fchmod(fd, mode & 0o777)

    class _FakeStat:
        def __init__(self, wrapped: os.stat_result) -> None:
            self._wrapped = wrapped
            self.st_mode = (wrapped.st_mode & ~0o7777) | 0o6750

        def __getattr__(self, name: str) -> object:
            return getattr(self._wrapped, name)

    def fake_lstat(path: object, *args: object, **kwargs: object) -> object:
        st = real_lstat(path, *args, **kwargs)
        if isinstance(path, (str, os.PathLike)) and os.fspath(path).endswith("key.bin"):
            return _FakeStat(st)
        return st

    def fake_path_lstat(self: Path) -> object:
        st = real_path_lstat(self)
        if self.name == "key.bin":
            return _FakeStat(st)
        return st

    async def scenario() -> None:
        await storage.upload("secrets/key.bin", b"v1")
        monkeypatch.setattr(os, "fchmod", spy_fchmod)
        monkeypatch.setattr(os, "lstat", fake_lstat)
        monkeypatch.setattr(Path, "lstat", fake_path_lstat)

        await storage.upload("secrets/key.bin", b"v2")

    asyncio.run(scenario())
    assert fchmod_modes == [0o750]


def test_await_uninterruptible_returns_result_when_cancelled_after_task_finishes() -> None:
    from mem_storage.local import _await_uninterruptible

    async def instant() -> str:
        return "completed-value"

    async def scenario() -> None:
        orig_shield = asyncio.shield
        injected = False

        async def racing_shield(fut: asyncio.Future[str]) -> str:
            nonlocal injected
            val = await orig_shield(fut)
            if not injected:
                injected = True
                raise asyncio.CancelledError("caller cancelled at completion")
            return val

        real_shield = asyncio.shield
        asyncio.shield = racing_shield  # type: ignore[assignment]
        try:
            result, cancelled = await _await_uninterruptible(instant())
        finally:
            asyncio.shield = real_shield  # type: ignore[assignment]

        assert result == "completed-value"
        assert isinstance(cancelled, asyncio.CancelledError)

    asyncio.run(scenario())


def test_upload_cancellation_during_handle_close_aborts_commit_and_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mem_storage.local as local_mod

    root = tmp_path / "store"
    storage = _make_storage(root)
    real_open_owned = local_mod._open_aiofile_owned
    entered_close = asyncio.Event()
    release_close = asyncio.Event()

    class _SlowCloseHandle:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        async def write(self, data: bytes) -> int:
            return await self._inner.write(data)  # type: ignore[attr-defined]

        async def flush(self) -> None:
            await self._inner.flush()  # type: ignore[attr-defined]

        async def close(self) -> None:
            entered_close.set()
            await release_close.wait()
            await self._inner.close()  # type: ignore[attr-defined]

    async def wrapped_open(fd: int, mode: str) -> object:
        handle = await real_open_owned(fd, mode)
        if mode == "wb":
            return _SlowCloseHandle(handle)
        return handle

    async def scenario() -> None:
        await storage.upload("docs/close-cancel.bin", b"stable-v1")
        monkeypatch.setattr(local_mod, "_open_aiofile_owned", wrapped_open)

        task = asyncio.create_task(storage.upload("docs/close-cancel.bin", b"v2-should-not-commit"))
        await entered_close.wait()
        task.cancel()
        release_close.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await storage.download("docs/close-cancel.bin") == b"stable-v1"
        entries = sorted(p.name for p in (root / "docs").iterdir())
        assert entries == ["close-cancel.bin"]

    asyncio.run(scenario())


def test_fallback_open_for_read_enotdir_raises_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mem_storage.local as local_mod

    root = tmp_path / "store"
    root.mkdir()
    (root / "a.txt").write_bytes(b"not a directory")
    storage = _make_storage(root)
    monkeypatch.setattr(local_mod, "_SUPPORTS_DIR_FD", False)

    async def scenario() -> None:
        with pytest.raises(FileNotFoundError):
            await storage.download("a.txt/child")
        with pytest.raises(FileNotFoundError):
            await _collect(storage.download_stream("a.txt/child"))

    asyncio.run(scenario())


def test_cleanup_staging_logs_warning_on_non_enoent_unlink_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mem_storage.local import _cleanup_staging

    staging_file = tmp_path / ".tmp-locked"
    staging_file.write_bytes(b"temp")

    def failing_unlink(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(self))

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    with caplog.at_level(logging.WARNING, logger="mem_storage.local"):
        _cleanup_staging(None, ".tmp-locked", staging_file)

    assert any(".tmp-locked" in record.getMessage() for record in caplog.records)


def test_local_storage_key_errors_also_satisfy_unsafe_storage_key(tmp_path: Path) -> None:
    root = tmp_path / "store"
    storage = _make_storage(root)

    async def scenario() -> None:
        for key in ("", "../outside.txt", "/etc/passwd"):
            with pytest.raises(UnsafeStorageKey):
                await storage.upload(key, b"blocked")
            with pytest.raises(UnsafeStorageKey):
                await storage.download(key)
            with pytest.raises(UnsafeStorageKey):
                await storage.delete(key)

    asyncio.run(scenario())


def test_atomic_write_helper_preserves_prior_file_and_mode_on_failure(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nested" / "data.bin"

    async def scenario() -> None:
        async with atomic_write(target) as handle:
            await handle.write(b"v1")
        os.chmod(target, 0o600)

        with pytest.raises(RuntimeError, match="boom"):
            async with atomic_write(target) as handle:
                await handle.write(b"partial-v2")
                raise RuntimeError("boom")

        assert target.read_bytes() == b"v1"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert [p.name for p in target.parent.iterdir()] == ["data.bin"]

    asyncio.run(scenario())
