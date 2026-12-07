"""Adapter D 阶段实时提示接线测试。

用真实子进程跑 fake CLI 往 logs/download.log 追加标记行，验证轮询接入
LogTail/StageTracker、(completed,total,stage) 去重、轮转后 log_slice 只含
新文件、提示异常不影响下载。不联网、不访问真实第三方项目。
"""

import sys
import threading

import pytest

from pixivdesk.core.adapter import DownloaderAdapter
from pixivdesk.core.cli_log import StageTracker
from pixivdesk.core.models import WorkRef, WorkType


def _adapter(tmp_path) -> DownloaderAdapter:
    cli = tmp_path / "cli.py"
    cli.write_text("", encoding="utf-8")
    return DownloaderAdapter(sys.executable, str(cli), state_dir=tmp_path / "state")


@pytest.fixture(autouse=True)
def _stub_ps_helpers(monkeypatch):
    # 与 test_adapter_security 一致：stub ps 辅助，避免 Popen mock 干扰。
    monkeypatch.setattr("pixivdesk.core.cookie_file._process_start_time", lambda pid: "")
    monkeypatch.setattr("pixivdesk.core.cookie_file._process_command", lambda pid: "")


# fake CLI：cwd=clone_root，往 logs/download.log 追加行，行间隔 sleep≥0.4
# 容忍 0.25s 轮询；末行后 sleep 0.4 再退出，保证末阶段被轮询到。
_FAKE_SEQ = r"""
import os, time
os.makedirs("logs", exist_ok=True)
def w(s):
    with open("logs/download.log", "a", encoding="utf-8") as f:
        f.write(s + "\n")
time.sleep(0.4)
w("===== 2026-01-01 =====")
time.sleep(0.4)
w("[INFO] Resolving Pixiv series metadata")
time.sleep(0.4)
w("[WARNING] Series overview request timed out on attempt 1/3. Retrying...")
time.sleep(0.4)
w("[INFO] Cover image already exists. Skipping")
time.sleep(0.4)
w("[INFO] Series resolved successfully")
time.sleep(0.4)
"""

_FAKE_ROTATE = r"""
import os, shutil, time
os.makedirs("logs/archive", exist_ok=True)
shutil.move("logs/download.log", "logs/archive/download.log")
def w(s):
    with open("logs/download.log", "a", encoding="utf-8") as f:
        f.write(s + "\n")
time.sleep(0.4)
w("===== 2026-01-01 =====")
time.sleep(0.4)
w("[INFO] Resolving Pixiv series metadata")
time.sleep(0.4)
w("[INFO] Series resolved successfully")
time.sleep(0.4)
"""


def test_real_cli_stage_sequence(tmp_path):
    # T-A1：stage 序列是期望文案的有序子序列，且包含总览与重试 2/3。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "600001")
    (adapter.clone_root / "cli.py").write_text(_FAKE_SEQ, encoding="utf-8")
    stages = []
    result = adapter.run(
        ref, "", cancel_event=threading.Event(),
        on_progress=lambda p: stages.append(p.stage),
        expected_chapter_ids=["1", "2", "3"],
    )
    assert result.exit_code == 0
    expected = [
        "启动第三方…",
        "获取系列总览…",
        "请求超时，重试 2/3…",
        "获取系列目录…",
        "目录已解析…",
    ]
    it = iter(stages)
    for e in expected:
        assert any(s == e for s in it), f"missing {e!r} in {stages}"
    assert "获取系列总览…" in stages
    assert "请求超时，重试 2/3…" in stages


def test_real_cli_dedup_no_log(tmp_path):
    # T-A2：sleep 1.5s 期间不写日志 → on_progress 调用次数 ≤ 2（去重）。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    (adapter.clone_root / "cli.py").write_text(
        "import time\ntime.sleep(1.5)\n", encoding="utf-8"
    )
    calls = []
    result = adapter.run(
        ref, "", cancel_event=threading.Event(),
        on_progress=lambda p: calls.append((p.completed, p.total, p.stage)),
        expected_chapter_ids=["1"],
    )
    assert result.exit_code == 0
    assert len(calls) <= 2


def test_real_cli_rotation_log_slice(tmp_path):
    # T-A3：预置 1.1MB 旧日志，fake CLI move 到 archive 再写新行 → stage 正常
    # 推进；result.log_slice 只含新文件内容，不含旧内容。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    logs = adapter.clone_root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "download.log").write_bytes(b"OLD-CONTENT\n" * 90000)  # ~1.08MB
    (adapter.clone_root / "cli.py").write_text(_FAKE_ROTATE, encoding="utf-8")
    stages = []
    result = adapter.run(
        ref, "", cancel_event=threading.Event(),
        on_progress=lambda p: stages.append(p.stage),
        expected_chapter_ids=["1"],
    )
    assert result.exit_code == 0
    assert "获取系列总览…" in stages
    assert "OLD-CONTENT" not in result.log_slice
    assert "Resolving Pixiv series metadata" in result.log_slice


def test_real_cli_tracker_error_fallback(tmp_path, monkeypatch):
    # T-A4：StageTracker.feed 抛异常 → run 正常返回 exit_code=0，提示停用后
    # stage 回落为 default（下载章节），绝不出现阶段文案。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    (adapter.clone_root / "cli.py").write_text(_FAKE_SEQ, encoding="utf-8")

    def _boom(self, line):
        raise RuntimeError("boom")

    monkeypatch.setattr(StageTracker, "feed", _boom)
    stages = []
    result = adapter.run(
        ref, "", cancel_event=threading.Event(),
        on_progress=lambda p: stages.append(p.stage),
        expected_chapter_ids=["1", "2", "3"],
    )
    assert result.exit_code == 0
    assert stages[-1] == "下载章节"
    assert "获取系列总览…" not in stages
