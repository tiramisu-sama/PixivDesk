"""adapter 经第三方 runner 启动。"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from pixivdesk.core.adapter import DownloaderAdapter
from pixivdesk.core.models import DownloadProgress, WorkRef, WorkType
from pixivdesk.core.third_party_runner import PLAN_PREFIX, RUNNER_PREFIX
from pixivdesk.core.timeline import Timeline


def _make_cli(root: Path) -> Path:
    (root / "logs").mkdir(parents=True)
    (root / "series").mkdir()
    (root / "novels").mkdir()
    cli = root / "cli.py"
    cli.write_text(
        "import os, sys\n"
        "p = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', 'download.log')\n"
        "with open(p, 'a', encoding='utf-8') as f:\n"
        "    f.write('Resolving Pixiv series metadata' + chr(10))\n"
        "    f.write('[PixivDesk] catalog replay hit' + chr(10))\n"
        "    f.write('[PixivDesk] series cover skipped' + chr(10))\n"
        "    f.write('Resolved 1 chapters' + chr(10))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    return cli


def _residual(state: Path) -> list[str]:
    return [p.name for p in state.iterdir()
            if p.name.startswith((PLAN_PREFIX, RUNNER_PREFIX))]


def test_disabled_switches_use_direct_command(tmp_path, monkeypatch):
    # R-3：两个开关都关 → 不写 runner / 计划，走原命令。
    root = tmp_path / "engine"
    cli = _make_cli(root)
    state = tmp_path / "state"
    adapter = DownloaderAdapter(
        sys.executable, str(cli), state_dir=state,
        catalog_replay=False, skip_series_cover=False,
    )
    called: list[str] = []
    direct = adapter._build_command
    monkeypatch.setattr(
        adapter, "_build_command", lambda wr: called.append("direct") or direct(wr)
    )
    runner = adapter._build_runner_command
    monkeypatch.setattr(
        adapter, "_build_runner_command",
        lambda wr, r, p: called.append("runner") or runner(wr, r, p),
    )
    result = adapter.run(
        WorkRef(WorkType.SERIES, "1"), "",
        cancel_event=threading.Event(), on_progress=lambda p: None,
    )
    assert result.exit_code == 0
    assert called == ["direct"]
    assert _residual(state) == []


def test_enabled_switches_use_runner_and_cleanup(tmp_path, monkeypatch):
    # R-3 + R-10：开关打开 → 经 runner 启动，任务结束后临时文件零残留。
    root = tmp_path / "engine"
    cli = _make_cli(root)
    state = tmp_path / "state"
    adapter = DownloaderAdapter(
        sys.executable, str(cli), state_dir=state,
        catalog_replay=True, skip_series_cover=True,
    )
    called: list[str] = []
    runner = adapter._build_runner_command
    monkeypatch.setattr(
        adapter, "_build_runner_command",
        lambda wr, r, p: called.append("runner") or runner(wr, r, p),
    )
    result = adapter.run(
        WorkRef(WorkType.SERIES, "1"), "",
        cancel_event=threading.Event(), on_progress=lambda p: None,
    )
    assert result.exit_code == 0
    assert called == ["runner"]
    assert _residual(state) == []


def test_novel_never_uses_runner(tmp_path, monkeypatch):
    # R-3：单篇任务即使开关打开也不经 runner。
    root = tmp_path / "engine"
    cli = _make_cli(root)
    adapter = DownloaderAdapter(
        sys.executable, str(cli), state_dir=tmp_path / "state",
        catalog_replay=True, skip_series_cover=True,
    )
    called: list[str] = []
    runner = adapter._build_runner_command
    monkeypatch.setattr(
        adapter, "_build_runner_command",
        lambda wr, r, p: called.append("runner") or runner(wr, r, p),
    )
    adapter.run(
        WorkRef(WorkType.NOVEL, "1"), "",
        cancel_event=threading.Event(), on_progress=lambda p: None,
    )
    assert called == []


def test_fast_exit_still_records_replay_and_first_chapter(tmp_path, monkeypatch):
    # AD-1：子进程在第一次轮询前后快速退出、on_progress=None 时，计时仍补采
    # 日志尾部与首章落盘（回放 / 封面 / 首章请求 / 首章落盘都不能是 —）。
    root = tmp_path / "engine"
    (root / "logs").mkdir(parents=True)
    (root / "series").mkdir()
    (root / "novels").mkdir()
    cli = root / "cli.py"
    cli.write_text(
        "import os, sys\n"
        "base = os.path.dirname(os.path.abspath(__file__))\n"
        "with open(os.path.join(base, 'logs', 'download.log'), 'a', encoding='utf-8') as f:\n"
        "    f.write('[PixivDesk] catalog replay hit' + chr(10))\n"
        "    f.write('[PixivDesk] series cover skipped' + chr(10))\n"
        "    f.write('Fetching novel content for chapter 1 (Novel ID: 1001)...' + chr(10))\n"
        "    f.write('Chapter 001 标题.txt already exists locally. "
        "Skipping download (use --force to overwrite).' + chr(10))\n"
        "open(os.path.join(base, 'done.flag'), 'w').close()\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    sentinel = root / "done.flag"
    adapter = DownloaderAdapter(
        sys.executable, str(cli), state_dir=tmp_path / "state",
        catalog_replay=False, skip_series_cover=False,
    )
    monkeypatch.setattr(
        adapter,
        "_current_progress",
        lambda work_ref, ids=None: DownloadProgress(
            completed=1 if sentinel.exists() else 0, total=1, stage="下载章节"
        ),
    )
    timeline = Timeline()
    result = adapter.run(
        WorkRef(WorkType.SERIES, "1"), "",
        cancel_event=threading.Event(), on_progress=None, timeline=timeline,
    )
    assert result.exit_code == 0
    line = timeline.line()
    assert "回放 1/1" in line
    assert "封面 跳过" in line
    assert "首章请求 @" in line
    assert "首章落盘 @" in line
    assert "首章请求 —" not in line
    assert "首章落盘 —" not in line
