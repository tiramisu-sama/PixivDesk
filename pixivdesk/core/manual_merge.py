"""本地目录扫描与手动合并总集。

纯本地、无网络：不导入 Qt，不导入 engine / adapter / auth / urls / proxy /
cookie_file / requests。只读成品目录（顶层与 .trash），识别总集 / 分章 / 番外 /
历史版本，按用户勾选与顺序合并，原子替换目标总集，旧总集复制进 .trash。

运行时只写两处：目标总集，以及 .trash 里的一份旧总集副本。分章、番外、marker、
其他文件与 .trash 里已有文件全部不动；不移动、不恢复历史分章，不清理 .trash。

并发与保护边界：同一目录的发布用「线程锁 + 目录 fd 上的 flock」串行化，
本进程多线程与同机多进程都不会交错；后一个发布在锁内复核摘要 / stat 时发现目标
已变化即中止，不覆盖前一个结果。备份边复制边算摘要，复制前后核对同一 inode 的
stat，并核对路径上仍是该 inode，全部通过才 os.replace。不共享这把锁的外部写入者
（文本编辑器、同步盘、下载引擎）仍有一个无法消除的微秒级窗口：最后一次 stat 核对
与 os.replace 之间。POSIX 没有「目标未变才改名」的原子操作，窗口只能缩小不能消除。
窗口之外的外部改动都会被发现（原地改写改变 size / mtime_ns，先写新文件再改名改变
inode）；例外是 HFS+ 的 mtime 只有 1 秒精度，同一秒内等长的原地改写若在复制之后
发生则发现不了，APFS / ext4 纳秒精度不受影响。下载引擎与手动合并的互斥由 GUI 保证
（下载进行中不能打开对话框），core 不为引擎加锁。fcntl 缺失（非 POSIX）或 flock
不被支持（某些网络盘）时退化为仅线程锁，跨进程不再串行，但锁内摘要 / stat 复核照常。
本程序是单用户桌面程序，不防同机恶意替换符号链接，故不使用 dir_fd 系列 API。

chapter_count 语义：publish_collection 不解析 data，chapter_count 由调用方传入，
默认 0 表示调用方未告知；run_manual_merge 传 len(versions)。
"""

from __future__ import annotations

import errno
import hashlib
import itertools
import json
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:          # 非 POSIX：只有线程锁，见 _publish_lock
    fcntl = None

from .filenames import (
    MARKER_NAME,
    prefixed_name,
    safe_name,
    safe_work_title,
)
from .merge import Chapter, merge_in_order, parse_chapter_filename
from .models import WorkMeta, WorkType

# 单文件读取上限，防止误选大文件撑爆内存（测试可 monkeypatch 调小）。
_MAX_FILE_BYTES = 64 * 1024 * 1024
# marker 读取上限，超过视为损坏。
_MAX_MARKER_BYTES = 1024 * 1024
# 分块读写大小（摘要 / 备份复制），测试可 monkeypatch 调小。
_CHUNK = 1024 * 1024

_THREAD_LOCK = threading.Lock()   # 发布很少、很快，全模块共用一把即可
_LOCK_TIMEOUT = 10.0              # 秒；测试可 monkeypatch 调小
_LOCK_POLL = 0.05

_TRASH_SUFFIX_RE = re.compile(r"^(?P<base>.+) \((?P<k>\d+)\)(?P<ext>\.txt)$", re.IGNORECASE)
_COLLECTION_RE = re.compile(r"^【总集】.+\.txt$", re.IGNORECASE)
_EXTRA_RE = re.compile(r"^【番外(\d*)】.+\.txt$", re.IGNORECASE)
_CHAPTER_RE = re.compile(r"^【(\d+)】.*\.txt$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(?P<n>\d+)(?: (?P<t>.*))?$")
_EXPORT_HEADER = "# PixivDesk 导出".encode("utf-8")
_UTF8_BOM = b"\xef\xbb\xbf"


class EntryKind(Enum):
    COLLECTION = "collection"   # 总集（只展示，永不参与合并）
    CHAPTER = "chapter"         # 【NNN】标题.txt
    EXTRA = "extra"             # 【番外】/【番外N】作品名.txt
    OTHER = "other"             # 其他普通 TXT


