"""GUI 进度列显示测试（offscreen + cocoa）。

真实 MainWindow + 真实建行（_on_download），验证进度列改用「紧凑进度条 + 可见
QLabel」后：阶段文案由标签承载（macOS 原生条不画 format 文字）、· 分隔符与
tooltip、total<=0 退化、所有文案永不截断、完成/失败/重试/取消清理，以及经
worker 信号的端到端序列与像素级可见性。所有 Qt 对象经 track fixture 释放，防
macOS 退出 139。
"""

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QFontDatabase  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pixivdesk.core.auth import CookieReadResult, CookieReadStatus  # noqa: E402
from pixivdesk.core.cli_log import _TEXTS  # noqa: E402
from pixivdesk.core.config import AppConfig  # noqa: E402
from pixivdesk.core.models import (  # noqa: E402
    DownloadEvent,
    DownloadProgress,
    DownloadResult,
    TaskStatus,
    WorkRef,
    WorkType,
)
from pixivdesk.gui import main_window as mw  # noqa: E402
from pixivdesk.gui.worker import DownloadWorker  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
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
        except RuntimeError:
            pass
    widgets.clear()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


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


def _window_with_row(monkeypatch, ref=None):
    """真实建行：stub save_config/_process_next，_on_download 后手动置当前行。"""
    win = _main_window(monkeypatch)
    monkeypatch.setattr(mw, "save_config", lambda *a, **k: None)
    if ref is None:
        ref = WorkRef(WorkType.SERIES, "600001")
    win._engine = SimpleNamespace(parse=lambda text, forced: ref)
    win._process_next = lambda: None
    win.url_edit.setText("https://www.pixiv.net/novel/series/600001")
    win._on_download()
    win._current_row = 0
    return win


def _shown_window(monkeypatch):
    """真实启动顺序：先 show 空表（app.py 先显示窗口），之后才加行。"""
    win = _main_window(monkeypatch)
    monkeypatch.setattr(mw, "save_config", lambda *a, **k: None)
    win._engine = SimpleNamespace(parse=lambda text, forced: WorkRef(WorkType.SERIES, "600001"))
    win._process_next = lambda: None
    win.setAttribute(Qt.WA_DontShowOnScreen)
    win.show()
    QApplication.processEvents()
    return win


def _add_first_row(win):
    win.url_edit.setText("https://www.pixiv.net/novel/series/600001")
    win._on_download()
    win._current_row = 0


def _cell(win):
    cell = win.table.cellWidget(0, 2)
    assert isinstance(cell, mw._ProgressCell)
    return cell


def test_on_progress_series_overview(qapp, track, monkeypatch):
    # T-G1：· 分隔符 + 可见标签 + tooltip 一致，进度条不承载文字。
    win = track(_window_with_row(monkeypatch))
    win._on_progress(0, 31, "获取系列总览…")
    cell = _cell(win)
    assert cell.text() == "0/31 · 获取系列总览…"
    assert cell.label.text() == cell.text()
    assert cell.toolTip() == cell.text()
    assert cell.bar.maximum() == 31
    assert cell.bar.value() == 0
    assert cell.bar.isTextVisible() is False


def test_on_progress_retry(qapp, track, monkeypatch):
    # T-G2。
    win = track(_window_with_row(monkeypatch))
    win._on_progress(0, 31, "请求超时，重试 2/3…")
    cell = _cell(win)
    assert cell.text() == "0/31 · 请求超时，重试 2/3…"
    assert cell.label.text() == cell.text()
    assert cell.toolTip() == cell.text()
    assert cell.bar.maximum() == 31
    assert cell.bar.value() == 0
    assert cell.bar.isTextVisible() is False


def test_on_progress_total_zero(qapp, track, monkeypatch):
    # T-G3：total<=0 busy（maximum==0），标签显示 stage；stage 为空显示「解析中…」。
    win = track(_window_with_row(monkeypatch))
    cell = _cell(win)
    win._on_progress(0, 0, "解析系列目录")
    assert cell.bar.maximum() == 0
    assert cell.label.text() == "解析系列目录"
    win._on_progress(0, 0, "")
    assert cell.bar.maximum() == 0
    assert cell.label.text() == "解析中…"


