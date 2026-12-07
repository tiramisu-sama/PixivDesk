"""安全文件名与保存目录管理。

自研（第三方 clean_filename 仅替换非法字符，不处理长度、行尾空格与点）。
"""

from __future__ import annotations

import itertools
import json
import os
import re
import tempfile
from pathlib import Path

from .models import WorkMeta, WorkType

# Windows 与 macOS 共同的不安全字符。
_ILLEGAL_RE = re.compile(r'[/\\:*?"<>|]')
# 控制字符（含换行、制表、0x00-0x1F）。
_CONTROL_RE = re.compile(r"[\x00-\x1f]")

# 单个文件名组件最大 UTF-8 字节数（macOS 上限 255，留余量）。
MAX_NAME_BYTES = 200

MARKER_NAME = ".pixivdesk_meta.json"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节边界截断，不切断多字节字符。"""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    for i in range(max_bytes, 0, -1):
        try:
            return data[:i].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return ""


def sanitize(name: str) -> str:
    """把任意字符串整理为安全的文件名片段。

    - 替换非法字符与控制字符为 ``_``
    - 去掉行尾空格与点
    - 去掉首尾空白
    - 空结果回退为 ``_``
    """
    text = _CONTROL_RE.sub("_", name or "")
    text = _ILLEGAL_RE.sub("_", text)
    text = text.strip().rstrip(" .")
    return text or "_"


def safe_name(name: str, max_bytes: int = MAX_NAME_BYTES) -> str:
    """先清洗再按字节限长。"""
    return _truncate_utf8(sanitize(name), max_bytes)


def safe_work_title(title: str, work_id: str) -> str:
    """作品名 -> 安全目录/文件名（空标题回退为作品 ID）。"""
    cleaned = safe_name(title)
    return cleaned if cleaned not in ("", "_") else f"work_{work_id}"


def prefixed_name(prefix: str, title: str, max_bytes: int = MAX_NAME_BYTES) -> str:
    """固定前缀 + 清洗限长标题：截断只作用于标题，前缀完整保留。"""
    budget = max_bytes - len(prefix.encode("utf-8"))
    return prefix + safe_name(title, budget)


def read_marker(directory: Path) -> dict | None:
    """读取保存目录下的作品标识文件，缺失或损坏返回 None。"""
    marker = directory / MARKER_NAME
    if not marker.exists():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def marker_payload(meta: WorkMeta) -> bytes:
    """作品标识的 JSON 字节，供引擎 staging 后原子发布。"""
    return json.dumps(
        {
            "work_id": meta.work_id,
            "work_type": meta.work_type.value,
            "title": meta.title,
            "author": meta.author,
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")


def write_marker(directory: Path, meta: WorkMeta) -> None:
    """在保存目录写入作品标识，用于同名作品冲突识别。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MARKER_NAME).write_bytes(marker_payload(meta))


def _marker_matches(directory: Path, meta: WorkMeta) -> bool:
    """目录标识与作品匹配：同时比较作品 ID 与类型（系列/单篇 ID 空间相互独立）。"""
    marker = read_marker(directory)
    return bool(
        marker
        and marker.get("work_id") == meta.work_id
        and marker.get("work_type") == meta.work_type.value
    )


def resolve_save_dir(save_root: str, meta: WorkMeta) -> Path:
    """解析最终保存目录：``<根>/<作品名>/``。

    同名作品冲突时通过作品 ID 区分（追加 `` (id)``），不静默覆盖：
    - 目录不存在 -> 直接用；
    - 目录存在且标识为同一作品（ID + 类型） -> 复用；
    - 目录存在但标识不同或缺失 -> 追加作品 ID。
    """
    root = Path(save_root)
    base = safe_work_title(meta.title, meta.work_id)

    candidate = root / base
    if not candidate.exists():
        return candidate
    if _marker_matches(candidate, meta):
        return candidate

    # 冲突或无法判定归属：追加作品 ID，若仍存在则继续加序号。
    # 标题截断留出后缀空间，避免超长标题把后缀截掉导致死循环。
    truncated = _truncate_utf8(base, MAX_NAME_BYTES - 32)
    for index in itertools.count(1):
        tag = meta.work_id if index == 1 else f"{meta.work_id}-{index}"
        candidate = root / f"{truncated} ({tag})"
        if not candidate.exists() or _marker_matches(candidate, meta):
            return candidate
    raise RuntimeError("无法解析保存目录")  # 理论不可达，仅为类型完备。


