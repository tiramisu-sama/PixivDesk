"""手动合并 GUI 测试。

处理器桩测试用 SimpleNamespace + 解绑调用；对话框与真实 MainWindow 测试用
offscreen QApplication，所有 Qt 对象经 track fixture 创建并在 teardown 释放，
QMessageBox / QFileDialog 全部 monkeypatch，不弹真实窗口、不碰钥匙串。
"""

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QDialog,
    QFormLayout,
    QGroupBox,
    QPushButton,
)

from pixivdesk.core.auth import CookieReadResult, CookieReadStatus  # noqa: E402
from pixivdesk.core.config import AppConfig  # noqa: E402
from pixivdesk.core.filenames import write_marker  # noqa: E402
from pixivdesk.core.manual_merge import ManualMergeError  # noqa: E402
from pixivdesk.core.models import WorkMeta, WorkType  # noqa: E402
from pixivdesk.gui import main_window as mw  # noqa: E402
from pixivdesk.gui import manual_merge_dialog as mmd  # noqa: E402
from pixivdesk.gui.manual_merge_dialog import ManualMergeDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 兜底清理：不 quit、不删 app，同进程其他 GUI 模块共用此实例。
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


@pytest.fixture
def track(qapp):
    widgets = []

    def _track(w):
        widgets.append(w)
        return w

    yield _track
    for w in reversed(widgets):
        try:
            w.close()
            w.deleteLater()
        except RuntimeError:      # C++ 对象已被删除（如主窗口已删掉子对话框）
            pass
    widgets.clear()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


class _FakeMessageBox:
    Yes = 1
    No = 0

    def __init__(self):
        self.infos = []
        self.questions = []
        self.warnings = []
        self.answer = self.Yes

    def information(self, parent, title, text):
        self.infos.append((title, text))

    def question(self, parent, title, text, buttons=0, default=0):
        self.questions.append((title, text))
        return self.answer

    def warning(self, parent, title, text):
        self.warnings.append((title, text))


@pytest.fixture
def msgbox(monkeypatch):
    box = _FakeMessageBox()
    monkeypatch.setattr(mw, "QMessageBox", box)
    return box


@pytest.fixture
def dlgbox(monkeypatch):
    box = _FakeMessageBox()
    monkeypatch.setattr(mmd, "QMessageBox", box)
    return box


# ---- 目录与快照辅助 ----

def _u8(text):
    return text.encode("utf-8")


def _series(tmp_path):
    d = tmp_path / "作品"
    d.mkdir()
    write_marker(d, WorkMeta(WorkType.SERIES, "600001", "作品", "作者", 2))
    (d / "【001】a.txt").write_bytes(_u8("1 a\n\n当前"))
    (d / ".trash").mkdir()
    (d / ".trash" / "【001】a.txt").write_bytes(_u8("1 a\n\n历史"))
    (d / "【002】b.txt").write_bytes(b"\x80\x80\xff")  # 不可选
    (d / "【番外】作品.txt").write_bytes(_u8("番外"))
    (d / "【总集】作品.txt").write_bytes(_u8("# PixivDesk 导出\n旧总集"))
    return d


def _snapshot(directory):
    """递归读取目录下所有文件字节，用于断言合并前后无写入。"""
    result = {}
    for root, _dirs, files in os.walk(directory):
        for f in files:
            p = Path(root) / f
            result[str(p.relative_to(directory))] = p.read_bytes()
    return result


def _gb_series(tmp_path, top_enc, trash_enc):
    """G7 用：同一章顶层与 .trash 正文不同、编码不同。另含仅历史版本章。"""
    d = tmp_path / "作品"
    d.mkdir()
    write_marker(d, WorkMeta(WorkType.SERIES, "600001", "作品", "作者", 2))
    (d / "【001】a.txt").write_bytes("1 a\n\n顶层正文".encode(top_enc))
    (d / ".trash").mkdir()
    (d / ".trash" / "【001】a.txt").write_bytes("1 a\n\n历史正文".encode(trash_enc))
    # 仅历史版本章（UTF-8），组级标记「仅历史版本」应保留
    (d / ".trash" / "【002】b.txt").write_bytes(_u8("2 b\n\n仅历史"))
    return d


