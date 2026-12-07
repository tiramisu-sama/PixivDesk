"""Timeline（`[计时]` 单行日志）纯逻辑测试。"""

from __future__ import annotations

from pixivdesk.core.cli_log import (
    COVER_DOWNLOADING,
    COVER_EXISTS,
    COVER_FAILED,
    COVER_NONE,
    COVER_SAVED,
    COVER_SKIPPED,
    FETCHING_CONTENT,
    SERIES_RESOLVED,
    SERIES_RESOLVING,
)
from pixivdesk.core.timeline import Timeline


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_missing_stages_render_placeholder():
    # T-1：全部阶段缺失时只输出固定文案与占位符。
    line = Timeline(Clock()).line()
    assert line.startswith("[计时] ")
    assert "凭证 —" in line
    assert "总览 —" in line
    assert "目录 —" in line
    assert "本地准备 —" in line
    assert "第三方启动 —" in line
    assert "第三方总览 —" in line
    assert "封面 —" in line
    assert "第三方目录 —" in line
    assert "回放 —" in line
    assert "首章请求 —" in line
    assert "首章落盘 —" in line
    assert "重试 0" in line
    assert line.endswith("(第三方段 ±0.25s)")


def test_full_sequence_segments():
    # T-1：典型系列任务的分段数值与页数。
    clock = Clock()
    tl = Timeline(clock)
    clock.advance(1.1)
    tl.mark("meta")
    clock.advance(1.0)
    tl.count_page()
    tl.count_page()
    tl.mark("catalog_done")
    clock.advance(0.04)
    tl.mark("adapter")
    clock.advance(0.1)
    tl.mark("popen")
    clock.advance(0.05)
    tl.observe_line(SERIES_RESOLVING)
    clock.advance(0.5)
    tl.observe_line(COVER_DOWNLOADING)
    clock.advance(0.6)
    tl.observe_line(COVER_SAVED)
    clock.advance(0.02)
    tl.observe_line(SERIES_RESOLVED)
    clock.advance(0.2)
    tl.observe_line(FETCHING_CONTENT)
    clock.advance(1.7)
    tl.observe_completed(0)
    tl.observe_completed(1)
    line = tl.line()
    assert "总览 1.1s" in line
    assert "目录 1.0s(2页)" in line
    assert "本地准备 0.1s" in line
    assert "第三方启动 0.05s" in line
    assert "第三方总览 0.5s" in line
    assert "封面 0.6s" in line
    assert "第三方目录 0.02s" in line
    assert "首章请求 @3.6s" in line
    assert "首章落盘 @5.3s" in line
    assert "重试 0" in line


def test_line_relative_to_task_start_with_offset_clock():
    # TL-1：单调时钟不从 0 开始时，各段仍相对任务起点；凭证段单独计时。
    clock = Clock(now=1000.0)
    tl = Timeline(clock)
    clock.advance(0.2)
    tl.mark("cookie")
    clock.advance(1.1)
    tl.mark("meta")
    clock.advance(1.0)
    tl.count_page()
    tl.mark("catalog_done")
    clock.advance(0.1)
    tl.mark("adapter")
    clock.advance(0.2)
    tl.mark("popen")
    clock.advance(0.5)
    tl.observe_line(SERIES_RESOLVING)
    clock.advance(0.6)
    tl.observe_line(COVER_DOWNLOADING)
    clock.advance(2.7)
    tl.observe_line(COVER_SAVED)
    clock.advance(0.3)
    tl.observe_line(SERIES_RESOLVED)
    clock.advance(0.2)
    tl.observe_line(FETCHING_CONTENT)
    tl.observe_completed(0)
    clock.advance(1.0)
    tl.observe_completed(1)
    line = tl.line()
    for fragment in (
        "凭证 0.2s",
        "总览 1.1s",
        "目录 1.0s(1页)",
        "本地准备 0.3s",
        "第三方启动 0.5s",
        "第三方总览 0.6s",
        "封面 2.7s",
        "第三方目录 0.3s",
        "首章请求 @6.9s",
        "首章落盘 @7.9s",
    ):
        assert fragment in line
    assert "1000" not in line and "1001" not in line


def test_cover_skip_bounds_third_party_overview():
    # TL-2：封面跳过行同时也是「第三方总览」的终点。
    clock = Clock()
    tl = Timeline(clock)
    tl.mark("popen")
    tl.observe_line(SERIES_RESOLVING)
    clock.advance(0.3)
    tl.observe_line(COVER_SKIPPED)
    clock.advance(0.5)
    tl.observe_line(SERIES_RESOLVED)
    line = tl.line()
    assert "第三方总览 0.3s" in line
    assert "封面 跳过" in line
    assert "第三方目录 0.5s" in line


def test_no_cover_boundary_leaves_third_party_split_unknown():
    # TL-3：没有封面边界时总览与目录不可拆分，显示占位符而非把总览混进目录。
    tl = Timeline(Clock())
    tl.observe_line(SERIES_RESOLVING)
    tl.observe_line(SERIES_RESOLVED)
    line = tl.line()
    assert "第三方总览 —" in line
    assert "第三方目录 —" in line


def test_cover_states():
    # T-1：封面四种结束状态的文案。
    for marker, text in (
        (COVER_EXISTS, "已存在"),
        (COVER_NONE, "无封面"),
        (COVER_FAILED[0], "失败"),
        (COVER_FAILED[1], "失败"),
    ):
        clock = Clock()
        tl = Timeline(clock)
        tl.observe_line(SERIES_RESOLVING)
        tl.observe_line(marker)
        assert f"封面 {text}" in tl.line()


def test_output_never_contains_sensitive_text():
    # T-1 / TL-4（含新增「凭证」段）：原始日志中的 URL / Cookie / 路径 / 标题
    # 不可能进入计时行。
    clock = Clock()
    tl = Timeline(clock)
    clock.advance(0.3)
    tl.mark("cookie")
    tl.observe_line(
        "Fetching novel content https://www.pixiv.net/ajax/novel/123 "
        "PHPSESSID=secret /Users/me/作品标题/001.txt"
    )
    tl.observe_line("Downloading series cover image: https://i.pximg.net/secret.jpg")
    line = tl.line()
    assert "凭证 0.3s" in line
    for secret in ("http", "PHPSESSID", "secret", "/Users", "作品标题", "pximg"):
        assert secret not in line


def test_completed_baseline_only_counts_growth():
    # T-1：续传时首次观察值作为基线，不误报首章落盘。
    clock = Clock()
    tl = Timeline(clock)
    tl.observe_completed(3)
    clock.advance(1.0)
    tl.observe_completed(3)
    assert "首章落盘 —" in tl.line()
    tl.observe_completed(4)
    assert "首章落盘 @1.0s" in tl.line()


def test_replay_counts_and_cover_skip():
    # R-6：runner 固定标记 → 回放命中/未命中计数与封面「跳过」。
    from pixivdesk.core.cli_log import COVER_SKIPPED, REPLAY_HIT, REPLAY_MISS

    tl = Timeline(Clock())
    tl.observe_line(REPLAY_HIT)
    tl.observe_line(REPLAY_HIT)
    tl.observe_line(REPLAY_MISS)
    tl.observe_line(COVER_SKIPPED)
    tl.observe_line("[INFO] Retrying...")
    line = tl.line()
    assert "回放 2/3" in line
    assert "封面 跳过" in line
    assert "重试 1" in line
