"""下载任务分段计时（常驻 `[计时]` 单行技术日志）。

纯逻辑模块：不依赖 Qt / 网络，只接收引擎与 adapter 的打点和第三方日志行。

脱敏保证：输出只由固定阶段文案、`—` / `跳过` / `已存在` / `无封面` / `失败`
与经过校验的整数、保留 1–2 位小数的数字组成；原始日志行、URL、标题、路径
与 Cookie 在构造上不可能进入输出。
"""

from __future__ import annotations

import time
from typing import Callable

from .cli_log import (
    COVER_DOWNLOADING,
    COVER_EXISTS,
    COVER_FAILED,
    COVER_NONE,
    COVER_SAVED,
    COVER_SKIPPED,
    FETCHING_CONTENT,
    REPLAY_HIT,
    REPLAY_MISS,
    SERIES_RESOLVED,
    SERIES_RESOLVING,
)

_NA = "—"
_THIRD_PARTY_SUFFIX = " (第三方段 ±0.25s)"


class Timeline:
    """一次下载任务的分段计时器。

    - mark(name)：记录某阶段**第一次**发生的单调时钟时刻；
    - count_page()：目录分页计数（含空末页）；
    - observe_line(line)：从第三方日志行识别封面 / 解析阶段与重试；
    - observe_completed(n)：首次观察值作为基线，之后增长即「首章落盘」；
    - line()：格式化恰好一行 `[计时] …`，可重复调用，结果稳定。
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._t0 = clock()
        self._marks: dict[str, float] = {}
        self._pages = 0
        self._retries = 0
        self._replay_hit = 0
        self._replay_miss = 0
        self._cover_state: str | None = None
        self._chapter_baseline: int | None = None

    # ---- 打点 ----
    def mark(self, name: str) -> None:
        self._marks.setdefault(name, self._clock())

    def count_page(self) -> None:
        self._pages += 1

    def observe_line(self, line: str) -> None:
        if not line:
            return
        if REPLAY_HIT in line:
            self._replay_hit += 1
            return
        if REPLAY_MISS in line:
            self._replay_miss += 1
            return
        if "Retrying..." in line:
            self._retries += 1
        if COVER_SKIPPED in line:
            self._cover_state = "skip"
            self.mark("cover_end")
        elif COVER_DOWNLOADING in line:
            self.mark("cover_start")
        elif COVER_EXISTS in line:
            self._cover_state = "exists"
            self.mark("cover_end")
        elif COVER_SAVED in line:
            self._cover_state = "saved"
            self.mark("cover_end")
        elif COVER_NONE in line:
            self._cover_state = "none"
            self.mark("cover_end")
        elif any(marker in line for marker in COVER_FAILED):
            self._cover_state = "failed"
            self.mark("cover_end")
        elif SERIES_RESOLVING in line:
            self.mark("resolving")
        elif SERIES_RESOLVED in line:
            self.mark("resolved")
        elif FETCHING_CONTENT in line:
            self.mark("fetching")

    def observe_completed(self, completed: int) -> None:
        if self._chapter_baseline is None:
            self._chapter_baseline = completed
        elif completed > self._chapter_baseline:
            self.mark("chapter")

    # ---- 输出 ----
    def line(self) -> str:
        parts = [
            f"凭证 {self._dur(None, 'cookie')}",
            f"总览 {self._dur(self._overview_start(), 'meta')}",
            f"目录 {self._catalog_text()}",
            f"本地准备 {self._dur(self._local_start(), 'popen')}",
            f"第三方启动 {self._dur('popen', 'resolving')}",
            f"第三方总览 {self._third_party_overview_text()}",
            f"封面 {self._cover_text()}",
            f"第三方目录 {self._dur('cover_end', 'resolved')}",
            f"回放 {self._replay_text()}",
            f"首章请求 {self._at('fetching')}",
            f"首章落盘 {self._at('chapter')}",
            f"重试 {self._retries}",
        ]
        return "[计时] " + "｜".join(parts) + _THIRD_PARTY_SUFFIX

    def _overview_start(self) -> str | None:
        # 总览从钥匙串读取结束算起；没有凭证打点时回退到任务起点。
        return "cookie" if "cookie" in self._marks else None

    def _local_start(self) -> str | None:
        return "catalog_done" if "catalog_done" in self._marks else "meta"

    def _third_party_overview_text(self) -> str:
        # 封面边界：优先 DOWNLOADING；否则取 SKIPPED / EXISTS / NONE / FAILED 中
        # 最先出现的一行。没有边界时总览无法与目录拆分，显示占位符。
        boundary = "cover_start" if "cover_start" in self._marks else "cover_end"
        return self._dur("resolving", boundary)

    def _catalog_text(self) -> str:
        if "catalog_done" not in self._marks or "meta" not in self._marks:
            return _NA
        return f"{self._fmt(self._marks['catalog_done'] - self._marks['meta'])}({self._pages}页)"

    def _dur(self, start: str | None, end: str) -> str:
        end_t = self._marks.get(end)
        if end_t is None:
            return _NA
        # 起点缺失时相对任务起点（t0），绝不返回单调时钟绝对值。
        start_t = self._t0 if start is None else self._marks.get(start)
        if start_t is None:
            return _NA
        return self._fmt(end_t - start_t)

    def _at(self, name: str) -> str:
        t = self._marks.get(name)
        if t is None:
            return _NA
        return "@" + self._fmt(t - self._t0)

    def _cover_text(self) -> str:
        state = self._cover_state
        if state == "skip":
            return "跳过"
        if state == "exists":
            return "已存在"
        if state == "none":
            return "无封面"
        if state == "failed":
            return "失败"
        if state == "saved":
            start = self._marks.get("cover_start")
            end = self._marks.get("cover_end")
            if start is not None and end is not None:
                return self._fmt(end - start)
        return _NA

    def _replay_text(self) -> str:
        total = self._replay_hit + self._replay_miss
        if total == 0:
            return _NA
        return f"{self._replay_hit}/{total}"

    @staticmethod
    def _fmt(seconds: float) -> str:
        if seconds < 0:
            seconds = 0.0
        if seconds < 0.1:
            return f"{seconds:.2f}s"
        return f"{seconds:.1f}s"
