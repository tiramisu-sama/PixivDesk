"""Adapter 产物解析与成功判定测试（不联网）。"""

import pytest

from pixivdesk.core.adapter import (
    Artifacts,
    collect_artifacts,
    effective_chapter_numbers,
    load_record_rows,
    load_refresh_tokens,
    parse_series_info,
    save_refresh_tokens,
)
from pixivdesk.core.engine import _evaluate
from pixivdesk.core.models import ErrorCategory, WorkRef, WorkType


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_parse_series_info(tmp_path):
    info = tmp_path / "series_1_info.txt"
    _write(
        info,
        "系列ID: 600001\n系列名称: 示例系列\n作者: 示例作者\n章节数: 31\n标签: 无\n",
    )
    parsed = parse_series_info(str(info))
    assert parsed["title"] == "示例系列"
    assert parsed["author"] == "示例作者"
    assert parsed["chapter_count"] == 31


def test_load_record_rows(tmp_path):
    csv = tmp_path / "records.csv"
    _write(csv, "001,7000001\n002,7000001\n")
    rows = load_record_rows(str(csv))
    assert rows == [("001", "7000001"), ("002", "7000001")]


def test_collect_artifacts_series(tmp_path):
    clone = tmp_path / "clone"
    work = clone / "series" / "series_600001"
    _write(work / "series_600001_info.txt", "系列名称: 测试\n作者: 作者A\n章节数: 2\n")
    _write(work / "series_600001_records.csv", "001,1\n002,2\n")
    _write(work / "chapters" / "001 一.txt", "a")
    _write(work / "chapters" / "002 二.txt", "b")

    artifacts = collect_artifacts(str(clone), WorkRef(WorkType.SERIES, "600001"))
    assert artifacts.exists
    assert artifacts.title == "测试"
    assert artifacts.author == "作者A"
    assert artifacts.expected == 2
    assert len(artifacts.chapters) == 2
    assert len(artifacts.record_rows) == 2


def test_collect_artifacts_novel(tmp_path):
    clone = tmp_path / "clone"
    work = clone / "novels" / "novel_80000001"
    _write(work / "novel_80000001_metadata.json", '{"001": {"title": "晚钟"}}')
    _write(work / "chapters" / "1 晚钟.txt", "正文")

    artifacts = collect_artifacts(str(clone), WorkRef(WorkType.NOVEL, "80000001"))
    assert artifacts.title == "晚钟"
    assert artifacts.expected == 1
    assert len(artifacts.chapters) == 1


def test_collect_artifacts_excludes_empty_files(tmp_path):
    # 场景：空章节文件不计入产物，避免把半截/占位文件当成品核对。
    clone = tmp_path / "clone"
    work = clone / "novels" / "novel_80000001"
    _write(work / "novel_80000001_metadata.json", '{"001": {"title": "晚钟"}}')
    _write(work / "chapters" / "1 晚钟.txt", "正文")
    _write(work / "chapters" / "2 残.txt", "")

    artifacts = collect_artifacts(str(clone), WorkRef(WorkType.NOVEL, "80000001"))
    assert artifacts.chapters == ["1 晚钟.txt"]


def _artifacts(chapters: int, expected: int, exists=True, record_rows=None):
    # 合法章节文件名：{补零编号} {标题}.txt，编号从 1 开始。
    names = [f"{i:03d} 第{i}章.txt" for i in range(1, chapters + 1)]
    if record_rows is None:
        record_rows = [(f"{i:03d}", str(i)) for i in range(1, expected + 1)]
    a = Artifacts(
        chapters=names, expected=expected, exists=exists, record_rows=record_rows
    )
    return a


def test_evaluate_series_full_success():
    a = _artifacts(31, 31)
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=[str(i) for i in range(1, 32)],
    )
    assert cat is ErrorCategory.UNKNOWN


def test_evaluate_series_partial():
    a = _artifacts(28, 31)
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=[str(i) for i in range(1, 32)],
    )
    assert cat is ErrorCategory.PARTIAL
    assert "未一一对应" in msg


