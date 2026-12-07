"""第三方 CLI 子进程封装。

以外部进程调用 pixiv-novel-epub（不 import、不复制、不修改其源码）：
- 下载前清理目标作品目录，保证任务输出隔离；
- 退出码仅用于识别参数错误（2），成败以产物解析为准；
- 进度来自磁盘上真实落盘的章节文件数与解析出的预期章节数；
- 以新进程组启动，取消时整组终止，确保无残留下载进程；
- EOF 监护进程在 GUI 异常退出后核验并终止残留 CLI 进程组；
- Cookie 通过受保护临时凭证文件注入，任务后清理。
"""

from __future__ import annotations

import csv
import hashlib
import itertools
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .cli_log import LogMark, LogTail, StageTracker, mark_log
from .timeline import Timeline
from .config import _app_support_dir
from .cookie_file import (
    clear_cli_proc,
    inject_cookie,
    prepare_slot,
    record_cli_proc,
    release_cookie,
    terminate_pgid,
)
from .merge import parse_chapter_filename
from .models import DownloadProgress, WorkRef, WorkType
from .third_party_runner import cleanup_files, write_plan, write_runner

_SERIES_INFO_FIELDS = {
    "title": re.compile(r"^系列名称[:：]\s*(.*)$"),
    "author": re.compile(r"^作者[:：]\s*(.*)$"),
    "chapter_count": re.compile(r"^章节数[:：]\s*(\d+)\s*$"),
}


@dataclass
class Artifacts:
    """第三方 CLI 落盘产物的解析结果。"""

    work_dir: str = ""
    exists: bool = False
    record_rows: list[tuple[str, str]] = field(default_factory=list)
    chapters: list[str] = field(default_factory=list)
    expected: int = 0  # 系列：series_info.txt 章节数；单篇：1
    title: str = ""
    author: str = ""


@dataclass
class AdapterResult:
    """一次 CLI 调用结束后的原始结果。"""

    exit_code: int = -1
    arg_error: bool = False
    cancelled: bool = False
    artifacts: Artifacts = field(default_factory=Artifacts)
    log_slice: str = ""
    # 清理之后、启动 CLI 之前快照的「已确认完成」章节编号 → 作品 ID 映射。
    # None 表示没有可信完成记录（首次下载）。供引擎按章号 + 作品 ID 判定哪些章是
    # 本次新下载（换 ID 的章旧记录不算数），从而只在新版正文成功保存后记录更新
    # 时间令牌。
    prior_completed: dict[int, str] | None = None
    # 清理前快照的受保护章节正文与完成记录 (文件名, 正文, 编号, 作品 ID)，供
    # 失败 / 取消时把活动缓存与 records 原样恢复。
    refresh_backup: list[tuple[str, bytes, str, str]] = field(default_factory=list)
    # 受保护章节编号 = 被刷新章 ∪ 换 ID 章。从首次清理到成品发布成功期间，
    # 任何失败 / 取消都要把这些章的旧正文、完成记录与版本信息恢复。
    protected_numbers: set[int] = field(default_factory=set)
    # 清理前的「有效章节」编号集合（非空正文 + 完成记录 ID 与预期一致 + 正文摘要
    # 核对），供引擎区分「未变化续传」与「本次新下载」。
    prior_valid: set[int] = field(default_factory=set)
    # 清理之后、启动 CLI 之前快照的完成记录行（已验证基线）。CLI 写坏 / 截断 CSV
    # 时，恢复据此保住未受影响章的记录，而非读取可能已损坏的当前文件。
    # None 表示尚未快照（清理前即失败），恢复回退到读取当前文件。
    prior_records: list[tuple[str, str]] | None = None
    # 凭证告警（仅路径与原因，不含 Cookie），由引擎透传到 DownloadResult。
    warnings: list[str] = field(default_factory=list)


# 引擎自有的更新时间令牌侧车文件（不属于第三方索引，清理时不得删除）。
_REFRESH_SIDECAR = "pixivdesk_refresh.json"


def _load_sidecar(work_dir: str | Path) -> dict:
    """读取侧车 JSON；缺失 / 损坏返回空字典。"""
    path = Path(work_dir) / _REFRESH_SIDECAR
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _str_map(value) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, str)}


def load_refresh_tokens(work_dir: str | Path) -> dict[str, str]:
    """读取已发布的更新时间令牌（novel_id → token）；缺失 / 损坏返回空。

    只含整部作品成品发布成功后提交的版本；兼容 v1 侧车（仅 tokens 字段）。
    """
    return _str_map(_load_sidecar(work_dir).get("tokens"))


def load_cache_versions(work_dir: str | Path) -> dict[str, str]:
    """读取已校验的缓存版本（novel_id → token）；缺失 / v1 侧车返回空。

    记录下载缓存中每章正文实际对应的版本（含已下载成功但尚未发布的章节），
    与已发布版本合并后作为刷新判定基线（部分失败不丢更新跟踪）。
    """
    return _str_map(_load_sidecar(work_dir).get("cache"))


def load_digests(work_dir: str | Path) -> dict[str, str]:
    """读取已验证正文摘要（novel_id → sha256）；缺失 / 损坏 / 旧侧车返回空。

    续传时据此核对缓存正文是否仍与上次验证一致：半截 / 截短 /
    回滚写坏的正文摘要不匹配，排除出续传集合后重下。
    """
    return _str_map(_load_sidecar(work_dir).get("digests"))


