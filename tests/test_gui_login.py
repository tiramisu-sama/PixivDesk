"""GUI 登录流程测试（offscreen）：LoginWorker / 等待框 / CookieDialog / 主窗口挂接。

参照 test_gui_account.py 的 stub + unbound 方法写法；Cookie 一律占位值。
红线断言：worker 不碰钥匙串；非 SUCCESS 不保存；界面与日志不泄露 Cookie。
"""

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtGui import QCloseEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
)

from pixivdesk.core.auth import (  # noqa: E402
    CookieReadResult,
    CookieReadStatus,
    CookieReplaceLostError,
)
from pixivdesk.core.config import AppConfig  # noqa: E402
from pixivdesk.core.login_helper import LoginHelperResult, LoginHelperStatus, redact  # noqa: E402
from pixivdesk.core.models import LoginStatus  # noqa: E402
from pixivdesk.gui import login_worker  # noqa: E402
from pixivdesk.gui import main_window as mw  # noqa: E402
from pixivdesk.gui.login_worker import LoginOutcome, LoginOutcomeKind, LoginWorker  # noqa: E402

COOKIE = "PHPSESSID=abc123"


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _FakeAuth:
    """whoami 可注入结果；set/clear/get 全部计数（worker 路径必须为 0）。"""

    def __init__(self, whoami_result=(LoginStatus.OK, "42", "用户")):
        self._whoami_result = whoami_result
        self.whoami_calls = []
        self.keychain_calls = []

    def whoami(self, cookie):
        self.whoami_calls.append(cookie)
        return self._whoami_result

    def set_cookie(self, cookie):
        self.keychain_calls.append(("set", cookie))

    def clear_cookie(self):
        self.keychain_calls.append(("clear",))

    def get_cookie(self):
        self.keychain_calls.append(("get",))
        return CookieReadResult(CookieReadStatus.NOT_FOUND)


def _run_worker(auth, runner):
    worker = LoginWorker(auth, Path("/fake/helper"), runner=runner)
    outcomes = []
    worker.finished_outcome.connect(outcomes.append)
    worker.run()  # 同步执行；emit 是线程最后动作
    assert len(outcomes) == 1
    return worker, outcomes[0]


# ---- 1. SUCCESS：worker 不碰钥匙串 ----


def test_worker_success_never_touches_keychain(qapp):
    auth = _FakeAuth()
    _, outcome = _run_worker(
        auth, lambda h, c: LoginHelperResult(LoginHelperStatus.OK, cookie=COOKIE)
    )
    assert outcome.kind is LoginOutcomeKind.SUCCESS
    assert outcome.cookie == COOKIE
    assert outcome.user_id == "42" and outcome.user_name == "用户"
    assert auth.whoami_calls == [COOKIE]
    assert auth.keychain_calls == []


def test_worker_helper_log_redacted(qapp):
    """L-T4：helper stderr 时间线进入 outcome 前必须脱敏。"""
    auth = _FakeAuth()
    _, outcome = _run_worker(
        auth,
        lambda h, c: LoginHelperResult(
            LoginHelperStatus.OK,
            cookie=COOKIE,
            stderr_tail="[login-helper] t+0.100 probe start PHPSESSID=abc\n",
        ),
    )
    assert outcome.kind is LoginOutcomeKind.SUCCESS
    assert "PHPSESSID=abc" not in outcome.helper_log
    assert "***" in outcome.helper_log


@pytest.mark.parametrize(
    "status", [LoginHelperStatus.CANCELLED, LoginHelperStatus.TIMEOUT]
)
def test_worker_helper_log_kept_on_non_success(qapp, status):
    """L-T4：失败 / 取消分支同样保留已脱敏时间线。"""
    auth = _FakeAuth()
    _, outcome = _run_worker(
        auth,
        lambda h, c: LoginHelperResult(
            status, detail="x", stderr_tail="[login-helper] t+0.200 probe result=no"
        ),
    )
    assert outcome.kind is not LoginOutcomeKind.SUCCESS
    assert outcome.helper_log == "[login-helper] t+0.200 probe result=no"


