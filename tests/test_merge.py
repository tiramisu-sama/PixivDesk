"""TXT 合并引擎测试：排序、正文保真、章节间空行、元数据头。"""

import json
import os
import random
import tempfile
import time

import pytest

from pixivdesk.core.engine import PublishError, _write_outputs
from pixivdesk.core import merge as merge_mod
from pixivdesk.core.merge import (
    Chapter,
    _budget,
    _build_fragment_index,
    _match_segment,
    _merge_ordered,
    _myers_scores,
    _normalize_for_match,
    _vote_starts,
    merge_chapters,
    merge_for_output,
    merge_for_output_full,
    parse_chapter_filename,
    plan_merge,
    render_header,
    sort_chapters,
)
from pixivdesk.core.models import WorkMeta, WorkType


def _meta(title="测试", author="作者", chapter_count=3):
    return WorkMeta(WorkType.SERIES, "600001", title, author, chapter_count)


def test_sort_chapters_numeric_order():
    chapters = [
        Chapter("10", "十", b""),
        Chapter("2", "乙", b""),
        Chapter("1", "甲", b""),
        Chapter("番外", "番外篇", b""),
    ]
    ordered = sort_chapters(chapters)
    assert [c.number for c in ordered] == ["1", "2", "10", "番外"]


def test_parse_chapter_filename():
    assert parse_chapter_filename("001 序章.txt") == ("001", "序章")
    assert parse_chapter_filename("1 晚钟.txt") == ("1", "晚钟")
    assert parse_chapter_filename("无编号.txt") == ("", "无编号")


def test_body_preserved_byte_exact():
    body = "第一行\r\n  行首空格\n\n空行后内容\n".encode("utf-8")
    chapters = [Chapter("1", "甲", body)]
    out = merge_chapters(chapters, _meta(chapter_count=1), "t")
    assert body in out


def test_header_contains_title_and_author():
    out = merge_chapters([Chapter("1", "甲", b"x")], _meta("作品名", "示例作者", 1), "t")
    text = out.decode("utf-8")
    assert "作品名称：作品名" in text
    assert "作者：示例作者" in text


def test_chapters_separated_by_blank_line():
    chapters = [Chapter("1", "甲", b"aaa\n"), Chapter("2", "乙", b"bbb\n")]
    out = merge_chapters(chapters, _meta(chapter_count=2), "t")
    text = out.decode("utf-8")
    assert "aaa\n" in text
    assert "bbb\n" in text
    # 章节标题按原编号+标题保留
    assert "1 甲" in text
    assert "2 乙" in text


def test_non_numeric_chapters_keep_order_after_numeric():
    chapters = [
        Chapter("2", "乙", b"b"),
        Chapter("番外1", "番外一", b"x"),
        Chapter("1", "甲", b"a"),
        Chapter("番外2", "番外二", b"y"),
    ]
    ordered = sort_chapters(chapters)
    assert [c.number for c in ordered] == ["1", "2", "番外1", "番外2"]


def test_write_outputs_series_merged_and_chapters_flat(tmp_path):
    # 系列：总集 + 每章一个分章文件，全部平铺在输出目录根（不建「分章」子目录）。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "正文一\n".encode("utf-8")),
        Chapter("2", "乙", "正文二\n".encode("utf-8")),
    ]

    merged_path = _write_outputs(tmp_path, meta, chapters, "2026-11-29 10:00:00")

    assert merged_path == tmp_path / "【总集】作品名.txt"
    merged_text = merged_path.read_text(encoding="utf-8")
    assert "正文一" in merged_text
    assert "正文二" in merged_text
    # 分章文件平铺在输出目录根，不建「分章」子目录。
    assert not (tmp_path / "分章").exists()
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "1 甲\n\n正文一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "2 乙\n\n正文二\n"


def test_write_outputs_novel_plain_file(tmp_path):
    # 单篇：只输出单个「<作品名>.txt」，不带【总集】前缀、不分章。
    meta = WorkMeta(WorkType.NOVEL, "80000001", "作品名", "作者", 1)
    chapters = [Chapter("1", "甲", "正文一\n".encode("utf-8"))]

    out_path = _write_outputs(tmp_path, meta, chapters, "2026-11-29 10:00:00")

    assert out_path == tmp_path / "作品名.txt"
    assert "正文一" in out_path.read_text(encoding="utf-8")
    assert not (tmp_path / "分章").exists()
    assert not (tmp_path / "【总集】作品名.txt").exists()


