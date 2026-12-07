"""完成/失败信号处理器释放 worker 引用的时序回归（第三阶段打包崩溃修复）。

打包环境暴露的竞态：worker 线程 emit 完成信号后仍在收尾退出，主线程若在
信号处理器里先清空最后一个 QThread 引用，析构落在运行中的线程上触发
「QThread: Destroyed while thread is still running」qFatal abort。

修复不变量：先 wait() 线程实际结束，再清空 _current_worker；
成功与失败路径一致。

测试只断言「清理顺序」这一不变量，不对 GUI 处理完成信号的时机（线程当时
是否仍存活）提额外要求——真实队列信号投递不保证处理器在线程退出前运行，
生产代码注释亦说明此时线程通常已在收尾、wait 立即返回。因此：
- wait() 进入那一刻 _current_worker 仍指向本 worker（引用尚未被清）；
- _current_worker 被置 None 那一刻线程必已结束（isFinished() 为 True）。
旧逻辑（先清引用后 wait / 不 wait）：wait 进入时引用已 None → 确定性必挂。
无需 linger/定时器固定线程存活窗口，纯事件循环驱动，时序完全确定。

补充场景（_HeldWorker）：线程 emit 信号后阻塞于同步事件
保持存活，仅阻塞式 wait() 放行事件并真正等到线程结束。用于覆盖「调用了
wait() 却没有真正等完」的变异（如 wait(0)）：此时清引用那一刻线程仍存活，
released_finished 必为 False。事件等待带兜底超时仅防悬挂，不参与断言时序。
"""

import os
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt, QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pixivdesk.core.models import DownloadResult, TaskStatus, WorkRef, WorkType  # noqa: E402
from pixivdesk.gui import main_window as mw  # noqa: E402
from pixivdesk.gui.worker import DownloadWorker  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _OrderWorker(DownloadWorker):
    """覆写 wait()：记录进入那一刻引用是否仍被持有（清理顺序探针）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wait_calls = 0
        self.held_at_wait_enter = None
        self._stub = None  # 由 _run_handler 注入，用于读取当前引用

    def wait(self, *args, **kwargs):
        self.wait_calls += 1
        # 进入 wait 时 _current_worker 是否仍指向本 worker：
        # 正确顺序（先 wait 后清）→ True；旧顺序（先清后 wait）→ False。
        # 不依赖线程此刻是否存活，仅验证引用清理发生在 wait 之后。
        self.held_at_wait_enter = self._stub._current_worker is self
        return super().wait(*args, **kwargs)


class _HeldWorker(DownloadWorker):
    """emit 信号后阻塞于同步事件保持线程存活，仅阻塞式 wait() 放行。

    覆盖「调用了 wait() 却没有真正等完」的变异（如 wait(0)）：
    - 阻塞式 wait()（无 timeout）：放行事件并真正等到线程结束 → 清引用时
      isFinished() 为 True；
    - 限时 / 非阻塞 wait()（如 wait(0)）：不放行事件，线程保持存活 →
      清引用时 isFinished() 为 False，released_finished 探针确定性必挂。
    run() 内事件等待带 5s 兜底超时，仅防悬挂，不参与断言时序。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wait_calls = 0
        self.held_at_wait_enter = None
        self._stub = None  # 由 _run_handler 注入，用于读取当前引用
        self._release = threading.Event()

    def run(self):
        try:
            super().run()  # emit finished_ok / failed（线程最后动作）
        finally:
            self._release.wait(timeout=5)

    def wait(self, *args, **kwargs):
        self.wait_calls += 1
        self.held_at_wait_enter = self._stub._current_worker is self
        timeout = args[0] if args else kwargs.get("timeout")
        if timeout is None:
            # 阻塞式 wait：放行线程并真正等完。
            self._release.set()
            return super().wait()
        # 非阻塞 / 限时 wait（变异）：不放行，线程保持存活。
        return super().wait(timeout)