# ---- 2. 失败映射（helper 侧 + whoami 侧）----


@pytest.mark.parametrize(
    "status,phrase",
    [
        (LoginHelperStatus.LAUNCH_FAILED, "无法启动登录窗口"),
        (LoginHelperStatus.TIMEOUT, "登录超时"),
        (LoginHelperStatus.LOAD_FAILED, "加载失败"),
        (LoginHelperStatus.HELPER_ERROR, "异常结束"),
        (LoginHelperStatus.PROTOCOL_ERROR, "异常结束"),
    ],
)
def test_worker_helper_failure_messages(qapp, status, phrase):
    auth = _FakeAuth()
    _, outcome = _run_worker(auth, lambda h, c: LoginHelperResult(status, detail="x"))
    assert outcome.kind is LoginOutcomeKind.FAILED
    assert phrase in outcome.message
    assert "原有登录状态未改变" in outcome.message
    assert outcome.cookie == ""
    assert auth.keychain_calls == []


@pytest.mark.parametrize(
    "status,phrase",
    [
        (LoginStatus.INVALID_COOKIE, "未能确认登录状态"),
        (LoginStatus.MAINTENANCE, "维护或限流"),
        (LoginStatus.NETWORK_ERROR, "网络错误"),
        (LoginStatus.UNEXPECTED, "登录状态验证失败"),
    ],
)
def test_worker_whoami_failure_messages(qapp, status, phrase):
    auth = _FakeAuth((status, "", ""))
    _, outcome = _run_worker(
        auth, lambda h, c: LoginHelperResult(LoginHelperStatus.OK, cookie=COOKIE)
    )
    assert outcome.kind is LoginOutcomeKind.FAILED
    assert phrase in outcome.message
    assert "原有登录状态未改变" in outcome.message
    assert outcome.cookie == ""
    assert auth.keychain_calls == []


def test_worker_helper_cancelled_maps_cancelled(qapp):
    auth = _FakeAuth()
    _, outcome = _run_worker(
        auth,
        lambda h, c: LoginHelperResult(LoginHelperStatus.CANCELLED, detail="window_closed"),
    )
    assert outcome.kind is LoginOutcomeKind.CANCELLED
    assert outcome.cookie == ""
    assert auth.whoami_calls == []


# ---- 3. whoami 期间取消 → 丢弃 Cookie ----


def test_worker_cancel_during_whoami_discards_cookie(qapp):
    auth = _FakeAuth()
    worker = LoginWorker(
        auth, Path("/fake/helper"),
        runner=lambda h, c: LoginHelperResult(LoginHelperStatus.OK, cookie=COOKIE),
    )
    original_whoami = auth.whoami

    def whoami_then_cancel(cookie):
        worker._cancel_event.set()
        return original_whoami(cookie)

    auth.whoami = whoami_then_cancel
    outcomes = []
    worker.finished_outcome.connect(outcomes.append)
    worker.run()
    assert outcomes[0].kind is LoginOutcomeKind.CANCELLED
    assert outcomes[0].cookie == ""
    assert auth.keychain_calls == []


# ---- 4. 内部异常只记类型名 ----


def test_worker_internal_error_hides_exception_text(qapp):
    def runner(helper, cancel):
        raise RuntimeError("PHPSESSID=abc123")

    _, outcome = _run_worker(_FakeAuth(), runner)
    assert outcome.kind is LoginOutcomeKind.FAILED
    assert outcome.tech_detail == "internal:RuntimeError"
    assert "abc123" not in outcome.message
    assert "abc123" not in outcome.tech_detail


