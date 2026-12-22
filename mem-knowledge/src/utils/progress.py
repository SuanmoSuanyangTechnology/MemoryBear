"""仅用于文档 progress_msg 的用户可读文本，按发生顺序追加。"""

import re
from collections.abc import Iterable
from datetime import timedelta, timezone

from .datetime_utils import utcnow

_DISPLAY_ZONE = timezone(timedelta(hours=8), name="北京时间")
_TIMESTAMP = r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
_TIME_PREFIX = re.compile(rf"^\[{_TIMESTAMP}\] ")
_LEGACY_SUFFIX = re.compile(rf"  ·  {_TIMESTAMP}$")
_COUNTERS = ("图片识别进度，", "Wiki 页面处理")


def progress_line(message: str) -> str:
    text = " ".join(message.replace("\x00", "").split())
    return f"[{utcnow().astimezone(_DISPLAY_ZONE):%m-%d %H:%M:%S}] {text}"


def _message_text(entry: str) -> str:
    """只比较正文，兼容滚动更新期间已有的后置时间记录。"""
    prefix = _TIME_PREFIX.match(entry)
    return entry[prefix.end():] if prefix else _LEGACY_SUFFIX.sub("", entry)


def merge_progress(current: str | None, entries: Iterable[str]) -> str:
    """按发生顺序接收记录，合并相邻的重复回调及同阶段计数。"""
    history = (current or "").strip().splitlines()
    for entry in entries:
        if not entry:
            continue
        text = _message_text(entry)
        if history:
            last = _message_text(history[-1])
            if last == text or any(last.startswith(k) and text.startswith(k) for k in _COUNTERS):
                history.pop()
        history.append(entry)
    return "\n".join(history)


def add_progress(current: str | None, message: str) -> str:
    return merge_progress(current, [progress_line(message)])


def without_progress(current: str | None, *prefixes: str) -> str:
    """仅移除已结束的临时提示，保留其他阶段及其原时间。"""
    return "\n".join(
        line for line in (current or "").splitlines()
        if not _message_text(line).startswith(prefixes)
    )


def revise_latest_progress(current: str | None, previous: str, replacement: str) -> str:
    """修正最近一条完全匹配的记录，保留原时间、顺序及历史轮次。"""
    lines = (current or "").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if _message_text(lines[index]) == previous:
            lines[index] = lines[index].replace(previous, replacement, 1)
            return "\n".join(lines)
    return add_progress(current, replacement)
