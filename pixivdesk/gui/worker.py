"""后台下载线程：把引擎的同步下载放到 QThread，信号回传主线程。"""

from __future__ import annotations

import threading

from PySide6.QtCore import QThread, Signal

from ..core.engine import DownloadEngine
from ..core.models import DownloadEvent, DownloadResult, WorkRef


class DownloadWorker(QThread):
    """在后台线程执行一次下载任务。"""

    progress = Signal(int, int, str)  # completed, total, stage
    message = Signal(str)  # 用户可读消息
    tech_log = Signal(str)  # 技术日志片段
    finished_ok = Signal(object)  # DownloadResult
    failed = Signal(str)

    def __init__(self, engine: DownloadEngine, work_ref: WorkRef, save_root: str):
        super().__init__()
        self._engine = engine
        self._work_ref = work_ref
        self._save_root = save_root
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:  # noqa: D401
        try:
            result: DownloadResult = self._engine.download(
                self._work_ref,
                self._save_root,
                cancel_event=self._cancel_event,
                on_event=self._on_event,
            )
            self.finished_ok.emit(result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))

    def _on_event(self, event: DownloadEvent) -> None:
        if event.progress is not None:
            self.progress.emit(
                event.progress.completed, event.progress.total, event.progress.stage
            )
        if event.message:
            self.message.emit(event.message)
        if event.tech_log:
            self.tech_log.emit(event.tech_log)
