"""GUI 账号行为测试（offscreen）：账号锁定 / 退出登录 / 启动提示 / 粘贴对话框。

参照 tests/test_gui_worker_release.py 的 stub + unbound 方法写法；
CookieDialog 用真实例 + mock auth/config。
"""

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
)

from pixivdesk.core.auth import (  # noqa: E402
    CookieReadResult,
    CookieReadStatus,
    CookieReplaceLostError,
)
from pixivdesk.core.config import AppConfig  # noqa: E402
from pixivdesk.core.models import LoginStatus, WorkRef, WorkType  # noqa: E402
from pixivdesk.gui import main_window as mw  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# ---- 防护 D：下载 / 排队期间禁止切换账号 ----


class _AccountStub:
    def __init__(self):
        self.login_btn = QPushButton()
        self.logout_btn = QPushButton()
        self.cancel_btn = QPushButton()
        self.third_btn = QPushButton()
        self._current_worker = None
        self._queue = []
        self._closing = False
        self._login_worker = None

    def _update_account_controls(self):
        mw.MainWindow._update_account_controls(self)


def test_account_controls_disabled_while_busy(qapp):
    stub = _AccountStub()
    stub._update_account_controls()
    assert stub.login_btn.isEnabled() and stub.logout_btn.isEnabled()
    assert stub.third_btn.isEnabled()

    # 有任务运行 → 禁用并提示（含引擎路径锁）。
    stub._current_worker = object()
    stub._update_account_controls()
    assert not stub.login_btn.isEnabled() and not stub.logout_btn.isEnabled()
    assert not stub.third_btn.isEnabled()
    assert "队列" in stub.login_btn.toolTip()

    # 无运行任务但队列非空 → 仍禁用。
    stub._current_worker = None
    stub._queue = [(0, WorkRef(WorkType.NOVEL, "1"), "/tmp")]
    stub._update_account_controls()
    assert not stub.login_btn.isEnabled() and not stub.logout_btn.isEnabled()

    # 队列结束 → 恢复。
    stub._queue = []
    stub._update_account_controls()
    assert stub.login_btn.isEnabled() and stub.logout_btn.isEnabled()
    assert stub.third_btn.isEnabled()
    assert stub.login_btn.toolTip() == ""


def test_process_next_updates_account_controls(qapp):
    stub = _AccountStub()
    stub._queue = [(0, WorkRef(WorkType.NOVEL, "1"), "/tmp")]
    stub._current_worker = object()  # busy → 早退分支也要刷新账号控件
    mw.MainWindow._process_next(stub)
    assert not stub.login_btn.isEnabled() and not stub.logout_btn.isEnabled()

    stub._current_worker = None
    stub._queue = []
    mw.MainWindow._process_next(stub)
    assert stub.login_btn.isEnabled() and stub.logout_btn.isEnabled()
    assert not stub.cancel_btn.isEnabled()


# ---- 退出登录 ----


def _logout_stub(calls):
    config = AppConfig()
    config.pixiv_user_id = "42"
    config.pixiv_user_name = "用户"
    return SimpleNamespace(
        _auth=SimpleNamespace(clear_cookie=lambda: calls.append("clear")),
        _config=config,
        _save_config=lambda: calls.append("save"),
        _refresh_cookie_status=lambda: calls.append("refresh"),
        _settle_residual=lambda: [],
        _log_message=lambda *a: None,
    )


def test_logout_clears_keychain_and_config(qapp, monkeypatch):
    calls = []
    stub = _logout_stub(calls)
    monkeypatch.setattr(mw.QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)

    mw.MainWindow._on_logout(stub)

    assert calls == ["clear", "save", "refresh"]
    assert stub._config.pixiv_user_id == ""
    assert stub._config.pixiv_user_name == ""


def test_logout_cancelled_does_nothing(qapp, monkeypatch):
    calls = []
    stub = _logout_stub(calls)
    monkeypatch.setattr(mw.QMessageBox, "question", lambda *a, **k: QMessageBox.No)

    mw.MainWindow._on_logout(stub)

    assert calls == []
    assert stub._config.pixiv_user_id == "42"


# ---- C2：钥匙串四态消费 ----


def _cookie_status_stub(read_result, *, uid="42", name="用户"):
    config = AppConfig()
    config.pixiv_user_id = uid
    config.pixiv_user_name = name
    vis: list[bool] = []
    stub = SimpleNamespace(
        cookie_status=QLabel(),
        login_btn=QPushButton(),
        logout_btn=SimpleNamespace(setVisible=vis.append),
        _config=config,
        _auth=SimpleNamespace(get_cookie=lambda: read_result),
    )
    return stub, vis


