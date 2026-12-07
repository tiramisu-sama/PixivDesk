"""后台登录线程：跑登录 helper + whoami 权威判定。

红线：worker 不碰钥匙串（不调用 set_cookie / clear_cookie / get_cookie），
也不写 config；保存凭证只由主线程在 SUCCESS 后执行。
异常只记类型名，不记 str(exc)；用户文案不含 Cookie。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from ..core.auth import AuthService
from ..core.login_helper import LoginHelperStatus, redact, run_login_helper
from ..core.models import LoginStatus


class LoginOutcomeKind(str, Enum):
    SUCCESS = "success"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class LoginOutcome:
    kind: LoginOutcomeKind
    message: str = ""        # 中文、面向用户，不含 Cookie
    tech_detail: str = ""    # 技术日志：状态/错误码/退出码，不含凭证
    cookie: str = field(default="", repr=False)
    user_id: str = ""
    user_name: str = ""
    helper_log: str = field(default="", repr=False)  # helper stderr 时间线（已脱敏）


_SUFFIX = "原有登录状态未改变。"
_INTERNAL_ERROR_MESSAGE = "登录过程出现内部错误，未保存任何凭证。" + _SUFFIX

_HELPER_FAILURE_MESSAGES = {
    LoginHelperStatus.LAUNCH_FAILED: "无法启动登录窗口，可改用「备用：手动粘贴 Cookie」。",
    LoginHelperStatus.TIMEOUT: "登录超时（15 分钟），未保存任何凭证。",
    LoginHelperStatus.LOAD_FAILED: "登录页面加载失败，请检查网络或 macOS 系统代理设置。",
    LoginHelperStatus.HELPER_ERROR: "登录窗口异常结束，未保存凭证。",
    LoginHelperStatus.PROTOCOL_ERROR: "登录窗口异常结束，未保存凭证。",
}

_WHOAMI_FAILURE_MESSAGES = {
    LoginStatus.INVALID_COOKIE: "未能确认登录状态，未保存凭证。请重试。",
    LoginStatus.MAINTENANCE: "Pixiv 暂时不可用（维护或限流），请稍后重试。",
    LoginStatus.NETWORK_ERROR: "网络错误，无法验证登录状态。若依赖代理，请见 README「代理」说明。",
}


class LoginWorker(QThread):
    """在后台线程执行一次登录窗口流程；finished_outcome 是线程的最后动作。"""

    finished_outcome = Signal(object)  # LoginOutcome

    def __init__(self, auth: AuthService, helper: Path, runner=run_login_helper):
        super().__init__()
        self._auth = auth
        self._helper = helper
        self._runner = runner
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            outcome = self._run()
        except Exception as exc:  # noqa: BLE001
            outcome = LoginOutcome(
                LoginOutcomeKind.FAILED,
                _INTERNAL_ERROR_MESSAGE,
                f"internal:{type(exc).__name__}",
            )
        self.finished_outcome.emit(outcome)

    def _run(self) -> LoginOutcome:
        result = self._runner(self._helper, self._cancel_event)
        helper_log = redact(result.stderr_tail)
        if self._cancel_event.is_set() or result.status is LoginHelperStatus.CANCELLED:
            return LoginOutcome(
                LoginOutcomeKind.CANCELLED,
                tech_detail=f"helper:{result.status.value}:{result.detail}",
                helper_log=helper_log,
            )
        if result.status is not LoginHelperStatus.OK:
            message = _HELPER_FAILURE_MESSAGES.get(
                result.status, "登录窗口异常结束，未保存凭证。"
            )
            return LoginOutcome(
                LoginOutcomeKind.FAILED,
                message + _SUFFIX,
                f"helper:{result.status.value}:{result.detail}:rc={result.returncode}",
                helper_log=helper_log,
            )
        # whoami 在工作线程里跑（最坏约 2×20s），不卡界面。
        # 异常按内部错误处理，但必须保留已脱敏的 helper 时间线（便于诊断）。
        # 只记类型名：str(exc) 可能携带 Cookie。
        try:
            status, uid, name = self._auth.whoami(result.cookie)
        except Exception as exc:  # noqa: BLE001
            return LoginOutcome(
                LoginOutcomeKind.FAILED,
                _INTERNAL_ERROR_MESSAGE,
                f"internal:{type(exc).__name__}",
                helper_log=helper_log,
            )
        if self._cancel_event.is_set():
            # 取消优先：丢弃已拿到的 Cookie。
            return LoginOutcome(
                LoginOutcomeKind.CANCELLED,
                tech_detail="cancelled_during_whoami",
                helper_log=helper_log,
            )
        if status is LoginStatus.OK:
            return LoginOutcome(
                LoginOutcomeKind.SUCCESS,
                cookie=result.cookie,
                user_id=uid,
                user_name=name,
                tech_detail="whoami:ok",
                helper_log=helper_log,
            )
        message = _WHOAMI_FAILURE_MESSAGES.get(status, "登录状态验证失败。")
        return LoginOutcome(
            LoginOutcomeKind.FAILED,
            message + _SUFFIX,
            f"whoami:{status.value}",
            helper_log=helper_log,
        )