def test_evaluate_series_duplicate_chapter_fails():
    # 数量凑够 3 但重复第 1 章、缺第 2 章，不得判成功。
    a = Artifacts(
        chapters=["001 一.txt", "001 一.txt", "003 三.txt"],
        expected=3,
        exists=True,
        record_rows=[("001", "1"), ("002", "2"), ("003", "3")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=["1", "2", "3"],
    )
    assert cat is ErrorCategory.PARTIAL


def test_evaluate_series_missing_chapter_fails():
    # 3 个文件但编号为 1/3/4（缺 2、越界 4），不得判成功。
    a = Artifacts(
        chapters=["001 一.txt", "003 三.txt", "004 四.txt"],
        expected=3,
        exists=True,
        record_rows=[("001", "1"), ("002", "2"), ("003", "3")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=["1", "2", "3"],
    )
    assert cat is ErrorCategory.PARTIAL


def test_evaluate_series_missing_series_info_fails():
    # 有章节文件但 series_info.txt 缺失（expected=0），总数不可信，判失败。
    cat, msg = _evaluate(WorkRef(WorkType.SERIES, "1"), _artifacts(3, 0), "")
    assert cat is ErrorCategory.PARTIAL
    assert "章节总数" in msg


def test_evaluate_series_incomplete_records_fails():
    # 章节文件数量/编号完整，但第三方完成记录缺一行，判失败。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt", "003 三.txt"],
        expected=3,
        exists=True,
        record_rows=[("001", "1"), ("002", "2")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=["1", "2", "3"],
    )
    assert cat is ErrorCategory.PARTIAL
    assert "未一一对应" in msg


def test_evaluate_series_no_chapters_401():
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), _artifacts(0, 0), "HTTP error ... Status code: 401"
    )
    assert cat is ErrorCategory.INVALID_COOKIE


def test_evaluate_series_no_chapters_503():
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), _artifacts(0, 0), "HTTP error ... Status code: 503"
    )
    assert cat is ErrorCategory.MAINTENANCE


# ---- 兜底按第三方日志证据三分（网络/正文/未知）----


def test_evaluate_no_chapters_network_timeout():
    # 超时重试警告 + 超时终态（第三方真实日志串）→ 网络错误。
    log = (
        "[WARNING] Novel metadata request timed out on attempt 3/3. Retrying...\n"
        "[ERROR] The novel request timed out after multiple attempts. "
        "This chapter may be temporarily unavailable or responding too slowly."
    )
    cat, msg = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.NETWORK_ERROR
    assert "网络错误" in msg


def test_evaluate_no_chapters_connection_error():
    # 连接错误重试警告 → 网络错误（终态「A network request failed」含 HTTPError 歧义，
    # 不单独作证据，靠重试警告判定）。
    log = (
        "[WARNING] Connection error occurred during novel metadata request on attempt 3/3. Retrying...\n"
        "[ERROR] A network request failed while downloading the chapter: ..."
    )
    cat, _ = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.NETWORK_ERROR


def test_evaluate_no_chapters_invalid_json_content_error():
    log = (
        "[ERROR] Failed to parse API response while downloading the chapter: "
        "Invalid JSON received during novel metadata request: Expecting value"
    )
    cat, msg = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.CONTENT_ERROR
    assert "正文获取失败" in msg


def test_evaluate_no_chapters_empty_body_content_error():
    # 200 空正文：parse_novel_payload 取 body["content"] 抛 TypeError → generic 终态。
    log = (
        "[ERROR] A network or parsing error occurred while downloading the chapter: "
        "'NoneType' object is not subscriptable"
    )
    cat, _ = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.CONTENT_ERROR


def test_evaluate_no_chapters_business_error_content_error():
    log = "[ERROR] Failed to fetch novel metadata: この作品は閲覧制限があります"
    cat, _ = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.CONTENT_ERROR


def test_evaluate_no_chapters_no_evidence_unknown():
    # 无错误证据（空文件但日志记成功）→ 通用下载失败提示，不误报网络错误。
    log = "[INFO] Chapter content saved successfully: /tmp/1 标题.txt"
    cat, msg = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log)
    assert cat is ErrorCategory.UNKNOWN
    assert "未获取到任何非空章节" in msg


def test_evaluate_401_precedes_network_evidence():
    # 401 日志同时含「A network request failed...401 Client Error」：401 主路径优先。
    log = (
        "[ERROR] HTTP error during novel metadata request. Status code: 401\n"
        "[ERROR] A network request failed while downloading the chapter: "
        "401 Client Error: Unauthorized for url: https://www.pixiv.net/ajax/novel/1"
    )
    cat, _ = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log, logged_in=False)
    assert cat is ErrorCategory.LOGIN_REQUIRED
    cat2, _ = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(0, 0), log, logged_in=True)
    assert cat2 is ErrorCategory.INVALID_COOKIE


def test_evaluate_novel_success():
    cat, msg = _evaluate(WorkRef(WorkType.NOVEL, "1"), _artifacts(1, 1), "")
    assert cat is ErrorCategory.UNKNOWN


def test_evaluate_series_stale_novel_id_fails():
    # 场景：系列某章换到别的作品，数量/编号都对，但 novel_id 与目录不符，
    # 不得判成功（否则会把旧正文当成品导出）。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt"],
        expected=2,
        exists=True,
        record_rows=[("001", "101"), ("002", "102")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "", expected_chapter_ids=["104", "102"]
    )
    assert cat is ErrorCategory.PARTIAL
    assert "未一一对应" in msg