def _isolated_main_window(monkeypatch, tmp_path):
    """复制自 test_gui_account._main_window，不碰钥匙串、不写真实配置目录。"""
    report = SimpleNamespace(
        legacy_txt_source=False, corrupt_backup=None, error="", save_blocked=False
    )
    config = AppConfig(save_root=str(tmp_path / "root"))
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
    monkeypatch.setattr(mw, "save_config", lambda *a, **k: None)
    return mw.MainWindow(config, report)


def _scripted_dialog(monkeypatch, script):
    """只替换 exec()，构造/扫描/渲染/清理走真实代码。script(dialog) -> int。"""
    created = []

    class _Dlg(mmd.ManualMergeDialog):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)

        def exec(self):
            return script(self)

    monkeypatch.setattr(mw, "ManualMergeDialog", _Dlg)
    return created


def _choose_btn(dialog):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == "选择目录…")


def _action_buttons(dialog):
    return (dialog.merge_btn, dialog.up_btn, dialog.down_btn,
            dialog.all_btn, dialog.none_btn, dialog.reset_btn)


# ---- 基础 1：下载进行中只提示，不创建对话框 ----

def test_handler_busy_only_prompts(qapp, msgbox, monkeypatch):
    created = []

    class _FakeDialog:
        def __init__(self, start, parent=None, *, tech_log=None):
            created.append(start)
            self.result_info = None

        def exec(self):
            return 0

        def close(self):
            pass

        def deleteLater(self):
            pass

    monkeypatch.setattr(mw, "ManualMergeDialog", _FakeDialog)
    stub = SimpleNamespace(
        _current_worker=object(),
        save_dir_edit=SimpleNamespace(text=lambda: "/some/dir"),
        _default_save_root=lambda: "/default",
        _log_message=lambda *a: None,
        _append_tech_log=lambda *a: None,
    )
    mw.MainWindow._on_manual_merge(stub)
    assert any("下载进行中" in text for _, text in msgbox.infos)
    assert created == []


# ---- 基础 2：空闲时创建对话框，起始目录回落 ----

def test_handler_idle_creates_dialog(qapp, msgbox, monkeypatch):
    created = []

    class _FakeDialog:
        def __init__(self, start, parent=None, *, tech_log=None):
            created.append(start)
            self.result_info = None

        def exec(self):
            return 0

        def close(self):
            pass

        def deleteLater(self):
            pass

    monkeypatch.setattr(mw, "ManualMergeDialog", _FakeDialog)
    dir_text = ["/chosen/dir"]
    stub = SimpleNamespace(
        _current_worker=None,
        save_dir_edit=SimpleNamespace(text=lambda: dir_text[0]),
        _default_save_root=lambda: "/default",
        _log_message=lambda *a: None,
        _append_tech_log=lambda *a: None,
    )
    mw.MainWindow._on_manual_merge(stub)
    assert created == ["/chosen/dir"]

    dir_text[0] = ""
    mw.MainWindow._on_manual_merge(stub)
    assert created[-1] == "/default"


# ---- 基础 3：对话框载入 ----