def test_write_outputs_replace_moves_old_to_trash(tmp_path):
    # 同一作品重下：被替换的旧成品 .txt 移入 .trash 保留，而不是直接覆盖丢弃。
    meta = _meta("作品名", "作者", 1)
    chapters = [Chapter("1", "甲", "新正文\n".encode("utf-8"))]

    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧分章\n", encoding="utf-8")

    _write_outputs(tmp_path, meta, chapters, "t")

    # 新成品到位
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "1 甲\n\n新正文\n"
    assert "旧总集" not in (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8")
    # 旧版被移入 .trash 保留
    trash = tmp_path / ".trash"
    assert (trash / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (trash / "【001】甲.txt").read_text(encoding="utf-8") == "旧分章\n"


def test_write_outputs_second_write_failure_preserves_old(tmp_path, monkeypatch):
    # 系列 2 章，第 2 个文件写入失败：旧成品保持完整，不产生半新半旧。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")

    real_mkstemp = tempfile.mkstemp
    calls = {"n": 0}

    def failing_mkstemp(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr("pixivdesk.core.engine.tempfile.mkstemp", failing_mkstemp)

    with pytest.raises(PublishError) as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is True

    # 旧成品保持完整，不产生 .trash、无残留 .tmp
    assert (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert not (tmp_path / ".trash").exists()
    assert not list(tmp_path.glob(".tmp-*"))


def test_write_outputs_series_shrink_moves_stale_to_trash(tmp_path):
    # 系列从 2 章缩到 1 章：失效的旧分章移入 .trash，不再留在成品目录。
    meta = _meta("作品名", "作者", 1)
    chapters = [Chapter("1", "甲", "新一\n".encode("utf-8"))]
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")

    _write_outputs(tmp_path, meta, chapters, "t")

    assert (tmp_path / ".trash" / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert (tmp_path / "【001】甲.txt").exists()
    assert not (tmp_path / "【002】乙.txt").exists()


@pytest.mark.parametrize(
    "work_title,chapter_title",
    [
        ("作品名", "甲"),  # 普通命名
        ("001 Name", "Name总集"),  # 旧规则下完全同名
        ("001 NAME", "Name总集"),  # 旧规则下仅大小写不同
        ("がく", "か\u3099く"),  # Unicode 等价写法（NFC / NFD）
    ],
    ids=["plain", "exact-clash", "case-clash", "unicode-equivalent"],
)
def test_write_outputs_fixed_prefixes_keep_files_independent(
    tmp_path, work_title, chapter_title
):
    # 固定前缀命名：分章【001】标题、总集【总集】作品名。同一系列覆盖普通 /
    # 完全同名 / 仅大小写 / Unicode 等价场景，每个分章和总集各有独立文件，
    # 分章正文字节原样。
    meta = _meta(work_title, "作者", 1)
    body = "分章正文\n".encode("utf-8")
    chapters = [Chapter("001", chapter_title, body)]

    merged_path = _write_outputs(tmp_path, meta, chapters, "t")

    assert merged_path == tmp_path / f"【总集】{work_title}.txt"
    chapter_path = tmp_path / f"【001】{chapter_title}.txt"
    assert chapter_path.read_bytes() == f"001 {chapter_title}\n\n".encode("utf-8") + body
    assert merged_path.exists()
    assert len(list(tmp_path.glob("*.txt"))) == 2
    assert "分章正文" in merged_path.read_text(encoding="utf-8")


def test_write_outputs_truncation_keeps_prefix(tmp_path):
    # 超长标题截断时保留固定前缀：分章【001】、总集【总集】不被截掉，
    # 整个文件名仍不超过字节上限。
    long_title = "字" * 100  # 300 字节
    meta = _meta(long_title, "作者", 1)
    chapters = [Chapter("1", long_title, b"x")]

    merged_path = _write_outputs(tmp_path, meta, chapters, "t")

    assert merged_path.name.startswith("【总集】")
    assert len(merged_path.stem.encode("utf-8")) <= 200
    chapter_names = [p.stem for p in tmp_path.glob("【001】*.txt")]
    assert len(chapter_names) == 1
    assert len(chapter_names[0].encode("utf-8")) <= 200


def test_write_outputs_fsync_failure_cleans_current_tmp(tmp_path, monkeypatch):
    # 第 2 个文件 fsync 失败：临时文件创建即登记，须一并清理，
    # 旧成品原样、成品目录无 .tmp 残留。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")

    real_fsync = os.fsync
    calls = {"n": 0}

    def failing_fsync(fd):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("sync failed")
        return real_fsync(fd)

    monkeypatch.setattr("pixivdesk.core.engine.os.fsync", failing_fsync)

    with pytest.raises(PublishError) as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is True

    assert (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert not (tmp_path / ".trash").exists()
    assert not list(tmp_path.glob(".tmp-*"))


def test_write_outputs_publish_failure_rolls_back_to_old(tmp_path, monkeypatch):
    # publish 第 2 次 os.replace 失败（move_to_trash 用 Path.rename 不受影响）：
    # 预检通过后逐文件原子换回旧版，旧成品原样、无半套新版、无 .tmp 残留、.trash 空。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")

    real_replace = os.replace
    calls = {"n": 0}

    def failing_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr("pixivdesk.core.engine.os.replace", failing_replace)

    with pytest.raises(PublishError) as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is True

    # 旧成品字节级原样（第 1 个已发布的新文件也被原子换回丢弃）
    assert (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    # 无半套新版残留、无临时文件、.trash 已清空、标识未写入
    assert not list(tmp_path.glob(".tmp-*"))
    trash = tmp_path / ".trash"
    assert not trash.exists() or not list(trash.iterdir())
    assert not (tmp_path / ".pixivdesk_meta.json").exists()


def test_write_outputs_publish_failure_precheck_blocks_restore(tmp_path, monkeypatch):
    # 预检不过（目录不可写）：一点不动，抛错并附 .trash 可复制路径，
    # 旧文件留在 .trash、已发布的新文件保持现状，交由用户手动恢复。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")

    real_replace = os.replace
    calls = {"n": 0}

    def failing_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr("pixivdesk.core.engine.os.replace", failing_replace)
    monkeypatch.setattr("pixivdesk.core.engine.os.access", lambda *a: False)

    with pytest.raises(PublishError, match=r"\.trash") as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is False

    # 一点不动：旧文件仍在 .trash，已发布的新文件原样，未发布的未就位
    trash = tmp_path / ".trash"
    assert (trash / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (trash / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (trash / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "1 甲\n\n新一\n"
    assert not (tmp_path / "【002】乙.txt").exists()
    assert not (tmp_path / "【总集】作品名.txt").exists()


def test_write_outputs_marker_published_with_outputs(tmp_path):
    # 成功发布：marker 与成品一同原子更新，无 .tmp 残留。
    meta = _meta("作品名", "作者", 1)
    chapters = [Chapter("1", "甲", "正文\n".encode("utf-8"))]
    (tmp_path / ".pixivdesk_meta.json").write_text('{"work_id": "old"}', encoding="utf-8")

    _write_outputs(tmp_path, meta, chapters, "t")

    marker = json.loads((tmp_path / ".pixivdesk_meta.json").read_text(encoding="utf-8"))
    assert marker == {
        "work_id": "600001",
        "work_type": "series",
        "title": "作品名",
        "author": "作者",
    }
    assert not list(tmp_path.glob(".tmp-*"))


def test_write_outputs_marker_publish_failure_rolls_back(tmp_path, monkeypatch):
    # marker 的 os.replace（发布提交点）失败：整套回滚，旧 TXT 与旧 marker
    # 字节级原样，无半套新版、无 .tmp 残留、.trash 清空。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")
    (tmp_path / ".pixivdesk_meta.json").write_text('{"work_id": "old"}', encoding="utf-8")
    old_marker = (tmp_path / ".pixivdesk_meta.json").read_bytes()

    real_replace = os.replace

    def failing_replace(src, dst):
        if str(dst).endswith(".pixivdesk_meta.json"):
            raise OSError("marker replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr("pixivdesk.core.engine.os.replace", failing_replace)

    with pytest.raises(PublishError) as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is True

    assert (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert (tmp_path / ".pixivdesk_meta.json").read_bytes() == old_marker
    assert not list(tmp_path.glob(".tmp-*"))
    trash = tmp_path / ".trash"
    assert not trash.exists() or not list(trash.iterdir())


def test_write_outputs_marker_staging_failure_preserves_old(tmp_path, monkeypatch):
    # marker staging fsync 失败（第 4 次）：发布尚未开始，旧 TXT 与旧 marker
    # 原样，无 .trash、无 .tmp 残留（创建即登记）。
    meta = _meta("作品名", "作者", 2)
    chapters = [
        Chapter("1", "甲", "新一\n".encode("utf-8")),
        Chapter("2", "乙", "新二\n".encode("utf-8")),
    ]
    (tmp_path / "【总集】作品名.txt").write_text("旧总集\n", encoding="utf-8")
    (tmp_path / "【001】甲.txt").write_text("旧一\n", encoding="utf-8")
    (tmp_path / "【002】乙.txt").write_text("旧二\n", encoding="utf-8")
    (tmp_path / ".pixivdesk_meta.json").write_text('{"work_id": "old"}', encoding="utf-8")
    old_marker = (tmp_path / ".pixivdesk_meta.json").read_bytes()

    real_fsync = os.fsync
    calls = {"n": 0}

    def failing_fsync(fd):
        calls["n"] += 1
        if calls["n"] == 4:
            raise OSError("sync failed")
        return real_fsync(fd)

    monkeypatch.setattr("pixivdesk.core.engine.os.fsync", failing_fsync)

    with pytest.raises(PublishError) as ei:
        _write_outputs(tmp_path, meta, chapters, "t")
    assert ei.value.rolled_back is True

    assert (tmp_path / "【总集】作品名.txt").read_text(encoding="utf-8") == "旧总集\n"
    assert (tmp_path / "【001】甲.txt").read_text(encoding="utf-8") == "旧一\n"
    assert (tmp_path / "【002】乙.txt").read_text(encoding="utf-8") == "旧二\n"
    assert (tmp_path / ".pixivdesk_meta.json").read_bytes() == old_marker
    assert not (tmp_path / ".trash").exists()
    assert not list(tmp_path.glob(".tmp-*"))


# ---- 作者自写总集检测与合并策略 ----


def _ch(num, title, text):
    return Chapter(str(num), title, text.encode("utf-8"))


def test_detect_no_collection_normal_series():
    # 验收①：无合集的普通系列，不产生任何候选。
    chapters = [_ch(1, "一", "甲正文_AAA_甲尾\n"), _ch(2, "二", "乙正文_BBB_乙尾\n"), _ch(3, "三", "丙正文_CCC_丙尾\n")]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3
    assert not any(it.replaced for it in plan.items)
    assert plan.unconfirmed == [] and plan.overlaps == []
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert data == merge_chapters(chapters, _meta(chapter_count=3), "t")
    assert note == ""


def test_detect_full_collection_at_end():
    # 验收②：总集位于系列最后，确认为完整总集并直接采用。
    a, b = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n"
    chapters = [_ch(1, "一", a), _ch(2, "二", b), _ch(3, "总集", a + b)]
    plan = plan_merge(chapters)
    assert len(plan.items) == 1
    assert plan.items[0].chapter is chapters[2]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert "总集" in note
    assert data.endswith(chapters[2].content_bytes + b"\n")
    assert data.decode("utf-8").count("甲正文") == 1  # 不重复合并


def test_detect_full_collection_not_at_end():
    # 验收③：置顶总集只吸收其前的「一」「二」，不向后吸收；
    # 输出为 [総集編, 三, 四] 的合并。（系列前两篇按普通分章，合集放第三篇。）
    a, b, c, d = ("甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n",
                  "丙正文_CCC_丙尾\n", "丁正文_DDD_丁尾\n")
    chapters = [
        _ch(1, "一", a),
        _ch(2, "二", b),
        _ch(3, "総集編", a + b + c + d),
        _ch(4, "三", c),
        _ch(5, "四", d),
    ]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3
    assert plan.items[0].chapter is chapters[2]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]
    assert [it.chapter for it in plan.items[1:]] == [chapters[3], chapters[4]]
    data, _ = merge_for_output(chapters, _meta(chapter_count=5), "t")
    assert data == merge_chapters(
        [chapters[2], chapters[3], chapters[4]], _meta(chapter_count=5), "t"
    )


def test_staged_collection_replaces_covered_chapters():
    # 验收④：阶段合集替换其覆盖的普通章，自身保留参与合并。
    a, b, c = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n", "丙正文_CCC_丙尾\n"
    chapters = [
        _ch(1, "一", a),
        _ch(2, "二", b),
        _ch(3, "1-2合集", "【合集开头】" + a + b + "【合集结尾】"),
        _ch(4, "四", c),
    ]
    plan = plan_merge(chapters)
    assert len(plan.items) == 2
    assert plan.items[0].chapter is chapters[2]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]
    assert plan.items[1].chapter is chapters[3]
    data, note = merge_for_output(chapters, _meta(chapter_count=4), "t")
    text = data.decode("utf-8")
    assert "已替换" in note and "1-2合集" in note
    assert "甲正文" in text and "乙正文" in text and "丙正文" in text
    assert "【合集开头】" in text  # 阶段合集自身保留


def test_detect_multiple_collections_overlap_keeps_first():
    # 验收⑤：多个合集（部分＋完整）重叠→保先选的部分合集，
    # 未覆盖章节由原分章补齐；完整总集不入总 TXT（不再「完整优先」）。
    a, b, c = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n", "丙正文_CCC_丙尾\n"
    chapters = [
        _ch(1, "一", a),
        _ch(2, "二", b),
        _ch(3, "合集①", "【部分】" + a + b),
        _ch(4, "四", c),
        _ch(5, "总集", a + b + c),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[2], chapters[3]]
    assert plan.overlaps == [(chapters[4], chapters[2])]
    data, note = merge_for_output(chapters, _meta(chapter_count=5), "t")
    assert data == merge_chapters([chapters[2], chapters[3]], _meta(chapter_count=5), "t")
    assert "重叠" in note and "总集" in note
    text = data.decode("utf-8")
    assert "【部分】" in text and "丙正文" in text
    assert text.count("甲正文") == 1


def test_keyword_title_but_not_full_collection_kept():
    # 验收⑥：标题含合集关键词但正文并非完整总集。
    # (a) 覆盖为零 → unconfirmed，保留参与合并（可能含独有正文）。
    chapters = [_ch(1, "一", "甲正文_AAA_甲尾\n"), _ch(2, "二", "乙正文_BBB_乙尾\n"),
                _ch(3, "まとめ", "独有正文\n")]
    plan = plan_merge(chapters)
    assert plan.unconfirmed == [chapters[2]]
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert "保留覆盖范围未确认" in note
    assert "独有正文" in data.decode("utf-8")
    # (b)（B 直采反转）：全文 只含第 1 章。锚点定位 倒序确认：第 2 章未覆盖→跳过，
    # 第 1 章精确覆盖→确认 {1}，合集替换第 1 章；第 2 章仍用原分章补齐，不丢。
    chapters2 = [
        _ch(1, "一", "甲正文_AAA_甲尾\n"),
        _ch(2, "二", "乙正文_BBB_乙尾\n"),
        _ch(3, "全文", "甲正文_AAA_甲尾\n"),
    ]
    plan2 = plan_merge(chapters2)
    assert plan2.unconfirmed == []
    assert [it.chapter for it in plan2.items] == [chapters2[2], chapters2[1]]
    assert plan2.items[0].absorbed == [chapters2[0]]
    data2, note2 = merge_for_output(chapters2, _meta(chapter_count=3), "t")
    assert "已替换" in note2
    assert "乙正文" in data2.decode("utf-8")  # 第 2 章不丢


def test_same_closing_no_false_positive():
    # 验收⑦：相同结束语不导致误判——后 50% 含各自独有正文，互不包含。
    closing = "共同的结束语\n"
    chapters = [
        _ch(1, "一", "甲独有内容" * 30 + closing),
        _ch(2, "二", "乙独有内容" * 30 + closing),
    ]
    plan = plan_merge(chapters)
    assert len(plan.items) == 2
    assert not any(it.replaced for it in plan.items)
    assert plan.unconfirmed == [] and plan.overlaps == []


def test_original_chapter_files_not_lost_by_detection(tmp_path):
    # 验收⑧：采用作者总集时，原始分章文件（含总集章本身）仍全部导出，不丢失。
    a, b = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n"
    chapters = [_ch(1, "一", a), _ch(2, "二", b), _ch(3, "总集", a + b)]
    merged_bytes, _ = merge_for_output(chapters, _meta(chapter_count=3), "t")
    _write_outputs(tmp_path, _meta(chapter_count=3), chapters, "t", merged_bytes=merged_bytes)
    assert (tmp_path / "【001】一.txt").read_bytes() == "1 一\n\n".encode() + chapters[0].content_bytes
    assert (tmp_path / "【002】二.txt").read_bytes() == "2 二\n\n".encode() + chapters[1].content_bytes
    assert (tmp_path / "【003】总集.txt").read_bytes() == "3 总集\n\n".encode() + chapters[2].content_bytes
    assert (tmp_path / "【总集】测试.txt").read_bytes() == merged_bytes


def test_tail_detection_without_keyword():
    # 无关键词标题：第三篇起正文达到前两篇普通分章合计 90% → 候选；全覆盖 → 替换。
    a = "甲长正文" * 30 + "\n"   # 120 归一化字符
    b = "乙长正文" * 30 + "\n"
    chapters = [_ch(1, "一", a), _ch(2, "二", b), _ch(3, "续", a + b + "丙新增\n")]
    plan = plan_merge(chapters)
    assert len(plan.items) == 1
    assert plan.items[0].chapter is chapters[2]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]


def test_keyword_skips_tail_detection():
    # 标题命中关键词即候选；正文不含前章、覆盖数为 0 → unconfirmed。
    chapters = [_ch(1, "一", "甲正文_AAA_甲尾\n"), _ch(2, "二", "乙正文_BBB_乙尾\n"),
                _ch(3, "合集", "完全不同\n")]
    plan = plan_merge(chapters)
    assert plan.unconfirmed == [chapters[2]]
    assert len(plan.items) == 3
    assert not any(it.replaced for it in plan.items)


def test_empty_body_chapter_kept():
    # 空正文分章不参与匹配（跳过），未被覆盖→整篇保留，不再透明吸收。
    chapters = [_ch(1, "一", ""), _ch(2, "二", "乙正文_BBB_乙尾\n"), _ch(3, "总集", "乙正文_BBB_乙尾\n")]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[0], chapters[2]]
    assert plan.items[1].absorbed == [chapters[1]]


def test_multiple_full_picks_first():
    # 多个完整总集：重叠保先选→采用第一个总集，后发的不入总 TXT。
    a, b = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n"
    chapters = [_ch(1, "一", a), _ch(2, "二", b),
                _ch(3, "总集早", a + b), _ch(4, "总集晚", a + b)]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[2]]
    assert plan.overlaps == [(chapters[3], chapters[2])]
    data, note = merge_for_output(chapters, _meta(chapter_count=4), "t")
    assert "总集早" in note and "完整总集" in note
    assert data.endswith(chapters[2].content_bytes + b"\n")
    assert data.decode("utf-8").count("甲正文") == 1


# ---- 合集检测与覆盖替换 ----


def _cjk(n, seed):
    rng = random.Random(seed)
    return "".join(chr(0x4E00 + rng.randrange(2500)) for _ in range(n))


def _substitute(text, positions, seed):
    """在指定位置做替换修改（固定 seed，替换字符保证与原字符不同）。"""
    rng = random.Random(seed)
    chars = list(text)
    for pos in positions:
        old = ord(chars[pos]) - 0x4E00
        new = rng.randrange(2500)
        if new == old:
            new = (new + 1) % 2500
        chars[pos] = chr(0x4E00 + new)
    return "".join(chars)


def _layout(text):
    # 全角空格缩进 + 每 80 字换行：归一化后与原文一致。
    return "　　" + "\n".join(text[i:i + 80] for i in range(0, len(text), 80))


# ---- 归一化与匹配原语 ----


def test_normalize_illustration_markers():
    # plan 3.3 示例逐字一致；四种插图形式都归一化为占位符 ￼。
    src = (
        "甲\n\n【插图: ch3_pid_123.jpg】\n\n乙【插图获取失败: 原图 9 请求超时或网络异常】"
        "丙【插图失效: 原图 9 已删除】\u200b丁　戊！"
    )
    assert _normalize_for_match(src) == "甲￼乙￼丙￼丁戊!"
    for marker in (
        "【插图: ch3_up_123.jpg】",
        "【插图: ch3_pid_123.jpg】",
        "【插图获取失败: 原图 9 请求超时或网络异常】",
        "【插图失效: 原图 9 已删除】",
    ):
        assert _normalize_for_match(marker) == "￼"


def test_normalize_does_not_touch_content_bytes():
    body = "甲\n\n【插图: ch3_pid_123.jpg】\n\n乙　丙！\u200b"
    chapters = [
        _ch(1, "一", body),
        _ch(2, "二", "乙正文_BBB_乙尾\n"),
        _ch(3, "总集", body + "乙正文_BBB_乙尾\n"),
    ]
    before = [c.content_bytes for c in chapters]
    plan_merge(chapters)
    merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert [c.content_bytes for c in chapters] == before


def _naive_dp_scores(pattern, text, global_start):
    """朴素 DP：scores[j] = D[m][j+1]，与 _myers_scores 定义一致。"""
    m, n = len(pattern), len(text)
    prev = [j if global_start else 0 for j in range(n + 1)]
    for i in range(1, m + 1):
        cur = [i] + [0] * n
        for j in range(1, n + 1):
            cost = 0 if pattern[i - 1] == text[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[1:]


def test_myers_matches_naive_dp():
    rng = random.Random(11)
    for _ in range(300):
        pattern = "".join(rng.choice("abc") for _ in range(rng.randrange(1, 71)))
        text = "".join(rng.choice("abc") for _ in range(rng.randrange(0, 91)))
        for global_start in (False, True):
            assert _myers_scores(pattern, text, global_start) == _naive_dp_scores(
                pattern, text, global_start
            )


def test_match_segment_threshold_49_50():
    p49 = _cjk(49, 1)
    t49 = p49[:25] + "插" + p49[25:]
    assert _match_segment(p49, t49, 0, len(t49)) is None  # k=0，只接受精确
    p50 = _cjk(50, 2)
    t50 = p50[:25] + "插" + p50[25:]
    assert _match_segment(p50, t50, 0, len(t50)) == (0, 51, 1)


def test_match_segment_prefers_leftmost_exact():
    # 最左优先：合集序言引用后章时靠下界跳过，精确命中取最左。
    p = _cjk(200, 3)
    x = _cjk(50, 4)
    t = p + x + p
    assert _match_segment(p, t, 0, len(t)) == (0, 200, 0)
    assert _match_segment(p, t, 201, len(t)) == (250, 450, 0)  # 下界排除第一处


def test_match_segment_long_whole_chapter():
    p = _cjk(60000, 5)
    rng = random.Random(6)
    t = _substitute(p, rng.sample(range(60000), 600), 7)  # 1% 替换
    start = time.perf_counter()
    hit = _match_segment(p, t, 0, len(t))
    elapsed = time.perf_counter() - start
    assert hit is not None
    assert elapsed < 2.0


def test_local_deletion_budget():
    p = _cjk(3000, 8)
    t60 = p[:1500] + p[1560:]   # 连续删 60 字 = 2%，恰好达整章预算上限
    t61 = p[:1500] + p[1561:]   # 删 61 字，超预算
    assert _match_segment(p, t60, 0, len(t60)) is not None
    assert _match_segment(p, t61, 0, len(t61)) is None


def test_whole_chapter_budget_beats_per_chunk():
    # 评论核心例：1 万字原章只在一处删 41 字，整章 98% 达标（旧逐块 98% 会漏判）。
    p = _cjk(10000, 9)
    t = p[:5000] + p[5041:]   # 连续删 41 字，落在某个 2000 字块内会超该块预算
    assert _match_segment(p, t, 0, len(t)) is not None


# ---- 合集检测 8 类验收场景 ----


def test_s1_normal_series_no_collection():
    chapters = [_ch(i, str(i), _cjk(3000, i)) for i in (1, 2, 3)]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3
    assert not any(it.replaced for it in plan.items)
    assert plan.unconfirmed == [] and plan.overlaps == []
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert data == merge_chapters(chapters, _meta(chapter_count=3), "t")
    assert note == ""


def test_s2_staged_collection_with_unique_extra():
    c1, c2, c3 = (_cjk(3000, i) for i in (1, 2, 3))
    extra = _cjk(800, 100)
    coll = _ch(4, "123合集", c1 + c2 + extra + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert len(plan.items) == 1
    assert plan.items[0].chapter is coll
    assert plan.items[0].absorbed == chapters[:3]
    meta = _meta(chapter_count=4)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == (render_header(meta, "t") + "\n\n").encode("utf-8") + coll.content_bytes + b"\n"
    assert extra in data.decode("utf-8")
    assert "完整总集" in note


def test_s3_revised_layout_and_illustrations():
    c1, c2, c3, c4 = (_cjk(3000, i) for i in (1, 2, 3, 4))
    rng = random.Random(20)
    rev1 = _substitute(c1, rng.sample(range(3000), 30), 21)  # 第 1 章 1% 替换
    orig3 = c3[:1500] + "【插图: ch3_pid_123.jpg】" + c3[1500:]
    rev3 = c3[:1500] + "【插图: ch4_pid_123.jpg】" + c3[1500:]  # 插图 chN 不一致
    chapters = [
        _ch(1, "1", c1),
        _ch(2, "2", c2),
        _ch(3, "3", orig3),
        _ch(4, "4", c4),
        _ch(5, "1234合集",
            _layout(rev1) + "\n" + _layout(c2) + "\n" + _layout(rev3) + "\n" + _layout(c4)),
    ]
    plan = plan_merge(chapters)
    assert len(plan.items) == 1
    assert plan.items[0].absorbed == chapters[:4]


def _s4_chapters():
    cs = [_cjk(3000, i) for i in range(1, 7)]
    return [
        _ch(1, "1", cs[0]),
        _ch(2, "2", cs[1]),
        _ch(3, "3", cs[2]),
        _ch(4, "123合集", cs[0] + cs[1] + cs[2]),
        _ch(5, "4", cs[3]),
        _ch(6, "5", cs[4]),
        _ch(7, "6", cs[5]),
        _ch(8, "123456合集", "".join(cs)),
    ]


def test_s4_cumulative_collections():
    # 累计合集不互相替换（重叠保先选）：保 123合集，原分章补 4、5、6；
    # 末尾 123456合集 与先选重叠→不入总 TXT（不再启发式快捷采用）。
    chapters = _s4_chapters()
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[3], chapters[4], chapters[5], chapters[6]]
    assert plan.overlaps == [(chapters[7], chapters[3])]
    meta = _meta(chapter_count=8)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == merge_chapters([chapters[3], chapters[4], chapters[5], chapters[6]], meta, "t")
    assert "重叠" in note and "123456合集" in note
    assert data.decode("utf-8").count(chapters[0].content_bytes.decode("utf-8")) == 1


def test_s5_segmented_collections_concat():
    # 评论表格行 2：无重叠的阶段合集接起来。
    cs = [_cjk(3000, i) for i in range(1, 7)]
    coll123 = _ch(4, "123合集", cs[0] + cs[1] + cs[2])
    coll456 = _ch(8, "456合集", cs[3] + cs[4] + cs[5])
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]),
        coll123,
        _ch(5, "4", cs[3]), _ch(6, "5", cs[4]), _ch(7, "6", cs[5]),
        coll456,
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll123, coll456]
    assert plan.items[0].absorbed == chapters[:3]
    assert plan.items[1].absorbed == [chapters[4], chapters[5], chapters[6]]
    assert plan.overlaps == []
    data, note = merge_for_output(chapters, _meta(chapter_count=8), "t")
    assert data == merge_chapters([coll123, coll456], _meta(chapter_count=8), "t")
    assert "已替换" in note and "覆盖止于" not in note


def test_s6_extra_in_earlier_collection_kept():
    # 重叠保先选：先选 123合集 独有的 150 字番外随合集进入总 TXT（不丢）；
    # 后发 123456合集 不入总 TXT，但作者原文件完整保存。
    cs = [_cjk(3000, i) for i in range(1, 7)]
    extra = _cjk(150, 101)
    coll123 = _ch(4, "123合集", cs[0] + cs[1] + extra + cs[2])
    coll123456 = _ch(8, "123456合集", "".join(cs))
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]),
        coll123,
        _ch(5, "4", cs[3]), _ch(6, "5", cs[4]), _ch(7, "6", cs[5]),
        coll123456,
    ]
    assert extra.encode("utf-8") in coll123.content_bytes  # 作者原文件完整
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll123, chapters[4], chapters[5], chapters[6]]
    assert plan.overlaps == [(coll123456, coll123)]
    meta = _meta(chapter_count=8)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == merge_chapters([coll123, chapters[4], chapters[5], chapters[6]], meta, "t")
    assert extra in data.decode("utf-8")  # 先选合集的独有番外随合集进总 TXT
    assert "重叠" in note and "123456合集" in note
    assert data.decode("utf-8").count(cs[0]) == 1  # 不重复内容


def test_s6b_long_collection_overlap_keeps_first():
    # 旧合集独有 500 字番外用例：重叠保先选→番外随先选合集进总 TXT；
    # 后发 123456合集 不入总 TXT；请假挪末尾但保留。
    cs = [_cjk(10000, i) for i in range(1, 7)]
    extra = _cjk(500, 102)
    leave = _ch(4, "请假", "今天请假一天")
    coll123 = _ch(5, "123合集", cs[0] + cs[1] + cs[2] + extra)
    coll123456 = _ch(9, "123456合集", "".join(cs))
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]),
        leave, coll123,
        _ch(6, "4", cs[3]), _ch(7, "5", cs[4]), _ch(8, "6", cs[5]),
        coll123456,
    ]
    assert extra.encode("utf-8") in coll123.content_bytes
    plan = plan_merge(chapters)
    # 请假在 3 之后→123合集 替换 1,2,3 插在 3 的位置（请假之前），请假留原位。
    assert [it.chapter for it in plan.items] == [coll123, leave, chapters[5], chapters[6], chapters[7]]
    assert plan.overlaps == [(coll123456, coll123)]
    meta = _meta(chapter_count=9)
    data, _ = merge_for_output(chapters, meta, "t")
    assert data == _merge_ordered([coll123, chapters[5], chapters[6], chapters[7], leave], meta, "t")
    assert extra in data.decode("utf-8")


