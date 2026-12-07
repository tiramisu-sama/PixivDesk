"""第三方加速 runner单元 / 集成测试。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from pixivdesk.core.cli_log import (
    COVER_SKIPPED,
    REPLAY_HIT,
    REPLAY_MISS,
)
from pixivdesk.core.third_party_runner import (
    PLAN_PREFIX,
    RUNNER_PREFIX,
    cleanup_files,
    cleanup_residual,
    runner_source,
    write_plan,
    write_runner,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_runner_source_injects_cli_log_markers_verbatim():
    # R-1：标记只在 cli_log 定义，runner 源码原样注入且不含网络信息。
    source = runner_source()
    for marker in (REPLAY_HIT, REPLAY_MISS, COVER_SKIPPED):
        assert json.dumps(marker) in source
    assert "PHPSESSID" not in source
    assert "http" not in source
    assert "__PIXIVDESK_" not in source


def test_write_plan_and_runner_are_private_files(tmp_path):
    # R-1：计划 / runner 均为 0600 普通文件（含 O_EXCL|O_NOFOLLOW）。
    plan = write_plan(tmp_path, [("https://nil.invalid/a", b'{"a": 1}')], True)
    runner = write_runner(tmp_path)
    assert _mode(plan) == 0o600
    assert _mode(runner) == 0o600
    assert plan.name.startswith(PLAN_PREFIX)
    assert runner.name.startswith(RUNNER_PREFIX)
    payload = json.loads(plan.read_text(encoding="utf-8"))
    assert payload == {
        "v": 1,
        "replay": {"https://nil.invalid/a": '{"a": 1}'},
        "skip_cover": True,
    }
    assert "PHPSESSID=" not in plan.read_text(encoding="utf-8")


def test_write_plan_null_replay_when_body_not_utf8(tmp_path):
    # R-1：任一正文无法 UTF-8 解码 → replay 置 null，不半套回放。
    plan = write_plan(tmp_path, [("https://nil.invalid/a", b"\xff\xfe")], False)
    payload = json.loads(plan.read_text(encoding="utf-8"))
    assert payload["replay"] is None
    assert payload["skip_cover"] is False


def test_cleanup_files_is_idempotent(tmp_path):
    plan = write_plan(tmp_path, None, True)
    runner = write_runner(tmp_path)
    cleanup_files(plan, runner)
    cleanup_files(plan, runner, None)
    assert not plan.exists()
    assert not runner.exists()


def test_cleanup_residual_only_regular_program_files(tmp_path):
    # R-10：只删本程序命名的普通文件，不跟随软链、不删目录、不碰无关文件。
    plan = write_plan(tmp_path, None, True)
    runner = write_runner(tmp_path)
    link = tmp_path / f"{PLAN_PREFIX}link.json"
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    os.symlink(outside, link)
    directory = tmp_path / f"{RUNNER_PREFIX}dir"
    directory.mkdir()
    unrelated = tmp_path / "download.log"
    unrelated.write_text("keep", encoding="utf-8")

    notes = cleanup_residual(tmp_path)

    assert notes == []
    assert not plan.exists() and not runner.exists()
    assert link.is_symlink() and outside.read_text(encoding="utf-8") == "keep"
    assert directory.is_dir()
    assert unrelated.exists()
    # 幂等。
    assert cleanup_residual(tmp_path) == []


def _make_fake_third_party(root: Path) -> Path:
    pkg = root / "pixiv_novel_toolkit" / "downloads"
    pkg.mkdir(parents=True)
    (root / "pixiv_novel_toolkit" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "scraper.py").write_text(
        "import logging\n"
        'logger = logging.getLogger("pixiv_novel_toolkit")\n'
        "\n"
        "class PixivNovelScraper:\n"
        "    def request_json(self, url, *args, **kwargs):\n"
        '        raise AssertionError("network: " + url)\n'
        "    def download_series_cover(self, *args, **kwargs):\n"
        '        raise AssertionError("cover request")\n',
        encoding="utf-8",
    )
    cli = root / "cli.py"
    cli.write_text(
        "import json\n"
        "import sys\n"
        "from pixiv_novel_toolkit.downloads.scraper import PixivNovelScraper\n"
        "\n"
        "s = PixivNovelScraper()\n"
        "result = {\n"
        '    "meta": s.request_json("https://www.pixiv.net/ajax/novel/series/1"),\n'
        '    "page": s.request_json('
        '"https://www.pixiv.net/ajax/novel/series_content/1?limit=30&last_order=0"),\n'
        '    "cover": s.download_series_cover(),\n'
        "}\n"
        'print("RESULT " + json.dumps(result))\n',
        encoding="utf-8",
    )
    return cli


def test_runner_replays_catalog_and_skips_cover(tmp_path):
    # R-2：真实子进程运行 runner：目录回放命中、封面原图接口零请求。
    root = tmp_path / "engine"
    cli = _make_fake_third_party(root)
    state = tmp_path / "state"
    meta_url = "https://www.pixiv.net/ajax/novel/series/1"
    page_url = "https://www.pixiv.net/ajax/novel/series_content/1?limit=30&last_order=0"
    plan = write_plan(
        state,
        [
            (meta_url, b'{"error": false, "body": {"meta": true}}'),
            (page_url, b'{"error": false, "body": {"page": true}}'),
        ],
        True,
    )
    runner = write_runner(state)
    try:
        proc = subprocess.run(
            [sys.executable, str(runner), str(cli), str(plan), "series", "1"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][-1]
        result = json.loads(line[len("RESULT "):])
        assert result["meta"] == {"error": False, "body": {"meta": True}}
        assert result["page"] == {"error": False, "body": {"page": True}}
        assert result["cover"] is None
        # runner 读完即删计划；runner 本身由 adapter / 启动恢复清理。
        assert not plan.exists()
    finally:
        cleanup_files(runner)


def test_runner_without_plan_falls_back_silently(tmp_path):
    # R-2：计划缺失时 runner 不崩、不写结果，第三方命令照常执行（此处以退出码体现）。
    root = tmp_path / "engine"
    cli = _make_fake_third_party(root)
    state = tmp_path / "state"
    runner = write_runner(state)
    try:
        proc = subprocess.run(
            [sys.executable, str(runner), str(cli), str(state / "missing.json"),
             "series", "1"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        # 计划不可读 → 不 patch → cli 的网络桩抛错，但 runner 以第三方退出码结束。
        assert proc.returncode != 0
        assert "Traceback" in proc.stderr
    finally:
        cleanup_files(runner)


def _make_network_cli(root: Path) -> Path:
    """假第三方：request_json 返回 {"network": url}，CLI 把 WARNING 以上打到 stderr。"""
    pkg = root / "pixiv_novel_toolkit" / "downloads"
    pkg.mkdir(parents=True)
    (root / "pixiv_novel_toolkit" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "scraper.py").write_text(
        "import logging\n"
        'logger = logging.getLogger("pixiv_novel_toolkit")\n'
        "\n"
        "class PixivNovelScraper:\n"
        "    def request_json(self, url, *args, **kwargs):\n"
        '        return {"network": url}\n',
        encoding="utf-8",
    )
    cli = root / "cli.py"
    cli.write_text(
        "import json\n"
        "import logging\n"
        "import sys\n"
        "logging.basicConfig(level=logging.INFO, stream=sys.stderr)\n"
        "from pixiv_novel_toolkit.downloads.scraper import PixivNovelScraper\n"
        "\n"
        "s = PixivNovelScraper()\n"
        "result = {\n"
        '    "meta": s.request_json('
        '"https://www.pixiv.net/ajax/novel/series/1"),\n'
        '    "page": s.request_json('
        '"https://www.pixiv.net/ajax/novel/series_content/1?limit=30&last_order=0"),\n'
        "}\n"
        'print("RESULT " + json.dumps(result))\n',
        encoding="utf-8",
    )
    return cli


def _run_runner(cli: Path, state: Path, records) -> subprocess.CompletedProcess:
    plan = write_plan(state, records, True)
    runner = write_runner(state)
    try:
        return subprocess.run(
            [sys.executable, str(runner), str(cli), str(plan), "series", "1"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        cleanup_files(runner)


def test_runner_corrupt_inner_body_falls_back_without_hit(tmp_path):
    # RN-1：外层计划合法但内层正文被截断 → 不记 HIT，按未命中回退原请求。
    cli = _make_network_cli(tmp_path / "engine")
    state = tmp_path / "state"
    meta_url = "https://www.pixiv.net/ajax/novel/series/1"
    page_url = "https://www.pixiv.net/ajax/novel/series_content/1?limit=30&last_order=0"
    proc = _run_runner(
        cli,
        state,
        [
            (meta_url, b'{"error": false, "body": '),
            (page_url, b'{"error": false, "body": {"page": true}}'),
        ],
    )
    assert proc.returncode == 0, proc.stderr
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][-1]
    result = json.loads(line[len("RESULT "):])
    assert result["meta"] == {"network": meta_url}
    assert result["page"] == {"error": False, "body": {"page": True}}
    assert proc.stderr.count(REPLAY_HIT) == 1
    assert proc.stderr.count(REPLAY_MISS) == 1


def test_runner_error_body_falls_back_without_hit(tmp_path):
    # RN-2：内层合法 JSON 但 error=true / body=null → 同样回退且不记 HIT。
    cli = _make_network_cli(tmp_path / "engine")
    state = tmp_path / "state"
    meta_url = "https://www.pixiv.net/ajax/novel/series/1"
    page_url = "https://www.pixiv.net/ajax/novel/series_content/1?limit=30&last_order=0"
    proc = _run_runner(
        cli,
        state,
        [
            (meta_url, b'{"error": true, "body": null}'),
            (page_url, b'{"error": false, "body": {"page": true}}'),
        ],
    )
    assert proc.returncode == 0, proc.stderr
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][-1]
    result = json.loads(line[len("RESULT "):])
    assert result["meta"] == {"network": meta_url}
    assert result["page"] == {"error": False, "body": {"page": True}}
    assert proc.stderr.count(REPLAY_HIT) == 1
    assert proc.stderr.count(REPLAY_MISS) == 1