def write_atomic_replace(directory: Path, stem: str, data: bytes) -> Path:
    """原子覆写成品 TXT：先写临时文件并 fsync，再 os.replace 原子替换（覆盖旧文件）。

    用于「成品 TXT 永远最新」的输出：重下后旧成品被原子替换，不会留下写了一半
    的成品（要么是完整的新文件、要么保持旧文件）。临时文件与目标同目录，避免
    os.replace 跨文件系统。
    """
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(directory), prefix=".tmp-", suffix=".txt"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        target = directory / f"{safe_name(stem)}.txt"
        os.replace(tmp_path, target)
        return target
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def move_to_trash(entry: Path, trash_dir: Path) -> Path:
    """把文件移入 .trash 子目录，保留原文件名，重名加序号。

    供成品目录与第三方工作目录共用：被替换 / 失效的文件不直接删除，而是移入
    .trash 保留旧版供恢复，避免误删用户内容。
    """
    trash_dir.mkdir(parents=True, exist_ok=True)
    target = trash_dir / entry.name
    if target.exists():
        stem = entry.stem
        suffix = entry.suffix
        for index in itertools.count(2):
            target = trash_dir / f"{stem} ({index}){suffix}"
            if not target.exists():
                break
    entry.rename(target)
    return target


# ---- 工作目录文件分类与 .trash 安全清理 ----
#
# 文件分类约定（清理边界据此设计）：
#   * 续传必需（绝不可清）：非空 chapters/*.txt、records.csv（哪怕为空）、
#     pixivdesk_refresh.json、cover.jpg、illustrations/、三类索引
#     （_info.txt / _metadata.json / _summary.txt）。
#   * 可恢复历史（仅此可清）：下载工作目录 chapters/.trash 内的早期下架分章。
#   * 用户成品（绝不可清）：最终成品目录及其 .trash、成品 TXT、
#     .pixivdesk_meta.json marker、用户校订文件。
#   * 引擎侧车（绝不可清）：引擎源码、pixiv_cookie.example.txt、.lock 残留。
# scan_trash / purge_trash 只触碰下载工作目录白名单 .trash 内的普通文件，
# 上述其余文件天然不在清理范围内（保留成品目录及其 .trash）。


def _iter_trash_dirs(clone_root: Path) -> list[Path]:
    """白名单枚举下载工作目录内可清理的 .trash。

    仅 clone_root/series/series_*/chapters/.trash 与
    clone_root/novels/novel_*/chapters/.trash；最终成品目录及其 .trash 一律
    保留，不在清理范围。整条路径任一环节为符号链接、或解析后越出 clone_root
    即跳过，防符号链接越界误删工作目录外文件。
    """
    dirs: list[Path] = []
    if clone_root.is_symlink() or not clone_root.is_dir():
        return dirs
    root = clone_root.resolve()
    for pattern in (
        "series/series_*/chapters/.trash",
        "novels/novel_*/chapters/.trash",
    ):
        for trash in clone_root.glob(pattern):
            if trash.is_symlink():
                continue
            # 逐级核对相对 clone_root 的每一级目录均非符号链接。
            cur = clone_root
            escaped = False
            for part in trash.relative_to(clone_root).parts:
                cur = cur / part
                if cur.is_symlink():
                    escaped = True
                    break
            if escaped:
                continue
            # 解析后的真实路径仍须落在 clone_root 内（双保险）。
            try:
                resolved = trash.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if resolved.is_dir():
                dirs.append(trash)
    return dirs


def scan_trash(clone_root: str | Path) -> dict:
    """预览下载工作目录内可清理的 .trash 历史（只统计普通文件，不删除）。

    返回 {files, bytes, errors}。符号链接与嵌套子目录不计入（保留）；
    最终成品目录及其 .trash 不在范围内。
    """
    clone_root = Path(clone_root)
    files = 0
    total = 0
    errors: list[str] = []
    for trash in _iter_trash_dirs(clone_root):
        if trash.is_symlink() or not trash.is_dir():
            continue
        try:
            entries = list(trash.iterdir())
        except OSError as exc:
            errors.append(f"{trash}: {exc}")
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                total += entry.stat().st_size
                files += 1
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
    return {"files": files, "bytes": total, "errors": errors}


def purge_trash(clone_root: str | Path) -> dict:
    """安全清理下载工作目录白名单 .trash 内的早期下架分章。

    只删普通文件（符号链接跳过、嵌套子目录保留、不递归）；删空后才 rmdir；
    OSError 收集进报告不中断。返回 {files, bytes, dirs_removed, errors}。
    续传记录、成品目录及其 .trash、缓存侧车与用户校订文件均不在清理范围内。
    """
    clone_root = Path(clone_root)
    files = 0
    total = 0
    dirs_removed = 0
    errors: list[str] = []
    for trash in _iter_trash_dirs(clone_root):
        if trash.is_symlink() or not trash.is_dir():
            continue
        try:
            entries = list(trash.iterdir())
        except OSError as exc:
            errors.append(f"{trash}: {exc}")
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                size = entry.stat().st_size
                entry.unlink()
                files += 1
                total += size
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
        try:
            if not any(trash.iterdir()):
                trash.rmdir()
                dirs_removed += 1
        except OSError as exc:
            errors.append(f"{trash}: {exc}")
    return {
        "files": files,
        "bytes": total,
        "dirs_removed": dirs_removed,
        "errors": errors,
    }