def test_s7_order_mismatch_and_partial():
    c1, c2, c3 = (_cjk(3000, i) for i in (1, 2, 3))
    # (a) 顺序错位：合集 = 1+3+2。锚点定位 倒序确认：3 覆盖；2 须在 3 之前出现而
    # 不在→跳过（不阻断）；1 在 3 之前精确覆盖→确认 {1,3}。合集替换 1、3 插在 3
    # 的位置，2 未确认仍用原分章（B 直采；顺序错位致 2 重复属已知限制）。
    coll = _ch(4, "合集", c1 + c3 + c2)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[1], coll]
    assert plan.items[1].absorbed == [chapters[0], chapters[2]]
    assert plan.uncertain == []
    # (b) 合集 = 1，最新章 2（半 1 半新）未被 锚点定位 确认→跳过；1 精确覆盖→
    # 确认 {1}，合集替换 1 插在 1 的位置，2 仍用原分章（B 直采，不再归 unconfirmed）。
    a, b = _cjk(3000, 10), _cjk(3000, 11)
    coll2 = _ch(3, "合集", a)
    chapters2 = [_ch(1, "1", a), _ch(2, "2", a[:1500] + b[:1500]), coll2]
    plan2 = plan_merge(chapters2)
    assert [it.chapter for it in plan2.items] == [coll2, chapters2[1]]
    assert plan2.items[0].absorbed == [chapters2[0]]
    assert plan2.unconfirmed == []


