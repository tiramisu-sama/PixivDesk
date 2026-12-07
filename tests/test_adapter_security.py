"""Adapter 安全与续传行为测试（不联网，不访问真实第三方项目）。

覆盖：下载前清理不误删校订文件、钥匙串凭证注入与任务后
清理（含 CLI 启动失败）、日志脱敏、取消进程组、进度排除空文件。
"""

import json
import os
import subprocess
import sys
import threading
import time
from unittest import mock

import pytest

from pixivdesk.core.adapter import (
    DownloaderAdapter,
    _redact_log,
    _register_guardian,
    _start_guardian,
    _terminate_process_group,
    _trim_records,
    load_record_rows,
    load_refresh_tokens,
    save_refresh_tokens,
)
from pixivdesk.core.cookie_file import CookieFileError, terminate_pgid
from pixivdesk.core.models import WorkRef, WorkType


def _adapter(tmp_path) -> DownloaderAdapter:
    cli = tmp_path / "cli.py"
    cli.write_text("", encoding="utf-8")
    return DownloaderAdapter(sys.executable, str(cli), state_dir=tmp_path / "state")


@pytest.fixture(autouse=True)
def _stub_ps_helpers(monkeypatch):
    # Popen 被 mock 时 subprocess.run（ps）走同一模块对象也会命中 mock 而报
    # TypeError；record_cli_proc 的启动时间属尽力而为，这里统一 stub ps 辅助
    # （真实启动时间强核验由 test_cookie_file 覆盖）。
    monkeypatch.setattr("pixivdesk.core.cookie_file._process_start_time", lambda pid: "")
    monkeypatch.setattr("pixivdesk.core.cookie_file._process_command", lambda pid: "")


def test_build_command_uses_realpath_for_cli_symlink(tmp_path):
    # 软链配置 CLI：启动命令的 cli.py 必须是真实路径，与监护/恢复的 realpath
    # 弱核验一致，否则软链下命令行对不上会漏杀孤儿。Python 解释器保留配置路径。
    real_cli = tmp_path / "real_cli.py"
    real_cli.write_text("", encoding="utf-8")
    link = tmp_path / "link_cli.py"
    link.symlink_to(real_cli)
    adapter = DownloaderAdapter(sys.executable, str(link), state_dir=tmp_path / "state")
    cmd = adapter._build_command(WorkRef(WorkType.NOVEL, "1"))
    assert cmd[0] == sys.executable
    assert cmd[1] == os.path.realpath(str(real_cli))
    assert cmd[1] != str(link)
    series_cmd = adapter._build_command(WorkRef(WorkType.SERIES, "600001"))
    assert series_cmd[1] == os.path.realpath(str(real_cli))


# ---- 下载前清理：保留非空章节与校订文件，删除空文件与索引 ----


