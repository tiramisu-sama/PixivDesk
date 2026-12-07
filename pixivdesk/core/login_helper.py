"""无痕登录 helper 的父进程侧（协议 v1）。

- 以子进程方式启动 Swift 登录 helper（argv 绝不带 Cookie / URL）；
- stdin 保持打开：取消 / 崩溃时关闭 stdin，helper 收到 EOF 自行退出；
- stdout 只接受一行 ≤8KB 的 JSON；解析失败一律 PROTOCOL_ERROR，
  detail 只含固定错误码，绝不回显输出原文；
- Cookie 经 filter_cookie 第二道白名单后才返回；stderr 尾部脱敏后
  只进技术日志；
- 本模块不访问钥匙串、不写 config：保存凭证只由 GUI 主线程在
  whoami 成功后执行（见 gui/login_worker.py 与 main_window.py）。
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Mapping

from .auth import filter_cookie

HELPER_NAME = "pixivdesk-login-helper"
PROTOCOL_VERSION = 1
HELPER_TIMEOUT_SECONDS = 900
PARENT_GRACE_SECONDS = 30
_MAX_STDOUT = 8192
_MAX_STDERR_TAIL = 4096
_CODE_RE = re.compile(r"^[a-z_]{1,32}$")


class LoginHelperStatus(str, Enum):
    OK = "ok"
    CANCELLED = "cancelled"            # 关窗 / ⌘Q / stdin EOF / 父进程取消
    TIMEOUT = "timeout"                # helper 自报，或父进程硬截止
    LOAD_FAILED = "load_failed"        # helper 报 error/load_failed（网络 / 代理）
    LAUNCH_FAILED = "launch_failed"    # 路径缺失 / 不可执行 / Popen OSError
    HELPER_ERROR = "helper_error"      # helper 自报的其他 error code
    PROTOCOL_ERROR = "protocol_error"  # 输出不合协议 / ok 但退出码非 0 / 崩溃无输出 / 过滤后为空


@dataclass(frozen=True)
class LoginHelperResult:
    status: LoginHelperStatus
    cookie: str = field(default="", repr=False)  # 只在 OK 时非空，且已经过 filter_cookie
    detail: str = ""                             # 固定错误码；绝不包含输出原文
    returncode: int | None = None
    stderr_tail: str = field(default="", repr=False)  # 已脱敏、已截断，只进技术日志


def find_login_helper(
    *,
    frozen: bool | None = None,
    executable: str | None = None,
    environ: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """定位登录 helper 可执行文件；找不到返回 None，不抛异常。

    冻结包：Contents/MacOS/PixivDesk → Contents/Helpers/，忽略环境变量
    覆盖（避免外部把 App 指向别的二进制）。开发环境：先看
    PIXIVDESK_LOGIN_HELPER，没设就用仓库下 build/login-helper/。
    """
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    if executable is None:
        executable = sys.executable
    if environ is None:
        environ = os.environ
    if frozen:
        candidate = Path(executable).resolve().parent.parent / "Helpers" / HELPER_NAME
    else:
        override = environ.get("PIXIVDESK_LOGIN_HELPER")
        if override:
            candidate = Path(override)
        else:
            if repo_root is None:
                repo_root = Path(__file__).resolve().parents[2]
            candidate = repo_root / "build" / "login-helper" / HELPER_NAME
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def redact(text: str) -> str:
    """把 PHPSESSID 的值替换为 ***（大小写不敏感），其余内容原样保留。"""
    return re.sub(r"(?i)(PHPSESSID\s*=\s*)[^;\s\"]*", r"\1***", text)


def parse_helper_output(
    stdout: bytes, returncode: int | None, *, overflow: bool = False
) -> LoginHelperResult:
    """按协议 v1 解析 helper 的单行 JSON 输出（纯函数，检查顺序固定）。"""
    if overflow:
        return _protocol_error("stdout_too_large", returncode)
    if not stdout:
        return _protocol_error("no_output", returncode)
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        return _protocol_error("stdout_not_utf8", returncode)
    if text.count("\n") != 1 or not text.endswith("\n") or not text[:-1].strip():
        return _protocol_error("stdout_not_single_line", returncode)
    try:
        obj = json.loads(text)
    except ValueError:
        return _protocol_error("stdout_not_json", returncode)
    if not isinstance(obj, dict):
        return _protocol_error("stdout_not_json", returncode)
    version = obj.get("v")
    if type(version) is not int or version != PROTOCOL_VERSION:
        return _protocol_error("bad_version", returncode)
    status = obj.get("status")
    if status not in ("ok", "cancelled", "timeout", "error"):
        return _protocol_error("bad_status", returncode)
    if status != "ok" and "cookie" in obj:
        return _protocol_error("unexpected_cookie", returncode)
    if status == "ok":
        if returncode != 0:
            return _protocol_error("ok_nonzero_exit", returncode)
        cookie = obj.get("cookie")
        if not isinstance(cookie, str):
            return _protocol_error("cookie_rejected", returncode)
        filtered = filter_cookie(cookie)
        if not filtered:
            return _protocol_error("cookie_rejected", returncode)
        return LoginHelperResult(LoginHelperStatus.OK, cookie=filtered, returncode=returncode)
    if status == "cancelled":
        code = obj.get("code")
        detail = code if isinstance(code, str) and _CODE_RE.match(code) else ""
        return LoginHelperResult(LoginHelperStatus.CANCELLED, detail=detail, returncode=returncode)
    if status == "timeout":
        return LoginHelperResult(LoginHelperStatus.TIMEOUT, detail="helper_timeout", returncode=returncode)
    # status == "error"
    code = obj.get("code")
    if code == "load_failed":
        return LoginHelperResult(LoginHelperStatus.LOAD_FAILED, detail="load_failed", returncode=returncode)
    detail = code if isinstance(code, str) and _CODE_RE.match(code) else "unknown"
    return LoginHelperResult(LoginHelperStatus.HELPER_ERROR, detail=detail, returncode=returncode)


def _protocol_error(detail: str, returncode: int | None) -> LoginHelperResult:
    return LoginHelperResult(LoginHelperStatus.PROTOCOL_ERROR, detail=detail, returncode=returncode)


def _shutdown(proc: subprocess.Popen) -> None:
    """关 stdin（EOF）→ 等 3s → SIGTERM → 等 2s → SIGKILL。

    只在 poll() 为 None（进程尚未回收）时 killpg，避免 pid 复用后误杀。
    """
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    proc.wait()


def run_login_helper(
    helper: Path,
    cancel_event: threading.Event,
    *,
    timeout: float = HELPER_TIMEOUT_SECONDS + PARENT_GRACE_SECONDS,
    helper_timeout: int | None = None,
    poll_interval: float = 0.1,
) -> LoginHelperResult:
    """启动登录 helper 并等待单行 JSON 结果。取消优先于一切输出。"""
    helper = Path(helper)
    if not helper.is_file() or not os.access(helper, os.X_OK):
        return LoginHelperResult(LoginHelperStatus.LAUNCH_FAILED, detail="helper_missing")
    argv = [str(helper), "--protocol", str(PROTOCOL_VERSION)]
    if helper_timeout is not None:
        argv += ["--timeout-seconds", str(helper_timeout)]
    # 防御性：冻结包的加载器变量不往下传；env 里本来就没有 Cookie。
    env = {k: v for k, v in os.environ.items() if not k.startswith("DYLD_")}
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            env=env,
            cwd="/",
        )
    except OSError as exc:
        return LoginHelperResult(
            LoginHelperStatus.LAUNCH_FAILED, detail=f"launch_errno={exc.errno}"
        )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    overflow = False

    def _read_stdout() -> None:
        nonlocal overflow
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                if not overflow:
                    stdout_buf.extend(chunk)
                    if len(stdout_buf) > _MAX_STDOUT:
                        overflow = True
                        del stdout_buf[_MAX_STDOUT + 1:]
                # 超限后继续读但丢弃，不让管道堵住。
        except (OSError, ValueError):
            pass

    def _read_stderr() -> None:
        try:
            while True:
                chunk = proc.stderr.read1(65536)
                if not chunk:
                    break
                stderr_buf.extend(chunk)
                if len(stderr_buf) > _MAX_STDERR_TAIL:
                    del stderr_buf[:-_MAX_STDERR_TAIL]
        except (OSError, ValueError):
            pass

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    outcome: LoginHelperResult | None = None
    try:
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event.is_set():
                _shutdown(proc)
                outcome = LoginHelperResult(LoginHelperStatus.CANCELLED, detail="parent_cancel")
                break
            if time.monotonic() > deadline:
                _shutdown(proc)
                outcome = LoginHelperResult(LoginHelperStatus.TIMEOUT, detail="parent_deadline")
                break
            if proc.poll() is not None:
                break
            cancel_event.wait(poll_interval)
        t_out.join(2)
        t_err.join(2)
        if outcome is None:
            if cancel_event.is_set():
                # 取消优先：即使 helper 已经输出了 ok 也丢弃。
                outcome = LoginHelperResult(LoginHelperStatus.CANCELLED, detail="parent_cancel")
            else:
                outcome = parse_helper_output(bytes(stdout_buf), proc.returncode, overflow=overflow)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        proc.wait()

    stderr_text = redact(bytes(stderr_buf).decode("utf-8", errors="replace"))
    stderr_text = "".join(
        c for c in stderr_text if c in "\n\t" or (ord(c) >= 0x20 and ord(c) != 0x7F)
    )
    return replace(outcome, returncode=proc.returncode, stderr_tail=stderr_text)