def test_worker_whoami_exception_keeps_helper_log(qapp):
    """whoami 抛异常仍保留已脱敏 helper 时间线，且只记异常类型名。"""

    class _BoomAuth(_FakeAuth):
        def whoami(self, cookie):
            self.whoami_calls.append(cookie)
            raise RuntimeError("PHPSESSID=leak123")

    auth = _BoomAuth()
    tail = "[login-helper] t+0.100 probe start PHPSESSID=abc\n"
    _, outcome = _run_worker(
        auth,
        lambda h, c: LoginHelperResult(
            LoginHelperStatus.OK, cookie=COOKIE, stderr_tail=tail
        ),
    )
    assert outcome.kind is LoginOutcomeKind.FAILED
    assert outcome.message == login_worker._INTERNAL_ERROR_MESSAGE
    assert outcome.tech_detail == "internal:RuntimeError"
    assert outcome.helper_log == redact(tail)
    assert outcome.helper_log
    assert "t+0.100 probe start" in outcome.helper_log
    assert "abc" not in outcome.helper_log
    assert "leak123" not in outcome.message
    assert "leak123" not in outcome.tech_detail
    assert "leak123" not in outcome.helper_log
    assert auth.keychain_calls == []


# ---- 5. _on_login_outcome：只有 SUCCESS 才保存 ----


def _outcome_stub(set_cookie_error=None):
    calls = []
    saved = []
    config = AppConfig()
    config.pixiv_user_id = "old"
    config.pixiv_user_name = "旧用户"

    def set_cookie(cookie):
        if set_cookie_error is not None:
            raise set_cookie_error
        saved.append(cookie)

    stub = SimpleNamespace(
        _login_worker=SimpleNamespace(wait=lambda: calls.append("wait")),
        _login_wait=SimpleNamespace(done=lambda r: calls.append("done"), deleteLater=lambda: None),
        _login_cancel_requested=False,
        _auth=SimpleNamespace(set_cookie=set_cookie),
        _config=config,
        _save_config=lambda: calls.append("save"),
        _refresh_cookie_status=lambda: calls.append("refresh"),
        _log_message=lambda text: calls.append(("log", text)),
        _append_tech_log=lambda text: calls.append(("tech", text)),
        _update_account_controls=lambda: calls.append("controls"),
    )
    return stub, saved, calls, config


def test_on_login_outcome_success_saves_and_refreshes(qapp):
    stub, saved, calls, config = _outcome_stub()
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == [COOKIE]
    assert config.pixiv_user_id == "42" and config.pixiv_user_name == "用户"
    assert "save" in calls and "refresh" in calls
    assert stub._login_worker is None and stub._login_wait is None


def test_on_login_outcome_success_logs_helper_timeline(qapp):
    """L-T5：成功分支把 helper 时间线写入技术日志，且保存顺序不变。"""
    stub, saved, calls, _ = _outcome_stub()
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS,
        cookie=COOKIE,
        user_id="42",
        user_name="用户",
        helper_log="[login-helper] t+0.100 probe start",
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == [COOKIE]
    timeline = ("tech", "[登录] helper 时间线：[login-helper] t+0.100 probe start")
    assert timeline in calls
    assert calls.index("save") < calls.index(timeline)


def test_on_login_outcome_success_skips_empty_helper_log(qapp):
    stub, saved, calls, _ = _outcome_stub()
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == [COOKIE]
    assert not any(isinstance(c, tuple) and c[0] == "tech" for c in calls)


def test_on_login_outcome_failed_logs_helper_timeline(qapp, monkeypatch):
    """FAILED 分支把 helper 时间线写入技术日志（数据到显示端到端闭环）。"""
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: None)
    stub, saved, calls, _ = _outcome_stub()
    outcome = LoginOutcome(
        LoginOutcomeKind.FAILED,
        message="文案",
        tech_detail="internal:RuntimeError",
        helper_log="[login-helper] t+0.100 probe start gen=1",
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == []
    assert ("tech", "[登录] internal:RuntimeError") in calls
    assert (
        "tech",
        "[登录] helper 时间线：[login-helper] t+0.100 probe start gen=1",
    ) in calls


def test_on_login_outcome_keychain_failure_keeps_config(qapp, monkeypatch):
    warnings = []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: warnings.append(a))
    stub, saved, calls, config = _outcome_stub(RuntimeError("写入钥匙串失败（-25293）"))
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert warnings
    assert "原有登录状态未改变" in warnings[0][2]
    assert config.pixiv_user_id == "old" and config.pixiv_user_name == "旧用户"
    assert "save" not in calls