def test_clean_work_dir_preserves_completed_chapters_only(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文", encoding="utf-8")  # 已完成
    (chapters / "002 残缺.txt").write_text("半截正文", encoding="utf-8")  # 无记录残缺
    (chapters / "003 空.txt").write_text("", encoding="utf-8")  # 空文件
    (work / "series_1_info.txt").write_text("x", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,1\n", encoding="utf-8")
    (work / "校订笔记.txt").write_text("用户校订", encoding="utf-8")

    # 系列目录抓取成功（novel_id 与 records 一致）时走正常续传清理。
    adapter.clean_work_dir(ref, expected_chapter_ids=["1"])

    assert (chapters / "001 一.txt").exists()  # 有完成记录的非空章节保留（续传）
    assert not (chapters / "002 残缺.txt").exists()  # 无完成记录的残缺章节移走
    assert (chapters / ".trash" / "002 残缺.txt").exists()  # 残缺章节移到 .trash 供审核
    assert not (chapters / "003 空.txt").exists()  # 空文件直接删除
    assert not (work / "series_1_info.txt").exists()  # 元数据删除
    assert (work / "series_1_records.csv").exists()  # 累积完成记录保留，续传依赖它
    assert (work / "校订笔记.txt").exists()  # 校订文件保留


def test_clean_work_dir_moves_unverifiable_chapters_to_trash(tmp_path):
    # 目录已知但无 records 时，非空正文无法验证（缺完成记录），不得
    # 进入续传集合（否则半截文件会凭旧记录过校验），移入 .trash 供审核 / 重下。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文", encoding="utf-8")

    adapter.clean_work_dir(ref, expected_chapter_ids=["1"])
    assert not (chapters / "001 一.txt").exists()
    assert (chapters / ".trash" / "001 一.txt").exists()


def test_clean_work_dir_preserves_when_catalog_unknown(tmp_path):
    # 场景：系列目录抓取失败（expected_chapter_ids=None）时，引擎在上游
    # 已报错中止、不会进入清理；这里兜底校验 clean_work_dir 在此情况下不得删除
    # 本地章节或记录（不删本地）。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("旧正文", encoding="utf-8")
    (chapters / "002 二.txt").write_text("旧正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")

    errors = adapter.clean_work_dir(ref, expected_chapter_ids=None)

    assert errors == []
    assert (chapters / "001 一.txt").exists()
    assert (chapters / "002 二.txt").exists()
    assert (work / "series_1_records.csv").exists()


def test_clean_work_dir_trims_shrunk_chapters(tmp_path):
    # 场景：系列从 2 章缩到 1 章，旧完成记录和文件仍在；clean 须删除编号
    # 超出的章节文件与 records 行，否则重试永远报 2/1。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文1", encoding="utf-8")
    (chapters / "002 二.txt").write_text("正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")

    adapter.clean_work_dir(ref, expected_chapter_ids=["101"])

    assert (chapters / "001 一.txt").exists()  # 第 1 章保留
    assert not (chapters / "002 二.txt").exists()  # 缩掉的第 2 章移走
    assert (chapters / ".trash" / "002 二.txt").exists()  # 缩掉的第 2 章移到 .trash 供审核
    # records 只剩第 1 章，避免完成记录核对报 2/1。
    assert load_record_rows(str(work / "series_1_records.csv")) == [("001", "101")]


def test_trim_records_rewrites_third_party_format(tmp_path):
    # 缩章修剪保留第三方格式（两列、补零三位、无表头），且不误删编号 <= max_num 的行。
    record_file = tmp_path / "records.csv"
    record_file.write_text("001,101\n002,102\n003,103\n", encoding="utf-8")

    _trim_records(record_file, 2)

    assert load_record_rows(str(record_file)) == [("001", "101"), ("002", "102")]


# ---- 临时凭证注入与清理 ----


def test_run_cancelled_before_clean_preserves_work_dir(tmp_path):
    # 适配器须在清理/文件变更之前检查取消，避免「已取消」任务仍清理旧章/索引。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("旧正文", encoding="utf-8")
    (work / "series_1_info.txt").write_text("x", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n", encoding="utf-8")

    cancel_event = threading.Event()
    cancel_event.set()

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen") as popen:
        result = adapter.run(
            ref,
            "cookie=A",
            cancel_event=cancel_event,
            expected_chapter_ids=["101"],
        )

    assert result.cancelled is True
    popen.assert_not_called()
    # 旧章、索引、记录保持原状，不产生 .trash，不启动 CLI。
    assert (chapters / "001 一.txt").exists()
    assert (work / "series_1_info.txt").exists()
    assert (work / "series_1_records.csv").exists()
    assert not (chapters / ".trash").exists()
    # 清理前即返回，未走到凭证注入，不产生临时凭证文件。
    assert not (adapter.clone_root / "pixiv_cookie.txt").exists()


def test_run_unknown_file_stops_download_and_preserves(tmp_path):
    # 新语义：归属未知的原有文件保留原样（字节 / 权限不变），
    # 注入前即抛 CookieFileError 停止下载，Popen 不被调用，不产生备份。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"
    original = b"  stale=cookie  \n"
    cookie_file.write_bytes(original)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen") as popen:
        with pytest.raises(CookieFileError) as exc:
            adapter.run(ref, "PHPSESSID=new", cancel_event=threading.Event())

    popen.assert_not_called()
    assert str(cookie_file) in str(exc.value)
    assert cookie_file.read_bytes() == original
    assert list(adapter.clone_root.glob("pixiv_cookie.txt.*")) == []
    assert not (adapter.state_dir / "inject_state.json").exists()


def test_run_removes_cookie_when_no_original(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"

    fake_proc = mock.Mock()
    fake_proc.pid = 12345
    polls = iter([None, 0])

    def _poll():
        try:
            return next(polls)
        except StopIteration:
            return 0

    fake_proc.poll.side_effect = _poll
    fake_proc.send_signal = mock.Mock()
    fake_proc.wait = mock.Mock(return_value=0)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=fake_proc):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            adapter.run(ref, "new=cookie", cancel_event=threading.Event())

    assert not cookie_file.exists()


def test_run_injects_cookie_and_records_cli_proc(tmp_path):
    # C3：Popen 期间凭证文件存在、字节一致、0600，cli_proc 尚未写；轮询期间
    # cli_proc 已写 pid；成功结束后 cookie/inject_state/cli_proc 全清。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"
    state_file = adapter.state_dir / "inject_state.json"
    cli_proc_file = adapter.state_dir / "cli_proc.json"
    cookie = "PHPSESSID=secret-value"
    seen = {}

    proc = _fake_proc()
    inner_poll = proc.poll.side_effect

    def _poll():
        if "pid" not in seen:
            seen["pid"] = json.loads(cli_proc_file.read_text(encoding="utf-8"))["pid"]
        return inner_poll()

    proc.poll.side_effect = _poll

    def _popen(command, **kwargs):
        if command[0] == "/bin/sh":
            return mock.Mock()  # 监护进程
        seen["exists"] = cookie_file.exists()
        seen["bytes"] = cookie_file.read_bytes()
        seen["mode"] = cookie_file.stat().st_mode & 0o777
        seen["cli_proc_at_popen"] = cli_proc_file.exists()
        return proc

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", side_effect=_popen):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            adapter.run(ref, cookie, cancel_event=threading.Event())

    assert seen["exists"] is True
    assert seen["bytes"] == cookie.encode("utf-8")
    assert seen["mode"] == 0o600
    assert seen["cli_proc_at_popen"] is False  # Popen 时 cli_proc 尚未写
    assert seen["pid"] == proc.pid  # 轮询期间已写入
    assert not cookie_file.exists()
    assert not state_file.exists()
    assert not cli_proc_file.exists()


def test_run_removes_cookie_on_cli_failure(tmp_path):
    # CLI 非零退出（失败）后同样删除凭证文件与状态文件。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    proc = mock.Mock()
    proc.pid = 12345
    proc.poll.return_value = 1
    proc.send_signal = mock.Mock()
    proc.wait = mock.Mock(return_value=1)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=proc):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(ref, "PHPSESSID=x", cancel_event=threading.Event())

    assert result.exit_code == 1
    assert not (adapter.clone_root / "pixiv_cookie.txt").exists()
    assert not (adapter.state_dir / "inject_state.json").exists()


def test_run_cancel_removes_injected_cookie(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cancel = threading.Event()

    with mock.patch(
        "pixivdesk.core.adapter.subprocess.Popen",
        return_value=_cancel_mid_run_proc(cancel),
    ):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(ref, "PHPSESSID=x", cancel_event=cancel)

    assert result.cancelled is True
    assert not (adapter.clone_root / "pixiv_cookie.txt").exists()
    assert not (adapter.state_dir / "inject_state.json").exists()


def test_run_popen_failure_removes_injected_cookie(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")

    with mock.patch(
        "pixivdesk.core.adapter.subprocess.Popen",
        side_effect=OSError("bad python path"),
    ):
        with pytest.raises(OSError):
            adapter.run(ref, "PHPSESSID=x", cancel_event=threading.Event())

    assert not (adapter.clone_root / "pixiv_cookie.txt").exists()
    assert not (adapter.state_dir / "inject_state.json").exists()


def test_run_anonymous_no_cookie_file_no_state(tmp_path):
    # 匿名：Popen 期间凭证文件与 inject_state 都不存在；但 cli_proc 仍登记
    # （C3：登录 + 匿名都登记），任务结束后清除。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"
    state_file = adapter.state_dir / "inject_state.json"
    cli_proc_file = adapter.state_dir / "cli_proc.json"
    seen = {}

    proc = _fake_proc()
    inner_poll = proc.poll.side_effect

    def _poll():
        if "registered" not in seen:
            seen["registered"] = cli_proc_file.exists()
            seen["pid"] = json.loads(cli_proc_file.read_text(encoding="utf-8"))["pid"]
        return inner_poll()

    proc.poll.side_effect = _poll

    def _popen(command, **kwargs):
        if command[0] == "/bin/sh":
            return mock.Mock()  # 监护进程
        seen["exists"] = cookie_file.exists()
        seen["state"] = state_file.exists()
        seen["cli_proc_at_popen"] = cli_proc_file.exists()
        return proc

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", side_effect=_popen):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            adapter.run(ref, "", cancel_event=threading.Event())

    assert seen["exists"] is False
    assert seen["state"] is False
    assert seen["cli_proc_at_popen"] is False
    assert seen["registered"] is True  # 匿名也登记
    assert seen["pid"] == proc.pid
    assert not cookie_file.exists()
    assert not state_file.exists()
    assert not cli_proc_file.exists()


def test_run_inject_failure_aborts_before_popen_and_restores(tmp_path):
    # §8.1：注入失败（路径被目录占用）→ Popen 未被调用、受保护章恢复、
    # 异常类型为 CookieFileError。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)
    (adapter.clone_root / "pixiv_cookie.txt").mkdir()

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen") as popen:
        with pytest.raises(CookieFileError):
            adapter.run(
                ref, "PHPSESSID=x", cancel_event=threading.Event(),
                expected_chapter_ids=["101", "102"], refresh_numbers={2},
            )

    popen.assert_not_called()
    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert (adapter.clone_root / "pixiv_cookie.txt").is_dir()  # 未做改动


def test_run_unknown_file_aborts_before_popen_no_notice(tmp_path):
    # C1：归属未知文件在注入阶段即中止（抛 CookieFileError），不启动 CLI、
    # 不产生改名提示；原文件保留，失败信息由引擎透传给用户。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"
    original = b"  user=own-file  \n"
    cookie_file.write_bytes(original)
    notices = []

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen") as popen:
        with pytest.raises(CookieFileError):
            adapter.run(
                ref, "PHPSESSID=x", cancel_event=threading.Event(),
                on_notice=notices.append,
            )

    popen.assert_not_called()
    assert notices == []
    assert cookie_file.read_bytes() == original
    assert list(adapter.clone_root.glob("pixiv_cookie.txt.*")) == []


# ---- 技术日志脱敏 ----


def test_redact_log_hides_cookie():
    cookie = "PHPSESSID=abc123; session=xyz"
    text = f"Request headers: Cookie: {cookie}\nother line"
    out = _redact_log(text, cookie)
    assert "PHPSESSID=abc123" not in out
    assert "session=xyz" not in out
    assert "other line" in out


# ---- 取消进程组 ----


def test_terminate_process_group_kills_child():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    _terminate_process_group(proc)
    assert proc.poll() is not None


def test_terminate_process_group_kills_grandchild(tmp_path):
    # 复现场景：主进程退出后同进程组孙进程仍在运行，必须被一并清理。
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script], start_new_session=True
    )

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists(), "孙进程 pid 未写出"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))

    _terminate_process_group(proc)
    assert proc.poll() is not None

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    # 孙进程应被 SIGKILL 清理（等待其被 init 收养并 reap）。
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and _alive(grandchild_pid):
        time.sleep(0.05)
    assert not _alive(grandchild_pid)