def test_s8_long_text_performance():
    cs = [_cjk(10000, i) for i in range(1, 101)]
    plain = [_ch(i, str(i), cs[i - 1]) for i in range(1, 101)]

    start = time.perf_counter()
    plan = plan_merge(plain)
    assert time.perf_counter() - start < 1.0
    assert len(plan.items) == 100

    def cumulative(texts):
        # 编号连续递增，保证 sort_chapters 后合集仍插在对应章之后。
        seq, num = [], 0
        for i in range(1, 101):
            num += 1
            seq.append(_ch(num, str(i), cs[i - 1]))
            if i % 25 == 0:
                num += 1
                seq.append(_ch(num, f"1-{i}合集",
                               "".join(_layout(texts[j]) for j in range(i))))
        return seq

    # 只改排版：归一化后精确。累计合集重叠保先选→1-25合集＋26..100，
    # 末尾 1-100合集 不入总 TXT（不再启发式快捷采用）。
    seq = cumulative(cs)
    expected = [seq[25]] + [c for c in seq[26:] if not c.title.endswith("合集")]
    start = time.perf_counter()
    data, note = merge_for_output(seq, _meta(chapter_count=len(seq)), "t")
    assert time.perf_counter() - start < 3.0
    assert data == merge_chapters(expected, _meta(chapter_count=len(seq)), "t")
    assert "重叠" in note and "1-100合集" in note

    # 每章 0.5% 散布修改：整章复核，累计合集不互相替换→保先选 1-25合集＋26..100。
    edited = [
        _substitute(t, random.Random(2000 + i).sample(range(10000), 50), 3000 + i)
        for i, t in enumerate(cs)
    ]
    start = time.perf_counter()
    plan2 = plan_merge(cumulative(edited))
    # 整章复核比旧逐块慢（每章模糊定位＋整章 Myers）；上限放宽，实测见基准。
    assert time.perf_counter() - start < 45.0
    assert len(plan2.items) == 76


# ---- 候选检测与边界 ----


def test_short_prev_no_false_candidate():
    chapters = [
        _ch(1, "1", _cjk(3000, 30)),
        _ch(2, "2", "待续。"),
        _ch(3, "3", "待续。" + _cjk(3000, 31)),
    ]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3
    assert not any(it.replaced for it in plan.items)


def test_length_gate_90_percent_of_previous_two():
    # 无关键词入口筛选：第三篇起，正文达到之前最近两篇普通分章合计字数的 90% 才查。
    c1, c2 = _cjk(1000, 32), _cjk(1000, 33)
    # 10 * 1799 < 9 * 2000 → 不过门：即使正文含完整第 1 章也按普通作品保留。
    below = c1 + c2[:799]
    plan = plan_merge([_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", below)])
    assert len(plan.items) == 3 and not any(it.replaced for it in plan.items)
    # 10 * 1800 == 9 * 2000 → 恰好过门；第 1 章精确、第 2 章前 80%（只有章首对齐，
    # 对上 80% ≥ 65%）→ 认定 {1,2}。
    at = c1 + c2[:800]
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", at)]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[2]]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]


def test_gate_needs_two_ordinary_predecessors():
    # 之前只有 1 篇普通分章（另一篇是请假）时不按字数查：单篇基数太容易误入。
    c1 = _cjk(2000, 41)
    chapters = [_ch(1, "1", c1), _ch(2, "请假", _cjk(30, 42)),
                _ch(3, "整理稿", c1 + _cjk(500, 43))]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3 and not any(it.replaced for it in plan.items)


def test_first_two_works_never_candidates():
    # 系列最前两篇按普通分章处理：第二篇即使标题含关键词、正文包含第一篇也不查。
    a = _cjk(2000, 34)
    chapters = [_ch(1, "1", a), _ch(2, "1合集", a + _cjk(500, 35))]
    plan = plan_merge(chapters)
    assert len(plan.items) == 2 and not any(it.replaced for it in plan.items)
    assert plan.unconfirmed == []


def test_gate_skips_collections_and_notices():
    # 90% 基数取前两篇普通分章，跳过已识别合集与独立通知（请假）。
    c1, c2, c3, c4 = (_cjk(1000, i) for i in (36, 37, 38, 39))
    chapters = [
        _ch(1, "1", c1), _ch(2, "2", c2),
        _ch(3, "12合集", c1 + c2),          # 已识别合集，不计入基数
        _ch(4, "请假", _cjk(50, 40)),       # 独立通知，不计入基数
        _ch(5, "3", c3), _ch(6, "4", c4),
        _ch(7, "整理稿", c3 + c4),          # 基数 = 3 + 4 = 2000 → 过门
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[2], chapters[3], chapters[6]]
    assert plan.items[2].absorbed == [chapters[4], chapters[5]]


def test_keywordless_revision_overlaps_keeps_first():
    # 合集之间不互相替换：无关键词修订版（整篇 2% 内替换，gate 模糊过关）
    # 覆盖 {1,2,3} 全已被 123合集 吸收→重叠保先选，修订版不入总 TXT
    # （其修订内容随作者原文件留磁盘），总 TXT 不重复。
    c1, c2, c3 = (_cjk(3000, i) for i in (1, 2, 3))
    coll = _ch(4, "123合集", c1 + c2 + c3)
    base = c1 + c2 + c3
    revision = _ch(5, "修订版", _substitute(base, random.Random(103).sample(range(9000), 50), 104))
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll, revision]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.overlaps == [(revision, coll)]
    meta = _meta(chapter_count=5)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == (render_header(meta, "t") + "\n\n").encode("utf-8") + coll.content_bytes + b"\n"
    assert "完整总集" in note and "重叠" in note and "修订版" in note
    assert data.decode("utf-8").count(c1) == 1  # 不重复内容


def test_blank_chapter_kept():
    c1, c3 = _cjk(3000, 1), _cjk(3000, 3)
    # (a) 空章 2 不参与匹配、未被覆盖→保留；合集替换 1、3，插在 3 的位置。
    chapters = [
        _ch(1, "1", c1), _ch(2, "2", " \n"), _ch(3, "3", c3),
        _ch(4, "合集", c1 + c3),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[1], chapters[3]]
    assert plan.items[1].absorbed == [chapters[0], chapters[2]]
    # (b) 合集只含 3：替换 3，空章 2 与 0、1 均保留。
    c0 = _cjk(3000, 0)
    chapters = [
        _ch(0, "0", c0), _ch(1, "1", c1), _ch(2, "2", " \n"),
        _ch(3, "3", c3), _ch(4, "合集", c3),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[0], chapters[1], chapters[2], chapters[4]]
    assert plan.items[3].absorbed == [chapters[3]]


def test_single_chapter_series_not_treated_as_collection():
    chapters = [_ch(1, "一", "甲正文_AAA_甲尾\n")]
    data, note = merge_for_output(chapters, _meta(chapter_count=1), "t")
    assert "1 一" in data.decode("utf-8")
    assert note == ""


def test_chapter_files_untouched_with_collection(tmp_path):
    chapters = _s4_chapters()
    meta = _meta(chapter_count=8)
    merged_bytes, _ = merge_for_output(chapters, meta, "t")
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=merged_bytes)
    for ch in chapters:
        num = f"{int(ch.number):03d}"
        path = tmp_path / f"【{num}】{ch.title}.txt"
        assert path.read_bytes() == (
            (ch.number + " " + ch.title + "\n\n").encode("utf-8") + ch.content_bytes
        )
    assert (tmp_path / "【总集】测试.txt").read_bytes() == merged_bytes


# ---- 4 类典型场景 + 边界 ----


def test_table_row1_last_full_collection_skips_merged():
    cs = [_cjk(2000, i) for i in (1, 2, 3)]
    coll = _ch(4, "123合集", "".join(cs))
    chapters = [_ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll]
    meta = _meta(chapter_count=4)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == (render_header(meta, "t") + "\n\n").encode("utf-8") + coll.content_bytes + b"\n"
    assert "完整总集" in note


def test_table_row3_overlap_fill_from_originals():
    # 先 123合集，后 345合集（重叠第 3 章）：保 123合集，原分章补 4、5；
    # 345合集 不入总 TXT，但作者原文件完整。
    cs = [_cjk(2000, i) for i in range(1, 6)]
    coll123 = _ch(4, "123合集", cs[0] + cs[1] + cs[2])
    coll345 = _ch(8, "345合集", cs[2] + cs[3] + cs[4])
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll123,
        _ch(5, "4", cs[3]), _ch(6, "5", cs[4]), coll345,
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll123, chapters[4], chapters[5]]
    assert plan.overlaps == [(coll345, coll123)]
    data, note = merge_for_output(chapters, _meta(chapter_count=7), "t")
    assert data == merge_chapters([coll123, chapters[4], chapters[5]], _meta(chapter_count=7), "t")
    assert "重叠" in note and "345合集" in note
    assert cs[3] in data.decode("utf-8") and cs[4] in data.decode("utf-8")