def test_evaluate_series_matching_novel_ids_succeeds():
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt"],
        expected=2,
        exists=True,
        record_rows=[("001", "104"), ("002", "102")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "", expected_chapter_ids=["104", "102"]
    )
    assert cat is ErrorCategory.UNKNOWN


def test_evaluate_series_without_catalog_fails():
    # 抓不到权威目录（expected_chapter_ids=None）时，直接报目录获取失败，不误判成功。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt"],
        expected=2,
        exists=True,
        record_rows=[("001", "101"), ("002", "102")],
    )
    cat, msg = _evaluate(WorkRef(WorkType.SERIES, "1"), a, "", None)
    assert cat is ErrorCategory.NETWORK_ERROR
    assert "目录获取失败" in msg


def test_evaluate_series_extra_chapter_fails():
    # 非空章节文件超出预期编号（额外章节），不构成双射，判失败。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt", "003 三.txt", "004 多余.txt"],
        expected=3,
        exists=True,
        record_rows=[("001", "1"), ("002", "2"), ("003", "3")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=["1", "2", "3"],
    )
    assert cat is ErrorCategory.PARTIAL
    assert "未一一对应" in msg


def test_evaluate_series_incomplete_catalog_fails():
    # 权威目录长度与 series_info 章节数不一致（目录不完整），直接报目录获取失败。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt"],
        expected=3,
        exists=True,
        record_rows=[("001", "1"), ("002", "2"), ("003", "3")],
    )
    cat, msg = _evaluate(
        WorkRef(WorkType.SERIES, "1"), a, "",
        expected_chapter_ids=["1", "2"],
    )
    assert cat is ErrorCategory.NETWORK_ERROR
    assert "目录获取失败" in msg


def test_effective_chapter_numbers_counts_only_valid():
    # 进度复用同一套判据：只计属于预期集合且 novel_id 匹配、记录唯一的有效章节。
    a = Artifacts(
        chapters=["001 一.txt", "002 二.txt", "003 三.txt", "004 多余.txt"],
        expected=3,
        exists=True,
        record_rows=[
            ("001", "1"),   # 有效
            ("002", "999"),  # novel_id 不符 → 无效
            ("003", "3"),   # 有效
            ("003", "3"),   # 重复记录 → 003 无效
        ],
    )
    valid = effective_chapter_numbers(
        WorkRef(WorkType.SERIES, "1"), a, expected_chapter_ids=["1", "2", "3"]
    )
    assert valid == {1}


def test_effective_chapter_numbers_file_duplicate_invalid():
    # 两个非空文件都是第 1 章 + 一条完成记录：第一个文件即使通过校验，
    # 该章号整体剔除 → 进度为 0（不虚高），成品判定拒绝。
    a = Artifacts(
        chapters=["001 一.txt", "001 一（副本）.txt"],
        expected=1,
        exists=True,
        record_rows=[("001", "1")],
    )
    ref = WorkRef(WorkType.SERIES, "1")
    valid = effective_chapter_numbers(ref, a, expected_chapter_ids=["1"])
    assert valid == set()
    cat, _ = _evaluate(ref, a, "", expected_chapter_ids=["1"])
    assert cat is ErrorCategory.PARTIAL


# ---- 更新时间令牌侧车文件读写 ----


def test_refresh_tokens_roundtrip(tmp_path):
    save_refresh_tokens(tmp_path, {"101": "1700000000", "102": "2026-11-29T10:00:00+09:00"})
    assert load_refresh_tokens(tmp_path) == {
        "101": "1700000000",
        "102": "2026-11-29T10:00:00+09:00",
    }
    # 原子写：无临时文件残留。
    assert not list(tmp_path.glob(".tmp-*"))


def test_refresh_tokens_missing_returns_empty(tmp_path):
    assert load_refresh_tokens(tmp_path) == {}


@pytest.mark.parametrize(
    "raw",
    ["{bad json", "[]", '"str"', '{"tokens": []}', '{"tokens": "x"}', "{}"],
    ids=["bad-json", "list", "string", "tokens-list", "tokens-str", "no-tokens"],
)
def test_refresh_tokens_corrupt_returns_empty(tmp_path, raw):
    (tmp_path / "pixivdesk_refresh.json").write_text(raw, encoding="utf-8")
    assert load_refresh_tokens(tmp_path) == {}


def test_refresh_tokens_filters_non_string_values(tmp_path):
    (tmp_path / "pixivdesk_refresh.json").write_text(
        '{"version": 1, "tokens": {"101": "ok", "102": 5, "103": null}}',
        encoding="utf-8",
    )
    assert load_refresh_tokens(tmp_path) == {"101": "ok"}


def test_refresh_tokens_save_overwrites(tmp_path):
    save_refresh_tokens(tmp_path, {"101": "old"})
    save_refresh_tokens(tmp_path, {"101": "new", "102": "t2"})
    assert load_refresh_tokens(tmp_path) == {"101": "new", "102": "t2"}