def test_on_login_outcome_replace_lost_clears_config_and_refreshes(qapp, monkeypatch):
    # 旧凭证已删、新值未写入时，不能沿用「原有状态未改变」，
    # 必须清空 config 用户名 / ID 并刷新为未登录状态。
    warnings = []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: warnings.append(a))
    stub, saved, calls, config = _outcome_stub(CookieReplaceLostError(-25293))
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert warnings
    assert "当前为未登录状态，请重新登录" in warnings[0][2]
    assert "原有登录状态未改变" not in warnings[0][2]
    assert config.pixiv_user_id == "" and config.pixiv_user_name == ""
    assert "save" in calls and "refresh" in calls
    assert "controls" in calls
    assert saved == []


@pytest.mark.parametrize("kind", [LoginOutcomeKind.CANCELLED, LoginOutcomeKind.FAILED])
def test_on_login_outcome_non_success_never_saves(qapp, monkeypatch, kind):
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: None)
    stub, saved, calls, config = _outcome_stub()
    outcome = LoginOutcome(kind, message="文案", tech_detail="helper:error:x")
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == []
    assert config.pixiv_user_id == "old"
    assert "save" not in calls


def test_on_login_outcome_success_after_cancel_discards_cookie(qapp):
    """取消先于已排队的 SUCCESS 送达时，凭证必须丢弃。"""
    stub, saved, calls, config = _outcome_stub()
    stub._login_cancel_requested = True
    outcome = LoginOutcome(
        LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
    )
    mw.MainWindow._on_login_outcome(stub, outcome)
    assert saved == []
    assert config.pixiv_user_id == "old" and config.pixiv_user_name == "旧用户"
    assert "save" not in calls and "refresh" not in calls
    assert ("log", "已取消登录，登录状态未改变") in calls
    assert "controls" in calls
    assert stub._login_worker is None and stub._login_wait is None


# ---- 6. CookieDialog 两态 ----


def test_cookie_dialog_unavailable_hides_button_expands_paste(qapp):
    dialog = mw.CookieDialog(_FakeAuth(), AppConfig(), login_window_available=False)
    try:
        assert dialog.login_window_btn.isHidden()
        assert dialog.paste_group.isChecked()
    finally:
        dialog.deleteLater()


def test_cookie_dialog_available_click_requests_login_window(qapp):
    dialog = mw.CookieDialog(_FakeAuth(), AppConfig(), login_window_available=True)
    try:
        assert not dialog.login_window_btn.isHidden()
        assert not dialog.paste_group.isChecked()
        dialog.login_window_btn.click()
        assert dialog.result() == mw.CookieDialog.LOGIN_WINDOW_REQUESTED
        assert not dialog.paste_group.isChecked()  # 粘贴框保持折叠
    finally:
        dialog.deleteLater()


def test_cookie_dialog_available_paste_content_hidden_until_checked(qapp):
    """折叠态下粘贴提示与输入框必须真正隐藏，勾选后展开。"""
    dialog = mw.CookieDialog(_FakeAuth(), AppConfig(), login_window_available=True)
    try:
        hints = dialog.paste_group.findChildren(QLabel)
        assert len(hints) == 1
        assert dialog.edit.isHidden() and hints[0].isHidden()
        dialog.paste_group.setChecked(True)
        assert not dialog.edit.isHidden() and not hints[0].isHidden()
        dialog.paste_group.setChecked(False)
        assert dialog.edit.isHidden() and hints[0].isHidden()
    finally:
        dialog.deleteLater()