def test_table_row4_new_chapters_after_full_collection():
    # 123456合集 是选中的阶段合集（无更早合集），其后新增 7、8→拼它再接 7、8。
    cs = [_cjk(2000, i) for i in range(1, 9)]
    coll = _ch(7, "123456合集", "".join(cs[:6]))
    chapters = [_ch(i, str(i), cs[i - 1]) for i in range(1, 7)] + [
        coll, _ch(8, "7", cs[6]), _ch(9, "8", cs[7]),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll, chapters[7], chapters[8]]
    data, _ = merge_for_output(chapters, _meta(chapter_count=9), "t")
    assert data == merge_chapters([coll, chapters[7], chapters[8]], _meta(chapter_count=9), "t")


def test_table_row4_earlier_collection_wins_on_overlap():
    # 若已有 123合集 选中，123456合集 重叠→保 123合集＋4,5,6＋7,8（评论条件句）。
    cs = [_cjk(2000, i) for i in range(1, 9)]
    coll123 = _ch(4, "123合集", "".join(cs[:3]))
    coll123456 = _ch(8, "123456合集", "".join(cs[:6]))
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll123,
        _ch(5, "4", cs[3]), _ch(6, "5", cs[4]), _ch(7, "6", cs[5]), coll123456,
        _ch(9, "7", cs[6]), _ch(10, "8", cs[7]),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [
        coll123, chapters[4], chapters[5], chapters[6], chapters[8], chapters[9],
    ]
    assert plan.overlaps == [(coll123456, coll123)]


def test_empty_first_chapter_not_full_collection():
    # 第 1 章正文为空：合集只覆盖第 2 章→非完整总集，正常合并保留空章 1 标题。
    chapters = [_ch(1, "1", " \n"), _ch(2, "2", "乙正文\n"), _ch(3, "合集", "乙正文\n")]
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert "完整总集" not in note
    assert "1 1" in data.decode("utf-8")  # 空章 1 仍按普通合并保留标题


def test_revised_first_chapter_breaks_coverage_chain():
    # 末尾合集的第 1 章被修订 5%：锚点定位 放宽门（≈90%）下 d=100<=200 仍确认第 1 章，
    # 倒序确认 {1,2}→合集为单项完整总集，直接采用（B 直采，原 1 被修订 1 替换）。
    # 旧 A 行为「断链覆盖拿不准、回退原分章」已有意反转。
    c1, c2 = _cjk(2000, 1), _cjk(2000, 2)
    rev1 = _substitute(c1, random.Random(5).sample(range(2000), 100), 6)  # 5% 修订
    coll = _ch(3, "12合集", rev1 + c2)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), coll]
    data, note = merge_for_output(chapters, _meta(chapter_count=3), "t")
    assert "完整总集" in note
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]
    assert plan.uncertain == []


def test_overlap_missing_originals_skips_new_collection(tmp_path):
    # 4、5 从未单独发表（只在 345合集 内）：重叠保先选→345合集 不入总 TXT，
    # 其独有 4、5 也不进总 TXT（取舍：保先选、不动刀），但作者原文件完整导出兜底。
    cs = [_cjk(2000, i) for i in range(1, 6)]
    coll123 = _ch(4, "123合集", cs[0] + cs[1] + cs[2])
    coll345 = _ch(5, "345合集", cs[2] + cs[3] + cs[4])
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll123, coll345,
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll123]
    assert plan.overlaps == [(coll345, coll123)]
    meta = _meta(chapter_count=5)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == (render_header(meta, "t") + "\n\n").encode("utf-8") + coll123.content_bytes + b"\n"
    assert cs[3] not in data.decode("utf-8") and cs[4] not in data.decode("utf-8")
    assert "重叠" in note and "345合集" in note
    # 兜底：作者原文件（含 345合集）仍全部导出，内容可手动找回。
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data)
    assert (tmp_path / "【005】345合集.txt").read_bytes() == (
        "5 345合集\n\n".encode("utf-8") + coll345.content_bytes
    )


def test_interleaved_notice_moved_to_end():
    # 1,2,请假,3,123合集,4,5：plan 里请假在合集前（自然位置），但总 TXT 把
    # 独立保留的请假挪到末尾→输出 123合集＋4＋5＋请假，故事开头不出现请假。
    cs = [_cjk(2000, i) for i in range(1, 6)]
    notice = _ch(3, "请假", "今天请假一天")
    coll = _ch(5, "123合集", cs[0] + cs[1] + cs[2])
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), notice, _ch(4, "3", cs[2]), coll,
        _ch(6, "4", cs[3]), _ch(7, "5", cs[4]),
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [notice, coll, chapters[5], chapters[6]]
    meta = _meta(chapter_count=7)
    data, _ = merge_for_output(chapters, meta, "t")
    assert data == _merge_ordered([coll, chapters[5], chapters[6], notice], meta, "t")
    text = data.decode("utf-8")
    assert text.index("今天请假一天") > text.index(cs[4])  # 请假在故事之后


# ---- 修复回归（断链/重叠/番外标题/统一阶段合集）----


def test_collection_title_with_extra_keyword_stays_in_story():
    # P3：合集标题含「番外」但已发生替换→属于故事线，不得挪到末尾；
    # 真正独立的番外（未发生替换）仍挪末尾。
    cs = [_cjk(2000, i) for i in (1, 2, 3)]
    coll = _ch(3, "12合集＋番外", cs[0] + cs[1])
    extra = _ch(5, "番外", _cjk(500, 9))
    chapters = [_ch(1, "1", cs[0]), _ch(2, "2", cs[1]), coll, _ch(4, "3", cs[2]), extra]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll, chapters[3], extra]
    meta = _meta(chapter_count=5)
    data, _ = merge_for_output(chapters, meta, "t")
    assert data == _merge_ordered([coll, chapters[3], extra], meta, "t")
    text = data.decode("utf-8")
    assert text.index(cs[0]) < text.index(cs[2])  # 合集仍在第 3 章之前，未被挪末尾


def test_tail_partial_collection_does_not_drop_chapters():
    # P4：末尾合集只含 1,2,3。锚点定位 倒序确认：6,5,4 未覆盖→跳过（不阻断），
    # 3,2,1 精确覆盖→确认 {1,2,3}，合集替换 1,2,3；4,5,6 仍用原分章补齐（B 直采，
    # 不再归 unconfirmed）。总 TXT 读作 合集＋4＋5＋6，六章正文各一次、不丢章。
    cs = [_cjk(2000, i) for i in range(1, 7)]
    coll = _ch(7, "123合集", "".join(cs[:3]))
    chapters = [_ch(i, str(i), cs[i - 1]) for i in range(1, 7)] + [coll]
    plan = plan_merge(chapters)
    assert plan.unconfirmed == []
    assert [it.chapter for it in plan.items] == [coll, chapters[3], chapters[4], chapters[5]]
    assert plan.items[0].absorbed == [chapters[0], chapters[1], chapters[2]]
    assert plan.items[0].replaced
    data, note = merge_for_output(chapters, _meta(chapter_count=7), "t")
    assert "完整总集" not in note
    text = data.decode("utf-8")
    for c in cs:
        assert c in text  # 4,5,6 不丢


def test_full_collection_at_end_keeps_earlier_extra():
    # P4：末尾完整总集不再快捷采用而丢弃独立番外；
    # 统一覆盖逻辑替换分章，番外挪末尾但仍进总 TXT。
    cs = [_cjk(2000, i) for i in range(1, 7)]
    extra = _ch(4, "番外", _cjk(500, 77))
    coll = _ch(8, "123456合集", "".join(cs))
    chapters = [
        _ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), extra,
        _ch(5, "4", cs[3]), _ch(6, "5", cs[4]), _ch(7, "6", cs[5]), coll,
    ]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [extra, coll]
    meta = _meta(chapter_count=8)
    data, note = merge_for_output(chapters, meta, "t")
    assert data == _merge_ordered([coll, extra], meta, "t")
    assert "完整总集" not in note  # 非单项直接采用（番外仍在 plan 中）
    assert extra.content_bytes.decode("utf-8") in data.decode("utf-8")


# ---- 断链重复正文回归（落盘总 TXT 阅读顺序＋出现次数）----


def test_p1_broken_chain_duplicate_falls_back_to_originals(tmp_path):
    # 样例（B 直采反转）：1,2,3,4,《234合集》(=2+修订3+4),5；第 3 章 2000 字
    # 集中改 41 字。锚点定位 放宽门 d=41<=200 确认第 3 章→倒序确认 {2,3,4}，合集以 2
    # 开头（upper=0）正常吸收。总 TXT 读作 1→2→修订3→4→5，各一次，原 3 被替换；
    # 作者《234合集》原文件仍完整单独保存。旧 A「覆盖拿不准回退原分章」已有意反转。
    c1, c2, c3, c4, c5 = (_cjk(2000, i) for i in (1, 2, 3, 4, 5))
    rev3 = _substitute(c3, random.Random(41).sample(range(2000), 41), 42)
    coll = _ch(5, "234合集", c2 + rev3 + c4)
    chapters = [
        _ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3),
        _ch(4, "4", c4), coll, _ch(6, "5", c5),
    ]
    meta = _meta(chapter_count=6)
    plan = plan_merge(chapters)
    assert plan.uncertain == []
    assert [it.chapter for it in plan.items] == [chapters[0], coll, chapters[5]]
    assert plan.items[1].absorbed == [chapters[1], chapters[2], chapters[3]]
    data, note = merge_for_output(chapters, meta, "t")
    assert "已替换" in note and "234合集" in note
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data)
    text = (tmp_path / "【总集】测试.txt").read_text(encoding="utf-8")
    for c in (c1, c2, rev3, c4, c5):
        assert text.count(c) == 1  # 各出现一次，无重复
    assert c3 not in text  # 原 3 被修订 3 替换
    assert text.index(c1) < text.index(c2) < text.index(rev3) < text.index(c4) < text.index(c5)
    # 作者《234合集》原文件仍完整单独保存。
    assert (tmp_path / "【005】234合集.txt").read_bytes() == (
        "5 234合集\n\n".encode("utf-8") + coll.content_bytes
    )


def test_p1_broken_chain_within_budget_adopts_collection(tmp_path):
    # 对照：修订 40 字（恰好达整章 2% 预算）→3 匹配成功，倒序确认 2,3,4，合集以 2
    # 开头 upper=0→正常吸收。落盘总 TXT 读作 1→2→修订3→4→5，各一次，原 3 被替换。
    c1, c2, c3, c4, c5 = (_cjk(2000, i) for i in (1, 2, 3, 4, 5))
    rev3 = _substitute(c3, random.Random(40).sample(range(2000), 40), 43)
    coll = _ch(5, "234合集", c2 + rev3 + c4)
    chapters = [
        _ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3),
        _ch(4, "4", c4), coll, _ch(6, "5", c5),
    ]
    meta = _meta(chapter_count=6)
    plan = plan_merge(chapters)
    assert plan.uncertain == []
    assert [it.chapter for it in plan.items] == [chapters[0], coll, chapters[5]]
    assert plan.items[1].absorbed == [chapters[1], chapters[2], chapters[3]]
    data, _ = merge_for_output(chapters, meta, "t")
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data)
    text = (tmp_path / "【总集】测试.txt").read_text(encoding="utf-8")
    for c in (c1, c2, rev3, c4, c5):
        assert text.count(c) == 1
    assert c3 not in text  # 原 3 被修订 3 替换
    assert text.index(c1) < text.index(c2) < text.index(rev3) < text.index(c4) < text.index(c5)


