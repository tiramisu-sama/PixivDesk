"""第三方 CLI 日志的实时阶段解析（D 阶段实时提示）。

纯逻辑模块：不依赖 Qt，不 import adapter / engine，完全离线可测。

- 标记常量：第三方日志标记的唯一定义处（BENCH_MARKERS）；
- LogMark / mark_log：Popen 前记录日志文件的 (dev, ino, size)；
- LogTail：增量读取，处理轮转 / 截断 / 半行 / 跨块 UTF-8 / 超长行；
- StageTracker：日志行 → 结构化阶段的状态机，只进不退、同态去重。

脱敏保证：StageTracker.stage() 的返回值只由 _TEXTS 常量、adapter 传入的
default 常量与两个经过范围校验的 1–9 整数组成，从不拼接原始日志文本，
日志里的 URL、路径、Cookie、标题在构造上不可能进入进度条文案。

范围声明：阶段与基准标记在此维护；失败分类证据仍在 engine.py:621-637
（_NETWORK_LOG_EVIDENCE / _CONTENT_LOG_EVIDENCE），本次不迁移。第三方升级时
两处都要对照新版本的日志文案重新核对。
"""

from __future__ import annotations

import codecs
import os
import re
from dataclasses import dataclass
from enum import Enum, IntEnum
from pathlib import Path

from .models import WorkType

# —— 第三方 pixiv-novel-epub 日志标记（子串、区分大小写）——
# 对照 0.10.1（85fd5bb）核实：scraper.py:516/556、novel.py:54/61、
# http.py:45-61、scraper.py:345/348/539/542/545。
SERIES_RESOLVING = "Resolving Pixiv series metadata"  # scraper.py:516
COVER_DOWNLOADING = "Downloading series cover image"  # novel.py:59
COVER_EXISTS = "Cover image already exists"  # novel.py:54
COVER_SAVED = "Cover image saved"  # novel.py:61（首次下载封面落盘，V2 核实）
COVER_NONE = "Series overview has no cover image"  # novel.py:49
COVER_FAILED = (
    "Cover image download failed",  # novel.py:63
    "Cover download error",  # scraper.py:532
)
SERIES_RESOLVED = "Series resolved successfully"  # scraper.py:556
RETRY_MARKERS = ("Retrying...", "on attempt")  # http.py:45-62
FETCHING_CONTENT = "Fetching novel content"  # scraper.py:348
CHAPTER_SKIP = "already exists locally. Skipping"  # scraper.py:345
FATAL_MARKERS = (
    "Failed to resolve series metadata",
    "timed out after multiple attempts",
    "A network error occurred",
)  # scraper.py:539/542/545

# runner 固定日志标记：由 third_party_runner 写入，第三方
# download.log 中可被 LogTail 捕获。均不含引擎失败分类 / 重试 / 致命证据子串。
REPLAY_HIT = "[PixivDesk] catalog replay hit"
REPLAY_MISS = "[PixivDesk] catalog replay miss"
COVER_SKIPPED = "[PixivDesk] series cover skipped"

# 基准标记表：与第三方日志关键文案逐键、逐值对应的标准快照。
# COVER_SAVED 只服务产品阶段提示，不进基准表。
BENCH_MARKERS = {
    "d_start": SERIES_RESOLVING,
    "cover_skip": COVER_EXISTS,
    "d_end": SERIES_RESOLVED,
    "retry": list(RETRY_MARKERS),
    "contaminate": [FETCHING_CONTENT],
    "chapter_skip": CHAPTER_SKIP,
    "fatal": list(FATAL_MARKERS),
}

# 重试 warning 的 k/n 格式（http.py:45/51/61，V1 核实）：
# "… timed out on attempt k/n. Retrying..." / "Connection error occurred
# during … on attempt k/n. Retrying..." / "Request error occurred during …
# on attempt k/n: {exc}"。k、n 均为 1–9 的整数，越界视为异常行。
_RETRY_RE = re.compile(r"on attempt (\d{1,2})/(\d{1,2})")

# 进度条短文案唯一来源（§3.5 决策 1：短文案 + 最小宽度 + tooltip）。
# 重试模板中 {k} 是「即将进行的尝试序号」（日志 k 失败 → 显示 k+1）。
_TEXTS = {
    "launching": "启动第三方…",
    "series_running": "解析系列…",
    "novel_running": "获取作品信息…",
    "overview": "获取系列总览…",
    "cover": "下载封面…",
    "catalog": "获取系列目录…",
    "resolved": "目录已解析…",
    "novel_fetching": "获取正文…",
    "retry_timeout": "请求超时，重试 {k}/{n}…",
    "retry_connection": "连接出错，重试 {k}/{n}…",
    "retry_request": "请求出错，重试 {k}/{n}…",
    "retry_timeout_exhausted": "请求超时，重试已用尽",
    "retry_connection_exhausted": "连接出错，重试已用尽",
    "retry_request_exhausted": "请求出错，重试已用尽",
}


