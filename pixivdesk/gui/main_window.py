"""PixivDesk 主窗口。

保持简洁、接近原生 macOS：单一窗口，URL 输入 + 任务列表 + 分级日志。
用户可读日志只显示必要信息；详细技术日志通过独立对话框查看。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.adapter import DownloaderAdapter
from ..core.auth import (
    AuthService,
    CookieReadStatus,
    CookieReplaceLostError,
    filter_cookie,
)
from ..core.config import (
    AppConfig,
    ConfigLoadReport,
    detect_third_party,
    save_config,
    validate_third_party,
)
from ..core.cookie_file import settle_residual
from ..core.engine import DownloadEngine
from ..core.filenames import purge_trash, scan_trash
from ..core.login_helper import find_login_helper
from ..core.models import DownloadResult, LoginStatus, TaskStatus, WorkRef, WorkType
from .login_worker import LoginOutcome, LoginOutcomeKind, LoginWorker
from .manual_merge_dialog import ManualMergeDialog
from .worker import DownloadWorker

_TYPE_LABELS = {WorkType.NOVEL: "单篇", WorkType.SERIES: "系列"}


def _manual_merge_log(result) -> str:
    """手动合并的用户日志文案：旧总集是复制进 .trash，不是移入。"""
    if result.trashed is None:
        return f"[手动合并] 已生成 {result.path}"
    return f"[手动合并] 已生成 {result.path}，旧总集已复制到 {result.trashed}"


_BAR_WIDTH = 48
# 标签宽度按这几条最长的可能文案计算（「000/000 · 」为最宽计数前缀）
_WIDEST_SAMPLES = (
    "000/000 · 请求超时，重试 9/9…",
    "000/000 · 请求出错，重试已用尽",
    "000/000 · 获取系列目录…",
)


def _progress_label_width(fm) -> int:
    """标签固定宽度：最宽样例文案的 advance + 8px 余量。"""
    return max(fm.horizontalAdvance(s) for s in _WIDEST_SAMPLES) + 8


class _ProgressCell(QWidget):
    """进度列控件：紧凑进度条 + 可见文字标签。

    macOS 原生 QProgressBar（QMacStyle）不绘制 format() 文字，阶段文案必须由
    QLabel 承载。进度条 setTextVisible(False)，各平台都只由标签显示文字。
    """

    def __init__(self) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(6)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(_BAR_WIDTH)
        self.label = QLabel()
        self._label_width = _progress_label_width(self.label.fontMetrics())
        self.label.setFixedWidth(self._label_width)
        layout.addWidget(self.bar)
        layout.addWidget(self.label)
        self._text = ""

    @classmethod
    def preferred_width(cls) -> int:
        """进度列完整首选宽度：与单元格 sizeHint 同源，必然一致。

        构造临时单元格取 sizeHint 后释放；列宽与每个单元格宽度由同一套代码算出。
        """
        cell = cls()
        width = cell.sizeHint().width()
        cell.deleteLater()
        return width

    def text(self) -> str:  # 完整文案（测试与 tooltip 用）
        return self._text

    def set_busy(self, text: str) -> None:
        self.bar.setRange(0, 0)
        self._set_text(text)

    def set_progress(self, value: int, maximum: int, text: str) -> None:
        self.bar.setRange(0, maximum)
        self.bar.setValue(value)
        self._set_text(text)

    def set_idle(self, text: str = "") -> None:
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self._set_text(text)

    def _set_text(self, text: str) -> None:
        self._text = text
        self.bar.setFormat(text)  # 保留属性（文字不可见），兼容辅助功能 / 调试
        shown = self.label.fontMetrics().elidedText(text, Qt.ElideRight, self._label_width)
        self.label.setText(shown)
        self.setToolTip(text)  # 子控件无 tooltip 时，ToolTip 事件会冒泡到本控件


class MainWindow(QMainWindow):
    def __init__(self, config: AppConfig, report: ConfigLoadReport):
        super().__init__()
        self.setWindowTitle("PixivDesk")
        self.resize(880, 560)

        # 配置由入口 app.main() 单次加载后传入，窗口不再二次加载。
        self._config, self._config_report = config, report
        # 启动提示由 app.py 在窗口显示后统一弹出，避免构造期模态阻塞。
        self._startup_notices: list[str] = []
        if self._config_report.legacy_txt_source:
            self._startup_notices.append(
                "检测到旧版「第三方 txt」Cookie 来源配置。PixivDesk 现在只使用钥匙串登录，"
                "请重新「登录 Pixiv」。原有 txt 文件不会被修改。"
            )
        if self._config_report.corrupt_backup is not None:
            self._startup_notices.append(
                f"配置文件损坏，已备份为 {self._config_report.corrupt_backup}，本次使用默认配置。"
            )
        elif self._config_report.error:
            self._startup_notices.append(
                f"配置文件读取失败（{self._config_report.error}），本次使用默认配置，且不会覆盖原文件。"
            )
        self._auth = AuthService()
        self._adapter = DownloaderAdapter(
            self._config.third_party_python,
            self._config.third_party_cli,
            catalog_replay=self._config.catalog_replay,
            skip_series_cover=self._config.skip_series_cover,
        )
        self._engine = DownloadEngine(self._auth, self._adapter)

        # 队列元素： (行号, 作品, 入队时的保存目录快照)。保存目录在入队时固定，
        # 避免后续修改保存目录影响到先前已排队的任务。
        self._queue: list[tuple[int, WorkRef, str]] = []
        self._current_worker: DownloadWorker | None = None
        self._current_row: int | None = None
        self._current_ref: WorkRef | None = None
        self._active_keys: set[tuple[WorkType, str]] = set()
        # 行号 → (作品, 保存目录快照)，用于失败/取消后一键重试。
        self._row_tasks: dict[int, tuple[WorkRef, str]] = {}
        self._closing: bool = False
        self._tech_log: list[str] = []
        # 登录窗口流程：worker 与等待框只由主线程管理。
        self._login_worker: LoginWorker | None = None
        self._login_wait: LoginWaitDialog | None = None
        # 取消意图（仅主线程读写）：worker 可能已 emit SUCCESS 后结束，
        # 此时 cancel() 是空操作，排队的 SUCCESS 仍会送达，需据此丢弃。
        self._login_cancel_requested = False

        self._build_ui()
        self._refresh_cookie_status()
        self._refresh_third_party_status()

    # ---- UI 构建 ----

    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)

        root.addWidget(self._build_download_group())
        root.addWidget(self._build_settings_group())
        root.addWidget(self._build_task_group())
        root.addWidget(self._build_log_group())

        self.setCentralWidget(central)

    def _build_download_group(self) -> QGroupBox:
        group = QGroupBox("下载")
        layout = QHBoxLayout(group)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "粘贴小说链接或 ID，如 https://www.pixiv.net/novel/show.php?id=…"
        )
        self.url_edit.returnPressed.connect(self._on_download)

        self.download_btn = QPushButton("下载")
        self.download_btn.setDefault(True)
        self.download_btn.clicked.connect(self._on_download)

        layout.addWidget(self.url_edit, 1)
        layout.addWidget(self.download_btn)
        return group

    def _build_settings_group(self) -> QGroupBox:
        group = QGroupBox("设置")
        form = QFormLayout(group)

        save_row = QHBoxLayout()
        self.save_dir_edit = QLineEdit(self._config.save_root or self._default_save_root())
        self.save_dir_edit.setPlaceholderText("选择保存目录")
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._on_browse_save_dir)
        manual_btn = QPushButton("手动合并…")
        manual_btn.clicked.connect(self._on_manual_merge)
        save_row.addWidget(self.save_dir_edit, 1)
        save_row.addWidget(browse_btn)
        save_row.addWidget(manual_btn)
        form.addRow("保存目录", save_row)

        cookie_row = QHBoxLayout()
        self.cookie_status = QLabel("未登录（仅公开作品）")
        self.login_btn = QPushButton("登录 Pixiv…")
        self.login_btn.clicked.connect(self._on_config_cookie)
        self.logout_btn = QPushButton("退出登录")
        self.logout_btn.clicked.connect(self._on_logout)
        cookie_row.addWidget(self.cookie_status, 1)
        cookie_row.addWidget(self.login_btn)
        cookie_row.addWidget(self.logout_btn)
        form.addRow("登录态", cookie_row)

        third_row = QHBoxLayout()
        self.third_status = QLabel("未配置")
        self.third_btn = QPushButton("第三方路径…")
        self.third_btn.clicked.connect(self._on_config_third_party)
        third_row.addWidget(self.third_status, 1)
        third_row.addWidget(self.third_btn)
        form.addRow("下载引擎", third_row)

        workdir_row = QHBoxLayout()
        open_workdir_btn = QPushButton("打开工作目录")
        open_workdir_btn.clicked.connect(self._on_open_work_dir)
        purge_btn = QPushButton("清理 .trash 历史…")
        purge_btn.clicked.connect(self._on_purge_trash)
        workdir_row.addWidget(open_workdir_btn)
        workdir_row.addWidget(purge_btn)
        workdir_row.addStretch(1)
        form.addRow("工作目录", workdir_row)

        return group

    def _build_task_group(self) -> QGroupBox:
        group = QGroupBox("任务")
        layout = QVBoxLayout(group)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["作品", "类型", "进度", "状态"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        # 空表时 ResizeToContents 塌缩到表头文字宽，且 setCellWidget
        # 不触发重算，进度列要拖动窗口才恢复。改为 Fixed 并预留完整单元格宽度
        #（+2px 网格线余量），加行时无需任何重算。
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.resizeSection(2, max(_ProgressCell.preferred_width() + 2, header.sectionSizeHint(2)))
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(140)
        layout.addWidget(self.table)

        action_row = QHBoxLayout()
        self.cancel_btn = QPushButton("取消当前任务")
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.cancel_btn.setEnabled(False)
        remove_btn = QPushButton("删除选中任务")
        remove_btn.clicked.connect(self._remove_selected_task)
        retry_btn = QPushButton("重试选中任务")
        retry_btn.clicked.connect(self._retry_selected_task)
        action_row.addWidget(self.cancel_btn)
        action_row.addWidget(remove_btn)
        action_row.addWidget(retry_btn)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        return group

    def _build_log_group(self) -> QGroupBox:
        group = QGroupBox("日志")
        layout = QVBoxLayout(group)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        layout.addWidget(self.log_view)

        tech_btn = QPushButton("查看技术日志…")
        tech_btn.clicked.connect(self._on_show_tech_log)
        layout.addWidget(tech_btn, alignment=Qt.AlignRight)

        return group

    # ---- 动作 ----

    def _default_save_root(self) -> str:
        # 仅作为「从未设置过保存目录」时的默认值；已保存的 config.save_root 优先，
        # 不会覆盖用户已自定义的目录。
        return str(Path.home() / "Downloads" / "Pixiv")

    def _on_browse_save_dir(self) -> None:
        start = self.save_dir_edit.text() or self._default_save_root()
        chosen = QFileDialog.getExistingDirectory(self, "选择保存目录", start)
        if chosen:
            self.save_dir_edit.setText(chosen)

    def _refresh_cookie_status(self) -> None:
        # 只读钥匙串四态与 config 缓存的用户名 / ID，不发网络请求。
        read = self._auth.get_cookie()
        if read.status is CookieReadStatus.OK:
            name = self._config.pixiv_user_name
            uid = self._config.pixiv_user_id
            if name and uid:
                self.cookie_status.setText(f"已登录：{name}（{uid}）")
            elif uid:
                self.cookie_status.setText(f"已登录：{uid}")
            else:
                self.cookie_status.setText("已登录")
            self.login_btn.setText("切换账号…")
            self.logout_btn.setVisible(True)
        elif read.status is CookieReadStatus.NOT_FOUND:
            self.cookie_status.setText("未登录（仅公开作品）")
            self.login_btn.setText("登录 Pixiv…")
            self.logout_btn.setVisible(False)
        elif read.status is CookieReadStatus.INVALID_FORMAT:
            self.cookie_status.setText("登录凭证无效，请重新登录")
            self.login_btn.setText("重新登录…")
            self.logout_btn.setVisible(True)
        else:  # READ_ERROR：保留登录状态，绝不自动退登录
            self.cookie_status.setText("读取钥匙串失败，登录状态已保留")
            self.login_btn.setText("重新登录…")
            self.logout_btn.setVisible(True)

    def _update_account_controls(self) -> None:
        # 防护 D：下载 / 排队期间禁止切换账号，避免任务中途
        # 更换钥匙串凭证导致注入文件与登录态不一致。
        login_busy = self._login_worker is not None
        busy = self._current_worker is not None or bool(self._queue) or login_busy
        self.login_btn.setEnabled(not busy)
        self.logout_btn.setEnabled(not busy)
        # 下载期锁引擎路径：换引擎会改变凭证文件所在目录，任务中途切换会让
        # 注入文件与清理记录指向不一致。
        self.third_btn.setEnabled(not busy)
        if login_busy:
            tip = "登录进行中，请完成或取消后再切换账号"
        else:
            tip = "下载进行中，请等待队列结束后再切换账号" if busy else ""
        self.login_btn.setToolTip(tip)
        self.logout_btn.setToolTip(tip)
        self.third_btn.setToolTip(
            "下载进行中，请等待队列结束后再更换下载引擎" if busy else ""
        )

    def _settle_residual(self) -> list[str]:
        """按清理记录删除残留凭证文件，返回告警（仅路径与原因，不含 Cookie）。"""
        return settle_residual(self._adapter.state_dir)

    def _on_logout(self) -> None:
        reply = QMessageBox.question(
            self, "退出登录",
            "将从钥匙串清除 Pixiv 登录凭证，之后仅可下载公开作品。是否继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self._auth.clear_cookie()
        except RuntimeError as exc:
            QMessageBox.warning(self, "退出登录失败", str(exc))
            return
        self._config.pixiv_user_id = ""
        self._config.pixiv_user_name = ""
        self._save_config()
        self._refresh_cookie_status()
        # 退出登录后清理可能残留的凭证文件；失败保留记录告警。
        warnings = self._settle_residual()
        for warning in warnings:
            self._log_message(f"[凭证] {warning}")
        if warnings:
            QMessageBox.warning(self, "凭证文件告警", "\n".join(warnings))
        self._log_message("已退出登录")

    def _refresh_third_party_status(self) -> None:
        ok = (
            validate_third_party(
                self._config.third_party_python, self._config.third_party_cli
            )
            is None
        )
        self.third_status.setText("已就绪" if ok else "未配置")

    def _on_config_cookie(self) -> None:
        helper = find_login_helper()
        dialog = CookieDialog(
            self._auth, self._config, self, login_window_available=helper is not None
        )
        code = dialog.exec()
        if code == CookieDialog.LOGIN_WINDOW_REQUESTED:
            self._start_login_window(helper)
        elif code == QDialog.Accepted:
            self._save_config()
            self._refresh_cookie_status()

    def _start_login_window(self, helper: Path) -> None:
        """打开无痕登录窗口。下载/排队/登录进行中一律拒绝。"""
        if self._current_worker is not None or self._queue or self._login_worker is not None:
            QMessageBox.information(
                self, "登录", "当前有下载任务或登录正在进行，请完成后再试。"
            )
            return
        self._login_cancel_requested = False
        self._login_worker = LoginWorker(self._auth, helper)
        self._login_wait = LoginWaitDialog(self)
        self._login_worker.finished_outcome.connect(self._on_login_outcome)
        self._login_wait.cancel_requested.connect(self._login_worker.cancel)
        self._login_wait.cancel_requested.connect(self._on_login_cancel_requested)
        self._login_worker.start()
        # ApplicationModal + show()：不用 exec() 嵌套事件循环。
        self._login_wait.show()
        self._update_account_controls()

    def _on_login_cancel_requested(self) -> None:
        """主线程记录取消意图；每次 _start_login_window 重置。"""
        self._login_cancel_requested = True

    def _on_login_outcome(self, outcome: LoginOutcome) -> None:
        # 与 DownloadWorker 同理：先 wait 线程实际结束再清引用，避免
        # QThread 在运行中被析构触发 qFatal。
        if self._login_worker is not None:
            self._login_worker.wait()
        self._login_worker = None
        if self._login_wait is not None:
            # done() 直接隐藏，不走 closeEvent（那会被当成又一次取消请求）。
            self._login_wait.done(0)
            self._login_wait.deleteLater()
            self._login_wait = None
        if outcome.kind is LoginOutcomeKind.SUCCESS and self._login_cancel_requested:
            # 取消先于已排队的 SUCCESS：worker 已结束、cancel 为空操作，
            # 凭证必须丢弃，不写钥匙串/config。
            self._log_message("已取消登录，登录状态未改变")
            self._update_account_controls()
            return
        if outcome.kind is LoginOutcomeKind.SUCCESS:
            try:
                self._auth.set_cookie(outcome.cookie)
            except CookieReplaceLostError as exc:
                # K3：旧凭证已删除、新凭证未写入，当前确为未登录状态。
                QMessageBox.warning(
                    self, "保存失败",
                    f"旧登录凭证已移除，但新凭证写入钥匙串失败（{exc}），"
                    "当前为未登录状态，请重新登录。",
                )
                self._config.pixiv_user_id = ""
                self._config.pixiv_user_name = ""
                self._save_config()
                self._refresh_cookie_status()
                self._update_account_controls()
                return
            except RuntimeError as exc:
                QMessageBox.warning(
                    self, "保存失败",
                    f"保存到钥匙串失败（{exc}），原有登录状态未改变。",
                )
                self._update_account_controls()
                return
            self._config.pixiv_user_id = outcome.user_id
            self._config.pixiv_user_name = outcome.user_name
            self._save_config()
            self._refresh_cookie_status()
            self._log_message(f"登录成功：{outcome.user_name}（{outcome.user_id}）")
            if outcome.helper_log:
                self._append_tech_log(f"[登录] helper 时间线：{outcome.helper_log}")
        elif outcome.kind is LoginOutcomeKind.CANCELLED:
            self._log_message("已取消登录，登录状态未改变")
        else:
            QMessageBox.warning(self, "登录失败", outcome.message)
            if outcome.tech_detail:
                self._append_tech_log(f"[登录] {outcome.tech_detail}")
            if outcome.helper_log:
                self._append_tech_log(f"[登录] helper 时间线：{outcome.helper_log}")
        self._update_account_controls()

    def _on_config_third_party(self) -> None:
        dialog = ThirdPartyDialog(self._config, self)
        if dialog.exec() == QDialog.Accepted:
            self._config = dialog.config()
            self._save_config()
            # 换引擎前先解决旧目录的凭证清理记录：记录里的
            # cookie_file 指向旧 clone_root，settle 按 inode 删除后才切换。
            warnings = self._settle_residual()
            for warning in warnings:
                self._log_message(f"[凭证] {warning}")
            if warnings:
                QMessageBox.warning(self, "凭证文件告警", "\n".join(warnings))
            self._adapter = DownloaderAdapter(
                self._config.third_party_python,
                self._config.third_party_cli,
                catalog_replay=self._config.catalog_replay,
                skip_series_cover=self._config.skip_series_cover,
            )
            self._engine = DownloadEngine(self._auth, self._adapter)
            self._refresh_third_party_status()

    def _on_open_work_dir(self) -> None:
        if validate_third_party(
            self._config.third_party_python, self._config.third_party_cli
        ) is not None:
            QMessageBox.information(
                self, "打开工作目录", "请先配置第三方下载器（工作目录尚未创建）。"
            )
            return
        clone_root = self._adapter.clone_root
        if not clone_root.is_dir():
            QMessageBox.information(
                self, "打开工作目录", "工作目录尚未创建，请先完成一次下载。"
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(clone_root)))

    def _on_purge_trash(self) -> None:
        # 复用「打开工作目录」的配置校验（复审 P2）：CLI 为空 / 无效时
        # clone_root 会解析到启动目录上一级，必须先拦截，绝不扫描 / 清理。
        if validate_third_party(
            self._config.third_party_python, self._config.third_party_cli
        ) is not None:
            QMessageBox.information(
                self, "清理 .trash", "请先配置第三方下载器（工作目录尚未创建）。"
            )
            return
        if self._current_worker is not None:
            QMessageBox.information(
                self, "清理 .trash", "下载进行中，请等待当前任务完成后再清理。"
            )
            return
        clone_root = self._adapter.clone_root
        preview = scan_trash(clone_root)
        if preview["files"] == 0:
            QMessageBox.information(self, "清理 .trash", "没有可清理的 .trash 历史文件。")
            return
        size_mb = preview["bytes"] / (1024 * 1024)
        reply = QMessageBox.question(
            self,
            "清理 .trash 历史",
            f"发现 {preview['files']} 个早期下架分章（约 {size_mb:.2f} MB）。\n"
            "仅清理下载工作目录 .trash 内的历史文件，续传记录、成品目录及其 .trash 不受影响。是否继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        report = purge_trash(clone_root)
        freed_mb = report["bytes"] / (1024 * 1024)
        msg = f"已清理 {report['files']} 个文件，释放约 {freed_mb:.2f} MB。"
        if report["errors"]:
            msg += f"\n{len(report['errors'])} 项跳过（详见技术日志）。"
            for err in report["errors"]:
                self._append_tech_log(f"[清理 .trash] {err}")
        self._log_message(f"[清理 .trash] {msg}")
        QMessageBox.information(self, "清理 .trash", msg)

    def _on_manual_merge(self) -> None:
        # 下载发布会把顶层 txt 全部移走，与手动合并抢同一个目录，进行中先拦下。
        if self._current_worker is not None:
            QMessageBox.information(
                self, "手动合并", "下载进行中，请等待当前任务完成后再手动合并。"
            )
            return
        start = self.save_dir_edit.text() or self._default_save_root()
        dialog = ManualMergeDialog(start, parent=self, tech_log=self._append_tech_log)
        try:
            dialog.exec()
            result = dialog.result_info
        finally:
            # 先取出 result_info 再释放：结果是纯 Python 冻结数据类，不引用 Qt 对象，
            # C++ 对象删除后仍可安全使用。整目录正文随对话框一起释放。
            dialog.close()
            dialog.deleteLater()
        if result is not None:
            self._log_message(_manual_merge_log(result))

    def _on_show_tech_log(self) -> None:
        dialog = TechLogDialog("\n".join(self._tech_log), self)
        dialog.exec()

    def _on_download(self) -> None:
        if self._login_worker is not None:
            QMessageBox.information(
                self, "登录进行中", "正在登录，请完成或取消后再下载。"
            )
            return
        text = self.url_edit.text().strip()
        if not text:
            self._log_message("请输入链接或 ID")
            return
        if not self._ensure_ready():
            return

        # 防护 D：仅当钥匙串凭证确实不存在（NOT_FOUND）时才清掉
        # 过期用户缓存并提示一次；READ_ERROR / INVALID_FORMAT 保留缓存与登录态。
        read = self._auth.get_cookie()
        if read.status is CookieReadStatus.NOT_FOUND and self._config.pixiv_user_id:
            self._config.pixiv_user_id = ""
            self._config.pixiv_user_name = ""
            self._save_config()
            self._refresh_cookie_status()
            QMessageBox.information(
                self, "登录状态",
                "钥匙串中的登录凭证已不存在，当前为未登录状态（仅可下载公开作品）。",
            )

        try:
            work_ref = self._engine.parse(text, None)
        except ValueError as exc:
            QMessageBox.warning(self, "无法识别", str(exc))
            return

        key = (work_ref.work_type, work_ref.work_id)
        if key in self._active_keys:
            QMessageBox.information(
                self, "重复任务",
                f"{_TYPE_LABELS[work_ref.work_type]} #{work_ref.work_id} 已在队列或下载中",
            )
            return

        self._save_settings()
        save_root = self._config.save_root

        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(text))
        self.table.setItem(row, 1, QTableWidgetItem(_TYPE_LABELS[work_ref.work_type]))
        cell = _ProgressCell()
        cell.set_busy("等待")
        self.table.setCellWidget(row, 2, cell)
        self.table.setItem(row, 3, QTableWidgetItem("等待"))

        self._row_tasks[row] = (work_ref, save_root)
        self._active_keys.add(key)
        self._queue.append((row, work_ref, save_root))
        self._log_message(f"已加入队列：{_TYPE_LABELS[work_ref.work_type]} #{work_ref.work_id}")
        self._process_next()

    def _ensure_ready(self) -> bool:
        error = validate_third_party(
            self._config.third_party_python, self._config.third_party_cli
        )
        if error:
            QMessageBox.warning(
                self, "下载引擎未配置",
                f"{error}\n请先在「下载引擎 → 第三方路径…」中指定 pixiv-novel-epub 的 python 与 cli.py。",
            )
            self._on_config_third_party()
            return False
        return True

    def _save_settings(self) -> None:
        self._config.save_root = self.save_dir_edit.text().strip() or self._default_save_root()
        self._save_config()

    def _save_config(self) -> None:
        # save_blocked（原配置读取失败且无法备份）时本次会话不覆盖原文件。
        if self._config_report.save_blocked:
            return
        save_config(self._config)

    def pop_startup_notices(self) -> list[str]:
        """取出启动提示（由 app.py 在窗口显示后统一弹出）。"""
        notices = self._startup_notices
        self._startup_notices = []
        return notices

    def _process_next(self) -> None:
        if self._closing:
            return
        if self._current_worker is not None or not self._queue:
            if not self._queue:
                self.cancel_btn.setEnabled(False)
            self._update_account_controls()
            return
        # 下次任务前清理上次残留凭证。持续失败（记录仍在）
        # 阻止新下载：保留队列、告警，待用户手动处理后重试。
        warnings = self._settle_residual()
        if warnings:
            for warning in warnings:
                self._log_message(f"[凭证] {warning}")
            QMessageBox.warning(self, "凭证文件告警", "\n".join(warnings))
            self._update_account_controls()
            return
        row, work_ref, save_root = self._queue.pop(0)

        worker = DownloadWorker(self._engine, work_ref, save_root)
        self._current_worker = worker
        self._current_row = row
        self._current_ref = work_ref
        self.cancel_btn.setEnabled(True)
        self._set_status(row, "下载中")
        self._on_progress(0, 0, "启动")

        # 信号不绑定固定行号：删除上方任务行会导致下方行号前移，
        # 回调里统一用 self._current_row 动态取当前任务行，避免更新到错误行。
        worker.progress.connect(self._on_progress)
        worker.message.connect(self._log_message)
        worker.tech_log.connect(self._append_tech_log)
        worker.finished_ok.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        worker.start()
        self._update_account_controls()

    def _progress_cell(self, row: int) -> _ProgressCell | None:
        cell = self.table.cellWidget(row, 2)
        return cell if isinstance(cell, _ProgressCell) else None

    def _on_progress(self, completed: int, total: int, stage: str) -> None:
        row = self._current_row
        if row is None:
            return
        cell = self._progress_cell(row)
        if cell is None:
            return
        if total <= 0:
            cell.set_busy(stage or "解析中…")
        else:
            cell.set_progress(
                completed, total,
                f"{completed}/{total} · {stage}" if stage else f"{completed}/{total}",
            )

    def _set_status(self, row: int, text: str) -> None:
        item = self.table.item(row, 3)
        if item:
            item.setText(text)

    def _on_finished(self, result: DownloadResult) -> None:
        row = self._current_row
        # 先等线程实际结束（wait 返回）再清空引用：完成信号
        # 是线程的最后动作，emit 之后 run() 仍需收尾退出；先清引用会使析构
        # 落在仍在收尾的线程上，触发「QThread: Destroyed while thread is
        # still running」qFatal abort。此时线程只做退出收尾，wait 立即返回。
        if self._current_worker is not None:
            self._current_worker.wait()
        self._current_worker = None
        self._current_row = None
        if self._current_ref is not None:
            self._active_keys.discard((self._current_ref.work_type, self._current_ref.work_id))
            self._current_ref = None
        if row is not None:
            cell = self._progress_cell(row)
            if cell is not None:
                if result.status is TaskStatus.SUCCESS and result.expected_count > 0:
                    cell.set_progress(
                        result.expected_count, result.expected_count,
                        f"{result.chapter_count}/{result.expected_count}",
                    )
                else:
                    cell.set_idle("")

            if result.status is TaskStatus.SUCCESS:
                self._set_status(row, "完成")
                self._log_message(f"完成：{result.output_dir}")
            elif result.status is TaskStatus.CANCELLED:
                self._set_status(row, "已取消")
            else:
                self._set_status(row, "失败")
                self._log_message(f"失败：{result.message}")

        # 凭证告警必须弹窗告知（仅路径与原因，不含 Cookie）。
        if result.warnings:
            for warning in result.warnings:
                self._log_message(f"[凭证] {warning}")
            QMessageBox.warning(self, "凭证文件告警", "\n".join(result.warnings))

        self._update_account_controls()
        self._process_next()

    def _on_failed(self, message: str) -> None:
        row = self._current_row
        # 与 _on_finished 相同顺序：失败信号同样是线程最后动作，先 wait
        # 线程实际结束再清空引用，避免 QThread 在运行中被析构导致 abort。
        if self._current_worker is not None:
            self._current_worker.wait()
        self._current_worker = None
        self._current_row = None
        if self._current_ref is not None:
            self._active_keys.discard((self._current_ref.work_type, self._current_ref.work_id))
            self._current_ref = None
        if row is not None:
            self._set_status(row, "失败")
            cell = self._progress_cell(row)
            if cell is not None:
                cell.set_idle("")
        self._log_message(f"出错：{message}")
        self._update_account_controls()
        self._process_next()

    def _on_cancel(self) -> None:
        # 取消当前任务，并清空排队任务。
        if self._current_worker is not None:
            self._current_worker.cancel()
        for row, work_ref, _ in self._queue:
            self._set_status(row, "已取消")
            cell = self._progress_cell(row)
            if cell is not None:
                cell.set_idle("")
            self._active_keys.discard((work_ref.work_type, work_ref.work_id))
        self._queue.clear()
        self._update_account_controls()
        self._log_message("已请求取消下载")

    def _remove_selected_task(self) -> None:
        """删除选中的任务行（运行中的任务需先取消）。"""
        rows = sorted(
            {index.row() for index in self.table.selectionModel().selectedRows()},
            reverse=True,
        )
        if not rows:
            QMessageBox.information(self, "删除任务", "请先选中要删除的任务行")
            return
        for row in rows:
            if row == self._current_row:
                QMessageBox.warning(self, "删除任务", "正在下载的任务请先「取消当前任务」")
                continue
            for queued in [t for t in self._queue if t[0] == row]:
                self._active_keys.discard((queued[1].work_type, queued[1].work_id))
            self._queue = [t for t in self._queue if t[0] != row]
            self.table.removeRow(row)
            self._queue = [(r - 1 if r > row else r, wr, sr) for r, wr, sr in self._queue]
            self._row_tasks = {
                (r - 1 if r > row else r): data
                for r, data in self._row_tasks.items()
                if r != row
            }
            if self._current_row is not None and self._current_row > row:
                self._current_row -= 1
        self._update_account_controls()
        self._log_message("已删除选中的任务")

    def _retry_selected_task(self) -> None:
        """把选中的「失败/已取消」任务重新加入队列。"""
        rows = sorted(
            {index.row() for index in self.table.selectionModel().selectedRows()},
            reverse=True,
        )
        if not rows:
            QMessageBox.information(self, "重试任务", "请先选中要重试的任务行")
            return
        for row in rows:
            status_item = self.table.item(row, 3)
            if status_item is None or status_item.text() not in ("失败", "已取消"):
                continue
            data = self._row_tasks.get(row)
            if data is None:
                continue
            work_ref, save_root = data
            key = (work_ref.work_type, work_ref.work_id)
            if key in self._active_keys:
                continue
            self._set_status(row, "等待")
            cell = self._progress_cell(row)
            if cell is not None:
                cell.set_busy("等待")
            self._active_keys.add(key)
            self._queue.append((row, work_ref, save_root))
            self._log_message(
                f"已重新加入队列：{_TYPE_LABELS[work_ref.work_type]} #{work_ref.work_id}"
            )
        self._process_next()

    def closeEvent(self, event: QCloseEvent) -> None:
        """关闭窗口前取消进行中的任务并等待线程结束，避免残留后台下载进程。"""
        login_worker = self._login_worker
        if login_worker is not None:
            # 记录取消意图：直接 close 路径不经等待框 cancel_requested，
            # 若 SUCCESS 已排队，worker.cancel 为空操作，需据此让守卫丢弃凭证。
            self._login_cancel_requested = True
            login_worker.cancel()
            if not login_worker.wait(15000):
                QMessageBox.warning(
                    self, "正在取消登录", "正在取消登录，请稍候再关闭窗口。"
                )
                event.ignore()
                return
        worker = self._current_worker
        if worker is not None:
            # 置关闭标志，阻止当前任务结束后自动启动下一个排队任务；
            # 若取消超时则复位，队列原样保留，界面不再出现「等待却无法继续」。
            self._closing = True
            worker.cancel()
            # 取消路径已对子进程组发 SIGKILL，线程应能及时退出；若仍超时，
            # 拒绝关闭而非带着运行中的线程销毁窗口。
            if not worker.wait(15000):
                self._closing = False
                QMessageBox.warning(self, "正在取消", "任务仍在取消中，请稍候再关闭窗口。")
                event.ignore()
                return
        # 退出前清理残留凭证。失败不阻止退出，但必须告知
        # 完整路径与风险：凭证可能仍有效，需立即手动删除。
        warnings = self._settle_residual()
        if warnings:
            QMessageBox.warning(
                self, "凭证文件告警",
                "\n".join(warnings)
                + "\n\n凭证可能仍有效，请立即手动删除上述文件，"
                "必要时在网页端处理（退出）相关会话。",
            )
        super().closeEvent(event)

    # ---- 日志 ----

    def _log_message(self, text: str) -> None:
        self.log_view.appendPlainText(text)

    def _append_tech_log(self, text: str) -> None:
        if text:
            self._tech_log.append(text.rstrip("\n"))


class CookieDialog(QDialog):
    """登录 Pixiv：主路径为无痕登录窗口，手动粘贴为备用。"""

    LOGIN_WINDOW_REQUESTED = 2

    def __init__(self, auth: AuthService, config: AppConfig, parent=None, *,
                 login_window_available: bool = False):
        super().__init__(parent)
        self.setWindowTitle("登录 Pixiv")
        self._auth = auth
        self._config = config
        layout = QVBoxLayout(self)

        note = QLabel("登录凭证仅保存到 macOS 钥匙串，不写入明文文件。")
        note.setWordWrap(True)
        layout.addWidget(note)

        self.login_window_btn = QPushButton("打开 Pixiv 登录窗口…")
        self.login_window_btn.clicked.connect(
            lambda: self.done(self.LOGIN_WINDOW_REQUESTED)
        )
        layout.addWidget(self.login_window_btn)
        if login_window_available:
            hint = QLabel(
                "独立无痕窗口：不保存浏览记录和密码；支持 pixiv ID/邮箱 + 密码登录，"
                "不支持 Google/Apple/X 第三方登录。"
            )
            hint.setWordWrap(True)
            layout.addWidget(hint)
        else:
            self.login_window_btn.hide()
            missing = QLabel(
                "未找到登录组件，请使用下方手动粘贴"
                "（开发环境请先运行 packaging/build_login_helper.sh）。"
            )
            missing.setWordWrap(True)
            layout.addWidget(missing)

        # 备用粘贴默认收起；登录组件缺失时自动展开，保证用户仍有可用的登录路径。
        self.paste_group = QGroupBox("备用：手动粘贴 Cookie")
        self.paste_group.setCheckable(True)
        self.paste_group.setChecked(not login_window_available)
        paste_layout = QVBoxLayout(self.paste_group)
        paste_hint = QLabel("粘贴浏览器中的 pixiv Cookie（至少包含 PHPSESSID=…）。")
        paste_hint.setWordWrap(True)
        paste_layout.addWidget(paste_hint)
        # 防护 C：密码模式回显，避免明文 Cookie 留在屏幕上。
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.Password)
        self.edit.setPlaceholderText("PHPSESSID=xxxxx; ...")
        paste_layout.addWidget(self.edit)
        # checkable QGroupBox 只改勾选态、不会隐藏子控件；手动同步可见性，
        # 避免"收起"时 Cookie 输入框仍留在屏幕上。
        def sync_paste_visibility(checked: bool) -> None:
            paste_hint.setVisible(checked)
            self.edit.setVisible(checked)
            # 真机 bug1：子控件显隐不会自动改 QDialog 高度，
            # 重算布局并 adjustSize，让窗口高度跟随展开/收起。
            # 仅在已显示时执行，避免构造期 adjustSize 把初始窗高压到 minimumSizeHint。
            if self.isVisible():
                self.paste_group.updateGeometry()
                self.layout().activate()
                self.adjustSize()

        self.paste_group.toggled.connect(sync_paste_visibility)
        sync_paste_visibility(self.paste_group.isChecked())
        layout.addWidget(self.paste_group)

        buttons = QDialogButtonBox()
        buttons.addButton("保存", QDialogButtonBox.AcceptRole)
        buttons.addButton(QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        text = self.edit.text().strip()
        if not text:
            # 空框保存：不动钥匙串，避免误清既有凭证。
            self.accept()
            return
        cookie = filter_cookie(text)
        if not cookie:
            QMessageBox.warning(
                self, "Cookie 无效",
                "未找到有效的 PHPSESSID 字段，请粘贴包含 PHPSESSID=… 的 Cookie。",
            )
            return
        # 先验证再写钥匙串：验证失败时不留无效凭证。
        # whoami 只在登录 / 粘贴时调用一次；失败不写用户缓存。
        status, user_id, user_name = self._auth.whoami(cookie)
        if status is not LoginStatus.OK:
            reason = {
                LoginStatus.INVALID_COOKIE: "Cookie 无效或已过期",
                LoginStatus.MAINTENANCE: "Pixiv 维护或访问受限",
                LoginStatus.NETWORK_ERROR: "网络错误，无法验证登录态",
            }.get(status, "登录态验证失败")
            QMessageBox.warning(self, "验证失败", f"{reason}，未保存用户信息。请检查后重试。")
            return
        try:
            self._auth.set_cookie(cookie)
        except CookieReplaceLostError as exc:
            # K3：旧凭证已删除、新凭证未写入，当前确为未登录状态。
            # accept() 让主窗口保存清空后的 config 并刷新登录状态。
            QMessageBox.warning(
                self, "保存失败",
                f"旧登录凭证已移除，但新凭证写入钥匙串失败（{exc}），"
                "当前为未登录状态，请重新登录。",
            )
            self._config.pixiv_user_id = ""
            self._config.pixiv_user_name = ""
            self.edit.clear()
            self.accept()
            return
        except RuntimeError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self._config.pixiv_user_id = user_id
        self._config.pixiv_user_name = user_name
        # 防护 C：保存成功后立即清空输入框，明文 Cookie 不残留在界面。
        self.edit.clear()
        self.accept()


class LoginWaitDialog(QDialog):
    """登录进行中的应用级模态等待框。

    Esc / 窗口关闭按钮 / [取消] 都只请求取消，不直接关闭对话框；
    等 worker 的 outcome 回来后由主窗口统一关闭。
    """

    cancel_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("登录 Pixiv")
        self.setWindowModality(Qt.ApplicationModal)
        layout = QVBoxLayout(self)
        label = QLabel("请在弹出的「PixivDesk 登录」窗口中完成登录。关闭该窗口即取消。")
        label.setWordWrap(True)
        layout.addWidget(label)
        bar = QProgressBar()
        bar.setRange(0, 0)
        layout.addWidget(bar)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        layout.addWidget(self.cancel_btn)

    def reject(self) -> None:
        if self.cancel_btn.isEnabled():
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("正在取消…")
            self.cancel_requested.emit()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.reject()
        event.ignore()


class ThirdPartyDialog(QDialog):
    def __init__(self, config: AppConfig, parent=None):
        super().__init__(parent)
        self.setWindowTitle("第三方下载引擎路径")
        self._config = config
        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.python_edit = QLineEdit(config.third_party_python)
        self.python_edit.setPlaceholderText("venv/bin/python 绝对路径")
        self.cli_edit = QLineEdit(config.third_party_cli)
        self.cli_edit.setPlaceholderText("pixiv-novel-epub/cli.py 绝对路径")
        form.addRow("Python", self.python_edit)
        form.addRow("cli.py", self.cli_edit)
        layout.addLayout(form)

        detect_btn = QPushButton("自动探测")
        detect_btn.clicked.connect(self._detect)
        layout.addWidget(detect_btn, alignment=Qt.AlignLeft)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _detect(self) -> None:
        python, cli = detect_third_party()
        if python:
            self.python_edit.setText(python)
        if cli:
            self.cli_edit.setText(cli)

    def _save(self) -> None:
        error = validate_third_party(self.python_edit.text(), self.cli_edit.text())
        if error:
            QMessageBox.warning(self, "路径无效", error)
            return
        self._config.third_party_python = self.python_edit.text().strip()
        self._config.third_party_cli = self.cli_edit.text().strip()
        self.accept()

    def config(self) -> AppConfig:
        return self._config


class TechLogDialog(QDialog):
    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("技术日志")
        self.resize(720, 480)
        layout = QVBoxLayout(self)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(text or "（暂无技术日志）")
        layout.addWidget(view)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