def test_cookie_dialog_unavailable_paste_content_visible(qapp):
    dialog = mw.CookieDialog(_FakeAuth(), AppConfig(), login_window_available=False)
    try:
        hints = dialog.paste_group.findChildren(QLabel)
        assert len(hints) == 1
        assert not dialog.edit.isHidden() and not hints[0].isHidden()
    finally:
        dialog.deleteLater()


def test_cookie_dialog_paste_toggle_resizes_dialog(qapp):
    """真机 bug1：展开/收起备用粘贴区时对话框高度必须跟随，
    输入框不被压扁、按钮盒始终在窗内；收起后缩回原高。"""
    dialog = mw.CookieDialog(_FakeAuth(), AppConfig(), login_window_available=True)
    try:
        dialog.show()
        qapp.processEvents()
        collapsed_h = dialog.height()
        assert collapsed_h >= dialog.sizeHint().height()

        dialog.paste_group.setChecked(True)
        qapp.processEvents()
        expanded_h = dialog.height()
        buttons = dialog.findChild(QDialogButtonBox)
        # 窗高跟随 sizeHint；输入框不被压扁；按钮盒在窗内。
        assert expanded_h >= dialog.sizeHint().height()
        assert dialog.edit.height() >= dialog.edit.sizeHint().height()
        assert buttons.geometry().bottom() <= expanded_h
        assert expanded_h > collapsed_h

        dialog.paste_group.setChecked(False)
        qapp.processEvents()
        assert dialog.height() < expanded_h
        assert dialog.height() >= dialog.sizeHint().height()
        assert dialog.edit.isHidden()
    finally:
        dialog.deleteLater()


# ---- 7. 按钮文案四态 ----


@pytest.mark.parametrize(
    "status,text",
    [
        (CookieReadStatus.OK, "切换账号…"),
        (CookieReadStatus.NOT_FOUND, "登录 Pixiv…"),
        (CookieReadStatus.INVALID_FORMAT, "重新登录…"),
        (CookieReadStatus.READ_ERROR, "重新登录…"),
    ],
)
def test_login_button_text_by_cookie_status(qapp, status, text):
    stub = SimpleNamespace(
        cookie_status=QLabel(),
        login_btn=QPushButton(),
        logout_btn=SimpleNamespace(setVisible=lambda v: None),
        _config=AppConfig(),
        _auth=SimpleNamespace(get_cookie=lambda: CookieReadResult(status)),
    )
    mw.MainWindow._refresh_cookie_status(stub)
    assert stub.login_btn.text() == text


# ---- 8. 登录进行中拒绝下载 ----


def test_on_download_rejected_while_login(qapp, monkeypatch):
    infos = []
    monkeypatch.setattr(mw.QMessageBox, "information", lambda *a: infos.append(a))

    def no_parse(text, forced):
        raise AssertionError("登录进行中不应调用 engine.parse")

    stub = SimpleNamespace(
        _login_worker=object(),
        url_edit=QLineEdit("80000004"),
        _engine=SimpleNamespace(parse=no_parse),
        _queue=[],
    )
    mw.MainWindow._on_download(stub)
    assert infos
    assert stub._queue == []


# ---- 9. 登录进行中禁用账号控件 ----


def test_account_controls_disabled_while_login(qapp):
    stub = SimpleNamespace(
        login_btn=QPushButton(),
        logout_btn=QPushButton(),
        third_btn=QPushButton(),
        _current_worker=None,
        _queue=[],
        _login_worker=object(),
    )
    mw.MainWindow._update_account_controls(stub)
    assert not stub.login_btn.isEnabled()
    assert not stub.logout_btn.isEnabled()
    assert not stub.third_btn.isEnabled()
    stub._login_worker = None
    mw.MainWindow._update_account_controls(stub)
    assert stub.login_btn.isEnabled() and stub.third_btn.isEnabled()


# ---- 10. closeEvent：先取消登录 ----