def test_terminate_process_group_kills_grandchild_after_parent_exit(tmp_path):
    # 场景：主进程已自行退出（poll 非 None），其孤儿子进程仍在进程组内，
    # 清理不得因主进程退出而提前返回，必须继续 killpg 补杀。
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "# 主进程立即退出，孙进程变孤儿但仍在同一进程组\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script], start_new_session=True
    )
    proc.wait(timeout=10)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists(), "孙进程 pid 未写出"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))

    assert proc.poll() is not None  # 主进程已退出
    _terminate_process_group(proc)

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and _alive(grandchild_pid):
        time.sleep(0.05)
    assert not _alive(grandchild_pid)


def test_clean_work_dir_removes_stale_chapter_on_novel_change(tmp_path):
    # 场景：系列第 1 章从作品 101 换成 104，续传须删除旧正文强制重下，
    # 不能把旧 novel_id 的正文当作当前章节的成品。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("旧正文", encoding="utf-8")
    (chapters / "002 二.txt").write_text("正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")

    # 权威目录映射：第 1 章已换成 104，第 2 章不变。
    adapter.clean_work_dir(ref, expected_chapter_ids=["104", "102"])

    assert not (chapters / "001 一.txt").exists()  # novel_id 已变的旧正文移走
    assert (chapters / ".trash" / "001 一.txt").exists()  # 换章的旧正文移到 .trash 供审核
    assert (chapters / "002 二.txt").exists()  # novel_id 未变，保留续传