def _atomic_write_json(target: Path, payload: dict) -> None:
    """先写临时文件 fsync 再 os.replace，避免写一半的 JSON。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(target.parent), prefix=".tmp-", suffix=".json"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def save_version_sidecar(
    work_dir: str | Path,
    published: dict[str, str],
    cache: dict[str, str],
    digests: dict[str, str] | None = None,
) -> None:
    """原子写入 v2 侧车：tokens=已发布版本，cache=已校验缓存版本。

    digests 提供时一并写入已验证正文摘要（novel_id → sha256），供续传核对；
    不提供则不写该字段（兼容一次性写入 / 既有测试）。
    """
    payload: dict = {"version": 2, "tokens": published, "cache": cache}
    if digests is not None:
        payload["digests"] = digests
    _atomic_write_json(Path(work_dir) / _REFRESH_SIDECAR, payload)


def save_refresh_tokens(work_dir: str | Path, tokens: dict[str, str]) -> None:
    """写入已发布版本（缓存版本置空），供既有测试与一次性写入使用。"""
    save_version_sidecar(work_dir, tokens, {})


def parse_series_info(path: str) -> dict:
    """解析系列 info.txt 的标题 / 作者 / 章节数。"""
    result: dict = {"title": "", "author": "", "chapter_count": 0}
    if not os.path.exists(path):
        return result
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    for line in lines:
        for key, pattern in _SERIES_INFO_FIELDS.items():
            match = pattern.match(line)
            if match:
                if key == "chapter_count":
                    try:
                        result[key] = int(match.group(1))
                    except ValueError:
                        pass
                else:
                    result[key] = match.group(1).strip()
    return result


def load_record_rows(path: str) -> list[tuple[str, str]]:
    """读取两列 records.csv。"""
    if not os.path.exists(path):
        return []
    rows: list[tuple[str, str]] = []
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if len(row) == 2:
                rows.append((row[0].strip(), row[1].strip()))
    return rows


def effective_chapter_numbers(
    work_ref: WorkRef,
    artifacts: Artifacts,
    expected_chapter_ids: list[str] | None = None,
) -> set[int]:
    """识别「有效章节」编号集合（编号为从 1 开始的整数）。

    以章节 ID 为依据，统一判定「预期章节」与「实际下载文件」之间是否一一对应，
    供成功判定（双射相等）与进度计算（只计有效章节）复用同一套逻辑。

    有效条件（全部满足才计入）：
    1. 章节文件名能解析出数字编号；
    2. 编号属于预期集合（不越界、非额外章节）；
    3. 对应完成记录存在且 novel_id 与预期一致；
    4. 该编号的文件名与完成记录均唯一（重复视为无效）。

    预期集合：系列取 expected_chapter_ids（权威目录，第 1..N 章 → novel_id）；
    单篇仅第 1 章，novel_id 即 work_ref.work_id。
    """
    if work_ref.work_type is WorkType.SERIES:
        expected_map: dict[int, str] = {}
        if expected_chapter_ids:
            for idx, novel_id in enumerate(expected_chapter_ids):
                expected_map[idx + 1] = str(novel_id)
    else:
        expected_map = {1: str(work_ref.work_id)}

    record_map: dict[int, str] = {}
    record_dup: set[int] = set()
    for num_str, novel_id in artifacts.record_rows:
        try:
            num = int(num_str)
        except ValueError:
            continue
        if num in record_map:
            record_dup.add(num)
        else:
            record_map[num] = str(novel_id)

    valid: set[int] = set()
    seen: set[int] = set()
    file_dup: set[int] = set()
    for name in artifacts.chapters:
        number_str, _ = parse_chapter_filename(name)
        if not number_str.isdigit():
            continue
        num = int(number_str)
        if num in seen:
            file_dup.add(num)
            continue
        seen.add(num)
        if num not in expected_map:
            continue
        if num in record_dup or num not in record_map:
            continue
        if record_map[num] != expected_map[num]:
            continue
        valid.add(num)
    # 文件重复的章号整体剔除：第一个文件即使通过校验也不计有效，
    # 否则进度会把重复章算成已完成（进度虚高），与双射判定不一致。
    return valid - file_dup


def resume_valid_numbers(
    work_ref: WorkRef,
    artifacts: Artifacts,
    expected_chapter_ids: list[str] | None,
    work_dir: str | Path,
) -> set[int]:
    """续传判据：有效章节中正文摘要与已验证记录一致的子集。

    在「非空正文 + 完成记录 ID 与预期一致」之上再核对 sha256(正文) == digests[id]：
    半截 / 截短 / 回滚写坏的正文摘要不匹配，排除出续传集合，交由清理移入 .trash
    并修剪记录后重下。侧车存在即强制核对（损坏 / 无效 UTF-8 / 旧侧车无摘要时
    load_digests 返回空，全部无法验证 → 重下）；侧车缺失（首次 / 未管理）才回退
    到记录判据。远端缺更新时间时同样先经此核对，确认本地正文有效才跳过下载。
    """
    valid = effective_chapter_numbers(work_ref, artifacts, expected_chapter_ids)
    if not (Path(work_dir) / _REFRESH_SIDECAR).exists():
        return valid
    digests = load_digests(work_dir)
    if not valid:
        return set()
    if work_ref.work_type is WorkType.SERIES:
        expected_map = {
            i + 1: str(nid) for i, nid in enumerate(expected_chapter_ids or [])
        }
    else:
        expected_map = {1: str(work_ref.work_id)}
    chapters_dir = Path(artifacts.work_dir) / "chapters"
    name_by_num: dict[int, str] = {}
    for name in artifacts.chapters:
        number, _ = parse_chapter_filename(name)
        if number.isdigit():
            name_by_num[int(number)] = name
    verified: set[int] = set()
    for num in valid:
        novel_id = expected_map.get(num)
        digest = digests.get(novel_id) if novel_id else None
        name = name_by_num.get(num)
        if not digest or not name:
            continue
        try:
            content = (chapters_dir / name).read_bytes()
        except OSError:
            continue
        if hashlib.sha256(content).hexdigest() == digest:
            verified.add(num)
    return verified


def _chapter_file_names(chapters_dir: Path) -> list[str]:
    """列出 chapters 目录下非空的 .txt 文件名（空文件不计入产物）。"""
    if not chapters_dir.is_dir():
        return []
    names: list[str] = []
    try:
        entries = os.listdir(chapters_dir)
    except OSError:
        return []
    for name in entries:
        if not name.lower().endswith(".txt"):
            continue
        try:
            if (chapters_dir / name).stat().st_size > 0:
                names.append(name)
        except OSError:
            continue
    return sorted(names)


def collect_artifacts(clone_root: str, work_ref: WorkRef) -> Artifacts:
    """按作品目录扫描第三方产物。"""
    root = Path(clone_root)
    if work_ref.work_type is WorkType.SERIES:
        work_dir = root / "series" / f"series_{work_ref.work_id}"
        scope = "series"
    else:
        work_dir = root / "novels" / f"novel_{work_ref.work_id}"
        scope = "novel"

    artifacts = Artifacts(work_dir=str(work_dir), exists=work_dir.is_dir())
    if not artifacts.exists:
        return artifacts

    chapters_dir = work_dir / "chapters"
    artifacts.chapters = _chapter_file_names(chapters_dir)

    record_file = work_dir / f"{scope}_{work_ref.work_id}_records.csv"
    artifacts.record_rows = load_record_rows(str(record_file))

    if work_ref.work_type is WorkType.SERIES:
        info = parse_series_info(str(work_dir / f"series_{work_ref.work_id}_info.txt"))
        artifacts.title = info["title"]
        artifacts.author = info["author"]
        artifacts.expected = info["chapter_count"]
    else:
        artifacts.expected = 1
        # 单篇标题从 metadata.json 或章节文件名取得；作者由 AuthService 补充。
        meta_file = work_dir / f"novel_{work_ref.work_id}_metadata.json"
        artifacts.title = _novel_title(meta_file, artifacts.chapters)

    return artifacts


def _novel_title(meta_file: Path, chapters: list[str]) -> str:
    import json

    if meta_file.exists():
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            for value in data.values():
                if isinstance(value, dict) and value.get("title"):
                    return str(value["title"])
        except (json.JSONDecodeError, OSError):
            pass
    if chapters:
        # 文件名形如 "{编号} {标题}.txt"
        stem = chapters[0][:-4]
        parts = stem.split(" ", 1)
        return parts[1] if len(parts) == 2 else stem
    return ""


def _move_to_trash(entry: Path, trash_dir: Path) -> None:
    """把需要人工审核的章节移动到 .trash 子目录，保留原文件名，重名加序号。"""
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


def _write_records_atomic(record_file: Path, rows: list[tuple[str, str]]) -> None:
    """原子重写 records.csv：写失败保留旧文件，不破坏未受影响章的续传记录。"""
    fd, tmp = tempfile.mkstemp(
        dir=str(record_file.parent), prefix=".tmp-", suffix=".csv"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            for row in rows:
                writer.writerow(row)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, record_file)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _trim_records(
    record_file: Path,
    max_num: int | None = None,
    remove_numbers: set[int] | None = None,
) -> None:
    """删除 records.csv 里需要重下的章节行（缩章残留 / 正文刷新）。

    系列缩章后，第三方续传不会再请求被删掉的章节，其完成记录会永久残留，
    导致「完成记录行数 == 预期章节数」的核对永远对不齐（报 N/M）。这里按第三方
    的格式（两列、补零三位、无表头）重写：删除编号 > max_num 的行（缩章），
    以及编号属于 remove_numbers 的行（同 ID 正文刷新，需让第三方重新下载）。
    """
    rows = load_record_rows(str(record_file))
    if not rows:
        return
    remove = remove_numbers or set()
    kept: list[tuple[str, str]] = []
    changed = False
    for num_str, novel_id in rows:
        try:
            num = int(num_str)
        except ValueError:
            kept.append((num_str, novel_id))
            continue
        if (max_num is not None and num > max_num) or num in remove:
            changed = True
            continue
        kept.append((num_str, novel_id))
    if not changed:
        return
    rows: list[tuple[str, str]] = []
    for num_str, novel_id in kept:
        try:
            formatted = f"{int(num_str):03d}"
        except ValueError:
            formatted = num_str
        rows.append((formatted, novel_id))
    _write_records_atomic(record_file, rows)


def _normalize_novel_chapter_names(work_dir: Path) -> None:
    """把单篇非补零编号的章节文件名归一为补零三位（「1 标题.txt」→「001 标题.txt」）。

    固定 CLI 写单篇用原始编号、续传却按补零编号查找，二者不一致会让未变化单篇
    每次重复请求正文。归一后 CLI 续传可命中跳过；已补零或撞名的文件不动。
    """
    chapters_dir = work_dir / "chapters"
    if not chapters_dir.is_dir():
        return
    try:
        entries = list(chapters_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_file() or not entry.name.lower().endswith(".txt"):
            continue
        number, title = parse_chapter_filename(entry.name)
        if not number.isdigit():
            continue
        padded = f"{int(number):03d}"
        if number == padded:
            continue
        target = chapters_dir / f"{padded} {title}.txt"
        if target.exists():
            continue
        try:
            entry.rename(target)
        except OSError:
            continue


class DownloaderAdapter:
    """把一次下载任务翻译为第三方 CLI 调用并收集结果。"""

    def __init__(
        self,
        third_party_python: str,
        third_party_cli: str,
        *,
        state_dir: Path | None = None,
        catalog_replay: bool = True,
        skip_series_cover: bool = True,
    ):
        self.python = third_party_python
        self.cli = third_party_cli
        # 凭证注入状态目录：默认用户级配置目录，测试传 tmp 目录。
        self.state_dir = Path(state_dir) if state_dir is not None else _app_support_dir()
        # 第三方加速开关（仅系列任务生效，默认开启）。
        self.catalog_replay = bool(catalog_replay)
        self.skip_series_cover = bool(skip_series_cover)

    @property
    def clone_root(self) -> Path:
        return Path(self.cli).resolve().parent

    def work_dir(self, work_ref: WorkRef) -> Path:
        if work_ref.work_type is WorkType.SERIES:
            return self.clone_root / "series" / f"series_{work_ref.work_id}"
        return self.clone_root / "novels" / f"novel_{work_ref.work_id}"

    def _completed_chapter_numbers(
        self, work_ref: WorkRef, work_dir: Path
    ) -> set[int] | None:
        """读取 records.csv 里「已确认完成」的章节编号集合。

        返回 None 表示没有可信的完成记录（首次下载或记录缺失），此时不应
        据此删除章节文件。records 的编号字段按整数归一化，与章节文件名前缀匹配。
        """
        if work_ref.work_type is WorkType.SERIES:
            record_file = work_dir / f"series_{work_ref.work_id}_records.csv"
        else:
            record_file = work_dir / f"novel_{work_ref.work_id}_records.csv"
        rows = load_record_rows(str(record_file))
        if not rows:
            return None
        numbers: set[int] = set()
        for num_str, _ in rows:
            try:
                numbers.add(int(num_str))
            except ValueError:
                continue
        return numbers

    def _record_file(self, work_ref: WorkRef, work_dir: Path) -> Path:
        scope = "series" if work_ref.work_type is WorkType.SERIES else "novel"
        return work_dir / f"{scope}_{work_ref.work_id}_records.csv"

    def _completed_record_map(
        self, work_ref: WorkRef, work_dir: Path
    ) -> dict[int, str] | None:
        """读取 records.csv 的「章节编号 → 作品 ID」映射；无记录返回 None。

        与 _completed_chapter_numbers 同源，但保留作品 ID，供引擎区分换 ID 章节
        （旧作品的完成记录不能算到新作品头上）。
        """
        rows = load_record_rows(str(self._record_file(work_ref, work_dir)))
        if not rows:
            return None
        mapping: dict[int, str] = {}
        for num_str, novel_id in rows:
            try:
                mapping[int(num_str)] = str(novel_id)
            except ValueError:
                continue
        return mapping

    def _stale_chapter_numbers(
        self, work_ref: WorkRef, work_dir: Path, expected_chapter_ids: list[str] | None
    ) -> set[int]:
        """返回「章节序号对应作品 ID 已变化」的章节编号集合（需强制重下）。

        系列某章换成别的作品后，章节文件与 records.csv 都还停留在旧 novel_id，
        第三方续传只按章节编号跳过、不核对 novel_id，会把旧正文当成品。这里用
        权威目录映射比对 records 里的 novel_id，识别出需要重下的章节。
        """
        if work_ref.work_type is not WorkType.SERIES or not expected_chapter_ids:
            return set()
        record_file = work_dir / f"series_{work_ref.work_id}_records.csv"
        stale: set[int] = set()
        for num_str, novel_id in load_record_rows(str(record_file)):
            try:
                idx = int(num_str) - 1
            except ValueError:
                continue
            if 0 <= idx < len(expected_chapter_ids) and str(novel_id) != str(expected_chapter_ids[idx]):
                stale.add(idx + 1)
        return stale

    def clean_work_dir(
        self,
        work_ref: WorkRef,
        expected_chapter_ids: list[str] | None = None,
        refresh_numbers: set[int] | None = None,
    ) -> list[str]:
        """下载前清理会破坏判定准确性的产物，仅保留「已确认完成」的非空章节。

        两级清理策略：
        - 空章节（0 字节）是明确损坏的占位/半截产物，直接删除；
        - 非空但需纠错的章节（换章、缩章、无完成记录的残缺文件）移动到
          chapters/.trash 子目录，保留原文件名供人工审核，避免误删用户内容。

        同时删除第三方会重新生成的索引文件（info/metadata/summary）；records.csv
        是累积完成记录必须保留（续传依赖），缩章时仅修剪编号超出的行。

        返回清理失败的错误信息列表（非空表示有删除/移动失败，需向上报错）。
        不再递归删除整个作品目录，避免误删用户放在其中的校订文件。
        """
        work_dir = self.work_dir(work_ref)
        if not work_dir.is_dir():
            return []

        errors: list[str] = []

        # 必须在删除索引文件之前读取完成记录。
        completed = self._completed_chapter_numbers(work_ref, work_dir)
        stale = self._stale_chapter_numbers(work_ref, work_dir, expected_chapter_ids)
        refresh = refresh_numbers or set()

        # 缩章：目录抓取成功时当前章节数 = 映射长度；编号超出的章节是「已缩掉」
        # 的残留，必须连同其 records 一起修剪，否则重试永远报 N/M 无法恢复。
        expected_total = (
            len(expected_chapter_ids)
            if work_ref.work_type is WorkType.SERIES and expected_chapter_ids is not None
            else None
        )

        # 可验证 = 单篇，或系列且拿到权威目录。可验证时以「有效章节」（非空正文 +
        # 完成记录 ID 与预期一致）作为续传判据：缺正文 / 缺记录 / 换 ID / 缩章 /
        # 重复的半截文件一律排除出续传集合，避免旧完成记录让半截文件过校验。
        verifiable = (
            work_ref.work_type is WorkType.NOVEL or expected_chapter_ids is not None
        )
        valid = (
            resume_valid_numbers(
                work_ref,
                collect_artifacts(str(self.clone_root), work_ref),
                expected_chapter_ids,
                work_dir,
            )
            if verifiable
            else set()
        )

        # 索引文件由第三方重新生成，直接删除。
        index_suffixes = (
            "_info.txt",
            "_metadata.json",
            "_summary.txt",
        )
        try:
            entries = list(work_dir.iterdir())
        except OSError as exc:
            return [f"读取作品目录失败：{exc}"]
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.name.endswith(index_suffixes):
                try:
                    entry.unlink()
                except OSError as exc:
                    errors.append(f"删除索引文件 {entry.name} 失败：{exc}")

        chapters_dir = work_dir / "chapters"
        if chapters_dir.is_dir():
            try:
                chapter_entries = list(chapters_dir.iterdir())
            except OSError as exc:
                errors.append(f"读取章节目录失败：{exc}")
                chapter_entries = []
            trash_dir = chapters_dir / ".trash"
            for entry in chapter_entries:
                if not entry.is_file() or not entry.name.lower().endswith(".txt"):
                    continue
                number, _ = parse_chapter_filename(entry.name)
                num = int(number) if number.isdigit() else None
                try:
                    empty = entry.stat().st_size == 0
                except OSError:
                    continue
                if empty:
                    # 空文件明确损坏，直接删除。
                    try:
                        entry.unlink()
                    except OSError as exc:
                        errors.append(f"删除空章节 {entry.name} 失败：{exc}")
                    continue
                if verifiable:
                    # stale / 缩章 / 缺记录 / 缺正文均不属于 valid，统一排除。
                    should_remove = num is not None and (
                        num in refresh or num not in valid
                    )
                else:
                    # 目录未知时保留旧保守行为：不据缺失记录删除本地章节。
                    should_remove = (
                        (completed is not None and num is not None and num not in completed)
                        or (num is not None and num in stale)
                        or (num is not None and num in refresh)
                    )
                if should_remove:
                    # 非空但需纠错的章节保留到 .trash 供人工审核。
                    try:
                        _move_to_trash(entry, trash_dir)
                    except OSError as exc:
                        errors.append(f"移动章节 {entry.name} 到 .trash 失败：{exc}")

        # records.csv：缩章时修剪编号超出的行，避免「完成记录行数 == 预期章节数」
        # 核对永久对不齐；正文刷新时删除需重下章节的行，让第三方重新下载。
        # 单篇刷新同样要删 records 行，故按类型取 record_file。
        if work_ref.work_type is WorkType.SERIES:
            record_file = work_dir / f"series_{work_ref.work_id}_records.csv"
            max_num = expected_total
        else:
            record_file = work_dir / f"novel_{work_ref.work_id}_records.csv"
            max_num = None
        if verifiable:
            # 仅保留「有效且非刷新」章的记录行：失效记录（缺正文 / 空文件 / 换 ID /
            # 缩章 / 重复）整体删除，让第三方对这些章重新下载。
            keep = valid - refresh
            row_nums: set[int] = set()
            for num_str, _ in load_record_rows(str(record_file)):
                try:
                    row_nums.add(int(num_str))
                except ValueError:
                    continue
            remove = row_nums - keep
            if remove:
                try:
                    _trim_records(record_file, None, remove)
                except OSError as exc:
                    errors.append(f"修剪完成记录失败：{exc}")
        elif max_num is not None or refresh:
            try:
                _trim_records(record_file, max_num, refresh)
            except OSError as exc:
                errors.append(f"修剪完成记录失败：{exc}")

        # 单篇续传命名对齐：固定 CLI 以 --chapter 1 写出「1 标题.txt」，
        # 但其续传按补零「001 *.txt」查找，导致未变化单篇每次重复请求正文。这里把
        # 已有非补零缓存归一为补零命名，使 CLI 续传命中并跳过（兼容旧「1 ...」缓存）。
        if work_ref.work_type is WorkType.NOVEL:
            _normalize_novel_chapter_names(work_dir)

        return errors

    def _snapshot_refresh(
        self, work_ref: WorkRef, protected_numbers: set[int]
    ) -> list[tuple[str, bytes, str, str]]:
        """清理前快照受保护章节的非空正文与完成记录，供失败时恢复。

        保护范围为被刷新章 ∪ 换 ID 章；快照其全部非空文件，并记录完成记录里的
        作品 ID（无记录时为空串，恢复时只写回正文、不补记录行）。
        """
        if not protected_numbers:
            return []
        work_dir = self.work_dir(work_ref)
        chapters_dir = work_dir / "chapters"
        if not chapters_dir.is_dir():
            return []
        records: dict[int, str] = {}
        for num_str, novel_id in load_record_rows(str(self._record_file(work_ref, work_dir))):
            try:
                records[int(num_str)] = str(novel_id)
            except ValueError:
                continue
        backup: list[tuple[str, bytes, str, str]] = []
        # 读取失败必须向上抛：备份不可用时若继续清理会移走有效旧章且无法恢复
        # 。调用方在任何文件变更之前中止下载。
        entries = list(chapters_dir.iterdir())
        for entry in entries:
            if not entry.is_file() or not entry.name.lower().endswith(".txt"):
                continue
            number, _ = parse_chapter_filename(entry.name)
            if not number.isdigit() or int(number) not in protected_numbers:
                continue
            num = int(number)
            content = entry.read_bytes()
            if content:
                backup.append(
                    (entry.name, content, f"{num:03d}", records.get(num, ""))
                )
        return backup

    def restore_refresh_backup(
        self,
        work_ref: WorkRef,
        backup: list[tuple[str, bytes, str, str]],
        protected_numbers: set[int],
        baseline_records: list[tuple[str, str]] | None = None,
    ) -> list[str]:
        """刷新失败 / 取消时把被替换的旧章节原样恢复。

        对每个受保护章号：删除当前全部同号 .txt（半截 / 改名 / 本轮未提交的新
        正文），写回快照旧正文；records 保留非保护行，保护行整体以快照行替换。
        非保护行优先取 baseline_records（启动 CLI 前已验证记录）：固定版 CLI 写坏 /
        截断 CSV 时，当前文件可能已丢失未受影响章的记录，用基线保住它们，健康重试
        只重下被刷新章；未提供基线时回退读取当前文件。
        幂等：重复调用结果一致。返回恢复过程中的错误信息（空表示全部恢复成功）。
        """
        protected = set(protected_numbers or set())
        if not backup and not protected:
            return []
        work_dir = self.work_dir(work_ref)
        chapters_dir = work_dir / "chapters"
        errors: list[str] = []
        try:
            chapters_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return [f"恢复缓存目录失败：{exc}"]
        try:
            entries = list(chapters_dir.iterdir())
        except OSError as exc:
            entries = []
            errors.append(f"读取章节目录失败：{exc}")
        for entry in entries:
            if not entry.is_file() or not entry.name.lower().endswith(".txt"):
                continue
            number, _ = parse_chapter_filename(entry.name)
            if number.isdigit() and int(number) in protected:
                try:
                    entry.unlink()
                except OSError as exc:
                    errors.append(f"清理未提交章节 {entry.name} 失败：{exc}")
        restored_nums: set[int] = set()
        for name, content, num_str, _novel_id in backup:
            try:
                (chapters_dir / name).write_bytes(content)
            except OSError as exc:
                errors.append(f"恢复章节 {name} 失败：{exc}")
                continue
            try:
                restored_nums.add(int(num_str))
            except ValueError:
                continue
        record_file = self._record_file(work_ref, work_dir)
        by_num: dict[int, str] = {}
        source = (
            baseline_records
            if baseline_records is not None
            else load_record_rows(str(record_file))
        )
        for num_str, novel_id in source:
            try:
                num = int(num_str)
            except ValueError:
                continue
            if num not in protected:
                by_num[num] = str(novel_id)
        # 只有正文成功写回的章号才补记录行：恢复写失败的半截 / 缺失正文不得
        # 重新获得完成记录，否则下次会被当成完整正文发布。
        for _name, _content, num_str, novel_id in backup:
            if not novel_id:
                continue
            try:
                num = int(num_str)
            except ValueError:
                continue
            if num in restored_nums:
                by_num[num] = str(novel_id)
        if not by_num and not record_file.exists():
            return errors
        try:
            _write_records_atomic(
                record_file, [(f"{num:03d}", by_num[num]) for num in sorted(by_num)]
            )
        except OSError as exc:
            errors.append(f"恢复完成记录失败：{exc}")
        return errors

    def _build_command(self, work_ref: WorkRef) -> list[str]:
        # cli.py 统一用真实路径：EOF 监护与启动恢复按 realpath 弱核验命令行，
        # 若启动用软链路径而核验用 realpath，软链配置下两边对不上会漏杀孤儿。
        # Python 解释器仍用配置路径，保留虚拟环境。
        cli = os.path.realpath(self.cli)
        if work_ref.work_type is WorkType.SERIES:
            return [self.python, cli, "series", work_ref.work_id]
        return [self.python, cli, "novel", work_ref.work_id, "--chapter", "1"]

    def _build_runner_command(
        self, work_ref: WorkRef, runner: Path, plan: Path
    ) -> list[str]:
        """经 runner 启动第三方，参数与原 series 命令一致。"""
        cli = os.path.realpath(self.cli)
        return [
            self.python,
            str(runner),
            cli,
            str(plan),
            "series",
            work_ref.work_id,
        ]

    def run(
        self,
        work_ref: WorkRef,
        cookie: str,
        *,
        cancel_event: threading.Event,
        on_progress: Callable[[DownloadProgress], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        expected_chapter_ids: list[str] | None = None,
        refresh_numbers: set[int] | None = None,
        on_notice: Callable[[str], None] | None = None,
        timeline: Timeline | None = None,
        replay_records: list[tuple[str, bytes]] | None = None,
    ) -> AdapterResult:
        """同步运行 CLI 并返回原始结果；期间通过回调上报真实进度。

        on_notice：凭证相关的用户提示（如第三方目录原有文件被改名保存）。
        """
        clone_root = self.clone_root
        log_file = clone_root / "logs" / "download.log"

        result = AdapterResult()
        # 在任何清理或文件变更之前先检查取消，避免「已取消」任务仍清理旧章/索引。
        if cancel_event.is_set():
            result.cancelled = True
            return result

        work_dir = self.work_dir(work_ref)
        refresh = refresh_numbers or set()
        stale = self._stale_chapter_numbers(work_ref, work_dir, expected_chapter_ids)
        # 清理前的有效章节（非空正文 + 完成记录 ID 与预期一致），供引擎区分
        # 「未变化续传」与「本次新下载」，让续传正文保留实际对应的版本。
        pre_artifacts = collect_artifacts(str(clone_root), work_ref)
        result.prior_valid = resume_valid_numbers(
            work_ref, pre_artifacts, expected_chapter_ids, work_dir
        )
        # 缩章残留（编号超出当前目录）也受保护：清理会把它们移走 / 修剪，若本次
        # 失败须恢复其旧正文与记录，避免丢活动缓存。
        shrink: set[int] = set()
        if work_ref.work_type is WorkType.SERIES and expected_chapter_ids is not None:
            total = len(expected_chapter_ids)
            for name in pre_artifacts.chapters:
                number, _ = parse_chapter_filename(name)
                if number.isdigit() and int(number) > total:
                    shrink.add(int(number))
            for num_str, _ in pre_artifacts.record_rows:
                try:
                    num = int(num_str)
                except ValueError:
                    continue
                if num > total:
                    shrink.add(num)
        # 旧版本保护范围 = 被刷新章 ∪ 换 ID 章 ∪ 缩章：自首次清理起至成品发布成功，
        # 任何失败 / 取消都须恢复这些章的旧正文、完成记录与版本信息。
        result.protected_numbers = refresh | stale | shrink
        # 清理前先快照受保护章的旧正文与完成记录：清理会把它们移入 .trash 并修剪
        # records 行，若本次失败需据此把活动缓存与记录原样恢复。
        # 备份读取失败时尚未改动任何文件，直接中止下载。
        try:
            result.refresh_backup = self._snapshot_refresh(
                work_ref, result.protected_numbers
            )
        except OSError as exc:
            raise RuntimeError(
                f"刷新前备份旧章节失败，已中止下载，本地文件未改动：{exc}"
            ) from exc

        try:
            cleanup_errors = self.clean_work_dir(work_ref, expected_chapter_ids, refresh_numbers)
            if cleanup_errors:
                raise RuntimeError("清理旧产物失败：" + "；".join(cleanup_errors))

            # 清理之后快照「已确认完成」章节编号 → 作品 ID：被刷新 / 缩章的章节记录已
            # 修剪，不在映射中；换 ID 章节保留旧作品 ID。
            result.prior_completed = self._completed_record_map(work_ref, work_dir)
            # 启动 CLI 前快照已验证完成记录行：CLI 写坏 / 截断 CSV 时据此恢复
            # 未受影响章的记录。
            result.prior_records = load_record_rows(
                str(self._record_file(work_ref, work_dir))
            )

            # 清理之后、启动 CLI 之前再检查一次取消（保留既有防线）。
            if cancel_event.is_set():
                result.cancelled = True
                return result

            # 凭证注入：钥匙串是唯一来源。已登录 → 直接对目标
            # O_EXCL|O_NOFOLLOW 0600 创建凭证文件（先写清理记录再写正文），任务
            # 结束后删除；匿名 → 只保证槽位为空，不写凭证文件。归属未知的文件
            # 保留原样并抛 CookieFileError 停止下载（防护 A）。
            handle = None
            if cookie:
                handle, notes = inject_cookie(clone_root, cookie, self.state_dir)
            else:
                notes = prepare_slot(clone_root, self.state_dir)
            for note in notes:
                if on_notice:
                    on_notice(note)
            plan_path: Path | None = None
            runner_path: Path | None = None
            try:
                log_mark = mark_log(log_file)

                command = self._build_command(work_ref)
                # 仅系列任务、且开关打开时经 runner 启动。
                # 写临时文件失败只回退原命令，绝不让任务失败。
                if work_ref.work_type is WorkType.SERIES and (
                    self.catalog_replay or self.skip_series_cover
                ):
                    try:
                        plan_path = write_plan(
                            self.state_dir,
                            replay_records if self.catalog_replay else None,
                            self.skip_series_cover,
                        )
                        runner_path = write_runner(self.state_dir)
                        command = self._build_runner_command(
                            work_ref, runner_path, plan_path
                        )
                    except OSError:
                        cleanup_files(plan_path, runner_path)
                        plan_path = runner_path = None
                        if on_log:
                            on_log("第三方加速未启用：临时文件写入失败")
                if on_log:
                    on_log("$ " + " ".join(_redact(command, cookie)))

                if cancel_event.is_set():
                    result.cancelled = True
                    return result

                # EOF 监护：先启动监护再 Popen CLI。GUI 异常
                # 退出后管道写端关闭触发 EOF，监护弱核验后终止残留 CLI 进程组。
                if timeline is not None:
                    try:
                        timeline.observe_completed(
                            self._current_progress(work_ref, expected_chapter_ids).completed
                        )
                    except Exception:  # noqa: BLE001 —— 计时绝不影响下载
                        pass
                guardian = _start_guardian()
                try:
                    proc = subprocess.Popen(
                        command,
                        cwd=str(clone_root),
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except BaseException:
                    _stop_guardian(guardian)
                    raise
                try:
                    # 先登记监护（µs 级管道写，最小化未就绪窗口），再写
                    # cli_proc.json（ps 可能慢，此时监护已覆盖）；登录 + 匿名
                    # 都登记，供启动恢复强核验并终止孤儿。
                    _register_guardian(guardian, proc.pid, os.path.realpath(self.cli))
                    record_cli_proc(self.state_dir, proc.pid, self.cli)
                    if timeline is not None:
                        timeline.mark("popen")

                    # 轮询子进程，同时上报真实进度。D 阶段实时提示：
                    # 增量读 download.log → StageTracker 映射为脱敏中文
                    # 阶段文案，只改 stage 字段；(completed, total, stage) 去重，
                    # 同一状态不重复上报。提示属尽力而为，异常即停用、回落原 stage。
                    tail = (
                        LogTail(log_file, log_mark)
                        if on_progress or timeline is not None
                        else None
                    )
                    tracker = StageTracker(work_ref.work_type)
                    last_key = None
                    normal_exit = False
                    while True:
                        code = proc.poll()
                        if code is not None:
                            result.exit_code = code
                            result.arg_error = code == 2
                            normal_exit = True
                            break

                        if cancel_event.is_set():
                            _terminate_process_group(proc)
                            result.cancelled = True
                            break

                        if on_progress:
                            progress = self._current_progress(work_ref, expected_chapter_ids)
                            if tail is not None:
                                try:
                                    for line in tail.poll():
                                        tracker.feed(line)
                                        if timeline is not None:
                                            timeline.observe_line(line)
                                    progress.stage = tracker.stage(progress.completed, progress.stage)
                                except Exception:  # noqa: BLE001 —— 绝不影响下载
                                    tail = None
                            if timeline is not None:
                                timeline.observe_completed(progress.completed)
                            key = (progress.completed, progress.total, progress.stage)
                            if key != last_key:
                                on_progress(progress)
                                last_key = key
                        time.sleep(0.25)

                    # 正常退出时补采队列尾部：不能只依赖 on_progress 的轮询，
                    # 否则首章请求 / 首章落盘可能整段丢失（EN-2）。取消 / 异常
                    # 分支不补采，避免给未完成任务伪造阶段。
                    if normal_exit and timeline is not None:
                        try:
                            if tail is not None:
                                for line in tail.poll():
                                    tracker.feed(line)
                                    timeline.observe_line(line)
                            timeline.observe_completed(
                                self._current_progress(
                                    work_ref, expected_chapter_ids
                                ).completed
                            )
                        except Exception:  # noqa: BLE001 —— 计时绝不影响下载
                            pass
                finally:
                    # 无论成功、失败还是取消，都确保第三方进程组无残留。
                    # 主进程可能已自行退出但其孙进程仍存活，因此不能以
                    # proc.poll() 是否为 None 作为是否需要清理的依据。
                    # 先杀组、再清登记、后关监护写端：监护见 pgid 消失静默退出。
                    _terminate_process_group(proc)
                    clear_cli_proc(self.state_dir)
                    _stop_guardian(guardian)

                # 单篇本次新下载的正文可能被 CLI 写成非补零「1 标题.txt」，归一为补零
                # 命名后再收集产物，保证下次续传命中且产物文件名一致。
                if work_ref.work_type is WorkType.NOVEL:
                    _normalize_novel_chapter_names(self.work_dir(work_ref))
                result.artifacts = collect_artifacts(str(clone_root), work_ref)
                result.log_slice = _redact_log(
                    _read_log_slice(log_file, log_mark, cookie=cookie), cookie
                )
                return result
            finally:
                # 成功 / 失败 / 取消 / 异常都删除临时凭证文件（只删 inode 匹配者），
                # 绝不留钥匙串明文；删除告警写入 result.warnings 由引擎透传。
                if handle:
                    result.warnings += release_cookie(handle, self.state_dir)
                # 计划文件与 runner 脚本一律在任务结束时删除；
                # runner 自身读完计划也会删，启动恢复再兜底清理残留。
                cleanup_files(plan_path, runner_path)
        except Exception:
            # 清理 / 启动 / 运行期异常：先把受保护章的旧正文与记录恢复，再向上抛。
            # 覆盖 Popen 启动失败、清理失败等「CLI 未落盘任何新正文」的情形。
            errs = self.restore_refresh_backup(
                work_ref, result.refresh_backup, result.protected_numbers,
                baseline_records=result.prior_records,
            )
            if errs and on_log:
                on_log("刷新中止后恢复下载缓存出错：" + "；".join(errs))
            raise

    def _current_progress(
        self, work_ref: WorkRef, expected_chapter_ids: list[str] | None = None
    ) -> DownloadProgress:
        total = 1
        stage = "下载正文"
        if work_ref.work_type is WorkType.SERIES:
            if expected_chapter_ids is not None:
                # 权威目录已由引擎提前抓取：总数直接取映射长度，进度条不再等
                # 第三方在下载正文前重建 series_info.txt，避免长时间转圈。
                total = len(expected_chapter_ids)
                stage = "下载章节"
            else:
                info = parse_series_info(
                    str(self.work_dir(work_ref) / f"series_{work_ref.work_id}_info.txt")
                )
                total = info["chapter_count"]
                stage = "解析系列目录" if total == 0 else "下载章节"
        # 进度只计「有效章节」：属于预期集合且已验证有效的章节，与成功判定共用同一套判据。
        artifacts = collect_artifacts(str(self.clone_root), work_ref)
        completed = len(effective_chapter_numbers(work_ref, artifacts, expected_chapter_ids))
        return DownloadProgress(completed=completed, total=total, stage=stage)


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """终止进程组并确保无残留进程（与崩溃恢复共用 cookie_file.terminate_pgid）。

    进程以 start_new_session=True 启动，进程组 id 恒等于主进程 pid。即使主进程
    已自行退出、`proc.poll()` 不再为 None，同进程组的孤儿子进程仍可能存活，因此
    不能因主进程退出就提前返回，必须继续对进程组补发 SIGKILL 并确认其消失，
    最后 reap 主进程避免僵尸。
    """
    # 优先取实际进程组 id；主进程已退出时 getpgid 失败，回退为其 pid
    #（start_new_session=True 时两者一致，且进程组只要仍有成员就仍以该 id 存在）。
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        pgid = proc.pid
    terminate_pgid(pgid)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


# EOF 监护脚本（POSIX sh）：阻塞读注册行（pgid<TAB>CLI realpath），写端关闭
# （GUI 退出）触发 EOF 后，用 ps -A 按 pgid 过滤（不用 ps -g，BSD 与 procps
# 语义不一致）并弱核验命令行包含 CLI 路径，匹配才 TERM→KILL 整组；组已消失 /
# 核验不匹配 / 注册行畸形 → 静默退出，绝不杀外国进程。
_GUARDIAN_SCRIPT = """\
IFS='\t' read -r pgid cli || exit 0
case "$pgid" in ''|*[!0-9]*) exit 0 ;; esac
[ "$pgid" -gt 0 ] || exit 0
[ -n "$cli" ] || exit 0
while IFS= read -r _line; do :; done
members=$(ps -A -o pid=,pgid=,command= | awk -v g="$pgid" '$2==g')
[ -n "$members" ] || exit 0
printf '%s\\n' "$members" | grep -F -- "$cli" >/dev/null || exit 0
kill -TERM "-$pgid" 2>/dev/null || exit 0
i=0
while [ "$i" -lt 40 ]; do
  kill -0 "-$pgid" 2>/dev/null || exit 0
  sleep 0.05
  i=$((i + 1))
