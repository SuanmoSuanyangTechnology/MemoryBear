"""仅用于文档 progress_msg 的用户可读文本，最新结果置顶。"""

from collections.abc import Iterable
from datetime import timedelta, timezone

from .datetime_utils import utcnow

_DISPLAY_ZONE = timezone(timedelta(hours=8), name="北京时间")
_SEPARATOR = "  ·  "
_COUNTERS = ("图片识别进度，", "Wiki 页面进度，")


def progress_line(message: str) -> str:
    text = " ".join(message.replace("\x00", "").split())
    return f"{text}{_SEPARATOR}{utcnow().astimezone(_DISPLAY_ZONE):%m-%d %H:%M:%S}"


def merge_progress(current: str | None, entries: Iterable[str]) -> str:
    """按发生顺序接收记录，合并相邻的重复回调及同阶段计数。"""
    history = list(reversed((current or "").strip().splitlines()))
    for entry in entries:
        if not entry:
            continue
        text = entry.rpartition(_SEPARATOR)[0] or entry
        if history:
            last = history[-1].rpartition(_SEPARATOR)[0] or history[-1]
            if last == text or any(last.startswith(k) and text.startswith(k) for k in _COUNTERS):
                history.pop()
        history.append(entry)
    return "\n".join(reversed(history))


def add_progress(current: str | None, message: str) -> str:
    return merge_progress(current, [progress_line(message)])