@dataclass(frozen=True)
class SourceFile:
    path: Path
    in_trash: bool
    mtime: float


@dataclass(frozen=True)
class SourceVersion:
    """同一组内一份去重后的正文版本。"""

    number: str
    title: str
    body: bytes | None
    encoding: str
    digest: str
    files: tuple[SourceFile, ...]
    chars: int
    error: str = ""

    @property
    def is_current(self) -> bool:
        return any(not f.in_trash for f in self.files)

    @property
    def selectable(self) -> bool:
        return self.body is not None and not self.error


@dataclass
class ChapterGroup:
    key: tuple
    kind: EntryKind
    versions: list[SourceVersion]
    default_checked: bool
    flags: tuple[str, ...] = ()


@dataclass
class LibraryScan:
    directory: Path
    meta: WorkMeta
    collection_stem: str
    collection_digest: str | None
    collections: list[Path]
    groups: list[ChapterGroup]
    skipped: list[tuple[Path, str]]
    notes: list[str]
    collection_name: str = ""

    @property
    def target_path(self) -> Path:
        return self.directory / (self.collection_name or self.collection_stem + ".txt")


@dataclass(frozen=True)
class ManualMergeResult:
    path: Path
    trashed: Path | None
    chapter_count: int


class ManualMergeError(Exception):
    """手动合并失败。抛出时旧总集字节未变；若本次新建的 .trash 副本未能清除，消息里写明其路径。"""