done
kill -KILL "-$pgid" 2>/dev/null
i=0
while [ "$i" -lt 60 ]; do
  kill -0 "-$pgid" 2>/dev/null || exit 0
  sleep 0.05
  i=$((i + 1))
done
exit 0
"""


def _start_guardian() -> subprocess.Popen | None:
    """启动 EOF 监护进程（独立会话，阻塞等注册行）；失败 → None。

    监护失败不中止下载：cli_proc.json 登记 + 启动恢复仍是兜底。
    """
    try:
        return subprocess.Popen(
            ["/bin/sh", "-c", _GUARDIAN_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None


def _register_guardian(
    guardian: subprocess.Popen | None, pgid: int, cli_realpath: str
) -> None:
    """写注册行（pgid<TAB>CLI realpath）并 flush；不关写端（EOF 是监护触发器）。"""
    if guardian is None:
        return
    try:
        guardian.stdin.write(f"{pgid}\t{cli_realpath}\n".encode("utf-8"))
        guardian.stdin.flush()
    except (OSError, ValueError):
        pass


def _stop_guardian(guardian: subprocess.Popen | None) -> None:
    """关写端触发 EOF 并 reap 监护；超时 kill 确保无监护残留。"""
    if guardian is None:
        return
    try:
        guardian.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        guardian.wait(timeout=6)
    except subprocess.TimeoutExpired:
        try:
            guardian.kill()
        except OSError:
            pass
        try:
            guardian.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


_SLICE_HEAD = 16 * 1024
_SLICE_TAIL = 48 * 1024


def _secret_patterns(cookie: str) -> list[tuple[str, str]]:
    """_redact_log 会替换的子串及其替换值：整串 Cookie 在前，随后各 key=value 片段。

    切片安全切点与脱敏共用同一张表，保证切点避开的正是脱敏认得的子串。
    key/value 切分与去空行为与原 _redact_log 完全一致。
    """
    if not cookie:
        return []
    pats = [(cookie, "***")]
    for fragment in cookie.split(";"):
        fragment = fragment.strip()
        if "=" in fragment:
            key, _, value = fragment.partition("=")
            if value:
                pats.append((f"{key}={value}", f"{key}=***"))
    return pats


def _is_cont(b: int) -> bool:
    """UTF-8 续字节（10xxxxxx）。"""
    return 0x80 <= b <= 0xBF


def _straddling(buf: bytes, pos: int, pats: list[bytes]) -> tuple[int, int] | None:
    """返回一个横跨 pos（start < pos < end）的受保护子串的出现位置，没有则 None。

    每个模式只需一次局部 find：在 [pos-len+1, …) 内找到的第一处出现，
    只要 i < pos 就必有 i + len > pos，即一定横跨切点。
    """
    for p in pats:
        i = buf.find(p, max(0, pos - len(p) + 1), pos + len(p) - 1)
        if i != -1 and i < pos:
            return i, i + len(p)
    return None


def _read_log_slice(
    log_file: Path,
    mark: LogMark,
    head_bytes: int = _SLICE_HEAD,
    tail_bytes: int = _SLICE_TAIL,
    *,
    cookie: str = "",
) -> str:
    """读取本次运行新增的日志片段（供技术日志查看与失败分类）。

    基于 LogMark 的 (dev, ino) 判断轮转：inode 变化（或起始时文件不存在）
    与截断都从 0 读，修复旧逻辑「轮转后新文件长过旧偏移就从中途读、漏掉
    开头 401/超时证据」的隐患。文件不存在或 OSError → ""。

    增量超过 head+tail 预算时保留头部 head_bytes + 尾部 tail_bytes，
    中间插省略标记；≤ 预算时与旧实现逐字节相同。切点只落在安全位置：
    1) 不在任何 UTF-8 字符中间；2) 不在任何受保护子串（_secret_patterns）
    的一次出现中间。优先按行对齐，其次 UTF-8 对齐（最多移动 3 字节），
    最后避开凭证（头退到凭证开头、尾跳到凭证结尾）。保留区里的凭证都是
    完整的，随后的 _redact_log 一定能整段认出；单独解码头尾不产生新 U+FFFD。
    标记不含任何失败分类证据子串。
    """
    try:
        with open(log_file, "rb") as f:
            st = os.fstat(f.fileno())
            if (st.st_dev, st.st_ino) != (mark.dev, mark.ino) or st.st_size < mark.offset:
                offset = 0
            else:
                offset = mark.offset
            length = st.st_size - offset
            if length <= head_bytes + tail_bytes:
                f.seek(offset)
                return f.read(length).decode("utf-8", errors="replace")
            pats = [p.encode("utf-8") for p, _ in _secret_patterns(cookie)]
            margin = max((len(p) for p in pats), default=0) + 4  # 4 = UTF-8 最长字符
            # 头：多读 margin 字节，只用于判断切点，不输出
            f.seek(offset)
            hbuf = f.read(head_bytes + margin)
            # 尾：向前多读 margin 字节，起点不早于 offset
            tpos = st.st_size - tail_bytes
            tstart = max(offset, tpos - margin)
            f.seek(tstart)
            tbuf = f.read(st.st_size - tstart)
        # 头切点：优先按行对齐（只在前 head_bytes 内找 \n）
        c = hbuf.rfind(b"\n", 0, head_bytes)
        c = head_bytes if c == -1 else c + 1
        for _ in range(3):  # UTF-8 对齐，最多回退 3 字节
            if 0 < c < len(hbuf) and _is_cont(hbuf[c]):
                c -= 1
        while m := _straddling(hbuf, c, pats):  # 落在凭证中间 → 退到凭证开头
            c = m[0]
        head = hbuf[:c]
        # 尾切点：优先按行对齐
        s = tpos - tstart
        nl = tbuf.find(b"\n", s)
        if nl != -1:
            s = nl + 1
        for _ in range(3):  # UTF-8 对齐，最多前进 3 字节
            if s < len(tbuf) and _is_cont(tbuf[s]):
                s += 1
        while m := _straddling(tbuf, s, pats):  # 落在凭证中间 → 跳到凭证结尾
            s = m[1]
        tail = tbuf[s:]
        omitted = length - len(head) - len(tail)
        marker = f"\n[…中间已省略 {omitted} 字节…]\n"
        return (
            head.decode("utf-8", errors="replace")
            + marker
            + tail.decode("utf-8", errors="replace")
        )
    except OSError:
        return ""


def _redact(command: list[str], cookie: str = "") -> list[str]:
    """把命令里可能出现的敏感项打码，避免 Cookie 进入日志。"""
    parts = [
        str(part) if "cookie" not in str(part).lower() else "***" for part in command
    ]
    if cookie:
        parts = [part.replace(cookie, "***") for part in parts]
    return parts


def _redact_log(text: str, cookie: str) -> str:
    """对第三方日志片段做凭证脱敏，避免 Cookie 随技术日志外泄。

    与切片安全切点共用 _secret_patterns 同一张表，
    替换顺序与语义不变：先整串 → ***，再各片段 → key=***。
    """
    if not text or not cookie:
        return text
    for pattern, replacement in _secret_patterns(cookie):
        text = text.replace(pattern, replacement)
    return text