def test_all_texts_fit_label_and_link_column_wider(qapp, track, monkeypatch):
    # T-G4：所有可能文案拼「000/000 · 」前缀都不被截断；链接列不比进度列窄。
    # 真实顺序：先 show 空表、后加行。
    win = track(_shown_window(monkeypatch))
    _add_first_row(win)
    qapp.processEvents()
    cell = _cell(win)
    fm = cell.label.fontMetrics()
    samples = [v.format(k=9, n=9) for v in _TEXTS.values()]
    samples += ["下载章节", "下载正文", "解析系列目录", "启动", "等待", "解析中…"]
    for s in samples:
        full = f"000/000 · {s}"
        assert fm.elidedText(full, Qt.ElideRight, cell._label_width) == full
    assert win.table.columnWidth(0) >= win.table.columnWidth(2), (
        f"{qapp.platformName()}/{qapp.style().name()}: 链接列 {win.table.columnWidth(0)}px "
        f"< 进度列 {win.table.columnWidth(2)}px"
    )
    # 默认窗宽下，常见链接都能完整显示，并留出单元格内边距余量。
    fm = win.table.fontMetrics()
    link_w = win.table.columnWidth(0)
    for url in (
        "https://www.pixiv.net/novel/series/600001",
        "https://www.pixiv.net/novel/series/12345678",
        "https://www.pixiv.net/novel/show.php?id=12345678",
    ):
        need = fm.horizontalAdvance(url) + 16
        assert need <= link_w, (
            f"{qapp.platformName()}/{qapp.style().name()}: 链接列 {link_w}px "
            f"< {url} 所需 {need}px（进度列 {win.table.columnWidth(2)}px）"
        )


def test_finished_success_label_and_tooltip(qapp, track, monkeypatch):
    # T-G5：成功后标签/tooltip 均为 31/31，不残留重试文案。
    win = track(_window_with_row(monkeypatch))
    win._on_progress(0, 31, "请求超时，重试 2/3…")
    cell = _cell(win)
    assert cell.text() != ""
    win._on_finished(DownloadResult(status=TaskStatus.SUCCESS, chapter_count=31, expected_count=31))
    assert cell.label.text() == "31/31"
    assert cell.toolTip() == "31/31"
    assert cell.text() == "31/31"


def test_failed_clears_label_and_tooltip(qapp, track, monkeypatch):
    # T-G5：失败后标签/tooltip 清空、bar idle（maximum==1），不残留重试文案。
    win = track(_window_with_row(monkeypatch))
    win._on_progress(0, 31, "连接出错，重试 2/3…")
    win._on_failed("网络错误")
    cell = _cell(win)
    assert cell.label.text() == ""
    assert cell.toolTip() == ""
    assert cell.text() == ""
    assert cell.bar.maximum() == 1


def test_retry_requeue_shows_waiting_busy(qapp, track, monkeypatch):
    # T-G5：重试重排后标签「等待」、busy（maximum==0），不残留重试文案。
    win = track(_window_with_row(monkeypatch))
    win._current_ref = WorkRef(WorkType.SERIES, "600001")
    win._on_progress(0, 31, "请求超时，重试 2/3…")
    win._on_failed("网络错误")
    cell = _cell(win)
    assert cell.text() == ""
    win.table.selectRow(0)
    win._retry_selected_task()
    assert cell.label.text() == "等待"
    assert cell.text() == "等待"
    assert cell.bar.maximum() == 0


def test_worker_signal_updates_cell(qapp, track, monkeypatch, tmp_path):
    # T-G6：假 engine 经 on_event 发三个 progress 事件，worker 信号端到端
    # 驱动单元格文案与可见标签按序变化。
    ref = WorkRef(WorkType.SERIES, "600001")
    win = track(_window_with_row(monkeypatch, ref))
    cell = _cell(win)
    events = [
        DownloadEvent(progress=DownloadProgress(0, 31, "获取系列总览…")),
        DownloadEvent(progress=DownloadProgress(0, 31, "请求超时，重试 2/3…")),
        DownloadEvent(progress=DownloadProgress(5, 31, "下载章节")),
    ]

    class _FakeEngine:
        def download(self, work_ref, save_root, *, cancel_event, on_event):
            for e in events:
                on_event(e)
            return DownloadResult(status=TaskStatus.SUCCESS)

    worker = DownloadWorker(_FakeEngine(), ref, str(tmp_path))
    seen = []
    worker.progress.connect(win._on_progress)
    worker.progress.connect(lambda c, t, s: seen.append((cell.text(), cell.label.text())))
    worker.start()
    try:
        assert worker.wait(5000)
        qapp.processEvents()
        assert seen == [
            ("0/31 · 获取系列总览…", "0/31 · 获取系列总览…"),
            ("0/31 · 请求超时，重试 2/3…", "0/31 · 请求超时，重试 2/3…"),
            ("5/31 · 下载章节", "5/31 · 下载章节"),
        ]
    finally:
        worker.deleteLater()
        qapp.processEvents()