class _BackupFailed(Exception):
    """备份内部失败且副本未能删除：residual 为残留副本路径，由 publish 转为 ManualMergeError。"""

    def __init__(self, message: str, residual: Path | None = None):
        super().__init__(message)
        self.residual = residual


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    """分块计算文件摘要，打开时带 O_NOFOLLOW，不一次读入整个文件。"""
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        while True:
            chunk = os.read(fd, _CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest()


def _silent_unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _discard(path: Path) -> str:
    """删除本次新建的副本：成功返回 ""，失败返回残留提示（拼到错误消息末尾）。"""
    try:
        os.unlink(path)
    except OSError:
        return f"（残留副本未能删除：{path}）"
    return ""


def _natural_key(text: str) -> tuple:
    parts = re.split(r"([0-9]+)", text)
    return tuple((0, int(p)) if i % 2 else (1, p) for i, p in enumerate(parts) if p)


def _logical_name(name: str, in_trash: bool) -> str:
    """.trash 内重名副本去序号（仅用于分类与显示）；顶层不去序号。保留原大小写。"""
    if in_trash:
        match = _TRASH_SUFFIX_RE.match(name)
        if match and int(match.group("k")) >= 2:
            return match.group("base") + match.group("ext")
    return name


def _classify(logical: str) -> tuple[EntryKind, tuple, int, str, str]:
    """返回 (kind, group_key, group_num, 文件名编号原文, 文件名标题)。"""
    if _COLLECTION_RE.match(logical):
        return EntryKind.COLLECTION, ("collection", logical), 0, "", ""
    extra = _EXTRA_RE.match(logical)
    if extra:
        seq = int(extra.group(1)) if extra.group(1) else 1
        label = "番外" + extra.group(1)
        return EntryKind.EXTRA, ("extra", seq), seq, "", label
    chapter = _CHAPTER_RE.match(logical)
    if chapter:
        num = chapter.group(1)
        title = logical[len(num) + 2:-4]  # 去掉 "【NNN】" 前缀与 ".txt"
        return EntryKind.CHAPTER, ("ch", int(num)), int(num), num, title
    num, title = parse_chapter_filename(logical)
    if num:
        return EntryKind.OTHER, ("ch", int(num)), int(num), num, title
    return EntryKind.OTHER, ("other", logical), 0, "", logical[:-4]


def _decode_body(raw: bytes) -> tuple[bytes | None, str, str, str]:
    """解码正文字节，返回 (body, encoding, error, flag)。body 已规范为 UTF-8。"""
    if raw.startswith(_UTF8_BOM):
        stripped = raw[len(_UTF8_BOM):]
        try:
            stripped.decode("utf-8")
        except UnicodeDecodeError:
            return None, "", "无法识别编码", ""
        return stripped, "utf-8-sig", "", ""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            return None, "", "无法识别编码", ""
        return text.encode("utf-8"), "utf-16", "", ""
    try:
        raw.decode("utf-8")
        return raw, "utf-8", "", ""
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("gb18030")
    except UnicodeDecodeError:
        return None, "", "无法识别编码", ""
    return text.encode("utf-8"), "gb18030", "", "已从 GB18030 转码，请核对"


def _split_heading(text: str, group_num: int, fname_number: str,
                   fname_title: str) -> tuple[str, str, bytes, int]:
    """拆标题行（只认 LF 的 \\n\\n，且编号等于组号）。返回 (number, title, body, chars)。"""
    idx = text.find("\n\n")
    if idx > 0:
        line = text[:idx]
        match = _HEADING_RE.fullmatch(line)
        if match and int(match.group("n")) == group_num:
            rest = text[idx + 2:]
            number = match.group("n")
            title = match.group("t") or fname_title
            return number, title, rest.encode("utf-8"), len(rest)
    return fname_number, fname_title, text.encode("utf-8"), len(text)


def _str_field(marker: dict, key: str) -> str:
    value = marker.get(key)
    return value if isinstance(value, str) else ""


def _load_marker(directory: Path) -> tuple[dict | None, str]:
    """返回 (marker 或 None, 提示)。缺失 → (None, "未找到作品标识，作品名取目录名")；
    损坏 / 非普通文件 / 过大 / 非对象 → (None, "作品标识损坏，作品名取目录名")。"""
    path = directory / MARKER_NAME
    corrupt = "作品标识损坏，作品名取目录名"
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None, "未找到作品标识，作品名取目录名"
    except OSError:
        return None, corrupt
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_MARKER_BYTES:
        return None, corrupt
    try:
        marker = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None, corrupt
    if not isinstance(marker, dict):
        return None, corrupt
    for key in ("title", "work_id", "author", "work_type"):
        value = marker.get(key)
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:      # 孤立代理码元，如 "\ud800"
                return None, corrupt
    return marker, ""


def scan_library(directory: str | Path) -> LibraryScan:
    try:
        directory = Path(directory).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:      # 不存在、权限、符号链接环
        raise ManualMergeError(f"目录不存在或无法访问：{directory}") from exc
    if not directory.is_dir():
        raise ManualMergeError(f"不是目录：{directory}")
    fallback_title = directory.name or "未命名作品"   # 只有文件系统根目录的 name 为空

    notes: list[str] = []
    skipped: list[tuple[Path, str]] = []
    marker, marker_note = _load_marker(directory)
    if marker_note:
        notes.append(marker_note)
    if marker is not None and _str_field(marker, "work_type") == WorkType.NOVEL.value:
        raise ManualMergeError("单篇作品只有一章，无需手动合并")
    if marker is not None:
        title = _str_field(marker, "title")
        work_id = _str_field(marker, "work_id")
        author = _str_field(marker, "author")
        if not title:
            title = fallback_title
            notes.append("作品标识损坏，作品名取目录名")
        meta = WorkMeta(WorkType.SERIES, work_id, title, author)
    else:
        title = fallback_title
        work_id = ""
        author = ""
        meta = WorkMeta(WorkType.SERIES, "", title, "")

    # 枚举顶层与 .trash 顶层（不递归）。
    raw_files: list[tuple[Path, bool]] = []
    top_names: list[str] = []
    trash = directory / ".trash"
    sources = [(directory, False)]
    if trash.is_dir() and not trash.is_symlink():
        sources.append((trash, True))
    collections: list[Path] = []
    named_top: list[Path] = []      # 名字匹配总集正则的顶层文件
    for parent, in_trash in sources:
        try:
            entries = sorted(parent.iterdir())
        except OSError as exc:
            raise ManualMergeError(f"无法读取目录：{exc}") from exc
        for entry in entries:
            if not in_trash:
                top_names.append(entry.name)
            if entry.is_symlink():
                skipped.append((entry, "符号链接"))
                continue
            if not entry.is_file():
                skipped.append((entry, "非普通文件"))
                continue
            if entry.suffix.lower() != ".txt":
                skipped.append((entry, "非 TXT 文件"))
                continue
            if entry.name.startswith("."):
                skipped.append((entry, "隐藏文件"))
                continue
            if _COLLECTION_RE.match(_logical_name(entry.name, in_trash)):
                collections.append(entry)
                if not in_trash:
                    named_top.append(entry)
                continue                          # 总集不读正文，不受大小上限约束
            try:
                size = entry.stat().st_size
            except OSError as exc:
                skipped.append((entry, f"读取失败：{exc}"))
                continue
            if size > _MAX_FILE_BYTES:
                skipped.append((entry, "文件过大"))
                continue
            raw_files.append((entry, in_trash))

    content_top: list[Path] = []    # 仅靠导出头部识别为总集的顶层文件
    # group_key -> list of (SourceFile, number, title, body, encoding, digest, chars, error, flag)
    grouped: dict[tuple, list] = {}
    group_kind: dict[tuple, EntryKind] = {}

    for path, in_trash in raw_files:
        logical = _logical_name(path.name, in_trash)
        kind, key, group_num, fname_number, fname_title = _classify(logical)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            skipped.append((path, f"读取失败：{exc}"))
            continue
        v_body, encoding, error, flag = _decode_body(raw)
        # 内容兜底：解码后以导出头部开头的一律改判总集（覆盖 UTF-8 / BOM / UTF-16 / GB18030）。
        if v_body is not None and (
                v_body.startswith(_EXPORT_HEADER + b"\n")
                or v_body.startswith(_EXPORT_HEADER + b"\r\n")):
            collections.append(path)
            if not in_trash:
                content_top.append(path)
            continue
        if v_body is None:
            digest = _sha256_bytes(raw)
            v_number, v_title, v_chars = fname_number, fname_title, 0
        else:
            digest = _sha256_bytes(v_body)
            text = v_body.decode("utf-8")
            if kind is EntryKind.EXTRA:
                v_number, v_title, v_chars = "", fname_title, len(text)
            elif kind is EntryKind.CHAPTER or (kind is EntryKind.OTHER and fname_number):
                v_number, v_title, v_body, v_chars = _split_heading(
                    text, group_num, fname_number, fname_title)
                digest = _sha256_bytes(v_body)
            else:
                v_number, v_title, v_chars = "", fname_title, len(text)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        sf = SourceFile(path, in_trash, mtime)
        grouped.setdefault(key, []).append(
            (sf, v_number, v_title, v_body, encoding, digest, v_chars, error, flag))
        group_kind[key] = kind

    groups: list[ChapterGroup] = []
    for key, items in grouped.items():
        kind = group_kind[key]
        # 按 digest 去重，收齐内容相同的所有文件。
        by_digest: dict[str, list] = {}
        for item in items:
            by_digest.setdefault(item[5], []).append(item)
        versions: list[SourceVersion] = []
        for digest, same in by_digest.items():
            ordered = sorted(
                same, key=lambda it: (it[0].in_trash, -it[0].mtime, str(it[0].path)))
            files = tuple(sf for sf, *_ in ordered)
            # 代表取排序后的第一份（当前优先、其次 mtime 最新），files[0] 即代表。
            _, r_number, r_title, r_body, r_encoding, _, r_chars, r_error, _r_flag = ordered[0]
            versions.append(SourceVersion(
                r_number, r_title, r_body, r_encoding, digest, files, r_chars, r_error))
        # 版本排序：当前版本在前，其余按代表文件 mtime 从新到旧，再按路径。
        versions.sort(key=lambda v: (
            not v.is_current, -v.files[0].mtime, str(v.files[0].path)))
        default = versions[0]
        flags: list[str] = []
        if not default.is_current:
            flags.append("仅历史版本")
        if default.encoding == "gb18030":
            flags.append("已从 GB18030 转码，请核对")
        if kind is EntryKind.EXTRA:
            checked = False
        else:
            checked = default.is_current
        if not default.selectable or default.encoding == "gb18030":
            checked = False
        groups.append(ChapterGroup(key, kind, versions, checked, tuple(flags)))

    groups.sort(key=lambda g: (
        (0, g.key[1], ()) if g.key[0] == "ch"
        else (1, g.key[1], ()) if g.key[0] == "extra"
        else (2, 0, _natural_key(g.key[1]))
    ))

    # 目标总集名（P1-2）：区分「名字像总集」与「仅内容像总集」，后者绝不作为目标。
    if marker is not None:
        want = prefixed_name("【总集】", safe_work_title(title, work_id)) + ".txt"
    elif len(named_top) == 1:
        want = named_top[0].name          # 沿用真实文件名（含原样大小写）
    else:
        want = prefixed_name("【总集】", safe_name(fallback_title)) + ".txt"
    # 按 want 在顶层查找已有文件：先完全相同，再 casefold 相同（兼容不区分大小写的文件系统）。
    exact = [n for n in top_names if n == want]
    if exact:
        collection_name = exact[0]
    else:
        folded = sorted(n for n in top_names if n.casefold() == want.casefold())
        if folded:
            collection_name = folded[0]
            if len(folded) > 1:
                notes.append(f"检测到多个同名总集（忽略大小写），沿用 {collection_name}")
        else:
            collection_name = want
    collection_stem = Path(collection_name).stem
    if len(named_top) > 1:
        notes.append(f"检测到多个总集，只替换 {collection_name}，其余保持不动")
    if content_top:
        notes.append("以下文件看起来是旧总集，已排除在选章之外，且不会被替换："
                     + "、".join(p.name for p in content_top))

    # 目标路径类型检查：存在但非普通文件（符号链接 / 目录）即拒绝。
    target = directory / collection_name
    try:
        st = target.lstat()
    except FileNotFoundError:
        collection_digest = None
    except OSError as exc:
        raise ManualMergeError(f"无法读取目标总集：{exc}") from exc
    else:
        if not stat.S_ISREG(st.st_mode):
            raise ManualMergeError(f"目标总集不是普通文件：{target}")
        try:
            collection_digest = _sha256_file(target)
        except OSError as exc:
            raise ManualMergeError(f"无法读取目标总集：{target}：{exc}") from exc

    return LibraryScan(directory, meta, collection_stem, collection_digest,
                       collections, groups, skipped, notes, collection_name)


def merge_manual(versions: list[SourceVersion], meta: WorkMeta, timestamp: str) -> bytes:
    if not versions:
        raise ManualMergeError("请至少勾选一章")
    for v in versions:
        if not v.selectable:
            raise ManualMergeError(f"版本不可选（{v.title or v.number}）：{v.error or '无正文'}")
    chapters = [Chapter(v.number, v.title, v.body) for v in versions]
    meta = replace(meta, chapter_count=len(chapters))
    return merge_in_order(chapters, meta, timestamp)


@contextmanager
def _publish_lock(directory: Path) -> Iterator[None]:
    """同目录发布串行化：线程锁 + 对目录 fd 加 fcntl.flock(LOCK_EX)。超时抛 ManualMergeError。

    不新建锁文件（运行时只写目标总集与 .trash 副本两处）。fcntl 缺失（非 POSIX）或
    flock 抛出 EAGAIN/EWOULDBLOCK 之外的 OSError（ENOLCK/ENOTSUP/EINVAL 等，某些网络盘）
    时退化为仅线程锁：跨进程不再串行，但锁内摘要 / stat 复核照常执行。
    """
    if not _THREAD_LOCK.acquire(timeout=_LOCK_TIMEOUT):
        raise ManualMergeError("另一个手动合并正在进行，请稍后再试")
    fd = None
    locked = False
    try:
        if fcntl is not None:
            try:
                fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            except OSError:
                fd = None
            if fd is not None:
                deadline = time.monotonic() + _LOCK_TIMEOUT
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                            break       # 不支持 flock：退化为仅线程锁
                        if time.monotonic() >= deadline:
                            raise ManualMergeError("另一个手动合并正在进行，请稍后再试")
                        time.sleep(_LOCK_POLL)
        yield
    finally:
        try:
            if fd is not None:
                try:
                    if locked:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass                    # close 会释放 flock
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        finally:
            _THREAD_LOCK.release()


def _commit_create(tmp: Path, target: Path) -> None:
    """目标不存在才创建的原子提交：首选硬链接；不支持时退化为 O_EXCL 占名 + replace。"""
    try:
        os.link(tmp, target)
    except FileExistsError as exc:
        raise ManualMergeError("目录已变化（总集已被创建），请重新扫描") from exc
    except OSError:
        # FAT/exFAT 等不支持硬链接：先独占占名，再覆盖自己刚建的空占位文件。
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o644)
        except FileExistsError as exc:
            raise ManualMergeError("目录已变化（总集已被创建），请重新扫描") from exc
        os.close(fd)
        try:
            os.replace(tmp, target)
        except OSError:
            _silent_unlink(target)
            raise
    else:
        _silent_unlink(tmp)


