"""URL / 目标作品标识解析。

只负责把用户输入（完整 URL、省略协议 URL、纯数字 ID）识别为
单篇（novel）或系列（series）的 WorkRef，不发起网络请求。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from .models import WorkRef, WorkType

_PIXIV_HOSTS = {"pixiv.net", "www.pixiv.net", "i.pixiv.net"}


def _normalize(value: str) -> str:
    return (value or "").strip().strip("'\"")


def _as_url(text: str):
    if re.fullmatch(r"\d+", text):
        return None
    if not re.match(r"^[a-z][a-z0-9+.-]*://", text, re.IGNORECASE):
        text = "https://" + text
    parsed = urlparse(text)
    if (parsed.hostname or "").lower() not in _PIXIV_HOSTS:
        return None
    return parsed


def parse_novel_id(value: str) -> str:
    """从纯数字或单篇小说 URL 提取小说 ID，失败抛 ValueError。"""
    text = _normalize(value)
    if re.fullmatch(r"\d+", text):
        return text
    parsed = _as_url(text)
    if parsed:
        if parsed.path.rstrip("/") == "/novel/show.php":
            ids = parse_qs(parsed.query).get("id") or []
            if ids and re.fullmatch(r"\d+", ids[0]):
                return ids[0]
        match = re.fullmatch(r"/novel/(\d+)/?", parsed.path)
        if match:
            return match.group(1)
    raise ValueError("无法识别为单篇小说 ID 或 URL")


def parse_series_id(value: str) -> str:
    """从纯数字或系列 URL 提取系列 ID，失败抛 ValueError。"""
    text = _normalize(value)
    if re.fullmatch(r"\d+", text):
        return text
    parsed = _as_url(text)
    if parsed:
        match = re.fullmatch(r"/novel/series/(\d+)/?", parsed.path)
        if match:
            return match.group(1)
    raise ValueError("无法识别为系列 ID 或 URL")


def parse_work_ref(value: str, forced_type: WorkType | None = None) -> WorkRef:
    """把用户输入解析为 WorkRef。

    优先依据 URL 结构自动识别类型；纯数字 ID 时若未强制指定类型则按单篇处理。
    """
    text = _normalize(value)
    if not text:
        raise ValueError("请输入小说或系列链接 / ID")

    parsed = _as_url(text)

    # 依据 URL 结构先自动识别，避免歧义。
    auto_type: WorkType | None = None
    if parsed:
        if re.fullmatch(r"/novel/series/\d+/?", parsed.path):
            auto_type = WorkType.SERIES
        elif (
            parsed.path.rstrip("/") == "/novel/show.php"
            or re.fullmatch(r"/novel/\d+/?", parsed.path)
        ):
            auto_type = WorkType.NOVEL

    work_type = forced_type or auto_type
    if work_type is None:
        # 纯数字且未指定类型：默认单篇。
        work_type = WorkType.NOVEL

    if work_type is WorkType.SERIES:
        return WorkRef(work_type, parse_series_id(text), url=text)
    return WorkRef(work_type, parse_novel_id(text), url=text)