# ---- 正文刷新清理与 prior 快照 ----


def test_clean_work_dir_refresh_moves_to_trash_and_trims_records(tmp_path):
    # 同 ID 正文刷新：被刷新章移入 .trash，records 删其行让第三方重下，其余保留。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    for num in (1, 2, 3):
        (chapters / f"{num:03d} 第{num}章.txt").write_text(f"正文{num}", encoding="utf-8")
    (work / "series_1_records.csv").write_text(
        "001,101\n002,102\n003,103\n", encoding="utf-8"
    )

    adapter.clean_work_dir(ref, expected_chapter_ids=["101", "102", "103"], refresh_numbers={2})

    assert (chapters / "001 第1章.txt").exists()
    assert (chapters / "003 第3章.txt").exists()
    assert not (chapters / "002 第2章.txt").exists()
    assert (chapters / ".trash" / "002 第2章.txt").exists()
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("003", "103")
    ]


def test_clean_work_dir_novel_refresh_trims_records(tmp_path):
    # 单篇刷新同样删 records 行（max_num=None 时仍按 refresh 修剪）。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "1 标题.txt").write_text("旧正文", encoding="utf-8")
    (work / "novel_1_records.csv").write_text("001,1\n", encoding="utf-8")

    adapter.clean_work_dir(ref, expected_chapter_ids=None, refresh_numbers={1})

    assert not (chapters / "1 标题.txt").exists()
    assert (chapters / ".trash" / "1 标题.txt").exists()
    assert load_record_rows(str(work / "novel_1_records.csv")) == []


