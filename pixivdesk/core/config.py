"""应用配置：第三方路径、保存目录等，存于用户级配置目录。

原子写入（0600）；损坏时先备份为 .corrupt.<ts> 再回退探测默认值。
旧 cookie_source / last_cookie_set 字段已移除，旧配置里
多出的字段静默忽略；检测到旧 txt 来源时通过 ConfigLoadReport 提示一次。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path


def _app_support_dir() -> Path:
    base = os.environ.get("PIXIVDESK_CONFIG_DIR")
    if base:
        return Path(base)
    return Path.home() / "Library" / "Application Support" / "PixivDesk"


def default_config_path() -> Path:
    return _app_support_dir() / "config.json"


@dataclass
class AppConfig:
    """PixivDesk 运行配置。

    third_party_python / third_party_cli：第三方 pixiv-novel-epub 的
    venv python 与 cli.py 绝对路径（下载引擎外部调用，不复制不修改其源码）。
    pixiv_user_id / pixiv_user_name：仅供界面显示的登录用户缓存，不敏感，
    不含 Cookie。
    """

    third_party_python: str = ""
    third_party_cli: str = ""
    save_root: str = ""
    pixiv_user_id: str = ""
    pixiv_user_name: str = ""
    # 第三方加速开关（仅系列任务，互相独立，默认开启）。
    # 只在设置文件里提供，不加界面。
    catalog_replay: bool = True
    skip_series_cover: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        config = cls(**known)
        # 严格校验：非 bool（含字符串 "false"、0、None）一律按默认 True 处理，
        # 避免被当成真值或静默改变行为。
        if not isinstance(config.catalog_replay, bool):
            config.catalog_replay = True
        if not isinstance(config.skip_series_cover, bool):
            config.skip_series_cover = True
        return config


@dataclass
class ConfigLoadReport:
    """配置加载的旁路信息，供 GUI 做一次性提示与写保护。"""

    legacy_txt_source: bool = False      # 旧配置 cookie_source == "third_party_txt"
    corrupt_backup: Path | None = None   # 损坏文件的备份路径
    error: str | None = None             # 读取或解析失败的原因（不含文件内容）
    save_blocked: bool = False           # True 时本次会话禁止 save_config 覆盖原文件


def detect_third_party() -> tuple[str, str]:
    """探测第三方项目默认安装路径，返回 (python, cli)。找不到返回空串。"""
    engine = Path.home() / "Library" / "Application Support" / "PixivDesk" / "engine"
    candidates_python = [
        engine / ".venv" / "bin" / "python",
    ]
    candidates_cli = [
        engine / "cli.py",
    ]
    python = next((str(p) for p in candidates_python if p.exists()), "")
    cli = next((str(p) for p in candidates_cli if p.exists()), "")
    return python, cli


def validate_third_party(python: str, cli: str) -> str | None:
    """校验第三方下载引擎路径（收紧）：非空、是文件、python 可执行。

    仅 `Path.exists()` 会把目录也判为可用；这里改为 `is_file()` 并校验
    python 可执行位，避免把目录或不可执行文件当作可用引擎。返回错误信息
    字符串，校验通过返回 None。
    """
    python = (python or "").strip()
    cli = (cli or "").strip()
    if not python:
        return "请指定第三方 Python 解释器路径"
    if not cli:
        return "请指定第三方 cli.py 路径"
    if not Path(python).is_file():
        return "Python 路径不是文件，请重新选择"
    if not os.access(python, os.X_OK):
        return "Python 路径不可执行，请重新选择"
    if not Path(cli).is_file():
        return "cli.py 路径不是文件，请重新选择"
    return None


def _timestamped_path(base: Path, suffix: str) -> Path:
    """生成不撞名的时间戳备份路径（重名时加 -1、-2 序号）。"""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = base.with_name(f"{base.name}.{suffix}.{ts}")
    index = 1
    while os.path.lexists(candidate):
        candidate = base.with_name(f"{base.name}.{suffix}.{ts}-{index}")
        index += 1
    return candidate


def _backup_corrupt(
    config_path: Path,
    defaults: AppConfig,
    report: ConfigLoadReport,
    reason: str,
) -> tuple[AppConfig, ConfigLoadReport]:
    """把损坏的配置原样改名备份，返回探测默认值；改名失败则禁止本次会话覆盖。"""
    report.error = reason
    backup = _timestamped_path(config_path, "corrupt")
    try:
        os.rename(config_path, backup)
    except OSError:
        report.save_blocked = True
        return defaults, report
    report.corrupt_backup = backup
    return defaults, report


def load_config_with_report(path: Path | None = None) -> tuple[AppConfig, ConfigLoadReport]:
    """加载配置并返回旁路报告。

    文件不存在 → 探测默认值；JSON 损坏 / 非 UTF-8 / 顶层非 dict → 原文件
    改名备份为 .corrupt.<ts> 后返回探测默认值；读取 OSError（如权限问题）
    → 不改名，save_blocked=True，本次会话不得覆盖原文件。
    """
    config_path = path or default_config_path()
    report = ConfigLoadReport()
    python, cli = detect_third_party()
    defaults = AppConfig(third_party_python=python, third_party_cli=cli)
    if not config_path.exists():
        return defaults, report
    try:
        raw = config_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _backup_corrupt(config_path, defaults, report, "配置文件不是有效的 UTF-8 文本")
    except OSError as exc:
        report.error = f"读取配置失败：{exc}"
        report.save_blocked = True
        return defaults, report
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return _backup_corrupt(config_path, defaults, report, "配置文件 JSON 解析失败")
    if not isinstance(data, dict):
        return _backup_corrupt(config_path, defaults, report, "配置文件顶层不是对象")
    # 旧配置兼容：仅用于一次性提示，字段本身不再进入 AppConfig。
    if data.get("cookie_source") == "third_party_txt":
        report.legacy_txt_source = True
    return AppConfig.from_dict(data), report


def load_config(path: Path | None = None) -> AppConfig:
    config, _report = load_config_with_report(path)
    return config


def save_config(config: AppConfig, path: Path | None = None) -> None:
    """原子写入：同目录临时文件 → fsync → 0600 → os.replace。

    任一步失败删除临时文件后抛异常，原文件保持不变。
    """
    config_path = path or default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(config_path.parent), prefix=".config.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(config.to_dict(), ensure_ascii=False, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    # 尽量对目录 fsync 保证改名落盘；失败不影响写入结果。
    try:
        dir_fd = os.open(str(config_path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
