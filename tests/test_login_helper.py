"""登录 helper 父进程侧测试：假 helper + 协议解析 + 取消语义。

不联网、不碰钥匙串。假 helper 是 tmp_path 里生成的 Python 脚本，
Cookie 一律使用占位值（PHPSESSID=abc123）。
"""

import errno
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from pixivdesk.core import login_helper as lh
from pixivdesk.core.login_helper import (
    HELPER_NAME,
    LoginHelperStatus,
    find_login_helper,
    parse_helper_output,
    redact,
    run_login_helper,
)

MARKER = "SECRET_MARKER_123"
OK_COOKIE = "PHPSESSID=abc123"


def _write_helper(tmp_path, source: str):
    helper = tmp_path / "fake-helper"
    helper.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    helper.chmod(0o755)
    return helper


def _emit_source(line: str, *, newline: bool = True) -> str:
    tail = " + chr(10)" if newline else ""
    return "import sys\nsys.stdout.write(" + repr(line) + tail + ")\n"


def _ok_line(**extra) -> str:
    obj = {"v": 1, "status": "ok", "cookie": OK_COOKIE}
    obj.update(extra)
    return json.dumps(obj)


def _run_in_thread(helper, cancel, **kwargs):
    """后台跑 run_login_helper，返回 (结果列表, 线程)。daemon 防止变异验证时挂死会话。"""
    results = []
    t = threading.Thread(
        target=lambda: results.append(run_login_helper(helper, cancel, **kwargs)),
        daemon=True,
    )
    t.start()
    return results, t


class _SpyPopen(subprocess.Popen):
    """记录 Popen 实例 / 参数，供 pid 与 argv 断言。"""

    captured = []

    def __init__(self, *args, **kwargs):
        _SpyPopen.captured.append({"args": args, "kwargs": kwargs, "proc": self})
        super().__init__(*args, **kwargs)


@pytest.fixture
def spy_popen(monkeypatch):
    _SpyPopen.captured = []
    monkeypatch.setattr(subprocess, "Popen", _SpyPopen)
    return _SpyPopen.captured


# ---- 1. ok 正常路径 ----


def test_ok_returns_filtered_cookie(tmp_path):
    helper = _write_helper(tmp_path, _emit_source(_ok_line()))
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.OK
    assert result.cookie == OK_COOKIE
    assert result.returncode == 0
    assert result.detail == ""


# ---- 2. 第二道白名单：多余字段被过滤 ----


def test_ok_extra_fields_filtered(tmp_path):
    line = _ok_line(cookie="PHPSESSID=abc123; __cf_bm=zzz; _ga=1")
    helper = _write_helper(tmp_path, _emit_source(line))
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.OK
    assert result.cookie == OK_COOKIE


# ---- 3. 非法 Cookie 值 → cookie_rejected ----


@pytest.mark.parametrize("value", ["", "abc 123", ";tail"])
def test_ok_invalid_cookie_rejected(tmp_path, value):
    line = _ok_line(cookie=f"PHPSESSID={value}")
    helper = _write_helper(tmp_path, _emit_source(line))
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.PROTOCOL_ERROR
    assert result.detail == "cookie_rejected"
    assert result.cookie == ""


# ---- 4. 非 ok 状态映射 ----


@pytest.mark.parametrize(
    "payload,expected_status,expected_detail",
    [
        ({"v": 1, "status": "cancelled", "code": "window_closed"}, LoginHelperStatus.CANCELLED, "window_closed"),
        ({"v": 1, "status": "cancelled", "code": "quit"}, LoginHelperStatus.CANCELLED, "quit"),
        ({"v": 1, "status": "cancelled", "code": "stdin_eof"}, LoginHelperStatus.CANCELLED, "stdin_eof"),
        ({"v": 1, "status": "timeout"}, LoginHelperStatus.TIMEOUT, "helper_timeout"),
        ({"v": 1, "status": "error", "code": "load_failed"}, LoginHelperStatus.LOAD_FAILED, "load_failed"),
        ({"v": 1, "status": "error", "code": "no_cookie"}, LoginHelperStatus.HELPER_ERROR, "no_cookie"),
        ({"v": 1, "status": "error", "code": "BAD CODE!"}, LoginHelperStatus.HELPER_ERROR, "unknown"),
    ],
)
def test_non_ok_status_mapping(tmp_path, payload, expected_status, expected_detail):
    helper = _write_helper(tmp_path, _emit_source(json.dumps(payload)))
    result = run_login_helper(helper, threading.Event())
    assert result.status is expected_status
    assert result.detail == expected_detail
    assert result.cookie == ""


