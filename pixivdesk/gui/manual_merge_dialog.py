"""手动合并对话框。

打开本地小说成品目录 → 勾选、排序、选版本 → 手动合并 → 原子替换总集，旧总集进
.trash。所有勾选与排序状态都存在 core 的 MergeSelectionModel 里，表格只是视图。
全程不访问 Pixiv；扫描在 GUI 线程同步执行（core 已用 64 MiB 上限兜住内存）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.manual_merge import (
    ManualMergeError,
    MergeSelectionModel,
    run_manual_merge,
    scan_library,
)

_HINT = (
    "合并时旧总集会先复制到 .trash 再替换；分章文件保持不动。"
    "之后再次下载该作品会重新生成总集，届时手动合并的版本会被移入 .trash，"
    "可找回或再合并一次。"
)
_GB18030_NOTE = "已从 GB18030 转码，请核对"


class ManualMergeDialog(QDialog):
    def __init__(self, start_dir: str, parent=None, *,
                 tech_log: Callable[[str], None] | None = None):
        super().__init__(parent)
        self.setWindowTitle("手动合并")
        self.resize(820, 560)
        self.result_info = None
        self._scan = None
        self._model = None
        self._rendering = False
        self._tech_log = tech_log
        self._build_ui()
        # 初始即禁用：只有 _load 成功才打开动作按钮，扫描失败不会留下可点的合并。
        self._set_actions_enabled(False)
        self._load(start_dir)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit()
        self.dir_edit.setReadOnly(True)
        choose_btn = QPushButton("选择目录…")
        choose_btn.clicked.connect(self._on_choose_dir)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(choose_btn)
        root.addLayout(dir_row)

        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        root.addWidget(self.info_label)
        hint = QLabel(_HINT)
        hint.setWordWrap(True)
        root.addWidget(hint)

        body = QHBoxLayout()
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["合并", "编号", "标题", "版本", "说明"])
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        # 文本列只读：关掉编辑触发器不影响勾选框的 setCheckState（仍触发 itemChanged）。
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.itemChanged.connect(self._on_item_changed)
        body.addWidget(self.table, 1)

        side = QVBoxLayout()
        self.up_btn = QPushButton("上移")
        self.up_btn.clicked.connect(lambda: self._move(-1))
        self.down_btn = QPushButton("下移")
        self.down_btn.clicked.connect(lambda: self._move(1))
        self.all_btn = QPushButton("全选")
        self.all_btn.clicked.connect(lambda: self._set_all(True))
        self.none_btn = QPushButton("全不选")
        self.none_btn.clicked.connect(lambda: self._set_all(False))
        self.reset_btn = QPushButton("恢复默认顺序")
        self.reset_btn.clicked.connect(self._reset_order)
        for btn in (self.up_btn, self.down_btn, self.all_btn, self.none_btn, self.reset_btn):
            side.addWidget(btn)
        side.addStretch(1)
        body.addLayout(side)
        root.addLayout(body, 1)

        self.buttons = QDialogButtonBox()
        self.merge_btn = self.buttons.addButton("合并并替换总集", QDialogButtonBox.AcceptRole)
        self.buttons.addButton("取消", QDialogButtonBox.RejectRole)
        self.merge_btn.clicked.connect(self._on_merge)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

    # ---- 扫描与渲染 ----

    def _on_choose_dir(self) -> None:
        start = self.dir_edit.text() or ""
        chosen = QFileDialog.getExistingDirectory(self, "选择小说目录", start)
        if chosen:
            self._load(chosen)

    def _load(self, directory: str) -> None:
        self.dir_edit.setText(directory)
        try:
            scan = scan_library(directory)
            model = MergeSelectionModel(scan)
        except (ManualMergeError, OSError) as exc:
            # 扫描与建模都成功才替换状态；失败必须清空，否则表格仍是上一个目录的，
            # 「合并并替换总集」会写进旧目录。
            self._clear(f"无法载入目录：{exc}")
            self._log_error(f"扫描失败：{directory}：{exc}")
            return
        self._scan, self._model = scan, model
        self.info_label.setText(self._info_text())
        self._render()
        self._set_actions_enabled(True)

    def _clear(self, message: str) -> None:
        self._scan = None
        self._model = None
        self.table.clearSelection()
        self.table.setRowCount(0)          # 同时清掉版本下拉框 cellWidget
        self.info_label.setText(message)
        self._set_actions_enabled(False)

    def _set_actions_enabled(self, enabled: bool) -> None:
        for w in (self.merge_btn, self.up_btn, self.down_btn,
                  self.all_btn, self.none_btn, self.reset_btn):
            w.setEnabled(enabled)

    def _log_error(self, text: str) -> None:
        if self._tech_log is not None:
            self._tech_log(f"[手动合并] {text}")

    def _target_name(self) -> str:
        # collection_name 保留 .TXT 的原始大小写。
        return self._scan.collection_name or f"{self._scan.collection_stem}.txt"

    def _info_text(self) -> str:
        meta = self._scan.meta
        name = self._target_name()
        if self._scan.collection_digest is None:
            name += "（新建）"
        info = (
            f"作品：{meta.title}　作者：{meta.author or '未知作者'}　"
            f"目标总集：{name}"
        )
        if self._scan.notes:
            info += "\n" + "；".join(self._scan.notes)
        return info

    def _version_text(self, version) -> str:
        label = "当前" if version.is_current else "历史"
        mtime = datetime.fromtimestamp(version.files[0].mtime).strftime("%Y-%m-%d %H:%M")
        text = f"{label} · {mtime} · {version.chars:,} 字"
        if len(version.files) > 1:
            text += f"（×{len(version.files)} 份）"
        return text

    def _desc_text(self, row, version) -> str:
        parts = [version.encoding] if version.encoding else []
        # 组级标记（如「仅历史版本」）照常显示；转码类标记一律剔除，
        # 改按当前选中的版本生成，避免切到 UTF-8 版本后仍挂着 GB18030 提示。
        parts += [f for f in row.group.flags if "GB18030" not in f]
        if version.encoding == "gb18030":
            parts.append(_GB18030_NOTE)
        if version.error:
            parts.append(version.error)
        return "　".join(parts)

    def _current_key(self):
        i = self.table.currentRow()
        if self._model is None or not (0 <= i < len(self._model.rows)):
            return None
        return self._model.rows[i].group.key

    def _render(self, keep_key=None) -> None:
        # 重排类操作（上移/下移/恢复默认顺序）在渲染前就改动了模型顺序，表格的
        # currentRow 仍指向旧行号，必须由调用方在改动模型前取好 key 传进来。
        key = self._current_key() if keep_key is None else keep_key
        self._rendering = True
        try:
            rows = self._model.rows if self._model else []
            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                version = row.group.versions[row.version_index]
                check = QTableWidgetItem()
                check.setFlags(
                    Qt.ItemIsUserCheckable | Qt.ItemIsSelectable
                    | (Qt.ItemIsEnabled if version.selectable else Qt.NoItemFlags)
                )
                check.setCheckState(Qt.Checked if row.checked else Qt.Unchecked)
                self.table.setItem(i, 0, check)
                # 文本列双保险：显式去掉 ItemIsEditable。
                text_flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled
                number = QTableWidgetItem(version.number)
                number.setFlags(text_flags)
                self.table.setItem(i, 1, number)
                title = QTableWidgetItem(version.title)
                title.setFlags(text_flags)
                self.table.setItem(i, 2, title)

                combo = QComboBox()
                for v in row.group.versions:
                    combo.addItem(self._version_text(v))
                combo.setCurrentIndex(row.version_index)
                combo.currentIndexChanged.connect(
                    lambda _idx, r=i, c=combo: self._on_version_changed(r, c.currentIndex())
                )
                self.table.setCellWidget(i, 3, combo)

                desc = QTableWidgetItem(self._desc_text(row, version))
                desc.setFlags(text_flags)
                self.table.setItem(i, 4, desc)
            # setCellWidget 不触发 ResizeToContents 重算，填行后立即
            # 按内容重算版本列，避免空表先 show、后填行时塌缩到表头文字宽。
            self.table.resizeColumnToContents(3)
        finally:
            self._rendering = False
        # 统一保持选中章：恢复默认顺序 / 上移下移 / 切换版本 / 全选都不丢选中。
        if key is not None:
            for i, row in enumerate(self._model.rows):
                if row.group.key == key:
                    self.table.selectRow(i)
                    break

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._rendering or item.column() != 0 or self._model is None:
            return
        index = item.row()
        checked = item.checkState() == Qt.Checked
        if not self._model.set_checked(index, checked):
            self._rendering = True
            item.setCheckState(Qt.Unchecked)
            self._rendering = False

    def _on_version_changed(self, index: int, version_index: int) -> None:
        if self._rendering or self._model is None:
            return
        self._model.set_version(index, version_index)
        self._render()

    # ---- 排序与勾选 ----

    def _move(self, delta: int) -> None:
        if self._model is None:
            return
        row = self.table.currentRow()
        if row < 0:
            return
        key = self._current_key()
        self._model.move(row, delta)
        self._render(key)

    def _set_all(self, checked: bool) -> None:
        if self._model is None:
            return
        self._model.set_all(checked)
        self._render()

    def _reset_order(self) -> None:
        if self._model is None:
            return
        key = self._current_key()
        self._model.reset_order()
        self._render(key)

    # ---- 合并 ----

    def _on_merge(self) -> None:
        if self._model is None or self._scan is None:
            return
        selected = self._model.selected()
        if not selected:
            QMessageBox.information(self, "手动合并", "请至少勾选一章。")
            return
        name = self._target_name()
        if self._scan.collection_digest is None:
            text = f"将按当前顺序合并 {len(selected)} 章，新建 {name}。是否继续？"
        else:
            text = (
                f"将按当前顺序合并 {len(selected)} 章，替换 {name}。"
                "旧总集会先复制到 .trash。是否继续？"
            )
        reply = QMessageBox.question(
            self,
            "手动合并",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self.result_info = run_manual_merge(self._scan, selected)
        except (ManualMergeError, OSError) as exc:
            self._log_error(f"合并失败：{self._scan.directory}：{exc}")
            QMessageBox.warning(self, "手动合并", str(exc))
            return
        self.accept()