def test_clean_work_dir_refresh_and_shrink_combined(tmp_path):
    # 刷新与缩章叠加：第 1 章刷新、第 3 章缩掉、第 2 章保留。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    for num in (1, 2, 3):
        (chapters / f"{num:03d} 第{num}章.txt").write_text(f"正文{num}", encoding="utf-8")
    (work / "series_1_records.csv").write_text(
        "001,101\n002,102\n003,103\n", encoding="utf-8"
    )

    adapter.clean_work_dir(ref, expected_chapter_ids=["101", "102"], refresh_numbers={1})

    assert (chapters / "002 第2章.txt").exists()
    assert (chapters / ".trash" / "001 第1章.txt").exists()
    assert (chapters / ".trash" / "003 第3章.txt").exists()
    assert load_record_rows(str(work / "series_1_records.csv")) == [("002", "102")]


def test_clean_work_dir_preserves_refresh_sidecar(tmp_path):
    # 引擎侧车文件不属于第三方索引，清理不得删除。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n", encoding="utf-8")
    save_refresh_tokens(work, {"101": "1700000000"})

    adapter.clean_work_dir(ref, expected_chapter_ids=["101"])

    assert load_refresh_tokens(work) == {"101": "1700000000"}


def _fake_proc():
    proc = mock.Mock()
    proc.pid = 12345
    polls = iter([None, 0])

    def _poll():
        try:
            return next(polls)
        except StopIteration:
            return 0

    proc.poll.side_effect = _poll
    proc.send_signal = mock.Mock()
    proc.wait = mock.Mock(return_value=0)
    return proc


def test_run_prior_completed_snapshot_after_refresh(tmp_path):
    # 清理修剪被刷新章的记录后快照 prior：仅含未刷新章，供引擎识别本次新下载。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文1", encoding="utf-8")
    (chapters / "002 二.txt").write_text("正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=_fake_proc()):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(
                ref, "c", cancel_event=threading.Event(),
                expected_chapter_ids=["101", "102"], refresh_numbers={2},
            )

    assert result.prior_completed == {1: "101"}
    assert result.protected_numbers == {2}
    assert result.prior_valid == {1, 2}
    assert (chapters / ".trash" / "002 二.txt").exists()
    assert load_record_rows(str(work / "series_1_records.csv")) == [("001", "101")]


def test_run_prior_completed_none_on_first_download(tmp_path):
    # 首次下载无完成记录：prior=None，引擎据此把全部章节当本次新下载。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=_fake_proc()):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(ref, "c", cancel_event=threading.Event())
    assert result.prior_completed is None