# ---- 5. 协议错误：detail 只有固定码，绝不回显输出原文 ----


@pytest.mark.parametrize(
    "source,expected_detail",
    [
        (_emit_source(f"{MARKER} not json"), "stdout_not_json"),
        (_emit_source(_ok_line()) + f"sys.stdout.write({MARKER!r} + chr(10))\n", "stdout_not_single_line"),
        (_emit_source(_ok_line(m=MARKER), newline=False), "stdout_not_single_line"),
        ("import sys\nsys.stdout.write(" + repr(MARKER + "x" * 9000) + " + chr(10))\n", "stdout_too_large"),
        (_emit_source(_ok_line(v=2, m=MARKER)), "bad_version"),
        (_emit_source(json.dumps({"v": True, "status": "ok", "cookie": OK_COOKIE, "m": MARKER})), "bad_version"),
        (_emit_source(json.dumps({"v": 1, "status": "weird", "m": MARKER})), "bad_status"),
        (_emit_source(json.dumps({"v": 1, "status": "cancelled", "cookie": OK_COOKIE, "m": MARKER})), "unexpected_cookie"),
        ("import sys\nsys.exit(1)\n", "no_output"),
        (_emit_source(_ok_line(m=MARKER)) + "sys.exit(3)\n", "ok_nonzero_exit"),
    ],
)
def test_protocol_errors_never_leak_output(tmp_path, source, expected_detail):
    helper = _write_helper(tmp_path, source)
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.PROTOCOL_ERROR
    assert result.detail == expected_detail
    assert result.cookie == ""
    assert MARKER not in repr(result)
    assert MARKER not in result.detail


# ---- 6. 取消走 stdin EOF 路径 ----


def test_cancel_closes_stdin_and_helper_sees_eof(tmp_path):
    marker = tmp_path / "eof-marker"
    source = (
        "import pathlib, sys\n"
        "sys.stdin.read()\n"
        f"pathlib.Path({str(marker)!r}).write_text('eof')\n"
    )
    helper = _write_helper(tmp_path, source)
    cancel = threading.Event()
    results, t = _run_in_thread(helper, cancel)
    time.sleep(0.5)
    cancel.set()
    t.join(3)
    assert not t.is_alive(), "取消后 3s 内必须返回"
    assert results[0].status is LoginHelperStatus.CANCELLED
    assert marker.exists(), "helper 必须经由 stdin EOF 路径退出"


# ---- 7. 顽固 helper：忽略 SIGTERM 与 EOF → SIGKILL 兜底 ----


def test_stubborn_helper_killed_by_sigkill(tmp_path, spy_popen):
    source = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "sys.stdin.read()\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    helper = _write_helper(tmp_path, source)
    cancel = threading.Event()
    results, t = _run_in_thread(helper, cancel)
    time.sleep(0.5)
    cancel.set()
    t.join(9)
    assert not t.is_alive(), "整个用例 10s 内完成"
    assert results[0].status is LoginHelperStatus.CANCELLED
    pid = spy_popen[0]["proc"].pid
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


# ---- 8. 取消与 ok 竞态：取消优先，丢弃已输出的 ok ----