def _main_window(monkeypatch):
    report = SimpleNamespace(
        legacy_txt_source=False, corrupt_backup=None, error="", save_blocked=False
    )
    monkeypatch.setattr(
        mw, "AuthService",
        lambda: SimpleNamespace(get_cookie=lambda: CookieReadResult(CookieReadStatus.NOT_FOUND)),
    )
    monkeypatch.setattr(
        mw, "DownloaderAdapter",
        lambda *a, **k: SimpleNamespace(state_dir="/nonexistent-pixivdesk-test"),
    )
    monkeypatch.setattr(mw, "DownloadEngine", lambda *a, **k: object())
    monkeypatch.setattr(mw, "validate_third_party", lambda *a, **k: None)
    return mw.MainWindow(AppConfig(), report)


def test_close_event_cancels_login_and_ignores_on_timeout(qapp, monkeypatch):
    win = _main_window(monkeypatch)
    try:
        calls = []
        win._login_worker = SimpleNamespace(
            cancel=lambda: calls.append("cancel"), wait=lambda ms: False
        )
        monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: None)
        event = QCloseEvent()
        win.closeEvent(event)
        assert calls == ["cancel"]
        assert not event.isAccepted()
    finally:
        win._login_worker = None
        win.close()
        win.deleteLater()


def test_close_event_proceeds_when_login_cancelled(qapp, monkeypatch):
    win = _main_window(monkeypatch)
    try:
        win._login_worker = SimpleNamespace(cancel=lambda: None, wait=lambda ms: True)
        event = QCloseEvent()
        win.closeEvent(event)
        assert event.isAccepted()
    finally:
        win._login_worker = None
        win.deleteLater()