def test_run_prior_completed_full_when_no_refresh(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文1", encoding="utf-8")
    (chapters / "002 二.txt").write_text("正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=_fake_proc()):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(
                ref, "c", cancel_event=threading.Event(),
                expected_chapter_ids=["101", "102"],
            )
    assert result.prior_completed == {1: "101", 2: "102"}


# ---- 单篇续传命名对齐 CLI ----


def test_clean_normalizes_novel_unpadded_cache(tmp_path):
    # 旧单篇缓存「1 标题.txt」归一为补零「001 标题.txt」，使 CLI 续传命中跳过。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "1 标题.txt").write_text("正文", encoding="utf-8")
    (work / "novel_1_records.csv").write_text("001,1\n", encoding="utf-8")

    adapter.clean_work_dir(ref, expected_chapter_ids=None)

    assert not (chapters / "1 标题.txt").exists()
    assert (chapters / "001 标题.txt").read_text(encoding="utf-8") == "正文"
    assert load_record_rows(str(work / "novel_1_records.csv")) == [("001", "1")]


def test_run_normalizes_novel_chapter_written_by_cli(tmp_path):
    # CLI 以 --chapter 1 写出「1 新.txt」，适配器归一为「001 新.txt」再收集产物。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    work = adapter.work_dir(ref)

    proc = mock.Mock()
    proc.pid = 12345
    state = {"written": False}

    def _poll():
        if not state["written"]:
            (work / "chapters").mkdir(parents=True, exist_ok=True)
            (work / "chapters" / "1 新.txt").write_text("新正文", encoding="utf-8")
            (work / "novel_1_records.csv").write_text("001,1\n", encoding="utf-8")
            state["written"] = True
            return None
        return 0

    proc.poll.side_effect = _poll
    proc.send_signal = mock.Mock()
    proc.wait = mock.Mock(return_value=0)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=proc):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            result = adapter.run(ref, "c", cancel_event=threading.Event())

    assert (work / "chapters" / "001 新.txt").exists()
    assert not (work / "chapters" / "1 新.txt").exists()
    assert result.artifacts.chapters == ["001 新.txt"]


# ---- 启动失败 / 清理失败 / 写入中断的旧版本恢复 ----


def _two_chapter_cache(tmp_path):
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.SERIES, "1")
    work = adapter.work_dir(ref)
    chapters = work / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "001 一.txt").write_text("正文1", encoding="utf-8")
    (chapters / "002 二.txt").write_text("旧正文2", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n002,102\n", encoding="utf-8")
    return adapter, ref, work, chapters


def test_run_restores_protected_cache_on_popen_failure(tmp_path):
    # CLI 启动失败：清理已把被刷新章移走，须恢复旧正文与记录，不丢有效缓存。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)

    with mock.patch(
        "pixivdesk.core.adapter.subprocess.Popen",
        side_effect=OSError("bad python path"),
    ):
        with pytest.raises(OSError):
            adapter.run(
                ref, "c", cancel_event=threading.Event(),
                expected_chapter_ids=["101", "102"], refresh_numbers={2},
            )

    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert not (adapter.clone_root / "pixiv_cookie.txt").exists()


def test_run_restores_stale_chapter_on_popen_failure(tmp_path):
    # 换 ID 章（stale）同样受保护：启动失败后旧作品正文与记录原样恢复。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)

    with mock.patch(
        "pixivdesk.core.adapter.subprocess.Popen",
        side_effect=OSError("bad python path"),
    ):
        with pytest.raises(OSError):
            adapter.run(
                ref, "c", cancel_event=threading.Event(),
                expected_chapter_ids=["104", "102"],
            )

    assert (chapters / "001 一.txt").read_text(encoding="utf-8") == "正文1"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]


def test_run_restores_on_cleanup_failure(tmp_path, monkeypatch):
    # 清理报错：已发生的移动 / 修剪须回滚，受保护章旧版本恢复。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)
    real_clean = adapter.clean_work_dir

    def bad_clean(work_ref, expected_chapter_ids=None, refresh_numbers=None):
        real_clean(work_ref, expected_chapter_ids, refresh_numbers)
        return ["模拟清理失败"]

    monkeypatch.setattr(adapter, "clean_work_dir", bad_clean)
    with pytest.raises(RuntimeError):
        adapter.run(
            ref, "c", cancel_event=threading.Event(),
            expected_chapter_ids=["101", "102"], refresh_numbers={2},
        )

    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]


def test_run_error_midwrite_restores_old_body(tmp_path):
    # 写入中途 I/O 错误：半截正文被清走，旧正文与记录恢复（复现场景）。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)
    proc = mock.Mock()
    proc.pid = 12345
    state = {"n": 0}

    def _poll():
        state["n"] += 1
        if state["n"] == 1:
            (chapters / "002 二.txt").write_text("半截", encoding="utf-8")
            return None
        if state["n"] == 2:
            raise OSError("模拟写入中断")
        return 0  # 进程组清理阶段的探测

    proc.poll.side_effect = _poll
    proc.send_signal = mock.Mock()
    proc.wait = mock.Mock(return_value=0)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen", return_value=proc):
        with mock.patch("pixivdesk.core.adapter.time.sleep"):
            with pytest.raises(OSError):
                adapter.run(
                    ref, "c", cancel_event=threading.Event(),
                    expected_chapter_ids=["101", "102"], refresh_numbers={2},
                )

    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]