@dataclass(frozen=True)
class LogMark:
    """Popen 前日志文件的身份与起始偏移。文件不存在 / stat 失败时 dev/ino 为 None。"""

    dev: int | None
    ino: int | None
    offset: int


def mark_log(path: Path) -> LogMark:
    try:
        st = os.stat(path)
    except OSError:
        return LogMark(None, None, 0)
    return LogMark(st.st_dev, st.st_ino, st.st_size)


class LogTail:
    """增量读取日志文件，返回本次新增的完整行（不含换行符，跳过空行）。

    - 每次 poll 重新 open + 对已打开 fd fstat：inode 与数据必来自同一文件，
      不存在「先 stat 再 open」被轮转插队的竞态；读完即关，不跨轮询持有 fd。
    - inode 变化（轮转 / 起始不存在）→ 从 0 读；同 inode 但 size < offset
      （截断）→ 从 0 读；两者都清空半行缓冲与丢弃标志。
    - 单次最多读 max_bytes，剩余留到下次 poll；末尾半行留缓冲等补齐。
    - 切行语义覆盖常见换行符（\\n、\\r、\\r\\n 均视为换行），并使用增量解码器，
      块边界切断多字节字符不会产生 U+FFFD。
    - 超长行（无论是否已带换行）一律丢弃，不交给下游：单次读入即完整的超长行
      直接丢弃（不设 discarding，避免误丢下一行）；缓冲超过 max_line 仍无换行
      → 清空并丢弃到下一个换行。
    - FileNotFoundError / 其他 OSError → 返回 []，状态不变，不向外抛。
    """

    def __init__(
        self,
        path: Path,
        mark: LogMark,
        *,
        max_bytes: int = 256 * 1024,
        max_line: int = 64 * 1024,
    ) -> None:
        self._path = path
        self._dev = mark.dev
        self._ino = mark.ino
        self._offset = mark.offset
        self._max_bytes = max_bytes
        self._max_line = max_line
        self._buf = ""
        self._discarding = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def poll(self) -> list[str]:
        try:
            with open(self._path, "rb") as f:
                st = os.fstat(f.fileno())
                if (st.st_dev, st.st_ino) != (self._dev, self._ino):
                    # 轮转（log_setup 在 FileHandler 创建前 shutil.move 旧文件）
                    # 或起始时文件不存在：新文件从 0 开始就是本任务完整增量。
                    self._dev, self._ino = st.st_dev, st.st_ino
                    self._reset()
                elif st.st_size < self._offset:
                    # 截断（防御 copytruncate 一类）：从 0 重读。
                    self._reset()
                if st.st_size == self._offset:
                    return []
                f.seek(self._offset)
                data = f.read(min(st.st_size - self._offset, self._max_bytes))
        except OSError:
            return []
        self._offset += len(data)
        return self._split(data)

    def _reset(self) -> None:
        self._offset = 0
        self._buf = ""
        self._discarding = False
        self._decoder.reset()

    def _split(self, data: bytes) -> list[str]:
        buf = self._buf + self._decoder.decode(data)
        lines: list[str] = []

        def _commit(line: str) -> None:
            if self._discarding:
                self._discarding = False  # 跨 poll 的超长行在此结束，丢弃其尾段
            elif len(line) > self._max_line:
                pass  # 单次读入即已完整的超长行：丢弃，不设 discarding
            elif line:
                lines.append(line)

        start = 0
        i = 0
        while i < len(buf):
            ch = buf[i]
            if ch == "\r":
                line = buf[start:i]
                if i + 1 < len(buf) and buf[i + 1] == "\n":
                    i += 1
                i += 1
                start = i
                _commit(line)
            elif ch == "\n":
                line = buf[start:i]
                i += 1
                start = i
                _commit(line)
            else:
                i += 1
        self._buf = buf[start:]
        if len(self._buf) > self._max_line:
            self._buf = ""
            self._discarding = True
        return lines


class Phase(IntEnum):
    """D 阶段进度（只进不退）。"""

    LAUNCHING = 0  # 已 Popen，本任务尚无任何日志行
    RUNNING = 1  # 已有日志行（如 ===== 时间戳 ===== 头），尚未命中具体标记
    OVERVIEW = 2  # 命中 SERIES_RESOLVING
    COVER = 3  # 命中 COVER_DOWNLOADING（封面阶段盲区）
    CATALOG = 4  # 命中 COVER_EXISTS / COVER_SAVED / COVER_NONE / COVER_FAILED / COVER_SKIPPED
    RESOLVED = 5  # 命中 SERIES_RESOLVED
    CHAPTERS = 6  # 进入章节循环（章节标记行，或 completed > baseline）


