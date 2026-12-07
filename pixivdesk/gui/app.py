"""PixivDesk GUI 入口。"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QDir, QLockFile
from PySide6.QtWidgets import QApplication, QMessageBox

from ..core.config import _app_support_dir, load_config_with_report
from ..core.cookie_file import recover_on_startup
from ..core.proxy import fill_macos_system_proxies
from .main_window import MainWindow


def _acquire_single_instance_lock() -> QLockFile | None:
    """阻止同时运行多个 PixivDesk 实例。

    第三方 CLI 的下载目录、日志与凭证文件都硬编码在其仓库内，多实例会互相
    覆盖同一份产物与日志；这里用跨进程文件锁在应用层禁止多开。
    """
    lock = QLockFile(QDir.tempPath() + "/pixivdesk.lock")
    if lock.tryLock(100):
        return lock
    return None


def main() -> int:
    # 发出任何网络请求、启动任何子进程之前：按协议补齐缺失的 macOS 系统代理。
    # 之后 Requests 与外部 CLI 都从同一份进程环境取代理。
    fill_macos_system_proxies()
    app = QApplication(sys.argv)
    app.setApplicationName("PixivDesk")
    app.setOrganizationName("PixivDesk")

    lock = _acquire_single_instance_lock()
    if lock is None:
        QMessageBox.warning(None, "已在运行", "PixivDesk 已在运行，请勿重复打开。")
        return 0

    # 单实例锁之后、窗口创建之前：清理上次崩溃残留的凭证文件与孤儿 CLI
    # 进程组。只删除能证明归属的文件，绝不触碰用户数据。
    # 配置单次加载：入口加载一次，config + report 传入窗口，
    # 避免 app 与 MainWindow 双重加载导致损坏备份/写保护状态不一致。
    config, config_report = load_config_with_report()
    clone_root = None
    if config.third_party_cli:
        clone_root = Path(config.third_party_cli).resolve().parent
    recovery_notes = recover_on_startup(clone_root, _app_support_dir())

    window = MainWindow(config, config_report)
    window.show()
    notices = recovery_notes + window.pop_startup_notices()
    if notices:
        QMessageBox.warning(None, "PixivDesk 启动提示", "\n\n".join(notices))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