def test_restore_refresh_backup_cleans_uncommitted_and_idempotent(tmp_path):
    # 恢复须清走同号半截 / 改名未提交文件、写回旧正文与记录；重复调用结果一致。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)
    backup = adapter._snapshot_refresh(ref, {2})
    assert backup == [("002 二.txt", "旧正文2".encode(), "002", "102")]

    # 模拟清理后 CLI 落盘半截同名文件与改名新文件，记录被修剪。
    (chapters / "002 二.txt").write_text("半截", encoding="utf-8")
    (chapters / "002 新名.txt").write_text("改名新正文", encoding="utf-8")
    (work / "series_1_records.csv").write_text("001,101\n", encoding="utf-8")

    assert adapter.restore_refresh_backup(ref, backup, {2}) == []
    assert sorted(p.name for p in chapters.glob("*.txt")) == ["001 一.txt", "002 二.txt"]
    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]

    assert adapter.restore_refresh_backup(ref, backup, {2}) == []
    assert sorted(p.name for p in chapters.glob("*.txt")) == ["001 一.txt", "002 二.txt"]
    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]


def test_run_snapshot_read_failure_aborts_without_changes(tmp_path, monkeypatch):
    # 备份读取失败时尚未改动任何文件，须中止下载（不产生 .trash / 不修剪）。
    adapter, ref, work, chapters = _two_chapter_cache(tmp_path)

    def bad_snapshot(self, work_ref, protected_numbers):
        raise OSError("模拟备份读取失败")

    monkeypatch.setattr(DownloaderAdapter, "_snapshot_refresh", bad_snapshot)
    with pytest.raises(RuntimeError, match="刷新前备份旧章节失败"):
        adapter.run(
            ref, "c", cancel_event=threading.Event(),
            expected_chapter_ids=["101", "102"], refresh_numbers={2},
        )

    assert (chapters / "002 二.txt").read_text(encoding="utf-8") == "旧正文2"
    assert not (chapters / ".trash").exists()
    assert load_record_rows(str(work / "series_1_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]


# ---- 钥匙串单一凭证源——归属未知文件保留并停止下载 ----


def _cancel_mid_run_proc(cancel_event):
    proc = mock.Mock()
    proc.pid = 12345
    state = {"n": 0}

    def _poll():
        state["n"] += 1
        if state["n"] == 1:
            cancel_event.set()
            return None
        return 0

    proc.poll.side_effect = _poll
    proc.send_signal = mock.Mock()
    proc.wait = mock.Mock(return_value=0)
    return proc


def test_run_anonymous_unknown_file_stops(tmp_path):
    # 匿名下载同样经 prepare_slot：归属未知文件保留原样并停止，不启动 CLI。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    cookie_file = adapter.clone_root / "pixiv_cookie.txt"
    original = b"  original=cookie  \n"
    cookie_file.write_bytes(original)

    with mock.patch("pixivdesk.core.adapter.subprocess.Popen") as popen:
        with pytest.raises(CookieFileError):
            adapter.run(ref, "", cancel_event=threading.Event())

    popen.assert_not_called()
    assert cookie_file.read_bytes() == original
    assert list(adapter.clone_root.glob("pixiv_cookie.txt.*")) == []
    assert not (adapter.state_dir / "inject_state.json").exists()


# ---- EOF 监护（真实进程）----


def _pg_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def _fake_sleep_cli(tmp_path, seconds=30):
    cli = tmp_path / "fake_cli.py"
    cli.write_text(f"import time\ntime.sleep({seconds})\n", encoding="utf-8")
    return cli


def test_guardian_eof_kills_registered_group(tmp_path):
    # 注册后直接关写端（模拟 GUI 死亡）、不杀进程组：监护 EOF → 弱核验匹配
    # → TERM/KILL 整组 → exit 0。
    cli = _fake_sleep_cli(tmp_path)
    proc = subprocess.Popen([sys.executable, str(cli)], start_new_session=True)
    guardian = _start_guardian()
    assert guardian is not None
    try:
        _register_guardian(guardian, proc.pid, os.path.realpath(str(cli)))
        guardian.stdin.close()
        proc.wait(timeout=10)  # 监护 TERM/KILL → 组长退出，reap
        assert guardian.wait(timeout=10) == 0
        assert _pg_gone(proc.pid)
    finally:
        if proc.poll() is None:
            terminate_pgid(proc.pid)
        if guardian.poll() is None:
            guardian.kill()
        guardian.wait(timeout=5)


def test_guardian_group_gone_exits_silently(tmp_path):
    # 进程组已消失：监护 EOF → ps 过滤为空 → 静默退出，不杀。
    cli = _fake_sleep_cli(tmp_path)
    proc = subprocess.Popen([sys.executable, str(cli)], start_new_session=True)
    terminate_pgid(proc.pid)
    proc.wait(timeout=10)
    guardian = _start_guardian()
    assert guardian is not None
    try:
        _register_guardian(guardian, proc.pid, os.path.realpath(str(cli)))
        guardian.stdin.close()
        assert guardian.wait(timeout=10) == 0
    finally:
        if guardian.poll() is None:
            guardian.kill()
        guardian.wait(timeout=5)


def test_guardian_eof_before_register_exits(tmp_path):
    # 注册行之前 EOF：read 失败 → exit 0，无残留。
    guardian = _start_guardian()
    assert guardian is not None
    try:
        guardian.stdin.close()
        assert guardian.wait(timeout=10) == 0
    finally:
        if guardian.poll() is None:
            guardian.kill()
        guardian.wait(timeout=5)


def test_guardian_malformed_register_exits(tmp_path):
    # 畸形注册行（非数字 pgid）：exit 0，不杀。
    guardian = _start_guardian()
    assert guardian is not None
    try:
        guardian.stdin.write(b"not-a-number\t/cli.py\n")
        guardian.stdin.flush()
        guardian.stdin.close()
        assert guardian.wait(timeout=10) == 0
    finally:
        if guardian.poll() is None:
            guardian.kill()
        guardian.wait(timeout=5)


def test_guardian_weak_verify_mismatch_spares_foreign_group(tmp_path):
    # 登记 CLI 路径与实际命令行不匹配 → 弱核验不通过 → 不杀外国组。
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    guardian = _start_guardian()
    assert guardian is not None
    try:
        _register_guardian(guardian, proc.pid, str(tmp_path / "other_cli.py"))
        guardian.stdin.close()
        assert guardian.wait(timeout=10) == 0
        assert proc.poll() is None  # 外国组未被杀
    finally:
        terminate_pgid(proc.pid)
        proc.wait(timeout=5)
        if guardian.poll() is None:
            guardian.kill()
        guardian.wait(timeout=5)


def test_run_real_cli_success_guardian_reaped(tmp_path):
    # 真实 CLI 正常完成：run 后监护已被 reap（poll 非 None），cli_proc 清除。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    (adapter.clone_root / "cli.py").write_text(
        "import time\ntime.sleep(0.3)\n", encoding="utf-8"
    )
    guardians = []
    real_start = _start_guardian

    def spy_start():
        g = real_start()
        guardians.append(g)
        return g

    with mock.patch("pixivdesk.core.adapter._start_guardian", side_effect=spy_start):
        result = adapter.run(ref, "", cancel_event=threading.Event())

    assert result.exit_code == 0
    assert len(guardians) == 1 and guardians[0] is not None
    assert guardians[0].poll() is not None  # 已 reap，无残留
    assert not (adapter.state_dir / "cli_proc.json").exists()


def test_run_real_cli_cancel_guardian_reaped(tmp_path):
    # 真实 CLI 取消：进程组终止、监护 reap、cli_proc 清除。
    adapter = _adapter(tmp_path)
    ref = WorkRef(WorkType.NOVEL, "1")
    (adapter.clone_root / "cli.py").write_text(
        "import time\ntime.sleep(30)\n", encoding="utf-8"
    )
    cancel = threading.Event()
    guardians = []
    real_start = _start_guardian

    def spy_start():
        g = real_start()
        guardians.append(g)
        return g

    def _progress(_p):
        cancel.set()

    with mock.patch("pixivdesk.core.adapter._start_guardian", side_effect=spy_start):
        result = adapter.run(ref, "", cancel_event=cancel, on_progress=_progress)

    assert result.cancelled is True
    assert len(guardians) == 1 and guardians[0] is not None
    assert guardians[0].poll() is not None
    assert not (adapter.state_dir / "cli_proc.json").exists()