def test_dialog_loads_rows_and_versions(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    dialog = track(ManualMergeDialog(str(d)))
    model = dialog._model
    assert dialog.table.rowCount() == len(model.rows) == 3
    assert dialog.table.item(0, 0).checkState() == Qt.Checked
    combo0 = dialog.table.cellWidget(0, 3)
    assert combo0.count() == 2
    assert combo0.itemText(0).startswith("当前")
    assert combo0.itemText(1).startswith("历史")
    assert dialog.table.item(1, 0).checkState() == Qt.Unchecked
    assert not (dialog.table.item(1, 0).flags() & Qt.ItemIsEnabled)
    assert dialog.table.item(2, 0).checkState() == Qt.Unchecked


def test_dialog_version_column_fits_combo(qapp, track, dlgbox, tmp_path):
    # T-M1：与主窗口进度列同根因——空表先 show、_render 后填行时
    # ResizeToContents 塌缩到表头文字宽，setCellWidget 不触发重算。真实路径：
    # 初始扫描失败 → 空表显示 → 用户「选择目录…」→ _load 在 show 之后填行。
    d = _series(tmp_path)
    dialog = track(ManualMergeDialog(str(tmp_path / "不存在")))
    dialog.setAttribute(Qt.WA_DontShowOnScreen)
    dialog.show()
    qapp.processEvents()
    assert dialog.table.rowCount() == 0
    dialog._load(str(d))
    qapp.processEvents()
    assert dialog.table.rowCount() > 0
    for i in range(dialog.table.rowCount()):
        combo = dialog.table.cellWidget(i, 3)
        assert dialog.table.columnWidth(3) >= combo.sizeHint().width(), (
            f"版本列 {dialog.table.columnWidth(3)}px < 下拉框 sizeHint {combo.sizeHint().width()}px"
        )


# ---- 基础 4：上移下移与全选 ----

def test_dialog_move_and_select_all(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    dialog = track(ManualMergeDialog(str(d)))
    dialog.table.selectRow(0)
    dialog.down_btn.click()
    assert dialog._model.rows[0].group.key == ("ch", 2)
    row0 = dialog._model.rows[0]
    assert dialog.table.item(0, 1).text() == row0.group.versions[row0.version_index].number
    dialog.up_btn.click()
    assert dialog._model.rows[0].group.key == ("ch", 1)
    dialog.all_btn.click()
    for i, row in enumerate(dialog._model.rows):
        version = row.group.versions[row.version_index]
        if version.selectable:
            assert row.checked
        else:
            assert not row.checked
    dialog.none_btn.click()
    assert dialog._model.selected() == []


# ---- 基础 5：合并确认 ----

def test_dialog_merge_yes_writes(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    target = d / "【总集】作品.txt"
    old = target.read_bytes()
    dialog = track(ManualMergeDialog(str(d)))
    dlgbox.answer = dlgbox.Yes
    dialog._on_merge()
    assert dlgbox.questions
    assert dialog.result_info is not None
    assert dialog.result() == QDialog.Accepted
    assert target.read_bytes() != old
    assert (d / ".trash" / "【总集】作品.txt").read_bytes() == old


def test_dialog_merge_no_keeps_files(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    target = d / "【总集】作品.txt"
    old = target.read_bytes()
    dialog = track(ManualMergeDialog(str(d)))
    dlgbox.answer = dlgbox.No
    dialog._on_merge()
    assert dialog.result_info is None
    assert target.read_bytes() == old
    assert not (d / ".trash" / "【总集】作品.txt").exists()


# ---- 基础 6：合并失败弹 warning，不禁按钮，允许重试 ----

def test_dialog_merge_failure_warns(qapp, track, dlgbox, tmp_path, monkeypatch):
    d = _series(tmp_path)
    target = d / "【总集】作品.txt"
    old = target.read_bytes()

    def _boom(*a, **k):
        raise ManualMergeError("发布失败注入")

    monkeypatch.setattr(mmd, "run_manual_merge", _boom)
    dialog = track(ManualMergeDialog(str(d)))
    dlgbox.answer = dlgbox.Yes
    dialog._on_merge()
    assert any("发布失败注入" in text for _, text in dlgbox.warnings)
    assert dialog.result_info is None
    assert dialog.result() != QDialog.Accepted
    assert target.read_bytes() == old
    # 合并失败后不禁用按钮，允许重试
    assert dialog.merge_btn.isEnabled()


# ---- G1：切换到不可读目录后清空状态、禁止合并 ----

def test_switch_to_unreadable_dir_disables_merge(qapp, track, dlgbox, monkeypatch, tmp_path):
    a = _series(tmp_path)
    b = tmp_path / "不可读"
    b.mkdir()
    (b / ".trash").mkdir()
    snap_a, snap_b = _snapshot(a), _snapshot(b)

    logs = []
    dialog = track(ManualMergeDialog(str(a), tech_log=logs.append))
    assert dialog._scan is not None

    real_scan = mmd.scan_library

    def _scan_wrapper(directory):
        if str(directory) == str(b):
            raise PermissionError("注入：目录不可读")
        return real_scan(directory)

    monkeypatch.setattr(mmd, "scan_library", _scan_wrapper)
    monkeypatch.setattr(mmd.QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(b))
    _choose_btn(dialog).click()

    assert dialog._scan is None
    assert dialog._model is None
    assert dialog.table.rowCount() == 0
    assert all(not btn.isEnabled() for btn in _action_buttons(dialog))
    assert "无法载入目录" in dialog.info_label.text()
    assert any("扫描失败" in t for t in logs)

    dialog._on_merge()
    assert _snapshot(a) == snap_a
    assert _snapshot(b) == snap_b


# ---- G2：真实 chmod 0 的 .trash 触发 PermissionError 路径 ----

@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="需要 POSIX 非 root 才能用 chmod 制造不可读")
def test_switch_to_dir_with_unreadable_trash_real_chmod(qapp, track, dlgbox, monkeypatch, tmp_path):
    a = _series(tmp_path)
    b = tmp_path / "真实不可读"
    b.mkdir()
    write_marker(b, WorkMeta(WorkType.SERIES, "1", "真实不可读", "作者", 1))
    (b / "【001】x.txt").write_bytes(_u8("1 x\n\n正文"))
    trash = b / ".trash"
    trash.mkdir()
    (trash / "【001】x.txt").write_bytes(_u8("1 x\n\n旧"))
    snap_a, snap_b = _snapshot(a), _snapshot(b)

    logs = []
    dialog = track(ManualMergeDialog(str(a), tech_log=logs.append))
    monkeypatch.setattr(mmd.QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(b))
    trash.chmod(0o000)
    try:
        _choose_btn(dialog).click()
        assert dialog._scan is None
        assert dialog._model is None
        assert dialog.table.rowCount() == 0
        assert all(not btn.isEnabled() for btn in _action_buttons(dialog))
        assert any("扫描失败" in t for t in logs)
        dialog._on_merge()
    finally:
        trash.chmod(0o700)
    # 恢复权限后再快照，否则 os.walk 读不到 .trash
    assert _snapshot(a) == snap_a
    assert _snapshot(b) == snap_b


# ---- G3：起始目录不可读，构造与主窗口入口均不抛异常 ----

def test_open_with_unreadable_start_dir_no_exception(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    b = tmp_path / "坏起始"
    b.mkdir()

    def _scan_fail(directory):
        raise PermissionError("注入：起始目录不可读")

    monkeypatch.setattr(mmd, "scan_library", _scan_fail)
    logs = []
    dialog = track(ManualMergeDialog(str(b), tech_log=logs.append))
    assert dialog._scan is None
    assert all(not btn.isEnabled() for btn in _action_buttons(dialog))
    assert any("扫描失败" in t for t in logs)

    # 真实主窗口入口同样不抛异常
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    win.save_dir_edit.setText(str(b))
    _scripted_dialog(monkeypatch, lambda dlg: 0)
    win._on_manual_merge()      # 不应抛出


# ---- G4：失败后重新选择成功目录，按钮恢复 ----

def test_reload_success_reenables_actions(qapp, track, dlgbox, monkeypatch, tmp_path):
    a = _series(tmp_path)
    b = tmp_path / "坏目录"
    b.mkdir()
    real_scan = mmd.scan_library

    def _scan_wrapper(directory):
        if str(directory) == str(b):
            raise PermissionError("注入")
        return real_scan(directory)

    monkeypatch.setattr(mmd, "scan_library", _scan_wrapper)
    dialog = track(ManualMergeDialog(str(b)))
    assert all(not btn.isEnabled() for btn in _action_buttons(dialog))

    monkeypatch.setattr(mmd.QFileDialog, "getExistingDirectory",
                        lambda *args, **kw: str(a))
    _choose_btn(dialog).click()
    assert dialog._scan is not None
    assert all(btn.isEnabled() for btn in _action_buttons(dialog))
    assert dialog.table.rowCount() == len(dialog._model.rows) == 3


# ---- G5：主窗口三次打开对话框后均释放 ----

def test_main_window_releases_dialogs(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    d = _series(tmp_path)
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    win.save_dir_edit.setText(str(d))

    def cancel(dialog):
        return 0

    def merge_ok(dialog):
        dlgbox.answer = dlgbox.Yes
        dialog._on_merge()
        return QDialog.Accepted

    def merge_fail(dialog):
        def _boom(*a, **k):
            raise ManualMergeError("注入失败")
        monkeypatch.setattr(mmd, "run_manual_merge", _boom)
        dlgbox.answer = dlgbox.Yes
        dialog._on_merge()
        return 0

    scripts = [cancel, merge_ok, merge_fail]
    idx = [0]

    def script(dialog):
        i = idx[0]
        idx[0] += 1
        return scripts[i](dialog)

    created = _scripted_dialog(monkeypatch, script)
    for _ in range(3):
        win._on_manual_merge()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        assert win.findChildren(mmd.ManualMergeDialog) == []
    assert len(created) == 3


# ---- G6：文本列禁止编辑，勾选与版本切换仍正常 ----

def test_table_text_not_editable(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    dialog = track(ManualMergeDialog(str(d)))
    assert dialog.table.editTriggers() == QAbstractItemView.NoEditTriggers
    for i in range(dialog.table.rowCount()):
        for col in (1, 2, 4):
            assert not (dialog.table.item(i, col).flags() & Qt.ItemIsEditable)
    # 勾选仍可用
    dialog.table.item(0, 0).setCheckState(Qt.Unchecked)
    assert dialog._model.rows[0].checked is False
    # 版本下拉仍可用
    combo = dialog.table.cellWidget(0, 3)
    combo.setCurrentIndex(1)
    assert dialog._model.rows[0].version_index == 1


# ---- G7：GB18030 提示跟随当前选中版本（两方向） ----

@pytest.mark.parametrize("top_enc,trash_enc,initial_has", [
    ("utf-8", "gb18030", False),
    ("gb18030", "utf-8", True),
])
def test_gb18030_note_follows_selected_version(qapp, track, dlgbox, tmp_path,
                                               top_enc, trash_enc, initial_has):
    d = _gb_series(tmp_path, top_enc, trash_enc)
    dialog = track(ManualMergeDialog(str(d)))
    desc = dialog.table.item(0, 4).text()
    assert ("GB18030" in desc) == initial_has

    # 切到历史版本
    dialog.table.cellWidget(0, 3).setCurrentIndex(1)
    desc = dialog.table.item(0, 4).text()
    assert ("GB18030" in desc) == (not initial_has)

    # 切回当前版本
    dialog.table.cellWidget(0, 3).setCurrentIndex(0)
    desc = dialog.table.item(0, 4).text()
    assert ("GB18030" in desc) == initial_has

    # 仅历史版本章的组级标记不受影响
    desc2 = dialog.table.item(1, 4).text()
    assert "仅历史版本" in desc2
    assert "GB18030" not in desc2


# ---- G8：恢复默认顺序 / 切换版本后保持选中章 ----

def test_reset_order_keeps_selected_chapter(qapp, track, dlgbox, tmp_path):
    d = _series(tmp_path)
    dialog = track(ManualMergeDialog(str(d)))
    # 选中第 2 章（row 1），上移到 row 0
    dialog.table.selectRow(1)
    dialog.up_btn.click()
    assert dialog.table.currentRow() == 0
    assert dialog._current_key() == ("ch", 2)
    # 恢复默认顺序：ch2 回到 row 1，选中跟随
    dialog.reset_btn.click()
    assert dialog._current_key() == ("ch", 2)
    assert dialog.table.currentRow() == 1

    # 切换版本后选中行不变
    dialog.table.selectRow(0)
    dialog.table.cellWidget(0, 3).setCurrentIndex(1)
    assert dialog.table.currentRow() == 0
    assert dialog._current_key() == ("ch", 1)


# ---- G9：合并失败写技术日志，用户日志无「已生成」 ----

def test_merge_failure_writes_tech_log(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    d = _series(tmp_path)
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    win.save_dir_edit.setText(str(d))

    def _boom(*a, **k):
        raise ManualMergeError("注入合并失败")

    monkeypatch.setattr(mmd, "run_manual_merge", _boom)

    def script(dialog):
        dlgbox.answer = dlgbox.Yes
        dialog._on_merge()
        return 0

    _scripted_dialog(monkeypatch, script)
    win._on_manual_merge()
    assert any("[手动合并] 合并失败" in t for t in win._tech_log)
    assert "已生成" not in win.log_view.toPlainText()


# ---- G10：首次生成措辞 ----

def test_log_and_confirm_wording_first_create(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    d = _series(tmp_path)
    (d / "【总集】作品.txt").unlink()
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    win.save_dir_edit.setText(str(d))

    def script(dialog):
        dlgbox.answer = dlgbox.Yes
        dialog._on_merge()
        return QDialog.Accepted

    _scripted_dialog(monkeypatch, script)
    win._on_manual_merge()
    assert dlgbox.questions
    text = dlgbox.questions[-1][1]
    assert "新建" in text
    assert ".trash" not in text
    log = win.log_view.toPlainText()
    assert "[手动合并] 已生成" in log
    assert "旧总集" not in log


# ---- G11：替换旧总集措辞与 .trash 副本 ----

def test_log_and_confirm_wording_with_old_collection(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    d = _series(tmp_path)
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    win.save_dir_edit.setText(str(d))

    def script(dialog):
        dlgbox.answer = dlgbox.Yes
        dialog._on_merge()
        return QDialog.Accepted

    _scripted_dialog(monkeypatch, script)
    win._on_manual_merge()
    text = dlgbox.questions[-1][1]
    assert "复制到 .trash" in text
    log = win.log_view.toPlainText()
    assert "已复制到 " in log
    trashed = d / ".trash" / "【总集】作品.txt"
    assert str(trashed) in log
    assert trashed.exists()


# ---- G12：目标总集名保留原始大小写 ----

def test_target_name_uses_collection_name(qapp, track, dlgbox, tmp_path):
    d = tmp_path / "旧名"
    d.mkdir()
    (d / "【总集】旧名.TXT").write_bytes(_u8("# PixivDesk 导出\n旧总集"))
    (d / "【001】a.txt").write_bytes(_u8("1 a\n\n正文"))
    dialog = track(ManualMergeDialog(str(d)))
    assert "【总集】旧名.TXT" in dialog.info_label.text()
    dlgbox.answer = dlgbox.No
    dialog._on_merge()
    assert dlgbox.questions
    assert "【总集】旧名.TXT" in dlgbox.questions[-1][1]


# ---- G13：真实主窗口入口按钮（取代基础第 7 条） ----

def test_entry_button_real_main_window(qapp, track, msgbox, dlgbox, monkeypatch, tmp_path):
    win = track(_isolated_main_window(monkeypatch, tmp_path))
    monkeypatch.setattr(win, "_default_save_root", lambda: str(tmp_path / "default"))
    manual_btn = next(b for b in win.findChildren(QPushButton) if b.text() == "手动合并…")

    # 补充断言：按钮与 save_dir_edit 处于同一设置行
    settings = next(g for g in win.findChildren(QGroupBox) if g.title() == "设置")
    form = settings.layout()
    same_row = False
    for row in range(form.rowCount()):
        field = form.itemAt(row, QFormLayout.FieldRole)
        if field and field.layout():
            lay = field.layout()
            widgets = [lay.itemAt(i).widget() for i in range(lay.count())]
            if win.save_dir_edit in widgets and manual_btn in widgets:
                same_row = True
    assert same_row

    created = _scripted_dialog(monkeypatch, lambda dlg: 0)

    # (a) 下载进行中：只提示，不创建对话框
    win._current_worker = object()
    try:
        manual_btn.click()
        assert any("下载进行中" in t for _, t in msgbox.infos)
        assert created == []
    finally:
        win._current_worker = None

    # (b) 空闲：起始目录 = save_dir_edit.text()
    manual_btn.click()
    assert len(created) == 1
    assert created[0].dir_edit.text() == win.save_dir_edit.text()

    # (c) 清空保存目录：起始目录 = _default_save_root()
    win.save_dir_edit.setText("")
    manual_btn.click()
    assert len(created) == 2
    assert created[1].dir_edit.text() == str(tmp_path / "default")