def test_cancel_after_ok_output_discards_cookie(tmp_path):
    """主循环取消分支：helper 输出 ok 后仍活着，取消必须丢弃 ok。"""
    source = (
        "import json, sys, time\n"
        "sys.stdout.write(json.dumps({'v': 1, 'status': 'ok', 'cookie': 'PHPSESSID=abc123'}) + chr(10))\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    helper = _write_helper(tmp_path, source)
    cancel = threading.Event()
    results, t = _run_in_thread(helper, cancel)
    time.sleep(0.5)  # helper 已输出 ok 并被读线程收到
    cancel.set()
    t.join(9)
    assert not t.is_alive()
    assert results[0].status is LoginHelperStatus.CANCELLED
    assert results[0].cookie == ""


def test_cancel_during_join_after_exit_discards_cookie(tmp_path):
    """退出后复查分支：helper 已输出 ok 并退出，但孙进程持有 stdout 管道，
    读线程 join(2) 期间置位取消 → 仍须 CANCELLED，不得解析 ok。"""
    source = (
        "import json, subprocess, sys\n"
        "sys.stdout.write(json.dumps({'v': 1, 'status': 'ok', 'cookie': 'PHPSESSID=abc123'}) + chr(10))\n"
        "sys.stdout.flush()\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], stderr=subprocess.DEVNULL)\n"
    )
    helper = _write_helper(tmp_path, source)
    cancel = threading.Event()
    results, t = _run_in_thread(helper, cancel)
    time.sleep(0.5)  # helper 已退出，runner 正在 join 读线程（管道被孙进程持有）
    cancel.set()
    t.join(9)
    assert not t.is_alive()
    assert results[0].status is LoginHelperStatus.CANCELLED
    assert results[0].cookie == ""


# ---- 9. 父进程硬截止 ----


def test_parent_deadline_kills_hung_helper(tmp_path, spy_popen):
    helper = _write_helper(tmp_path, "import time\ntime.sleep(60)\n")
    result = run_login_helper(helper, threading.Event(), timeout=1)
    assert result.status is LoginHelperStatus.TIMEOUT
    assert result.detail == "parent_deadline"
    pid = spy_popen[0]["proc"].pid
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


# ---- 10. argv / env / Popen 参数 ----


def test_argv_env_and_popen_kwargs(tmp_path, spy_popen, monkeypatch):
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/evil.dylib")
    helper = _write_helper(tmp_path, _emit_source(_ok_line()))
    run_login_helper(helper, threading.Event())
    argv = spy_popen[0]["args"][0]
    kwargs = spy_popen[0]["kwargs"]
    assert argv == [str(helper), "--protocol", "1"]
    assert kwargs["start_new_session"] is True
    assert kwargs["close_fds"] is True
    assert kwargs["stdin"] == subprocess.PIPE
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["cwd"] == "/"
    assert not any(k.startswith("DYLD_") for k in kwargs["env"])


def test_helper_timeout_appended_to_argv(tmp_path, spy_popen):
    helper = _write_helper(tmp_path, _emit_source(_ok_line()))
    run_login_helper(helper, threading.Event(), helper_timeout=5)
    argv = spy_popen[0]["args"][0]
    assert argv == [str(helper), "--protocol", "1", "--timeout-seconds", "5"]


# ---- 11. stderr 脱敏 ----


def test_stderr_tail_redacted(tmp_path):
    source = (
        "import json, sys\n"
        "sys.stderr.write('diag PHPSESSID=abc123' + chr(10))\n"
        "sys.stdout.write(json.dumps({'v': 1, 'status': 'ok', 'cookie': 'PHPSESSID=abc123'}) + chr(10))\n"
    )
    helper = _write_helper(tmp_path, source)
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.OK
    assert "PHPSESSID=***" in result.stderr_tail
    assert "abc123" not in result.stderr_tail
    assert "abc123" not in repr(result)


# ---- 12. 启动失败 ----


def test_launch_failed_missing_path(tmp_path):
    result = run_login_helper(tmp_path / "missing", threading.Event())
    assert result.status is LoginHelperStatus.LAUNCH_FAILED
    assert result.detail == "helper_missing"


def test_launch_failed_not_executable(tmp_path):
    helper = tmp_path / "noexec"
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o644)
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.LAUNCH_FAILED
    assert result.detail == "helper_missing"


def test_launch_failed_popen_oserror(tmp_path, monkeypatch):
    helper = _write_helper(tmp_path, _emit_source(_ok_line()))

    def _raise(*args, **kwargs):
        raise OSError(errno.ENOENT, "spawn failed")

    monkeypatch.setattr(subprocess, "Popen", _raise)
    result = run_login_helper(helper, threading.Event())
    assert result.status is LoginHelperStatus.LAUNCH_FAILED
    assert result.detail == f"launch_errno={errno.ENOENT}"
    assert "spawn failed" not in result.detail


# ---- 13. find_login_helper ----


def _make_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def test_find_frozen_layout(tmp_path):
    app = tmp_path / "PixivDesk.app"
    exe = _make_executable(app / "Contents" / "MacOS" / "PixivDesk")
    helper = _make_executable(app / "Contents" / "Helpers" / HELPER_NAME)
    found = find_login_helper(frozen=True, executable=str(exe), environ={})
    assert found == helper


def test_find_frozen_ignores_env_override(tmp_path):
    app = tmp_path / "PixivDesk.app"
    exe = _make_executable(app / "Contents" / "MacOS" / "PixivDesk")
    helper = _make_executable(app / "Contents" / "Helpers" / HELPER_NAME)
    other = _make_executable(tmp_path / "other-helper")
    found = find_login_helper(
        frozen=True, executable=str(exe),
        environ={"PIXIVDESK_LOGIN_HELPER": str(other)},
    )
    assert found == helper


def test_find_dev_env_override(tmp_path):
    custom = _make_executable(tmp_path / "custom-helper")
    found = find_login_helper(
        frozen=False, environ={"PIXIVDESK_LOGIN_HELPER": str(custom)}, repo_root=tmp_path
    )
    assert found == custom


