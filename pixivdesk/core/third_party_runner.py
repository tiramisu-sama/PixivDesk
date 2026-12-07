"""第三方 CLI 加速 runner。

两项互相独立的能力，只在系列任务、且对应开关打开时启用：

- 目录回放：复用本任务已被 PixivDesk 采纳的总览 / 目录响应正文，命中即回放，
  未命中自动联网；计划文件以**完整目录 / 总览 URL（含查询参数，如 limit、
  last_order 游标）为键**，值为**本任务已采纳的原始响应正文**，因此包含正文
  里本来的系列标题、章节标题等内容；严格不含 Cookie、请求头或任何凭证。
- 跳过原图封面：替换 ``download_series_cover``，PixivDesk 只导出 TXT 不用封面。

实现方式：写一个计划文件与一个 runner 脚本（均 0600、O_EXCL、O_NOFOLLOW），
以 ``python runner.py <cli 真实路径> <计划文件> series <id>`` 启动第三方。
runner 运行在第三方 venv 内，**不能 import pixivdesk**；日志标记由
``cli_log`` 唯一定义，通过 ``.replace`` 注入源码（不用 ``str.format``，
避免花括号转义隐患）。

清理有双重保证：adapter 的 finally 删除；runner 读完计划文件后自行删除；
启动恢复 ``cookie_file.recover_on_startup`` 再清理残留（只删本程序命名的
普通文件，不跟随软链）。
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from .cli_log import COVER_SKIPPED, REPLAY_HIT, REPLAY_MISS

PLAN_PREFIX = "pixivdesk-plan-"
RUNNER_PREFIX = "pixivdesk-runner-"

RUNNER_SOURCE = '''# PixivDesk third-party runner v1 —— 由 pixivdesk/core/third_party_runner.py 生成
import json
import logging
import os
import runpy
import sys


def _note(text):
    try:
        sys.stderr.write("[pixivdesk-runner] " + text + "\\n")
    except Exception:
        pass


def _patch(plan):
    from pixiv_novel_toolkit.downloads import scraper as _s
    cls = _s.PixivNovelScraper
    log = getattr(_s, "logger", None) or logging.getLogger("pixiv_novel_toolkit")
    replay = plan.get("replay")
    if isinstance(replay, dict) and replay:
        try:
            orig = cls.request_json
            if not callable(orig):
                raise AttributeError("request_json")
            table = dict(replay)

            def request_json(self, url, *args, **kwargs):
                body = table.pop(url, None)
                if body is not None:
                    try:
                        data = json.loads(body)
                    except ValueError:
                        data = None
                    if (
                        isinstance(data, dict)
                        and not data.get("error")
                        and isinstance(data.get("body"), dict)
                    ):
                        log.info(__PIXIVDESK_HIT__)
                        return data
                    # 坏正文：不记 HIT，按未命中处理，回退原请求。
                if "/ajax/novel/series/" in url or "/ajax/novel/series_content/" in url:
                    log.info(__PIXIVDESK_MISS__)
                return orig(self, url, *args, **kwargs)

            cls.request_json = request_json
        except Exception as exc:
            _note("replay disabled: " + type(exc).__name__)
    if plan.get("skip_cover") is True:
        try:
            if not callable(getattr(cls, "download_series_cover", None)):
                raise AttributeError("download_series_cover")

            def download_series_cover(self, *args, **kwargs):
                log.info(__PIXIVDESK_SKIP__)
                return None

            cls.download_series_cover = download_series_cover
        except Exception as exc:
            _note("cover skip disabled: " + type(exc).__name__)


def main():
    cli, plan_path, rest = sys.argv[1], sys.argv[2], sys.argv[3:]
    plan = None
    try:
        with open(plan_path, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError):
        _note("plan unreadable")
    finally:
        try:
            os.unlink(plan_path)
        except OSError:
            pass
    sys.path[0] = os.path.dirname(cli)
    if isinstance(plan, dict) and plan.get("v") == 1:
        try:
            _patch(plan)
        except Exception as exc:
            _note("patch skipped: " + type(exc).__name__)
    else:
        _note("plan ignored")
    sys.argv = [cli] + rest
    runpy.run_path(cli, run_name="__main__")


main()
'''


def runner_source() -> str:
    """生成可执行的 runner 源码（标记字符串来自 cli_log，单一定义处）。"""
    return (
        RUNNER_SOURCE.replace("__PIXIVDESK_HIT__", json.dumps(REPLAY_HIT))
        .replace("__PIXIVDESK_MISS__", json.dumps(REPLAY_MISS))
        .replace("__PIXIVDESK_SKIP__", json.dumps(COVER_SKIPPED))
    )


def _create_exclusive(state_dir: Path, prefix: str, suffix: str, data: bytes) -> Path:
    """以 O_CREAT|O_EXCL|O_NOFOLLOW、0600 创建随机命名的普通文件。"""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    while True:
        path = state_dir / f"{prefix}{secrets.token_hex(8)}{suffix}"
        try:
            fd = os.open(str(path), flags, 0o600)
            break
        except FileExistsError:
            continue
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def write_plan(
    state_dir: Path,
    records: list[tuple[str, bytes]] | None,
    skip_cover: bool,
) -> Path:
    """写计划文件；任一响应正文无法按 UTF-8 解码时把 replay 置为 null。"""
    replay: dict[str, str] | None = None
    if records:
        table: dict[str, str] = {}
        for url, body in records:
            try:
                table[url] = body.decode("utf-8")
            except UnicodeDecodeError:
                table = {}
                break
        replay = table or None
    payload = {"v": 1, "replay": replay, "skip_cover": bool(skip_cover)}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _create_exclusive(Path(state_dir), PLAN_PREFIX, ".json", data)


def write_runner(state_dir: Path) -> Path:
    """写 runner 脚本（0600、O_EXCL、O_NOFOLLOW）。"""
    return _create_exclusive(
        Path(state_dir), RUNNER_PREFIX, ".py", runner_source().encode("utf-8")
    )


def cleanup_files(*paths: Path | None) -> None:
    """删除给定文件（不存在 / 失败一律忽略；调用方保证路径都是自己创建的）。"""
    for path in paths:
        if path is None:
            continue
        try:
            os.unlink(path)
        except OSError:
            pass


def cleanup_residual(state_dir: Path) -> list[str]:
    """启动恢复：删除 state_dir 下残留的计划文件与 runner（不跟随软链）。"""
    notes: list[str] = []
    try:
        entries = list(os.scandir(Path(state_dir)))
    except OSError:
        return notes
    for entry in entries:
        name = entry.name
        if not (name.startswith(PLAN_PREFIX) or name.startswith(RUNNER_PREFIX)):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            os.unlink(entry.path)
        except OSError as exc:
            notes.append(f"清理第三方加速残留文件失败：{exc}")
    return notes