class _ReleaseRecorder:
    """桩 self：记录 _current_worker 被置 None 那一刻线程是否已结束。"""

    def __init__(self, worker):
        self._worker = worker
        self.released_finished = None
        self._current_row = None
        self._current_ref = None
        self._active_keys = set()
        self._queue = []
        self._closing = False

    @property
    def _current_worker(self):
        return self._worker

    @_current_worker.setter
    def _current_worker(self, value):
        if value is None and self._worker is not None:
            self.released_finished = self._worker.isFinished()
        self._worker = value

    def _set_status(self, *args):
        pass

    def _log_message(self, *args):
        pass

    def _process_next(self):
        pass


def _run_handler(qapp, handler_name, download, worker_cls=_OrderWorker):
    engine = SimpleNamespace(download=download)
    ref = WorkRef(work_type=WorkType.NOVEL, work_id="1")
    worker = worker_cls(engine, ref, "/tmp")
    stub = _ReleaseRecorder(worker)
    worker._stub = stub
    signal = worker.finished_ok if handler_name == "_on_finished" else worker.failed
    signal.connect(
        lambda payload: getattr(mw.MainWindow, handler_name)(stub, payload),
        Qt.QueuedConnection,
    )
    worker.start()
    try:
        # 超时保护：事件循环驱动至处理器释放引用，不依赖固定延时。
        deadline = time.monotonic() + 10
        while stub._current_worker is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        qapp.processEvents()
        return stub, worker
    finally:
        # 兜底清理：放行存活线程并等到真正结束，避免断言失败（变异场景）后
        # worker 析构触发 destroyed-while-running abort。直接调 QThread.wait
        # 绕过子类探针，不污染 wait_calls / held_at_wait_enter 记录。
        release = getattr(worker, "_release", None)
        if release is not None:
            release.set()
        QThread.wait(worker)


def test_on_finished_waits_thread_before_release(qapp):
    result = DownloadResult(status=TaskStatus.SUCCESS, chapter_count=1, expected_count=1)
    stub, worker = _run_handler(qapp, "_on_finished", lambda *a, **k: result)

    assert stub._current_worker is None, "处理器未释放引用（事件循环未驱动）"
    assert worker.wait_calls >= 1, "释放引用前必须 wait() 线程结束"
    assert worker.held_at_wait_enter is True, "wait 进入时引用应仍被持有（先 wait 后清）"
    assert stub.released_finished is True, "清空引用必须发生在线程结束之后"
    assert worker.isFinished()


def _raise(*args, **kwargs):
    raise RuntimeError("模拟失败")


def test_on_failed_waits_thread_before_release(qapp):
    stub, worker = _run_handler(qapp, "_on_failed", _raise)

    assert stub._current_worker is None
    assert worker.wait_calls >= 1
    assert worker.held_at_wait_enter is True
    assert stub.released_finished is True
    assert worker.isFinished()


def test_on_finished_held_thread_waits_before_release(qapp):
    """线程 emit 后仍存活：wait 必须真正等完线程，wait(0) 变异确定性必挂。"""
    result = DownloadResult(status=TaskStatus.SUCCESS, chapter_count=1, expected_count=1)
    stub, worker = _run_handler(
        qapp, "_on_finished", lambda *a, **k: result, worker_cls=_HeldWorker
    )

    assert stub._current_worker is None, "处理器未释放引用（事件循环未驱动）"
    assert worker.wait_calls >= 1, "释放引用前必须 wait() 线程结束"
    assert worker.held_at_wait_enter is True, "wait 进入时引用应仍被持有（先 wait 后清）"
    assert stub.released_finished is True, "线程仍存活时不得清空引用（wait 必须真正等完）"
    assert worker.isFinished()


def test_on_failed_held_thread_waits_before_release(qapp):
    stub, worker = _run_handler(qapp, "_on_failed", _raise, worker_cls=_HeldWorker)

    assert stub._current_worker is None
    assert worker.wait_calls >= 1
    assert worker.held_at_wait_enter is True
    assert stub.released_finished is True
    assert worker.isFinished()