# ---- 稀疏索引（仅定位层）＋锚点兜底 ----


def test_match_segment_index_parity():
    # 索引定位与锚点定位对同一批复修订章给出一致匹配（判据同为整章 98%）。
    rng = random.Random(42)
    for _ in range(60):
        p = _cjk(rng.randrange(200, 1500), rng.randrange(100000))
        rev = _substitute(p, rng.sample(range(len(p)), max(1, len(p) // 80)), rng.randrange(100000))
        t = _cjk(30, rng.randrange(100000)) + rev + _cjk(30, rng.randrange(100000))
        idx = _build_fragment_index(t)
        a = _match_segment(p, t, 0, len(t))
        b = _match_segment(p, t, 0, len(t), idx)
        assert (a is None) == (b is None)
        if a is not None:
            assert a == b


def test_vote_starts_any_offset():
    # 索引步长 11，查询必须步长 1：任意偏移（含非 11 倍数）都要投中真实起点。
    # 隔离索引层（不经锚点兜底），步长写错会在此暴露。
    p = _cjk(500, 21)
    for off in (1, 7, 30):
        t = _cjk(off, 22) + p + _cjk(20, 23)
        idx = _build_fragment_index(t)
        assert off in _vote_starts(p, idx, len(t), _budget(len(p)))


def test_index_fallback_complete(monkeypatch):
    # 索引投票被强制清空（模拟低复杂度全跳过）→必须回退锚点扫描仍命中（完备）。
    p = _cjk(2000, 7)
    rev = _substitute(p, random.Random(8).sample(range(2000), 20), 9)
    t = _cjk(100, 10) + rev + _cjk(100, 11)
    idx = _build_fragment_index(t)
    monkeypatch.setattr(merge_mod, "_vote_starts", lambda *a, **kw: [])
    assert _match_segment(p, t, 0, len(t), idx) is not None


def test_index_threshold_small_collection(monkeypatch):
    # 小合集（< _INDEX_MIN_CHARS）不建索引，idx=None 走锚点。
    calls = {"n": 0}
    real = merge_mod._build_fragment_index

    def spy(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(merge_mod, "_build_fragment_index", spy)
    cs = [_cjk(2000, i) for i in (1, 2, 3)]
    coll = _ch(4, "123合集", "".join(cs))
    chapters = [_ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll]
    plan_merge(chapters)
    assert calls["n"] == 0  # 6000 字 < 50000，不建索引


def test_repeated_afterword_divider_performance():
    # 评论验收重点：重复后记/分隔线下的长篇性能＋正确性。30 章共享 2000 字后记
    # ＋低复杂度分隔线，合集含 1% 修订正文；索引跳过高命中片段仍靠独有正文覆盖全部。
    afterword = _cjk(2000, 999)
    divider = "＝＝＝＝＝＝＝＝＝＝\n" * 30
    bodies = [_cjk(8000, i) for i in range(1, 31)]
    chapters = [_ch(i, str(i), bodies[i - 1] + afterword + divider) for i in range(1, 31)]
    rev = [_substitute(b, random.Random(500 + i).sample(range(8000), 80), 600 + i)
           for i, b in enumerate(bodies)]
    coll = _ch(31, "1-30合集", "".join(rb + afterword + divider for rb in rev))
    start = time.perf_counter()
    plan = plan_merge(chapters + [coll])
    assert time.perf_counter() - start < 15.0
    assert plan.items[-1].chapter is coll
    assert len(plan.items[-1].absorbed) == 30  # 全部覆盖，无漏判


def test_illustration_failure_prompt_preserved_in_output():
    # 规则 3：阶段合集里的插图获取失败提示按原文拼入总 TXT。
    c1 = _cjk(500, 1)
    prompt = "【插图获取失败: 原图 9 请求超时或网络异常】"
    coll = _ch(2, "1合集", c1 + prompt)
    chapters = [_ch(1, "1", c1), coll]
    data, _ = merge_for_output(chapters, _meta(chapter_count=2), "t")
    assert prompt.encode("utf-8") in data


def test_large_collection_uses_index(monkeypatch):
    # 大合集（>= _INDEX_MIN_CHARS）建索引加速；输出与无索引一致。
    cs = [_cjk(20000, i) for i in (1, 2, 3)]
    coll = _ch(4, "123合集", "".join(cs))
    chapters = [_ch(1, "1", cs[0]), _ch(2, "2", cs[1]), _ch(3, "3", cs[2]), coll]
    calls = {"n": 0}
    real = merge_mod._build_fragment_index

    def spy(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(merge_mod, "_build_fragment_index", spy)
    plan = plan_merge(chapters)
    assert calls["n"] >= 1  # 60000 字 >= 50000，建索引
    assert plan.items[0].chapter is coll
    assert plan.items[0].absorbed == chapters[:3]


# ---- 90% 入口筛选、首尾锚点定位、章间番外、番外原文逐字节----


def _paras(n_lines, seed, width=100):
    """带全角缩进与 CRLF 的原文段落（归一化后每行 width 字）。"""
    return "".join("　　" + _cjk(width, seed * 1000 + i) + "\r\n" for i in range(n_lines))


@pytest.mark.parametrize("title", ["23合集", "整理稿"])
def test_keywordless_reorganized_text_confirms_two_chapters(tmp_path, title):
    # 同一份 4,000 字正文（第 2 章＋修订后第 3 章），前两篇普通分章合计 4,000 字：
    # 带关键词与改名《整理稿》都应确认 {2,3}，总 TXT 不重复拼入。
    c1, c2, c3 = (_cjk(2000, i) for i in (51, 52, 53))
    rev3 = _substitute(c3, random.Random(54).sample(range(2000), 41), 55)
    coll = _ch(4, title, c2 + rev3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[0], coll]
    assert plan.items[1].absorbed == [chapters[1], chapters[2]]
    data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    text = data.decode("utf-8")
    assert text.count(c1) == 1 and text.count(c2) == 1 and text.count(rev3) == 1
    assert c3 not in text
    assert extras == []


@pytest.mark.parametrize("new_mid_len", [1600, 1000, 2600])
def test_anchor_head_tail_anchors_confirm_rewritten_middle(tmp_path, new_mid_len):
    # 发布序 1,2,3,4,《234合集》,5：第 4 章 2,000 字，保留首尾各 200 字、中间换成新正文。
    # 应确认 {2,3,4}，总 TXT 为 1 →《234合集》→ 5，新版 4 只出现一次，不生成番外副本。
    c1, c2, c3, c4, c5 = (_cjk(2000, i) for i in (61, 62, 63, 64, 65))
    new4 = c4[:200] + _cjk(new_mid_len, 66) + c4[-200:]
    coll = _ch(5, "234合集", c2 + c3 + new4)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), _ch(4, "4", c4),
                coll, _ch(6, "5", c5)]
    meta = _meta(chapter_count=6)
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[0], coll, chapters[5]]
    assert plan.items[1].absorbed == [chapters[1], chapters[2], chapters[3]]
    data, _note, extras = merge_for_output_full(chapters, meta, "t")
    assert extras == []
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data, extra_bytes=extras)
    text = (tmp_path / "【总集】测试.txt").read_text(encoding="utf-8")
    for c in (c1, c2, c3, new4, c5):
        assert text.count(c) == 1
    assert c4 not in text
    assert text.index(c1) < text.index(c2) < text.index(new4) < text.index(c5)
    assert not list(tmp_path.glob("【番外*"))
    assert (tmp_path / "【005】234合集.txt").exists()  # 作者合集原文件照常保存


def test_anchor_unmatched_chapter_does_not_stop_others():
    # 某章未命中继续查其他章：第 3 章在合集中彻底重写（零可定位片段），2、4 仍确认。
    c1, c2, c3, c4 = (_cjk(2000, i) for i in (67, 68, 69, 70))
    coll = _ch(5, "234合集", c2 + _cjk(2000, 71) + c4)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), _ch(4, "4", c4), coll]
    plan = plan_merge(chapters)
    assert plan.items[-1].chapter is coll
    assert plan.items[-1].absorbed == [chapters[1], chapters[3]]


def test_anchor_truncated_chapter_tail_confirmed_one_end():
    # 章尾在合集里缺失（只收了第 2 章前 80%）：章首对齐、对上 80% ≥ 65% → 认定 {1,2}，
    # 总 TXT 不再补原第 2 章；章尾一侧不可信，不切番外；提示写明章尾未找到的字数。
    c1, c2 = _cjk(1000, 72), _cjk(1000, 73)
    coll = _ch(3, "12合集", c1 + c2[:800])
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), coll]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == [chapters[0], chapters[1]]
    assert plan.items[0].extra_spans == []
    assert plan.items[0].partial == [(chapters[1], 0, 200)]
    data, note, extras = merge_for_output_full(chapters, _meta(chapter_count=3), "t")
    assert extras == []
    assert "「2」章尾约 200 字未找到" in note and "原分章文件已保留" in note
    assert data.decode("utf-8").count(c2[:800]) == 1


def test_inter_chapter_extra_copied_byte_exact(tmp_path):
    # 《123合集》在第 2、3 章间插入 500 字：两侧边界确认后复制为番外副本，
    # 保留行首全角缩进与 CRLF，与构造时预先记录的原文字节逐字节全等。
    c1, c2, c3 = _paras(20, 81), _paras(20, 82), _paras(20, 83)
    extra = _paras(5, 84)
    expected = extra.encode("utf-8")
    coll = _ch(4, "123合集", c1 + c2 + extra + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    meta = _meta(chapter_count=4)
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == chapters[:3]
    data, _note, extras = merge_for_output_full(chapters, meta, "t")
    assert extras == [expected]
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data, extra_bytes=extras)
    assert (tmp_path / "【番外】测试.txt").read_bytes() == expected
    assert (tmp_path / "【004】123合集.txt").read_bytes().endswith(coll.content_bytes)
    assert data.endswith(coll.content_bytes + b"\n")   # 固定【总集】直接采用作者合集


def test_tail_extra_keeps_indent_and_crlf(tmp_path):
    # 卷末 500 字番外开头两个全角缩进、CRLF 换行：副本逐字节全等，不丢缩进。
    c1, c2, c3 = _paras(20, 85), _paras(20, 86), _paras(20, 87)
    extra = _paras(5, 88)
    coll = _ch(4, "123合集", c1 + c2 + c3 + extra)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == [extra.encode("utf-8")]


def test_inter_and_tail_extras_saved_separately(tmp_path):
    # 章间与卷末各一段番外：分别保存为【番外】与【番外2】，各自逐字节全等；
    # 不足 100 字的章间短段（如标题行）随合集保留，不另存。
    c1, c2, c3 = _paras(20, 89), _paras(20, 90), _paras(20, 91)
    mid, tail = _paras(3, 92, width=40), _paras(2, 93, width=60)   # 120 字、120 字
    short = "　　" + _cjk(99, 94) + "\r\n"                           # 99 字
    coll = _ch(4, "123合集", c1 + short + c2 + mid + c3 + tail)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    meta = _meta(chapter_count=4)
    data, _note, extras = merge_for_output_full(chapters, meta, "t")
    assert extras == [mid.encode("utf-8"), tail.encode("utf-8")]
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data, extra_bytes=extras)
    assert (tmp_path / "【番外】测试.txt").read_bytes() == mid.encode("utf-8")
    assert (tmp_path / "【番外2】测试.txt").read_bytes() == tail.encode("utf-8")


