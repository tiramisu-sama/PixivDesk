"""清理入口（MainWindow._on_purge_trash）配置校验与清理边界测试（复审 P2）。

不启 QApplication：以桩 self 解绑调用真实处理器，monkeypatch QMessageBox
记录提示，DownloaderAdapter 指向临时目录，scan_trash / purge_trash 走真实逻辑。
"""

import os
from types import SimpleNamespace

import pytest

from pixivdesk.core.adapter import DownloaderAdapter
from pixivdesk.core.config import AppConfig
from pixivdesk.gui import main_window as mw


class _FakeMessageBox:
    """记录 information / question 调用；Yes/No 用整数以便位或与非等比较。"""

    Yes = 1
    No = 0

    def __init__(self):
        self.infos: list[tuple[str, str]] = []
        self.questions: list[tuple[str, str]] = []
        self.answer = self.Yes

    def information(self, parent, title, text):
        self.infos.append((title, text))

    def question(self, parent, title, text, buttons=0, default=0):
        self.questions.append((title, text))
        return self.answer


@pytest.fixture
def msgbox(monkeypatch):
    box = _FakeMessageBox()
    monkeypatch.setattr(mw, "QMessageBox", box)
    return box


def _stub(config, adapter):
    return SimpleNamespace(
        _config=config,
        _adapter=adapter,
        _current_worker=None,
        _append_tech_log=lambda *a, **k: None,
        _log_message=lambda *a, **k: None,
    )


def _danger_history(root):
    """在 root 下放符合工作目录命名规则的历史文件（误清即丢失）。"""
    trash = root / "series" / "series_1" / "chapters" / ".trash"
    trash.mkdir(parents=True)
    (trash / "001 旧章.txt").write_bytes(b"precious")
    return trash / "001 旧章.txt"


def test_purge_empty_cli_prompts_and_keeps_files(tmp_path, monkeypatch, msgbox):
    # 复现复审场景：CLI 为空时 clone_root 解析为启动目录上一级（cwd.parent）。
    # 在那里放历史文件，未配置时点击清理只提示先配置下载器，文件原样。
    launch = tmp_path / "launch"
    launch.mkdir()
    precious = _danger_history(tmp_path)  # 落在 clone_root（=tmp_path）内
    monkeypatch.chdir(launch)  # Path("").resolve()=launch → clone_root=tmp_path
    stub = _stub(AppConfig(), DownloaderAdapter("", ""))

    mw.MainWindow._on_purge_trash(stub)

    assert any("请先配置第三方下载器" in text for _, text in msgbox.infos)
    assert msgbox.questions == []  # 未进入预览 / 确认
    assert precious.read_bytes() == b"precious"


def test_purge_invalid_cli_prompts_and_keeps_files(tmp_path, monkeypatch, msgbox):
    # CLI 非空但无效（路径不是文件）：同样只提示先配置，不扫描不清理。
    launch = tmp_path / "launch"
    launch.mkdir()
    precious = _danger_history(tmp_path)
    monkeypatch.chdir(launch)
    config = AppConfig(
        third_party_python="/nonexistent/python",
        third_party_cli="/nonexistent/cli.py",
    )
    stub = _stub(config, DownloaderAdapter(config.third_party_python, config.third_party_cli))

    mw.MainWindow._on_purge_trash(stub)

    assert any("请先配置第三方下载器" in text for _, text in msgbox.infos)
    assert msgbox.questions == []
    assert precious.read_bytes() == b"precious"


def test_purge_valid_config_cleans_workdir_only(tmp_path, msgbox):
    # 配置有效：预览并清理指定工作目录内历史文件；成品目录 .trash 与符号链接
    # 指向的外部文件保持原样。
    clone = tmp_path / "clone"
    clone.mkdir()
    cli = clone / "cli.py"
    cli.write_text("# stub", encoding="utf-8")
    python = tmp_path / "python"
    python.write_text("# stub", encoding="utf-8")
    os.chmod(python, 0o755)  # validate_third_party 要求可执行位
    config = AppConfig(third_party_python=str(python), third_party_cli=str(cli))
    stub = _stub(config, DownloaderAdapter(str(python), str(cli)))

    # 工作目录历史（可清）+ 指向外部文件的符号链接（保留）。
    trash = clone / "series" / "series_1" / "chapters" / ".trash"
    trash.mkdir(parents=True)
    (trash / "001 旧章.txt").write_bytes(b"old")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_bytes(b"precious")
    (trash / "link.txt").symlink_to(outside / "precious.txt")
    # 成品目录及其 .trash（保留）。
    product = tmp_path / "out" / "作品"
    (product / ".trash").mkdir(parents=True)
    (product / ".trash" / "old.txt").write_bytes(b"product-old")

    msgbox.answer = msgbox.Yes
    mw.MainWindow._on_purge_trash(stub)

    assert msgbox.questions  # 进入预览确认
    assert not (trash / "001 旧章.txt").exists()  # 工作目录历史已清
    assert (trash / "link.txt").is_symlink()
    assert (outside / "precious.txt").read_bytes() == b"precious"
    assert (product / ".trash" / "old.txt").read_bytes() == b"product-old"