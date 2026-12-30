"""社区合并、混合部署的模型引用身份。全独立部署沿用原有内部协议。"""

import errno
import os
import secrets
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

DOMAIN_URLS = {
    "identity": "IDENTITY_SERVICE_BASE_URL",
    "application": "APPLICATION_SERVICE_BASE_URL",
    "knowledge": "MEM_KNOWLEDGE_BASE_URL",
}
# 先按业务域声明允许的方向，合并部署时只给实际宿主分发对应的权限。
_CALLS = {
    ("model", "identity"): {"query"},
    ("model", "application"): {"query"},
    ("model", "knowledge"): {"query"},
    ("model", "memory"): {"query"},
    ("identity", "model"): {"validate"},
    ("application", "identity"): {"resolve"},
    ("application", "model"): {"validate"},
    ("knowledge", "identity"): {"resolve"},
    ("knowledge", "model"): {"validate"},
    ("memory", "identity"): {"resolve"},
}


def _initialize(directory: Path, actions: dict[tuple[str, str], set[str]]) -> None:
    """同一源码树的并发启动只发布一套完整凭据。已有目录缺项时不再补发。"""
    if os.name == 'nt':
        from ._windows import initialize
        return initialize(directory, actions)
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    parent = directory.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise RuntimeError("模型引用凭据的上级目录须归当前用户所有且不允许其他用户写入")
    if not directory.exists():
        with TemporaryDirectory(dir=directory.parent) as staging:
            for source, target in actions:
                path = Path(staging) / f"{source}-to-{target}"
                with path.open("x", encoding="ascii") as file:
                    os.fchmod(file.fileno(), 0o600)
                    file.write(secrets.token_hex(32))
            try:
                Path(staging).rename(directory)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError("社区模型引用凭据目录必须为当前用户私有目录")


def _read_posix(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 256:
            raise RuntimeError(f"模型引用凭据须为私有普通文件: {path.name}")
        return file.read().strip()


def _read_token(path: Path) -> str:
    if os.name == 'nt':
        from ._windows import read_token
        raw = read_token(path)
    else:
        raw = _read_posix(path)
    if len(raw) < 32 or not all(32 < byte < 127 for byte in raw):
        raise RuntimeError(f"模型引用凭据无效: {path.name}")
    return raw.decode("ascii")


@dataclass(frozen=True)
class Host:
    role: str
    directory: Path
    mounted: bool
    independent: frozenset[str] = frozenset()
    tokens: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)

    def owner(self, domain: str) -> str:
        return "api" if domain in DOMAIN_URLS and domain not in self.independent else domain

    @cached_property
    def actions(self) -> dict[tuple[str, str], set[str]]:
        routes = defaultdict(set)
        for (caller, domain), actions in _CALLS.items():
            source, target = self.owner(caller), self.owner(domain)
            if source == target:
                continue
            prefix = f"{domain}/" if target == "api" else ""
            routes[source, target].update(prefix + action for action in actions)
        return routes

    def initialize(self) -> None:
        if not self.mounted:
            _initialize(self.directory, self.actions)
        tokens = {
            (source, target): _read_token(self.directory / f"{source}-to-{target}")
            for source, target in self.actions if self.role in (source, target)
        }
        shared = {
            os.getenv("MEMORY_INTERNAL_TOKEN", "").strip(),
            os.getenv("MEMORY_ENTERPRISE_TOKEN", "").strip(),
        }
        if len(set(tokens.values())) != len(tokens) or shared.intersection(tokens.values()):
            raise RuntimeError("模型引用凭据不能与其他方向或共享令牌复用")
        self.tokens.update(tokens)

    def token(self, target: str) -> str:
        return self.tokens.get((self.role, target), "")

    def caller(self, action: str, token: str) -> str | None:
        for (source, target), expected in self.tokens.items():
            if (
                target == self.role
                and action in self.actions[source, target]
                and secrets.compare_digest(expected.encode(), token.encode())
            ):
                return source
        return None


def load(
    role: str, *, mode: str | None = None, root: Path | None = None,
) -> Host | None:
    """Web 进程在 lifespan 初始化凭据，避免导入应用时写文件。"""
    if (mode if mode is not None else os.getenv("DEPLOYMENT_MODE", "community")) != "community":
        return None
    independent = frozenset(
        domain for domain, key in DOMAIN_URLS.items() if os.getenv(key, "").strip()
    )
    # 与 API 的知识库代理共用开关，预填地址不改变本地引用归属。
    if os.getenv("ENABLE_MEM_KNOWLEDGE", "").lower() != "true":
        independent -= {"knowledge"}
    elif "knowledge" not in independent:
        raise RuntimeError("启用独立知识库须配置 MEM_KNOWLEDGE_BASE_URL")
    if independent == DOMAIN_URLS.keys() or (role in DOMAIN_URLS and role not in independent):
        return None
    mounted = os.getenv("MODEL_REFERENCE_DIR")
    if mounted:
        directory = Path(mounted)
    elif root is not None and (root / "api").is_dir():
        name = "-".join(["model-references", *sorted(independent)])
        directory = root / "tmp" / name
    elif independent:
        raise RuntimeError("社区混合部署须使用同一源码目录或挂载 MODEL_REFERENCE_DIR")
    else:
        return None
    return Host(role, directory, bool(mounted), independent)