def _write_all(fd: int, data: bytes) -> None:
    """写完整个 data；正数短写继续写，返回 <= 0 视为失败。"""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, "写入备份副本失败（短写）")
        view = view[n:]


def _backup_verified(target: Path, trash_dir: Path, expected: str) -> tuple[Path, os.stat_result]:
    """复制旧总集进 .trash，边复制边算摘要；返回 (副本路径, 复制前的 fstat)。

    摘要与 expected 不符、或复制期间文件被改：删掉副本并抛 ManualMergeError。
    内部失败（写入 / fsync / 时间戳 / 摘要）自行清理副本；清理失败抛 _BackupFailed。
    """
    src = None
    dst = None
    copy_path: Path | None = None
    try:
        try:
            src = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ManualMergeError(f"目标总集不是普通文件：{target}") from exc
            raise
        st0 = os.fstat(src)
        if not stat.S_ISREG(st0.st_mode):
            raise ManualMergeError(f"目标总集不是普通文件：{target}")
        trash_dir.mkdir(exist_ok=True)
        if not stat.S_ISDIR(trash_dir.lstat().st_mode):
            raise ManualMergeError(f".trash 不是真实目录：{trash_dir}")
        stem, suffix = target.stem, target.suffix
        names = itertools.chain([target.name],
                                (f"{stem} ({k}){suffix}" for k in itertools.count(2)))
        for name in names:
            path = trash_dir / name
            try:
                dst = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                              | getattr(os, "O_NOFOLLOW", 0), 0o644)
            except FileExistsError:
                continue
            copy_path = path
            break
        if dst is None:
            raise ManualMergeError("无法在 .trash 中为旧总集占名")  # 理论不可达
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(src, _CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            _write_all(dst, chunk)
            total += len(chunk)
        os.fsync(dst)
        if os.fstat(dst).st_size != total:
            raise OSError(errno.EIO, "备份副本大小不符")
        os.close(dst)
        dst = None
        # 用已核对的 st0 保留时间戳与权限，避免再按路径读取 target。
        os.chmod(copy_path, stat.S_IMODE(st0.st_mode))
        os.utime(copy_path, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        st1 = os.fstat(src)
        if ((st0.st_size, st0.st_mtime_ns) != (st1.st_size, st1.st_mtime_ns)
                or digest.hexdigest() != expected):
            raise ManualMergeError("目录已变化（总集被修改），请重新扫描")
        return copy_path, st0
    except Exception as exc:
        if copy_path is not None and _discard(copy_path):
            raise _BackupFailed(str(exc), copy_path) from exc
        raise
    finally:
        if dst is not None:
            os.close(dst)
        if src is not None:
            os.close(src)


def _recheck_same(target: Path, st0: os.stat_result) -> None:
    """路径上仍是同一 inode，且 size / mtime_ns 未变；否则按「目录已变化」处理。"""
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise ManualMergeError("目录已变化（总集被修改），请重新扫描") from exc
    if (not stat.S_ISREG(st.st_mode)
            or (st.st_dev, st.st_ino) != (st0.st_dev, st0.st_ino)
            or (st.st_size, st.st_mtime_ns) != (st0.st_size, st0.st_mtime_ns)):
        raise ManualMergeError("目录已变化（总集被修改），请重新扫描")


def publish_collection(scan: LibraryScan, data: bytes, *,
                       chapter_count: int = 0) -> ManualMergeResult:
    """原子发布新总集。chapter_count 由调用方传入（不解析 data），默认 0 表示未告知。"""
    directory = scan.directory
    target = scan.target_path
    trash_dir = directory / ".trash"
    # 0. 预检（锁外）：.trash 若存在必须是真实目录（非符号链接）。
    try:
        tst = trash_dir.lstat()
    except FileNotFoundError:
        tst = None
    except OSError as exc:
        raise ManualMergeError(f"无法读取 .trash：{exc}") from exc
    if tst is not None and not stat.S_ISDIR(tst.st_mode):
        raise ManualMergeError(f".trash 不是真实目录：{trash_dir}")
    # 1. 暂存（锁外）。
    try:
        fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".tmp-", suffix=".txt")
    except OSError as exc:
        raise ManualMergeError(f"暂存新总集失败：{exc}") from exc
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        _silent_unlink(tmp_path)
        raise ManualMergeError(f"暂存新总集失败：{exc}") from exc

    copy_path: Path | None = None
    committed = False
    try:
        try:
            with _publish_lock(directory):
                if scan.collection_digest is None:    # 扫描时没有总集 → 只允许「不存在才创建」
                    _commit_create(tmp_path, target)
                else:
                    copy_path, st0 = _backup_verified(target, trash_dir, scan.collection_digest)
                    _recheck_same(target, st0)
                    os.replace(tmp_path, target)
                committed = True
        except Exception:
            if committed:                   # 新总集已就位：收尾异常不影响结果，备份保留
                return ManualMergeResult(target, copy_path, chapter_count)
            raise
    except _BackupFailed as exc:
        _silent_unlink(tmp_path)
        raise ManualMergeError(f"{exc}（残留副本未能删除：{exc.residual}）") from exc
    except OSError as exc:
        _silent_unlink(tmp_path)
        residual = _discard(copy_path) if copy_path is not None else ""
        raise ManualMergeError(f"发布新总集失败：{exc}{residual}") from exc
    except ManualMergeError as exc:
        _silent_unlink(tmp_path)
        if copy_path is not None:
            residual = _discard(copy_path)
            if residual:
                raise ManualMergeError(f"{exc}{residual}") from exc
        raise
    return ManualMergeResult(target, copy_path, chapter_count)


def run_manual_merge(scan: LibraryScan, versions: list[SourceVersion],
                     timestamp: str | None = None) -> ManualMergeResult:
    ts = timestamp or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    data = merge_manual(versions, scan.meta, ts)
    return publish_collection(scan, data, chapter_count=len(versions))


@dataclass
class Row:
    group: ChapterGroup
    checked: bool
    version_index: int


class MergeSelectionModel:
    """纯 Python 的勾选与排序模型，GUI 只是它的视图。"""

    def __init__(self, scan: LibraryScan):
        self._default_order = list(scan.groups)
        self.rows = [Row(g, g.default_checked, 0) for g in scan.groups]

    def move(self, index: int, delta: int) -> int:
        new = index + delta
        if 0 <= index < len(self.rows) and 0 <= new < len(self.rows):
            self.rows.insert(new, self.rows.pop(index))
            return new
        return index

    def set_checked(self, index: int, checked: bool) -> bool:
        row = self.rows[index]
        version = row.group.versions[row.version_index]
        if checked and not version.selectable:
            return False
        row.checked = checked
        return True

    def set_version(self, index: int, version_index: int) -> None:
        row = self.rows[index]
        row.version_index = version_index
        if not row.group.versions[version_index].selectable:
            row.checked = False

    def set_all(self, checked: bool) -> None:
        for i, row in enumerate(self.rows):
            if checked:
                self.set_checked(i, True)
            else:
                row.checked = False

    def reset_order(self) -> None:
        order = {id(g): i for i, g in enumerate(self._default_order)}
        self.rows.sort(key=lambda r: order[id(r.group)])

    def selected(self) -> list[SourceVersion]:
        return [row.group.versions[row.version_index]
                for row in self.rows if row.checked]