def test_close_event_discards_queued_success(qapp, monkeypatch):
    """直接 closeEvent 取消登录后，已排队的 SUCCESS 不得保存。"""
    win = _main_window(monkeypatch)
    try:
        auth = _FakeAuth()
        win._auth = auth
        win._save_config = lambda: None
        win._config.pixiv_user_id = "old"
        win._config.pixiv_user_name = "旧用户"
        win._login_worker = SimpleNamespace(cancel=lambda: None, wait=lambda *a: True)
        monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: None)
        event = QCloseEvent()
        win.closeEvent(event)
        assert event.isAccepted()
        assert win._login_cancel_requested is True
        # 排队的 SUCCESS 在关闭之后送达主线程
        mw.MainWindow._on_login_outcome(
            win,
            LoginOutcome(LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"),
        )
        assert auth.keychain_calls == []
        assert win._config.pixiv_user_id == "old"
        assert win._config.pixiv_user_name == "旧用户"
    finally:
        win._login_worker = None
        win.close()
        win.deleteLater()


# ---- 等待框与启动挂接 ----


def test_login_wait_dialog_reject_only_requests_cancel(qapp):
    dialog = mw.LoginWaitDialog()
    try:
        requests = []
        dialog.cancel_requested.connect(lambda: requests.append(1))
        dialog.show()
        dialog.reject()
        assert requests == [1]
        assert dialog.isVisible()  # 不直接关闭
        assert not dialog.cancel_btn.isEnabled()
        assert dialog.cancel_btn.text() == "正在取消…"
        dialog.reject()  # 重复取消不再发请求
        assert requests == [1]
        dialog.done(0)
        assert not dialog.isVisible()
    finally:
        dialog.deleteLater()


def test_start_login_window_rejected_while_busy(qapp, monkeypatch):
    win = _main_window(monkeypatch)
    try:
        infos = []
        monkeypatch.setattr(mw.QMessageBox, "information", lambda *a: infos.append(a))
        win._current_worker = object()
        mw.MainWindow._start_login_window(win, Path("/fake/helper"))
        assert infos
        assert win._login_worker is None
    finally:
        win._current_worker = None
        win.close()
        win.deleteLater()


def test_start_login_window_wires_worker_and_wait(qapp, monkeypatch):
    win = _main_window(monkeypatch)
    try:
        slots = []

        class _FakeWorker:
            def __init__(self, auth, helper):
                self.cancel_calls = []
                self.finished_outcome = SimpleNamespace(connect=slots.append)

            def start(self):
                pass

            def cancel(self):
                self.cancel_calls.append(1)

            def wait(self):
                return True

        monkeypatch.setattr(mw, "LoginWorker", _FakeWorker)
        mw.MainWindow._start_login_window(win, Path("/fake/helper"))
        assert win._login_worker is not None and win._login_wait is not None
        assert not win.login_btn.isEnabled()
        # 等待框取消 → worker.cancel
        win._login_wait.reject()
        assert win._login_worker.cancel_calls == [1]
        # outcome 回调 → 清理引用、恢复控件
        slots[0](LoginOutcome(LoginOutcomeKind.CANCELLED))
        assert win._login_worker is None and win._login_wait is None
        assert win.login_btn.isEnabled()
    finally:
        win.close()
        win.deleteLater()


def test_cancel_before_queued_success_discards_and_resets(qapp, monkeypatch):
    """cancel 后投递 SUCCESS 不保存；再次启动重置标志。"""
    win = _main_window(monkeypatch)
    try:
        slots = []

        class _FakeWorker:
            def __init__(self, auth, helper):
                self.cancel_calls = []
                self.finished_outcome = SimpleNamespace(connect=slots.append)

            def start(self):
                pass

            def cancel(self):
                self.cancel_calls.append(1)

            def wait(self):
                return True

        monkeypatch.setattr(mw, "LoginWorker", _FakeWorker)
        auth = _FakeAuth()
        win._auth = auth
        win._save_config = lambda: None
        win._config.pixiv_user_id = "old"
        win._config.pixiv_user_name = "旧用户"
        success = LoginOutcome(
            LoginOutcomeKind.SUCCESS, cookie=COOKIE, user_id="42", user_name="用户"
        )

        mw.MainWindow._start_login_window(win, Path("/fake/helper"))
        assert win._login_cancel_requested is False
        win._login_wait.reject()  # worker 已"结束"，cancel 是空操作
        assert win._login_cancel_requested is True
        slots[0](success)  # 排队的 SUCCESS 在取消之后送达
        assert auth.keychain_calls == []
        assert win._config.pixiv_user_id == "old"
        assert win._config.pixiv_user_name == "旧用户"
        assert win._login_worker is None and win._login_wait is None

        # 再次启动：标志重置，正常 SUCCESS 照常保存
        mw.MainWindow._start_login_window(win, Path("/fake/helper"))
        assert win._login_cancel_requested is False
        slots[1](success)
        assert [c for c in auth.keychain_calls if c[0] == "set"] == [("set", COOKIE)]
        assert win._config.pixiv_user_id == "42"
    finally:
        win.close()
        win.deleteLater()


# ---- 11. 泄露扫描：弹窗 / 用户日志 / 技术日志都不含 Cookie ----


def test_no_cookie_leak_in_ui_and_logs(qapp, monkeypatch):
    texts = []
    monkeypatch.setattr(
        mw.QMessageBox, "warning", lambda *a: texts.extend(str(x) for x in a)
    )
    monkeypatch.setattr(
        mw.QMessageBox, "information", lambda *a: texts.extend(str(x) for x in a)
    )

    def runner(helper, cancel):
        raise RuntimeError("PHPSESSID=abc123")

    _, outcome = _run_worker(_FakeAuth(), runner)
    stub, _, _, _ = _outcome_stub()
    stub.log_view = QPlainTextEdit()
    stub._tech_log = []
    stub._log_message = stub.log_view.appendPlainText
    stub._append_tech_log = stub._tech_log.append
    mw.MainWindow._on_login_outcome(stub, outcome)
    everything = texts + [stub.log_view.toPlainText()] + stub._tech_log
    assert everything
    assert all("abc123" not in t for t in everything)