def test_refresh_cookie_status_ok(qapp):
    stub, vis = _cookie_status_stub(CookieReadResult(CookieReadStatus.OK, cookie="PHPSESSID=x"))
    mw.MainWindow._refresh_cookie_status(stub)
    assert "已登录" in stub.cookie_status.text()
    assert "用户" in stub.cookie_status.text() and "42" in stub.cookie_status.text()
    assert vis == [True]


def test_refresh_cookie_status_not_found(qapp):
    stub, vis = _cookie_status_stub(CookieReadResult(CookieReadStatus.NOT_FOUND))
    mw.MainWindow._refresh_cookie_status(stub)
    assert "未登录" in stub.cookie_status.text()
    assert vis == [False]


def test_refresh_cookie_status_invalid_format(qapp):
    stub, vis = _cookie_status_stub(CookieReadResult(CookieReadStatus.INVALID_FORMAT))
    mw.MainWindow._refresh_cookie_status(stub)
    assert "重新登录" in stub.cookie_status.text()
    assert vis == [True]


def test_refresh_cookie_status_read_error_preserves_login(qapp):
    stub, vis = _cookie_status_stub(
        CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=-25293)
    )
    mw.MainWindow._refresh_cookie_status(stub)
    assert "保留" in stub.cookie_status.text()
    assert "未登录" not in stub.cookie_status.text()
    assert vis == [True]


def _download_gate_stub(read_result, monkeypatch):
    config = AppConfig()
    config.pixiv_user_id = "42"
    config.pixiv_user_name = "用户"
    calls: list[str] = []
    ref = WorkRef(WorkType.NOVEL, "1")
    stub = SimpleNamespace(
        url_edit=QLineEdit("https://www.pixiv.net/novel/show.php?id=1"),
        _login_worker=None,
        _ensure_ready=lambda: True,
        _auth=SimpleNamespace(get_cookie=lambda: read_result),
        _config=config,
        _save_config=lambda: calls.append("save"),
        _refresh_cookie_status=lambda: calls.append("refresh"),
        _engine=SimpleNamespace(parse=lambda text, forced: ref),
        _active_keys={(ref.work_type, ref.work_id)},
        _log_message=lambda *a: None,
    )
    monkeypatch.setattr(mw.QMessageBox, "information", lambda *a, **k: calls.append("info"))
    return stub, config, calls


def test_on_download_clears_cache_only_on_not_found(qapp, monkeypatch):
    stub, config, calls = _download_gate_stub(
        CookieReadResult(CookieReadStatus.NOT_FOUND), monkeypatch
    )
    mw.MainWindow._on_download(stub)
    assert config.pixiv_user_id == "" and config.pixiv_user_name == ""
    assert "save" in calls and "refresh" in calls


def test_on_download_read_error_keeps_cache(qapp, monkeypatch):
    stub, config, calls = _download_gate_stub(
        CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=-25293), monkeypatch
    )
    mw.MainWindow._on_download(stub)
    assert config.pixiv_user_id == "42" and config.pixiv_user_name == "用户"
    assert "save" not in calls and "refresh" not in calls


def test_on_download_invalid_format_keeps_cache(qapp, monkeypatch):
    stub, config, calls = _download_gate_stub(
        CookieReadResult(CookieReadStatus.INVALID_FORMAT), monkeypatch
    )
    mw.MainWindow._on_download(stub)
    assert config.pixiv_user_id == "42"
    assert "save" not in calls


# ---- 旧 txt 配置提示只出现一次 ----


def _main_window(monkeypatch, *, legacy_txt=False, report=None, config=None):
    if report is None:
        report = SimpleNamespace(
            legacy_txt_source=legacy_txt, corrupt_backup=None, error="", save_blocked=False
        )
    if config is None:
        config = AppConfig()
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
    return mw.MainWindow(config, report)


def test_legacy_txt_notice_shown_once(qapp, monkeypatch):
    win = _main_window(monkeypatch, legacy_txt=True)
    try:
        first = win.pop_startup_notices()
        assert len(first) == 1 and "txt" in first[0]
        assert win.pop_startup_notices() == []
    finally:
        win.close()
        win.deleteLater()


def test_no_legacy_notice_by_default(qapp, monkeypatch):
    win = _main_window(monkeypatch, legacy_txt=False)
    try:
        assert win.pop_startup_notices() == []
    finally:
        win.close()
        win.deleteLater()


# ---- 配置单次加载 + 损坏备份完整路径 ----


def test_main_window_uses_passed_config_without_reload(qapp, monkeypatch):
    # 窗口直接使用入口传入的 config 对象，不再二次加载。
    config = AppConfig(pixiv_user_id="99", pixiv_user_name="传入")
    win = _main_window(monkeypatch, config=config)
    try:
        assert win._config is config
    finally:
        win.close()
        win.deleteLater()