def test_on_cancel_clears_queued_row(qapp, track, monkeypatch):
    # T-G7：_on_cancel 清空排队行进度（标签空、idle），与失败/取消后显示一致。
    win = track(_main_window(monkeypatch))
    monkeypatch.setattr(mw, "save_config", lambda *a, **k: None)
    win._process_next = lambda: None
    ref_a = WorkRef(WorkType.SERIES, "600001")
    ref_b = WorkRef(WorkType.SERIES, "80000002")
    win._engine = SimpleNamespace(parse=lambda text, forced: ref_a)
    win.url_edit.setText("https://www.pixiv.net/novel/series/600001")
    win._on_download()
    win._engine = SimpleNamespace(parse=lambda text, forced: ref_b)
    win.url_edit.setText("https://www.pixiv.net/novel/series/80000002")
    win._on_download()
    # 行 0 作为当前任务（移出队列），行 1 仍在队列中。
    win._queue.pop(0)
    win._current_row = 0
    win._on_progress(0, 31, "获取系列总览…")
    cell1 = win.table.cellWidget(1, 2)
    assert isinstance(cell1, mw._ProgressCell)
    assert cell1.text() == "等待"
    win._on_cancel()
    assert win.table.item(1, 3).text() == "已取消"
    assert cell1.label.text() == ""
    assert cell1.text() == ""
    assert cell1.bar.maximum() == 1


def test_progress_cell_pixel_visible_text_change(qapp, track, monkeypatch):
    # T-G8：像素级可见性——切阶段文案时单元格/标签截图不同、进度条截图相同。
    # offscreen 与 cocoa 共用；cocoa 额外断言原生 macos 样式。
    # 真实顺序：先 show 空表、后加行。
    if not QFontDatabase.families():
        pytest.skip("no fonts available (headless CI)")
    win = track(_shown_window(monkeypatch))
    _add_first_row(win)
    qapp.processEvents()
    cell = _cell(win)

    win._on_progress(0, 31, "获取系列总览…")
    qapp.processEvents()
    cell_img1 = cell.grab().toImage()
    bar_img1 = cell.bar.grab().toImage()
    label_img1 = cell.label.grab().toImage()

    win._on_progress(0, 31, "请求超时，重试 2/3…")
    qapp.processEvents()
    cell_img2 = cell.grab().toImage()
    bar_img2 = cell.bar.grab().toImage()
    label_img2 = cell.label.grab().toImage()

    assert cell_img1 != cell_img2  # 可见文字确实变化（P1 回归判据）
    assert label_img1 != label_img2  # 文字只由标签承载
    assert bar_img1 == bar_img2  # 进度条内不承载文字

    # total=0 busy 切两条阶段文案，标签截图同样不同（直接抓 label 避免 busy 动画干扰）。
    win._on_progress(0, 0, "获取系列目录…")
    qapp.processEvents()
    busy_label1 = cell.label.grab().toImage()
    win._on_progress(0, 0, "解析系列目录")
    qapp.processEvents()
    busy_label2 = cell.label.grab().toImage()
    assert busy_label1 != busy_label2

    if qapp.platformName() == "cocoa":
        assert qapp.style().name().lower() == "macos"


def test_progress_column_fits_cell_real_order(qapp, track, monkeypatch):
    # T-G9：真实顺序——先 show 空表、后 _on_download 加行。
    # bece0e4 上 ResizeToContents 空表塌缩到表头文字宽（offscreen 28px / cocoa 31px），
    # setCellWidget 不触发重算，进度列必须拖动窗口才恢复；本用例修复前失败。
    win = track(_shown_window(monkeypatch))
    _add_first_row(win)
    qapp.processEvents()
    cell = _cell(win)
    assert win.table.columnWidth(2) >= cell.sizeHint().width(), (
        f"{qapp.platformName()}/{qapp.style().name()}: 进度列 {win.table.columnWidth(2)}px "
        f"< 单元格 sizeHint {cell.sizeHint().width()}px"
    )
    assert cell.label.width() == cell._label_width
    assert cell.label.isVisible()


def test_progress_column_reserved_before_first_task(qapp, track, monkeypatch):
    # T-G10：空表 show 后即预留完整进度列宽（含网格线余量），
    # 加行后单元格不被挤压（cell.width() >= sizeHint）。
    win = track(_shown_window(monkeypatch))
    assert win.table.columnWidth(2) >= mw._ProgressCell.preferred_width(), (
        f"{qapp.platformName()}/{qapp.style().name()}: 空表进度列 {win.table.columnWidth(2)}px "
        f"< 预留宽 {mw._ProgressCell.preferred_width()}px"
    )
    _add_first_row(win)
    qapp.processEvents()
    cell = _cell(win)
    assert cell.width() >= cell.sizeHint().width()