class RetryKind(Enum):
    TIMEOUT = "timeout"  # "… timed out on attempt k/n. Retrying..."
    CONNECTION = "connection"  # "Connection error occurred during … on attempt k/n. Retrying..."
    REQUEST = "request"  # 其余含 "on attempt k/n" 的行（如 "Request error occurred during …"）


class StageTracker:
    """日志行 → 阶段文案的状态机（系列 / 单篇共用，单篇阶段集合更小）。

    - feed()：按 §1.4 规则表分类行；重试叠加态只由合法 k/n 行设置，
      任何非重试行清除叠加态；越界 k/n 完全忽略（不动阶段、不清叠加态）。
    - stage()：首次调用记录 baseline；completed 比上次增加 → 清叠加态；
      系列 completed > baseline → 进入 CHAPTERS（续传时启动瞬间 completed
      就可能大于 0，不能用 >0 作判据）。返回值只来自 _TEXTS / default /
      范围校验后的整数，构造上脱敏。
    """

    def __init__(self, work_type: WorkType) -> None:
        self._work_type = work_type
        self.phase = Phase.LAUNCHING
        self._retry: tuple[RetryKind, int, int] | None = None
        self._novel_fetching = False
        self._baseline: int | None = None
        self._last_completed: int | None = None

    def feed(self, line: str) -> None:
        if not line:
            return
        m = _RETRY_RE.search(line)
        if m is not None:
            k, n = int(m.group(1)), int(m.group(2))
            if 1 <= k <= n <= 9:
                if "timed out" in line:
                    kind = RetryKind.TIMEOUT
                elif "Connection error occurred during" in line:
                    kind = RetryKind.CONNECTION
                else:
                    kind = RetryKind.REQUEST
                self._retry = (kind, k, n)
            # 越界 k/n：异常行，完全忽略（阶段不变、叠加态不清）。
            return
        # 非重试行：第三方已继续前进，清除重试叠加态。
        self._retry = None
        if SERIES_RESOLVING in line:
            self._advance(Phase.OVERVIEW)
        elif COVER_DOWNLOADING in line:
            self._advance(Phase.COVER)
        elif (
            COVER_EXISTS in line
            or COVER_SAVED in line
            or COVER_NONE in line
            or COVER_SKIPPED in line
            or any(marker in line for marker in COVER_FAILED)
        ):
            self._advance(Phase.CATALOG)
        elif SERIES_RESOLVED in line:
            self._advance(Phase.RESOLVED)
        elif self._work_type is WorkType.SERIES and (
            CHAPTER_SKIP in line or FETCHING_CONTENT in line
        ):
            self._advance(Phase.CHAPTERS)
        elif self._work_type is WorkType.NOVEL and FETCHING_CONTENT in line:
            self._novel_fetching = True
        else:
            self._advance(Phase.RUNNING)

    def _advance(self, phase: Phase) -> None:
        if phase > self.phase:
            self.phase = phase

    def stage(self, completed: int, default: str) -> str:
        if self._baseline is None:
            self._baseline = completed
        if self._last_completed is not None and completed > self._last_completed:
            self._retry = None
        self._last_completed = completed
        if self._work_type is WorkType.SERIES and completed > self._baseline:
            self._advance(Phase.CHAPTERS)
        if self._retry is not None:
            kind, k, n = self._retry
            # 章节阶段与 D 阶段共用同一条重试文案，不再拼接 default
            # 前缀（计数前缀已表明进入章节下载，语义不丢，且标签永不截断）。
            return self._retry_text(kind, k, n)
        return self._base_text(completed, default)

    def _base_text(self, completed: int, default: str) -> str:
        if self._work_type is WorkType.NOVEL:
            if self._novel_fetching:
                return _TEXTS["novel_fetching"] if completed < 1 else default
            if self.phase is Phase.LAUNCHING:
                return _TEXTS["launching"]
            return _TEXTS["novel_running"]
        if self.phase is Phase.LAUNCHING:
            return _TEXTS["launching"]
        if self.phase is Phase.RUNNING:
            return _TEXTS["series_running"]
        if self.phase is Phase.OVERVIEW:
            return _TEXTS["overview"]
        if self.phase is Phase.COVER:
            return _TEXTS["cover"]
        if self.phase is Phase.CATALOG:
            return _TEXTS["catalog"]
        if self.phase is Phase.RESOLVED:
            return _TEXTS["resolved"]
        return default  # CHAPTERS：与现状一致（下载章节）

    @staticmethod
    def _retry_text(kind: RetryKind, k: int, n: int) -> str:
        if k >= n:
            return _TEXTS[f"retry_{kind.value}_exhausted"]
        # 日志「on attempt k/n」= 第 k 次失败、即将第 k+1 次。
        return _TEXTS[f"retry_{kind.value}"].format(k=k + 1, n=n)