def test_corrupt_backup_notice_shows_full_path(qapp, monkeypatch, tmp_path):
    # 损坏备份提示须含完整路径（不止 basename），便于用户定位文件。
    backup = tmp_path / "config.json.corrupt.20261204-000000"
    report = SimpleNamespace(
        legacy_txt_source=False, corrupt_backup=backup,
        error="配置文件 JSON 解析失败", save_blocked=False,
    )
    win = _main_window(monkeypatch, report=report)
    try:
        notices = win.pop_startup_notices()
        assert len(notices) == 1
        assert str(backup) in notices[0]
    finally:
        win.close()
        win.deleteLater()


# ---- 防护 C：粘贴框密码模式、先验证后保存、保存后清空 ----


def test_paste_dialog_password_mode_and_filtered_save(qapp):
    config = AppConfig()
    saved = []
    auth = SimpleNamespace(
        whoami=lambda cookie: (LoginStatus.OK, "42", "用户"),
        set_cookie=lambda cookie: saved.append(cookie),
    )
    dialog = mw.CookieDialog(auth, config)
    try:
        assert dialog.edit.echoMode() == QLineEdit.Password
        dialog.edit.setText("PHPSESSID=abc123; _ga=GA1.2.999; __cf_bm=zzz")
        dialog._save()
        # set_cookie 收到的是过滤后的值（只剩 PHPSESSID）。
        assert saved == ["PHPSESSID=abc123"]
        assert dialog.edit.text() == ""
        assert dialog.result() == QDialog.Accepted
        assert config.pixiv_user_id == "42"
        assert config.pixiv_user_name == "用户"
    finally:
        dialog.deleteLater()


def test_paste_dialog_whoami_failure_does_not_set_cookie(qapp, monkeypatch):
    warnings = []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
    saved = []
    auth = SimpleNamespace(
        whoami=lambda cookie: (LoginStatus.INVALID_COOKIE, "", ""),
        set_cookie=lambda cookie: saved.append(cookie),
    )
    dialog = mw.CookieDialog(auth, AppConfig())
    try:
        dialog.edit.setText("PHPSESSID=expired")
        dialog._save()
        assert saved == []
        assert warnings
        assert dialog.edit.text() == "PHPSESSID=expired"  # 未清空，可修改重试
        assert dialog.result() != QDialog.Accepted
    finally:
        dialog.deleteLater()


def test_paste_dialog_invalid_cookie_skips_whoami_and_set(qapp, monkeypatch):
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: None)
    saved = []

    def _no_whoami(cookie):
        raise AssertionError("无效 Cookie 不应调用 whoami")

    auth = SimpleNamespace(whoami=_no_whoami, set_cookie=lambda c: saved.append(c))
    dialog = mw.CookieDialog(auth, AppConfig())
    try:
        dialog.edit.setText("_ga=GA1.2.999")
        dialog._save()
        assert saved == []
        assert dialog.result() != QDialog.Accepted
    finally:
        dialog.deleteLater()


def test_paste_dialog_empty_save_keeps_keychain(qapp):
    saved = []

    def _no_whoami(cookie):
        raise AssertionError("空框保存不应调用 whoami")

    auth = SimpleNamespace(whoami=_no_whoami, set_cookie=lambda c: saved.append(c))
    dialog = mw.CookieDialog(auth, AppConfig())
    try:
        dialog._save()
        assert saved == []
        assert dialog.result() == QDialog.Accepted
    finally:
        dialog.deleteLater()


def test_paste_dialog_replace_lost_clears_config(qapp, monkeypatch):
    # 旧凭证已删、新值未写入时提示重新登录，清空 config，
    # 并 accept 让主窗口保存配置 / 刷新登录状态；输入框明文一并清空。
    warnings = []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
    config = AppConfig()
    config.pixiv_user_id = "old"
    config.pixiv_user_name = "旧用户"

    def _lost(cookie):
        raise CookieReplaceLostError(-25293)

    auth = SimpleNamespace(
        whoami=lambda cookie: (LoginStatus.OK, "42", "用户"),
        set_cookie=_lost,
    )
    dialog = mw.CookieDialog(auth, config)
    try:
        dialog.edit.setText("PHPSESSID=abc123")
        dialog._save()
        assert warnings
        assert "当前为未登录状态，请重新登录" in warnings[0][2]
        assert config.pixiv_user_id == "" and config.pixiv_user_name == ""
        assert dialog.edit.text() == ""
        assert dialog.result() == QDialog.Accepted
    finally:
        dialog.deleteLater()
