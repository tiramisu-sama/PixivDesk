"""配置校验收紧与原子写 / 损坏处理测试（不联网、不依赖 GUI）。"""

import json
import os
import stat
from pathlib import Path

import pytest

from pixivdesk.core.config import (
    AppConfig,
    detect_third_party,
    load_config_with_report,
    save_config,
    validate_third_party,
)


def test_validate_third_party_empty():
    assert validate_third_party("", "") == "请指定第三方 Python 解释器路径"
    assert validate_third_party("/usr/bin/python3", "") == "请指定第三方 cli.py 路径"


def test_validate_third_party_directory_rejected(tmp_path):
    # 目录存在但不被当作可用引擎（收紧：is_file 而非 exists）。
    assert (
        validate_third_party(str(tmp_path), "/no/such/cli.py")
        == "Python 路径不是文件，请重新选择"
    )


def test_validate_third_party_non_executable_rejected(tmp_path):
    python = tmp_path / "python"
    python.write_text("", encoding="utf-8")
    python.chmod(0o644)  # 无执行位
    cli = tmp_path / "cli.py"
    cli.write_text("", encoding="utf-8")
    assert (
        validate_third_party(str(python), str(cli))
        == "Python 路径不可执行，请重新选择"
    )


def test_validate_third_party_ok(tmp_path):
    python = tmp_path / "python"
    python.write_text("", encoding="utf-8")
    python.chmod(0o755)
    cli = tmp_path / "cli.py"
    cli.write_text("", encoding="utf-8")
    assert validate_third_party(str(python), str(cli)) is None


# ---- 原子写、损坏处理与旧配置兼容 ----


def test_save_config_replace_failure_keeps_original(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    original = b'{"save_root": "/original"}'
    path.write_bytes(original)

    def broken_replace(src, dst):
        raise OSError("模拟 os.replace 失败")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        save_config(AppConfig(save_root="/new"), path)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".config.*.tmp"))


@pytest.mark.parametrize(
    "raw",
    [b"{not valid json", b"[1, 2, 3]", b"\xff\xfe\x00bad"],
    ids=["broken-json", "non-dict", "non-utf8"],
)
def test_load_corrupt_config_backs_up_bytes(tmp_path, raw):
    path = tmp_path / "config.json"
    path.write_bytes(raw)
    cfg, report = load_config_with_report(path)
    python, cli = detect_third_party()
    assert cfg == AppConfig(third_party_python=python, third_party_cli=cli)
    assert report.corrupt_backup is not None
    assert report.corrupt_backup.read_bytes() == raw
    assert ".corrupt." in report.corrupt_backup.name
    assert not path.exists()
    assert report.error
    assert report.save_blocked is False


def test_load_read_oserror_blocks_save_without_rename(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    raw = b'{"save_root": "/keep"}'
    path.write_bytes(raw)

    def broken_read_text(self, *args, **kwargs):
        raise OSError("模拟读取失败")

    monkeypatch.setattr(Path, "read_text", broken_read_text)
    cfg, report = load_config_with_report(path)
    assert report.save_blocked is True
    assert report.error
    assert report.corrupt_backup is None
    assert path.read_bytes() == raw
    assert not list(tmp_path.glob("config.json.corrupt.*"))
    assert cfg.save_root == ""


def test_legacy_txt_source_reported_once_and_dropped_on_save(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({
            "cookie_source": "third_party_txt",
            "last_cookie_set": True,
            "save_root": "/data",
        }),
        encoding="utf-8",
    )
    cfg, report = load_config_with_report(path)
    assert report.legacy_txt_source is True
    assert cfg.save_root == "/data"
    assert not hasattr(cfg, "cookie_source")
    save_config(cfg, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "cookie_source" not in data
    assert "last_cookie_set" not in data
    # 保存后的新配置不再触发旧 txt 提示。
    _cfg2, report2 = load_config_with_report(path)
    assert report2.legacy_txt_source is False


def test_legacy_keychain_source_not_reported(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"cookie_source": "keychain"}), encoding="utf-8")
    _cfg, report = load_config_with_report(path)
    assert report.legacy_txt_source is False


def test_save_config_permissions_0600(tmp_path):
    path = tmp_path / "config.json"
    save_config(AppConfig(), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # 覆盖一个宽权限的旧文件后仍收紧为 0600。
    path.chmod(0o644)
    save_config(AppConfig(save_root="/x"), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_pr_d_switches_default_on_and_strict():
    # R-7：缺省开启；显式 false 生效；非 bool 一律回默认 True。
    cfg = AppConfig.from_dict({})
    assert cfg.catalog_replay is True
    assert cfg.skip_series_cover is True
    cfg = AppConfig.from_dict(
        {"catalog_replay": False, "skip_series_cover": "false"}
    )
    assert cfg.catalog_replay is False
    assert cfg.skip_series_cover is True
    cfg = AppConfig.from_dict({"catalog_replay": 0, "skip_series_cover": None})
    assert cfg.catalog_replay is True
    assert cfg.skip_series_cover is True


def test_detect_third_party_prefers_engine_venv_only(tmp_path, monkeypatch):
    # 自动探测只认标准引擎目录：engine/.venv/bin/python 与 engine/cli.py；
    # 标准引擎目录之外的同名解释器（例如家目录下其他 venv 里的）不应被选中。
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    stray = tmp_path / "git" / ".venvs" / "pixiv-novel-epub" / "bin" / "python"
    stray.parent.mkdir(parents=True)
    stray.write_text("")
    assert detect_third_party() == ("", "")

    engine = tmp_path / "Library" / "Application Support" / "PixivDesk" / "engine"
    python = engine / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    (engine / "cli.py").write_text("")
    assert detect_third_party() == (str(python), str(engine / "cli.py"))