def _lines(text, width=100, crlf=True):
    """把归一化正文按 width 字分行，加全角缩进与换行（模拟真实分段格式）。"""
    eol = "\r\n" if crlf else "\n"
    return "".join("　　" + text[i:i + width] + eol for i in range(0, len(text), width))


def test_inter_chapter_extra_cut_exact_with_edited_edges():
    # 30 组：第 2 章章尾、第 3 章章首各有零星改字（带自然分段），并列切点取落在换行
    # 处的那个，番外仍逐字节切准。
    meta = _meta(chapter_count=4)
    for seed in range(30):
        rng = random.Random(3000 + seed)
        b1, b2, b3 = (_cjk(2000, 300 + seed * 3 + i) for i in range(3))
        rev2 = _substitute(b2, rng.sample(range(1950, 2000), 3), 4000 + seed)
        rev3 = _substitute(b3, rng.sample(range(0, 50), 3), 5000 + seed)
        extra = _lines(_cjk(500, 6000 + seed))
        coll = _ch(4, "123合集", _lines(b1) + _lines(rev2) + extra + _lines(rev3))
        chapters = [_ch(1, "1", _lines(b1)), _ch(2, "2", _lines(b2)),
                    _ch(3, "3", _lines(b3)), coll]
        plan = plan_merge(chapters)
        assert plan.items[0].absorbed == chapters[:3], f"seed {seed}"
        _data, _note, extras = merge_for_output_full(chapters, meta, "t")
        assert extras == [extra.encode("utf-8")], f"seed {seed} 番外切点偏位"


def test_ambiguous_edge_without_line_break_not_cut():
    # 纯汉字无换行：章尾删 1、2 字与改 1、2 字单看文本分不出，并列切点没有换行可依，
    # 该侧不可信——不切番外（不吞番外开头），第 2 章仍认定（章首对齐、对上 ≥ 65%）。
    c1, c2, c3 = (_cjk(2000, i) for i in (111, 112, 113))
    extra = _cjk(500, 114)
    for k in (1, 2):
        coll = _ch(4, "123合集", c1 + c2[:-k] + extra + c3)
        chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
        plan = plan_merge(chapters)
        assert plan.items[0].absorbed == chapters[:3]
        _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
        assert extras == []


def test_long_ordinary_chapter_passes_gate_but_kept():
    # 特别长的普通章过了 90% 门，但正文查不到已发表分章：整篇保留、不生成番外，
    # 且之后的合集仍可把它当普通分章吸收。
    c1, c2, c3 = _cjk(1000, 95), _cjk(1000, 96), _cjk(3000, 97)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3)]
    plan = plan_merge(chapters)
    assert len(plan.items) == 3 and not any(it.replaced for it in plan.items)
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=3), "t")
    assert extras == []
    coll = _ch(4, "1-3合集", c1 + c2 + c3)
    plan = plan_merge(chapters + [coll])
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == chapters


def test_short_chapter_confirmed_between_neighbors():
    # 短章（不足 100 字）只在已确认邻章之间精确查找。
    c1, c3 = _cjk(2000, 98), _cjk(2000, 99)
    chapters = [_ch(1, "1", c1), _ch(2, "2", "待续。"), _ch(3, "3", c3),
                _ch(4, "合集", c1 + "待续。" + c3)]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[3]]
    assert plan.items[0].absorbed == chapters[:3]


# ---- 认定与切番外解耦、番外防误切、换行定切点、整行规则 ----


@pytest.mark.parametrize("k", [5, 20, 150])
def test_deleted_chapter_tail_afterword_confirmed(k):
    # 编合集时删掉单发第 2 章章尾 k 字（作者的话/下章预告）：仍认定 {1,2,3}，总 TXT
    # 不重复补第 2 章，也不把第 2 章导出成番外；提示写明章尾未找到。
    b1, b2, b3 = (_cjk(2000, i) for i in (121, 122, 123))
    c1, c2, c3 = _lines(b1), _lines(b2), _lines(b3)
    coll = _ch(4, "123合集", c1 + _lines(b2[:-k]) + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == chapters[:3]
    data, note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []
    assert "章尾" in note and "未找到" in note
    assert data.decode("utf-8").count(b2[:100]) == 1


def test_deleted_afterword_followed_by_extra_not_cut():
    # 删掉第 2 章 150 字后记、后面又跟 500 字番外：第 2 章认定，但章尾一侧不可信，
    # 番外整段随合集保留（不硬切），更不会把第 2 章正文切出去。
    b1, b2, b3 = (_cjk(2000, i) for i in (131, 132, 133))
    extra = _lines(_cjk(500, 134))
    coll = _ch(4, "123合集", _lines(b1) + _lines(b2[:-150]) + extra + _lines(b3))
    chapters = [_ch(1, "1", _lines(b1)), _ch(2, "2", _lines(b2)),
                _ch(3, "3", _lines(b3)), coll]
    plan = plan_merge(chapters)
    assert plan.items[0].absorbed == chapters[:3]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


@pytest.mark.parametrize("k", [1, 2])
def test_deleted_tail_chars_with_line_break_cut_exact(k):
    # 带换行时章尾删 1、2 字：并列切点中唯一落在换行处的就是真边界，番外逐字节切准。
    b1, b2, b3 = (_cjk(2000, i) for i in (141, 142, 143))
    extra = _lines(_cjk(500, 144))
    coll = _ch(4, "123合集", _lines(b1) + _lines(b2[:-k]) + extra + _lines(b3))
    chapters = [_ch(1, "1", _lines(b1)), _ch(2, "2", _lines(b2)),
                _ch(3, "3", _lines(b3)), coll]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == [extra.encode("utf-8")]


def test_deleted_head_chars_with_line_break_cut_exact():
    # 对称：第 3 章章首删 2 字，番外在第 3 章之前，仍逐字节切准。
    b1, b2, b3 = (_cjk(2000, i) for i in (145, 146, 147))
    extra = _lines(_cjk(500, 148))
    coll = _ch(4, "123合集", _lines(b1) + _lines(b2) + extra + _lines(b3[2:]))
    chapters = [_ch(1, "1", _lines(b1)), _ch(2, "2", _lines(b2)),
                _ch(3, "3", _lines(b3)), coll]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == [extra.encode("utf-8")]


def test_truly_skipped_chapter_kept():
    # 合集真的只收 1、3（第 2 篇是支线）：第 2 篇零锚点，不认定，原篇保留，不生成番外。
    c1, c2, c3 = (_cjk(2000, i) for i in (151, 152, 153))
    coll = _ch(4, "13合集", c1 + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [chapters[1], coll]
    assert plan.items[1].absorbed == [chapters[0], chapters[2]]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


@pytest.mark.parametrize("piece", ["recap", "partial"])
def test_unconfirmed_published_text_not_cut_as_extra(piece):
    # 1、3 之间夹着第 2 章的前情提要（10%）或半截正篇（40%）：第 2 章证据不够、不认定，
    # 但这段含已发表正文的 14 字片段，不得导出成番外，整段随合集保留。
    c1, c2, c3 = (_cjk(2000, i) for i in (161, 162, 163))
    middle = c2[:200] if piece == "recap" else c2[:800]
    coll = _ch(4, "123合集", c1 + middle + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert plan.items[-1].absorbed == [chapters[0], chapters[2]]
    assert chapters[1] in [it.chapter for it in plan.items]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


def test_published_independent_work_in_gap_not_cut():
    # 合集收录了单独发表的番外篇：它已是独立文件，不再另存为【番外】副本。
    c1, c2 = _cjk(2000, 171), _cjk(2000, 172)
    side = _cjk(600, 173)
    coll = _ch(4, "合集", c1 + side + c2)
    chapters = [_ch(1, "1", c1), _ch(2, "番外篇", side), _ch(3, "2", c2), coll]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


@pytest.mark.parametrize("after", ["\r\n", "\r\n\r\n", "\r\n\r\n\r\n"])
def test_inter_chapter_extra_keeps_own_line_end_only(after):
    # 整行规则：c2 + CRLF + 番外 + 空行若干 + c3 → 番外加它自己的一个 CRLF，多余空行剥离。
    c1, c2, c3 = (_cjk(2000, i) for i in (181, 182, 183))
    extra = "　　" + _cjk(250, 184) + "\r\n" + "　　" + _cjk(250, 185)
    coll = _ch(4, "123合集", c1 + "\r\n" + c2 + "\r\n" + extra + after + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == [extra.encode("utf-8") + b"\r\n"]
    assert len(extras[0]) == len(extra.encode("utf-8")) + 2


def test_tail_extra_trailing_blank_lines_stripped():
    # 卷末同一规则：保留番外自身行尾换行，剥离其后的多余空行；没有换行则止于末字。
    c1, c2, c3 = (_cjk(2000, i) for i in (186, 187, 188))
    extra = "　　" + _cjk(300, 189)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3)]
    for tail, expected in ((extra + "\n\n\n", extra + "\n"), (extra, extra)):
        coll = _ch(4, "123合集", c1 + c2 + c3 + "\n" + tail)
        _data, _note, extras = merge_for_output_full(chapters + [coll],
                                                     _meta(chapter_count=4), "t")
        assert extras == [expected.encode("utf-8")]


def test_invalid_utf8_collection_skips_extra():
    # 合集原文不是合法 UTF-8（例如截断的 4 字节字符，replace 解码后字节数恰好相同）：
    # 切点映射不可信，番外整段随合集保留。
    c1, c2, c3 = (_cjk(2000, i) for i in (191, 192, 193))
    raw = (c1 + c2 + c3).encode("utf-8") + b"\xf0\x9f\x98" + _cjk(300, 194).encode("utf-8")
    assert len(raw.decode("utf-8", errors="replace").encode("utf-8")) == len(raw)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3),
                Chapter("4", "123合集", raw)]
    plan = plan_merge(chapters)
    assert plan.items[0].absorbed == chapters[:3]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


# ---- 双轴去重、精修后重检门槛、跨行吞字、来源池、展开字符切点 ----