def test_find_dev_repo_default(tmp_path):
    helper = _make_executable(tmp_path / "build" / "login-helper" / HELPER_NAME)
    found = find_login_helper(frozen=False, environ={}, repo_root=tmp_path)
    assert found == helper


def test_find_missing_or_not_executable(tmp_path):
    assert find_login_helper(frozen=False, environ={}, repo_root=tmp_path) is None
    helper = tmp_path / "build" / "login-helper" / HELPER_NAME
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o644)
    assert find_login_helper(frozen=False, environ={}, repo_root=tmp_path) is None


# ---- 14. parse_helper_output 纯函数表（覆盖 §6.4 每一行）----


@pytest.mark.parametrize(
    "stdout,returncode,overflow,expected_status,expected_detail",
    [
        (b"whatever", 0, True, LoginHelperStatus.PROTOCOL_ERROR, "stdout_too_large"),
        (b"", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "no_output"),
        (b"\xff\xfe\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_utf8"),
        (b"{}\n{}\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_single_line"),
        (b"{}", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_single_line"),
        (b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_single_line"),
        (b"not json\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_json"),
        (b"[1]\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_json"),
        (b"null\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "stdout_not_json"),
        (json.dumps({"status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_version"),
        (json.dumps({"v": 2, "status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_version"),
        (json.dumps({"v": True, "status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_version"),
        (json.dumps({"v": "1", "status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_version"),
        (json.dumps({"v": 1.0, "status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_version"),
        (json.dumps({"v": 1}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_status"),
        (json.dumps({"v": 1, "status": "weird"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "bad_status"),
        (json.dumps({"v": 1, "status": "cancelled", "cookie": OK_COOKIE}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "unexpected_cookie"),
        (json.dumps({"v": 1, "status": "ok", "cookie": OK_COOKIE}).encode() + b"\n", 3, False, LoginHelperStatus.PROTOCOL_ERROR, "ok_nonzero_exit"),
        (json.dumps({"v": 1, "status": "ok", "cookie": OK_COOKIE}).encode() + b"\n", None, False, LoginHelperStatus.PROTOCOL_ERROR, "ok_nonzero_exit"),
        (json.dumps({"v": 1, "status": "ok"}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "cookie_rejected"),
        (json.dumps({"v": 1, "status": "ok", "cookie": 123}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "cookie_rejected"),
        (json.dumps({"v": 1, "status": "ok", "cookie": "PHPSESSID="}).encode() + b"\n", 0, False, LoginHelperStatus.PROTOCOL_ERROR, "cookie_rejected"),
        (json.dumps({"v": 1, "status": "ok", "cookie": OK_COOKIE}).encode() + b"\n", 0, False, LoginHelperStatus.OK, ""),
        (json.dumps({"v": 1, "status": "cancelled", "code": "window_closed"}).encode() + b"\n", 0, False, LoginHelperStatus.CANCELLED, "window_closed"),
        (json.dumps({"v": 1, "status": "cancelled", "code": "BAD!"}).encode() + b"\n", 0, False, LoginHelperStatus.CANCELLED, ""),
        (json.dumps({"v": 1, "status": "cancelled"}).encode() + b"\n", 0, False, LoginHelperStatus.CANCELLED, ""),
        (json.dumps({"v": 1, "status": "timeout"}).encode() + b"\n", 0, False, LoginHelperStatus.TIMEOUT, "helper_timeout"),
        (json.dumps({"v": 1, "status": "error", "code": "load_failed"}).encode() + b"\n", 0, False, LoginHelperStatus.LOAD_FAILED, "load_failed"),
        (json.dumps({"v": 1, "status": "error", "code": "no_cookie"}).encode() + b"\n", 0, False, LoginHelperStatus.HELPER_ERROR, "no_cookie"),
        (json.dumps({"v": 1, "status": "error", "code": "BAD!"}).encode() + b"\n", 0, False, LoginHelperStatus.HELPER_ERROR, "unknown"),
        (json.dumps({"v": 1, "status": "error"}).encode() + b"\n", 0, False, LoginHelperStatus.HELPER_ERROR, "unknown"),
    ],
)
def test_parse_table(stdout, returncode, overflow, expected_status, expected_detail):
    result = parse_helper_output(stdout, returncode, overflow=overflow)
    assert result.status is expected_status
    assert result.detail == expected_detail
    if expected_status is LoginHelperStatus.OK:
        assert result.cookie == OK_COOKIE
    else:
        assert result.cookie == ""


def test_redact():
    assert redact("PHPSESSID=abc123; other=1") == "PHPSESSID=***; other=1"
    assert redact("phpsessid = xyz tail") == "phpsessid = *** tail"
    assert redact("no cookie here") == "no cookie here"