def test_covered_dedupes_both_axes():
    # 原章内同一段 60 字出现两次、合集只有「首 20 + 60 + 尾 20」= 100 字对应证据：
    # 双轴去重后只计 100/1000 < 15%，不认定，原第 2 章中段留在总 TXT。
    h, x, mid, t = _cjk(20, 201), _cjk(60, 202), _cjk(840, 203), _cjk(20, 204)
    c1, c3 = _cjk(2000, 205), _cjk(2000, 206)
    c2 = h + x + mid + x + t
    coll = _ch(4, "123合集", c1 + h + x + t + _cjk(900, 207) + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert plan.items[-1].absorbed == [chapters[0], chapters[2]]
    data, _ = merge_for_output(chapters, _meta(chapter_count=4), "t")
    assert data.decode("utf-8").count(mid) == 1
    assert merge_mod._covered([merge_mod._Run(0, 0, 80), merge_mod._Run(920, 20, 80)]) == 100


def _recap_case(rewrite_middle):
    # 第 2 章开头近似复述第 1 章末句（无 14 字精确片段），合集删掉这段复述：初查章首
    # 能借第 1 章章尾对齐，邻章精修后章首不可信。
    c1 = _cjk(2000, 211)
    recap = list(c1[-60:])
    for i in range(11, 60, 12):
        recap[i] = chr(0x4E00 + (ord(recap[i]) - 0x4E00 + 7) % 2500)
    body = _cjk(940, 212)
    c2 = "".join(recap) + body
    in_coll = body[:100] + _cjk(700, 213) + body[-140:] if rewrite_middle else body
    c3 = _cjk(2000, 214)
    coll = _ch(4, "123合集", c1 + in_coll + c3)
    return [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]


def test_refined_edge_rechecks_share_threshold():
    # 精修后只剩一端对齐、证据约 24% < 65%：从确认清单剔除，原第 2 章保留。
    chapters = _recap_case(rewrite_middle=True)
    plan = plan_merge(chapters)
    assert plan.items[-1].absorbed == [chapters[0], chapters[2]]
    assert chapters[1] in [it.chapter for it in plan.items]


def test_refined_edge_reports_missing_head():
    # 同样精修后章首不可信，但对上 94% ≥ 65%：仍认定，提示写明章首约 60 字未找到。
    chapters = _recap_case(rewrite_middle=False)
    plan = plan_merge(chapters)
    assert plan.items[0].absorbed == chapters[:3]
    assert plan.items[0].partial == [(chapters[1], 60, 0)]
    _data, note, _extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert "「2」章首约 60 字未找到" in note


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_cut_crossing_line_into_middle_not_trusted(eol):
    # 合集删掉第 2 章章尾「完了」，下一行番外以「好了」开头：吞掉「好了」编辑距离更低，
    # 但切点跨过换行落在下一行中间 → 该侧不可信，番外整段随合集保留，不缺字。
    b1, b3 = _cjk(1000, 221), _cjk(1000, 223)
    b2 = _cjk(998, 222) + "完了"
    fmt = lambda t: "".join("　　" + t[i:i + 100] + eol for i in range(0, len(t), 100))
    extra = "　　好了" + _cjk(300, 224) + eol
    coll = _ch(4, "123合集", fmt(b1) + fmt(b2[:-2]) + extra + fmt(b3))
    chapters = [_ch(1, "1", fmt(b1)), _ch(2, "2", fmt(b2)), _ch(3, "3", fmt(b3)), coll]
    plan = plan_merge(chapters)
    assert plan.items[0].absorbed == chapters[:3]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


def test_unconfirmed_keyword_candidate_text_not_cut_as_extra():
    # 早先的《设定合集》没匹配上任何分章（关键词候选未认定），其正文出现在之后
    # 《全文》的章间：属于已发表作品，不导出成番外。
    c1, c2, c3, c4 = (_cjk(2000, 230 + i) for i in range(4))
    setting = _cjk(600, 235)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "设定合集", setting),
                _ch(4, "3", c3), _ch(5, "4", c4),
                _ch(6, "全文", c1 + c2 + setting + c3 + c4)]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=6), "t")
    assert extras == []


def test_cut_inside_nfkc_expanded_char_not_copied():
    # 单发第 2 章以 ff 结尾，合集写成连字 ﬃ（ff+i 是同一个原文字符）后接番外：
    # 切点落在这个字符展开的中间，副本会脱落连字 → 不切，整段随合集保留。
    c1, c3 = _cjk(2000, 241), _cjk(2000, 243)
    c2 = _cjk(1998, 242) + "ff"
    coll = _ch(4, "123合集", c1 + c2[:-2] + "ﬃ" + _cjk(300, 244) + c3)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    plan = plan_merge(chapters)
    assert plan.items[0].absorbed == chapters[:3]
    _data, _note, extras = merge_for_output_full(chapters, _meta(chapter_count=4), "t")
    assert extras == []


# ---- 锚点定位 直采验收规格与已知限制（待实现）----


# ---- 锚点定位 直采（选项 B）验收规格与已知限制（已实现）----
#
# 本节把已敲定的语义写成可执行规格。锚点定位 直采已在 merge.py 落地：
#   * test_anchor_acceptance_normal_revision_41char 摘 xfail 转绿（验收①）；
#   * 旧 test_p1_broken_chain_duplicate_falls_back_to_originals /
#     test_revised_first_chapter_breaks_coverage_chain / test_s7_order_mismatch_and_partial /
#     test_keyword_title_but_not_full_collection_kept(b) 的 A 断言已同步反转为 B 期望；
#   * test_anchor_double_quote_equal_length_not_misconfirmed 回归守卫（放到
#     第 3 篇并经过 _anchor_locate：首尾对齐但只对上 ~10.1% < 15%，不认定）；
#   * test_anchor_acceptance_extra_copy_500_byte_exact 摘 skip 补全（验收②，保留3；
#     30 组样例带自然分段，番外副本为列表）；
#   * 整篇改写去重为已知限制，仍 skip。


def test_anchor_acceptance_normal_revision_41char(tmp_path):
    # 验收①：发布序 1,2,3,4,《234合集》,5；合集=2+3+修订4（2000 字集中改 41 字）。
    # 锚点定位 确认 {2,3,4} → 总 TXT 读作 1→《234合集》→5，原 4 被修订 4 替换、各章一次。
    c1, c2, c3, c4, c5 = (_cjk(2000, i) for i in (1, 2, 3, 4, 5))
    rev4 = _substitute(c4, random.Random(41).sample(range(2000), 41), 42)
    coll = _ch(5, "234合集", c2 + c3 + rev4)
    chapters = [
        _ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3),
        _ch(4, "4", c4), coll, _ch(6, "5", c5),
    ]
    meta = _meta(chapter_count=6)
    plan = plan_merge(chapters)
    assert plan.uncertain == [] and plan.unconfirmed == []
    assert [it.chapter for it in plan.items] == [chapters[0], coll, chapters[5]]
    assert plan.items[1].absorbed == [chapters[1], chapters[2], chapters[3]]
    data, _ = merge_for_output(chapters, meta, "t")
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data)
    text = (tmp_path / "【总集】测试.txt").read_text(encoding="utf-8")
    for c in (c1, c2, c3, rev4, c5):
        assert text.count(c) == 1
    assert c4 not in text  # 原 4 被修订 4 替换
    assert text.index(c1) < text.index(c2) < text.index(c3) < text.index(rev4) < text.index(c5)


def test_anchor_double_quote_equal_length_not_misconfirmed():
    # 回归守卫：原章/新章等长 2000，新章首尾各引旧章 101 字。
    # 放到第 3 篇、标题带关键词，真正经过 _anchor_locate：锚点链首尾都对齐，但去重后
    # 只对上 202/2000≈10.1% < 15%，不认定，原章不被挤出总 TXT。
    # 已知限制：15% 只是把线划在这里——首尾各引 ≥ 7.5% 的同构造仍会被认定，单看
    # 文本与「首尾保留、中间重写」无法区分（真实样本出现时再定）。
    old = _cjk(2000, 71)
    new = old[:101] + _cjk(1798, 72) + old[-101:]
    old_norm = _normalize_for_match(old)
    new_norm = _normalize_for_match(new)
    assert _match_segment(old_norm, new_norm, 0, len(new_norm)) is None
    chapters = [_ch(1, "1", old), _ch(2, "2", _cjk(2000, 73)), _ch(3, "新篇合集", new)]
    plan = plan_merge(chapters)
    assert not any(it.replaced for it in plan.items)
    assert plan.unconfirmed == [chapters[2]] and plan.uncertain == []


def test_anchor_acceptance_extra_copy_500_byte_exact(tmp_path):
    # 验收②（保留3）：合集=1+2+3+卷末 500 字番外，锚点定位 确认 {1,2,3}，末确认章 3
    # 结束位置后的剩余≥100 归一化字符 → 逐字节复制为独立番外副本文件（无标题包裹）。
    # expected 在构造时预先记录；多切一个章尾字/少切一个缩进都会被逐字节比对发现。
    c1, c2, c3 = (_cjk(2000, i) for i in (1, 2, 3))
    extra = _cjk(500, 102)
    expected = extra.encode("utf-8")          # 构造时预先记录的原文字节
    coll = _ch(4, "123合集", c1 + c2 + c3 + extra)
    chapters = [_ch(1, "1", c1), _ch(2, "2", c2), _ch(3, "3", c3), coll]
    meta = _meta(chapter_count=4)
    plan = plan_merge(chapters)
    assert [it.chapter for it in plan.items] == [coll]
    assert plan.items[0].absorbed == chapters[:3]
    data, _note, extra_bytes = merge_for_output_full(chapters, meta, "t")
    assert extra_bytes == [expected]          # 逐字节，无标题包裹（番外副本列表）
    _write_outputs(tmp_path, meta, chapters, "t", merged_bytes=data, extra_bytes=extra_bytes)
    assert (tmp_path / "【番外】测试.txt").read_bytes() == expected
    # 入选合集原文已含番外，随合集读到一次；总 TXT 仍为完整合集（直接采用）。
    assert data.endswith(coll.content_bytes + b"\n")

    # 30 组散布修订样例：末确认章 3 改 41 字（等长）。样例带自然分段（全角
    # 缩进＋CRLF，与真实正文一致）：章尾末字被改时「改 1 字」与「删 1 字＋番外」代价
    # 并列，单看文本分不出，取唯一落在原文换行处的切点；纯汉字无换行的并列切点改为
    # 保守不切（见 test_ambiguous_edge_without_line_break_not_cut）。
    for seed in range(30):
        b1, b2, b3 = (_cjk(2000, i) for i in (1, 2, 3))
        extra = _lines(_cjk(500, 200 + seed))
        expected = extra.encode("utf-8")
        rev3 = _substitute(b3, random.Random(seed).sample(range(2000), 41), 1000 + seed)
        coll = _ch(4, "123合集", _lines(b1) + _lines(b2) + _lines(rev3) + extra)
        chapters = [_ch(1, "1", _lines(b1)), _ch(2, "2", _lines(b2)),
                    _ch(3, "3", _lines(b3)), coll]
        _data, _note, extra_bytes = merge_for_output_full(chapters, meta, "t")
        assert extra_bytes == [expected], f"seed {seed} 番外切点偏位"


@pytest.mark.skip(
    reason="已知限制（反例，去重留待手动选篇/合并）：发布序 1,2,3,4,《234合集》,5，"
    "单发全在；合集=2+3+彻底重写4（零可匹配片段），锚点定位 只确认 {2,3}。"
    "整篇拼入＋补原4 → 第4章读到重写版与原版两次。当前代码走 unconfirmed 回退、行为不同；"
    "去重规则未定，先记录构造样例，不作断言以免把重复 bless 成正确。"
    "作者合集与所有单发仍完整保存；卷末剩余≥100 归一化字符按已定规则复制为番外副本。"
)
def test_anchor_known_limitation_full_rewrite_duplication():
    # 构造样例（待定去重规则后再断言）：
    #   c1..c5 = _cjk(2000, i); rewritten4 = _cjk(2000, 999)  # 与 c4 零可匹配片段
    #   coll = _ch(5, "234合集", c2 + c3 + rewritten4)
    #   chapters = [1,2,3,4,coll,5]
    #   锚点定位 确认 {2,3}；整篇拼入 + 补原4 → 重写4 与 原4 并存（已知限制）。
    pass
