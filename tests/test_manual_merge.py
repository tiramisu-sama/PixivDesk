"""手动合并测试：扫描分类、编码、去重、合并字节精确、原子发布、排序模型。

全程离线：autouse fixture 封死 socket 连接。目录只用 tmp_path，不读写用户目录。
"""

import errno
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from pixivdesk.core import manual_merge as mm
from pixivdesk.core.manual_merge import (
    EntryKind,
    ManualMergeError,
    MergeSelectionModel,
    merge_manual,
    publish_collection,
    run_manual_merge,
    scan_library,
)
from pixivdesk.core.merge import Chapter, _merge_ordered, merge_in_order, render_header
from pixivdesk.core.filenames import (
    MARKER_NAME,
    prefixed_name,
    safe_name,
    safe_work_title,
    write_marker,
)
from pixivdesk.core.models import WorkMeta, WorkType


def _u8(text):
    return text.encode("utf-8")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("manual_merge 测试禁止联网")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def _meta(title="测试作品", author="作者", work_id="600001", count=3):
    return WorkMeta(WorkType.SERIES, work_id, title, author, count)


def _write_chapter(directory, name, number, title, body, trash=False):
    parent = directory / ".trash" if trash else directory
    parent.mkdir(parents=True, exist_ok=True)
    path = parent / name
    path.write_bytes(_u8(f"{number} {title}\n\n") + body)
    return path


def _series_dir(tmp_path, title="测试作品", work_id="600001", author="作者"):
    d = tmp_path / title
    d.mkdir()
    write_marker(d, WorkMeta(WorkType.SERIES, work_id, title, author, 3))
    return d


def _snapshot(directory):
    out = {}
    for p in sorted(directory.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(directory))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _group(scan, key):
    return next(g for g in scan.groups if g.key == key)


# ---- 1. 混合目录分类与跳过 ----

def test_mixed_directory_classification_and_skipped(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文1"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("正文2"))
    (d / "【总集】测试作品.txt").write_bytes(_u8("# PixivDesk 导出\n旧总集"))
    (d / "【番外】测试作品.txt").write_bytes(_u8("番外正文"))
    (d / "【番外2】测试作品.txt").write_bytes(_u8("番外2正文"))
    (d / ".tmp-x.txt").write_bytes(b"temp")
    (d / ".hidden.txt").write_bytes(b"hidden")
    (d / "notes.md").write_bytes(b"# md")
    (d / "subdir").mkdir()
    link = d / "link.txt"
    link.symlink_to(d / "【001】a.txt")

    scan = scan_library(d)
    keys = {g.key for g in scan.groups}
    assert ("ch", 1) in keys and ("ch", 2) in keys
    assert ("extra", 1) in keys and ("extra", 2) in keys
    assert _group(scan, ("ch", 1)).kind is EntryKind.CHAPTER
    assert _group(scan, ("extra", 1)).kind is EntryKind.EXTRA
    assert all(g.kind is not EntryKind.COLLECTION for g in scan.groups)
    assert (d / "【总集】测试作品.txt") in scan.collections
    skipped_paths = {p for p, _ in scan.skipped}
    assert link in skipped_paths
    assert (d / "notes.md") in skipped_paths
    assert (d / "subdir") in skipped_paths
    assert (d / ".tmp-x.txt") in skipped_paths
    assert (d / ".hidden.txt") in skipped_paths
    reasons = dict(scan.skipped)
    assert reasons[link] == "符号链接"
    assert reasons[d / "notes.md"] == "非 TXT 文件"
    assert reasons[d / "subdir"] == "非普通文件"


# ---- 2. 拆标题行，正文逐字节 ----

def test_heading_split_byte_exact(tmp_path):
    d = _series_dir(tmp_path)
    body = _u8("第一行\r\n第二行")
    (d / "【001】短标题.txt").write_bytes(_u8("1 很长的原始标题\n\n") + body)
    scan = scan_library(d)
    v = _group(scan, ("ch", 1)).versions[0]
    assert v.number == "1"
    assert v.title == "很长的原始标题"
    assert v.body == body


# ---- 3. 不拆标题行的三种情况 ----

def test_heading_not_split_number_mismatch(tmp_path):
    d = _series_dir(tmp_path)
    raw = _u8("2 别的标题\n\n正文")
    (d / "【001】文件名标题.txt").write_bytes(raw)
    v = _group(scan_library(d), ("ch", 1)).versions[0]
    assert v.number == "001"
    assert v.title == "文件名标题"
    assert v.body == raw


def test_heading_not_split_no_blank_line(tmp_path):
    d = _series_dir(tmp_path)
    raw = _u8("1 标题\n正文没有空行")
    (d / "【001】文件名标题.txt").write_bytes(raw)
    v = _group(scan_library(d), ("ch", 1)).versions[0]
    assert v.title == "文件名标题"
    assert v.body == raw


def test_heading_not_split_crlf(tmp_path):
    d = _series_dir(tmp_path)
    raw = _u8("1 标题\r\n\r\n正文")
    (d / "【001】文件名标题.txt").write_bytes(raw)
    v = _group(scan_library(d), ("ch", 1)).versions[0]
    assert v.title == "文件名标题"
    assert v.body == raw


# ---- 4. .trash 版本归组 ----

def test_trash_versions_grouped(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("相同正文"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("相同正文"), trash=True)
    _write_chapter(d, "【002】b (2).txt", "2", "b", _u8("相同正文"), trash=True)
    g = _group(scan_library(d), ("ch", 2))
    assert len(g.versions) == 1
    assert len(g.versions[0].files) == 3


# ---- 5. 去重与版本顺序 ----

def test_dedup_and_version_order(tmp_path):
    d = _series_dir(tmp_path)
    top = _write_chapter(d, "【002】b.txt", "2", "b", _u8("当前正文"))
    h1 = _write_chapter(d, "【002】b.txt", "2", "b", _u8("当前正文"), trash=True)
    h2 = _write_chapter(d, "【002】b (2).txt", "2", "b", _u8("当前正文"), trash=True)
    h3 = _write_chapter(d, "【002】b (3).txt", "2", "b", _u8("不同历史正文"), trash=True)
    os.utime(h1, (1000, 1000))
    os.utime(h2, (1000, 1000))
    os.utime(h3, (2000, 2000))
    os.utime(top, (3000, 3000))
    g = _group(scan_library(d), ("ch", 2))
    assert len(g.versions) == 2
    cur, hist = g.versions
    assert cur.is_current and len(cur.files) == 3
    assert not hist.is_current and hist.body == _u8("不同历史正文")
    assert g.versions[0].is_current


def test_history_only_versions_mtime_order(tmp_path):
    d = _series_dir(tmp_path)
    old = _write_chapter(d, "【003】c.txt", "3", "c", _u8("旧"), trash=True)
    new = _write_chapter(d, "【003】c (2).txt", "3", "c", _u8("新"), trash=True)
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    g = _group(scan_library(d), ("ch", 3))
    assert not g.default_checked
    assert "仅历史版本" in g.flags
    assert g.versions[0].body == _u8("新")


# ---- 6. 默认勾选 ----

def test_default_checked_rules(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("当前"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("仅历史"), trash=True)
    (d / "【番外】测试作品.txt").write_bytes(_u8("番外"))
    (d / "其他.txt").write_bytes(_u8("顶层其他"))
    scan = scan_library(d)
    assert _group(scan, ("ch", 1)).default_checked is True
    g2 = _group(scan, ("ch", 2))
    assert g2.default_checked is False and "仅历史版本" in g2.flags
    assert _group(scan, ("extra", 1)).default_checked is False
    assert _group(scan, ("other", "其他.txt")).default_checked is True


# ---- 7. 总集绝不进 groups ----

def test_collections_never_in_groups(tmp_path):
    d = _series_dir(tmp_path)
    header = _u8("# PixivDesk 导出\n")
    (d / "【总集】X.txt").write_bytes(header + _u8("总集"))
    (d / ".trash").mkdir()
    (d / ".trash" / "【总集】X (3).txt").write_bytes(header + _u8("旧总集"))
    (d / "备份.txt").write_bytes(header + _u8("改名总集"))
    (d / "bom.txt").write_bytes(b"\xef\xbb\xbf" + header + _u8("BOM总集"))
    scan = scan_library(d)
    assert scan.groups == []
    assert len(scan.collections) == 4


# ---- 8. 编码 ----

def test_encoding_utf8_bom_stripped(tmp_path):
    d = _series_dir(tmp_path)
    body = _u8("正文")
    (d / "【001】a.txt").write_bytes(b"\xef\xbb\xbf" + _u8("1 a\n\n") + body)
    v = _group(scan_library(d), ("ch", 1)).versions[0]
    assert v.encoding == "utf-8-sig"
    assert v.body == body


def test_encoding_utf16_le_and_be(tmp_path):
    d = _series_dir(tmp_path)
    text = "1 a\n\n中文正文"
    (d / "【001】a.txt").write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
    v = _group(scan_library(d), ("ch", 1)).versions[0]
    assert v.encoding == "utf-16"
    assert v.body == _u8("中文正文")
    (d / "【002】b.txt").write_bytes(b"\xfe\xff" + "2 b\n\n正文BE".encode("utf-16-be"))
    v2 = _group(scan_library(d), ("ch", 2)).versions[0]
    assert v2.encoding == "utf-16"
    assert v2.body == _u8("正文BE")


def test_encoding_gb18030_flag_and_unchecked(tmp_path):
    d = _series_dir(tmp_path)
    (d / "【001】a.txt").write_bytes("1 a\n\n中文".encode("gb18030"))
    g = _group(scan_library(d), ("ch", 1))
    v = g.versions[0]
    assert v.encoding == "gb18030"
    assert v.body == _u8("中文")
    assert "已从 GB18030 转码，请核对" in g.flags
    assert g.default_checked is False


def test_encoding_undecodable_unselectable(tmp_path):
    d = _series_dir(tmp_path)
    (d / "【001】a.txt").write_bytes(b"\x80\x80\xff")
    g = _group(scan_library(d), ("ch", 1))
    v = g.versions[0]
    assert v.body is None
    assert v.error == "无法识别编码"
    assert not v.selectable
    assert g.default_checked is False


# ---- 9. 元数据 ----

def test_meta_from_marker(tmp_path):
    d = _series_dir(tmp_path, title="作品X", work_id="123", author="某人")
    scan = scan_library(d)
    assert scan.meta.title == "作品X"
    assert scan.meta.author == "某人"
    assert scan.meta.work_id == "123"


def test_meta_fallback_no_marker(tmp_path):
    d = tmp_path / "目录名作品"
    d.mkdir()
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.meta.title == "目录名作品"
    assert scan.meta.work_id == ""
    assert any("未找到作品标识" in n for n in scan.notes)


def test_meta_fallback_corrupt_marker(tmp_path):
    d = tmp_path / "损坏目录"
    d.mkdir()
    (d / MARKER_NAME).write_bytes(b"{not json")
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.meta.title == "损坏目录"


def test_single_work_raises(tmp_path):
    d = tmp_path / "单篇"
    d.mkdir()
    write_marker(d, WorkMeta(WorkType.NOVEL, "999", "单篇", "作者"))
    with pytest.raises(ManualMergeError):
        scan_library(d)


def test_scan_missing_directory_raises(tmp_path):
    with pytest.raises(ManualMergeError):
        scan_library(tmp_path / "不存在")


# ---- 10. 目标总集名 ----

def test_collection_name_with_marker(tmp_path):
    d = _series_dir(tmp_path, title="作品X", work_id="123")
    scan = scan_library(d)
    assert scan.collection_stem == prefixed_name("【总集】", safe_work_title("作品X", "123"))


def test_collection_name_single_top_collection_no_marker(tmp_path):
    d = tmp_path / "无标识"
    d.mkdir()
    (d / "【总集】沿用名.txt").write_bytes(_u8("# PixivDesk 导出\nx"))
    scan = scan_library(d)
    assert scan.collection_stem == "【总集】沿用名"


def test_collection_name_multiple_top_collections(tmp_path):
    d = tmp_path / "多总集"
    d.mkdir()
    (d / "【总集】A.txt").write_bytes(_u8("# PixivDesk 导出\na"))
    (d / "【总集】B.txt").write_bytes(_u8("# PixivDesk 导出\nb"))
    scan = scan_library(d)
    assert scan.collection_stem == prefixed_name("【总集】", safe_name("多总集"))
    assert any("检测到多个总集" in n for n in scan.notes)


# ---- 11. 超大文件跳过 ----

def test_oversized_file_skipped(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", b"x")
    big = d / "【002】b.txt"
    big.write_bytes(b"x" * 50)
    monkeypatch.setattr(mm, "_MAX_FILE_BYTES", 10)
    scan = scan_library(d)
    assert ("ch", 1) in {g.key for g in scan.groups}
    assert ("ch", 2) not in {g.key for g in scan.groups}
    assert (big, "文件过大") in scan.skipped


# ---- 12. 合并字节精确 ----

def test_merge_byte_exact_order(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "甲", _u8("正文甲"))
    _write_chapter(d, "【002】b.txt", "2", "乙", _u8("正文乙"))
    _write_chapter(d, "【003】c.txt", "3", "丙", _u8("正文丙"))
    scan = scan_library(d)
    v1 = _group(scan, ("ch", 1)).versions[0]
    v2 = _group(scan, ("ch", 2)).versions[0]
    v3 = _group(scan, ("ch", 3)).versions[0]
    versions = [v3, v1, v2]
    ts = "2026-12-06 10:00:00"
    data = merge_manual(versions, scan.meta, ts)
    m = replace(scan.meta, chapter_count=3)
    expected = _u8(render_header(m, ts) + "\n\n")
    for i, v in enumerate(versions):
        heading = v.number + (" " if v.number else "") + v.title
        expected += _u8(heading + "\n\n") + v.body
        if i != len(versions) - 1:
            expected += b"\n\n"
    expected += b"\n"
    assert data == expected


# ---- 13. 选用历史版本 ----

def test_merge_uses_selected_history_version(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "当前标题", _u8("当前正文"))
    _write_chapter(d, "【001】a.txt", "1", "历史标题", _u8("历史正文"), trash=True)
    scan = scan_library(d)
    g = _group(scan, ("ch", 1))
    hist = next(v for v in g.versions if not v.is_current)
    ts = "2026-12-06 10:00:00"
    data = merge_manual([hist], scan.meta, ts)
    assert _u8("历史正文") in data
    assert _u8("当前正文") not in data
    assert _u8("历史标题") in data


# ---- 14. 空选 / 不可选抛错 ----

def test_merge_empty_raises(tmp_path):
    d = _series_dir(tmp_path)
    scan = scan_library(d)
    with pytest.raises(ManualMergeError):
        merge_manual([], scan.meta, "ts")


def test_merge_unselectable_raises(tmp_path):
    d = _series_dir(tmp_path)
    (d / "【001】a.txt").write_bytes(b"\x80\x80\xff")
    scan = scan_library(d)
    v = _group(scan, ("ch", 1)).versions[0]
    with pytest.raises(ManualMergeError):
        merge_manual([v], scan.meta, "ts")


# ---- 15. 作者自写合集作为普通行原样拼入 ----

def test_author_collection_as_plain_row(tmp_path):
    d = _series_dir(tmp_path)
    author_text = _u8("这是作者自写的合集正文，没有导出头部。")
    (d / "作者合集.txt").write_bytes(author_text)
    scan = scan_library(d)
    g = _group(scan, ("other", "作者合集.txt"))
    assert g.default_checked is True
    model = MergeSelectionModel(scan)
    ts = "2026-12-06 10:00:00"
    data = merge_manual(model.selected(), scan.meta, ts)
    assert author_text in data
    assert _u8("检测到") not in data
    result = run_manual_merge(scan, model.selected(), ts)
    assert not list(d.glob("【番外*"))
    assert result.path.exists()


# ---- 16. merge_in_order 与 _merge_ordered 逐字节相同 ----

def test_merge_in_order_matches_private():
    chapters = [Chapter("2", "乙", _u8("正文乙")), Chapter("1", "甲", _u8("正文甲"))]
    meta = _meta()
    ts = "2026-12-06 10:00:00"
    assert merge_in_order(chapters, meta, ts) == _merge_ordered(chapters, meta, ts)


# ---- 17. 发布成功 ----

def test_publish_success_preserves_others(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧总集")
    target.write_bytes(old)
    os.utime(target, (1500, 1500))
    (d / ".trash").mkdir()
    (d / ".trash" / "已有.txt").write_bytes(_u8("已有历史"))
    scan = scan_library(d)
    before = _snapshot(d)
    new_data = _u8("# PixivDesk 导出\n新总集")
    result = publish_collection(scan, new_data)
    assert result.path == target
    assert target.read_bytes() == new_data
    assert result.trashed == d / ".trash" / "【总集】测试作品.txt"
    assert result.trashed.read_bytes() == old
    assert int(result.trashed.stat().st_mtime) == 1500
    after = _snapshot(d)
    for rel, digest in before.items():
        if rel == "【总集】测试作品.txt":
            continue
        assert after[rel] == digest
    assert not list(d.glob(".tmp-*"))


# ---- 18. .trash 重名 ----

def test_publish_trash_name_collision(tmp_path):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    target.write_bytes(_u8("# PixivDesk 导出\n旧"))
    (d / ".trash").mkdir()
    (d / ".trash" / "【总集】测试作品.txt").write_bytes(_u8("占位1"))
    (d / ".trash" / "【总集】测试作品 (2).txt").write_bytes(_u8("占位2"))
    scan = scan_library(d)
    result = publish_collection(scan, _u8("# PixivDesk 导出\n新"))
    assert result.trashed == d / ".trash" / "【总集】测试作品 (3).txt"
    assert (d / ".trash" / "【总集】测试作品.txt").read_bytes() == _u8("占位1")
    assert (d / ".trash" / "【总集】测试作品 (2).txt").read_bytes() == _u8("占位2")


# ---- 19. 原来没有总集 ----

def test_publish_no_original_collection(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.collection_digest is None
    before = _snapshot(d)
    result = publish_collection(scan, _u8("# PixivDesk 导出\n新总集"))
    assert result.trashed is None
    assert result.path.read_bytes() == _u8("# PixivDesk 导出\n新总集")
    after = _snapshot(d)
    added = set(after) - set(before)
    assert added == {"【总集】测试作品.txt"}


# ---- 20. 失败注入 ----

def _assert_publish_failed_clean(d, target, old, trash_before):
    assert target.read_bytes() == old
    assert not list(d.glob(".tmp-*"))
    trash_after = {p.name for p in (d / ".trash").iterdir()} if (d / ".trash").exists() else set()
    assert trash_after == trash_before


def test_publish_failure_fsync(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)

    def _boom(*a, **k):
        raise OSError("fsync failed")

    monkeypatch.setattr(mm.os, "fsync", _boom)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    _assert_publish_failed_clean(d, target, old, set())


def test_publish_failure_backup(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)

    def _boom(*a, **k):
        raise OSError("backup write failed")

    monkeypatch.setattr(mm, "_backup_verified", _boom)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    _assert_publish_failed_clean(d, target, old, set())


def test_publish_failure_replace(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)

    def _boom(*a, **k):
        raise OSError("replace failed")

    monkeypatch.setattr(mm.os, "replace", _boom)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    _assert_publish_failed_clean(d, target, old, set())


# ---- 21. 目录已变化 ----

def test_publish_detects_modified_target(tmp_path):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    target.write_bytes(_u8("# PixivDesk 导出\n旧"))
    scan = scan_library(d)
    target.write_bytes(_u8("# PixivDesk 导出\n被改"))
    before = _snapshot(d)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    after = _snapshot(d)
    assert after == before


def test_publish_detects_deleted_target(tmp_path):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    target.write_bytes(_u8("# PixivDesk 导出\n旧"))
    scan = scan_library(d)
    target.unlink()
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    assert not target.exists()


# ---- 22. 重复合并 ----

def test_repeat_merge(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文甲"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("正文乙"))
    target = d / "【总集】测试作品.txt"
    target.write_bytes(_u8("# PixivDesk 导出\n旧总集"))
    scan = scan_library(d)
    model = MergeSelectionModel(scan)
    run_manual_merge(scan, model.selected(), "2026-12-06 10:00:00")
    scan2 = scan_library(d)
    assert all(g.kind is not EntryKind.COLLECTION for g in scan2.groups)
    assert target in scan2.collections
    assert (d / ".trash" / "【总集】测试作品.txt") in scan2.collections
    model2 = MergeSelectionModel(scan2)
    run_manual_merge(scan2, model2.selected(), "2026-12-06 11:00:00")
    assert (d / ".trash" / "【总集】测试作品 (2).txt").exists()


# ---- 23. 排序模型 ----

def test_selection_model_move_boundaries(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("甲"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("乙"))
    _write_chapter(d, "【003】c.txt", "3", "c", _u8("丙"))
    model = MergeSelectionModel(scan_library(d))
    assert model.move(0, -1) == 0
    assert model.move(2, 1) == 2
    assert model.move(0, 1) == 1
    assert model.rows[1].group.key == ("ch", 1)


def test_selection_model_unselectable(tmp_path):
    d = _series_dir(tmp_path)
    (d / "【001】a.txt").write_bytes(b"\x80\x80\xff")
    model = MergeSelectionModel(scan_library(d))
    assert model.set_checked(0, True) is False
    assert model.rows[0].checked is False


def test_selection_model_set_version_unchecks(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("当前"))
    (d / ".trash").mkdir()
    (d / ".trash" / "【001】a.txt").write_bytes(b"\x80\x80\xff")
    scan = scan_library(d)
    g = _group(scan, ("ch", 1))
    bad_idx = next(i for i, v in enumerate(g.versions) if not v.selectable)
    model = MergeSelectionModel(scan)
    assert model.rows[0].checked is True
    model.set_version(0, bad_idx)
    assert model.rows[0].checked is False


def test_selection_model_set_all_and_reset_and_selected(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("甲"))
    _write_chapter(d, "【002】b.txt", "2", "b", _u8("乙"))
    (d / "【番外】测试作品.txt").write_bytes(_u8("番外"))
    scan = scan_library(d)
    model = MergeSelectionModel(scan)
    model.set_all(True)
    assert all(r.checked for r in model.rows if r.group.versions[r.version_index].selectable)
    model.set_all(False)
    assert model.selected() == []
    model.set_all(True)
    model.move(0, 2)
    model.reset_order()
    assert [r.group.key for r in model.rows] == [g.key for g in scan.groups]
    sel = model.selected()
    assert [v.number for v in sel[:2]] == ["1", "2"]


# ==== 回归测试（一）====

# ---- P1-1 并发与竞态 ----

def test_two_scans_second_publish_rejected(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧总集")
    target.write_bytes(old)
    s1 = scan_library(d)
    s2 = scan_library(d)
    v1 = _group(s1, ("ch", 1)).versions[0]
    v2 = _group(s2, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    r1 = run_manual_merge(s1, [v1], ts)
    with pytest.raises(ManualMergeError):
        run_manual_merge(s2, [v2], ts)
    assert target.read_bytes() == r1.path.read_bytes()
    trash = list((d / ".trash").iterdir())
    assert len(trash) == 1 and trash[0].read_bytes() == old
    assert not list(d.glob(".tmp-*"))


def test_two_scans_first_create_only_one_wins(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    s1 = scan_library(d)
    s2 = scan_library(d)
    assert s1.collection_digest is None
    v1 = _group(s1, ("ch", 1)).versions[0]
    v2 = _group(s2, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    r1 = run_manual_merge(s1, [v1], ts)
    with pytest.raises(ManualMergeError, match="总集已被创建"):
        run_manual_merge(s2, [v2], ts)
    assert r1.trashed is None
    assert r1.path.read_bytes() == (d / "【总集】测试作品.txt").read_bytes()
    trash = d / ".trash"
    assert not trash.exists() or not list(trash.iterdir())
    assert not list(d.glob(".tmp-*"))


@pytest.mark.skipif(mm.fcntl is None, reason="需要 POSIX fcntl")
def test_publish_blocked_by_other_process_lock(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)
    before = _snapshot(d)
    script = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script, str(d)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        monkeypatch.setattr(mm, "_LOCK_TIMEOUT", 0.3)
        with pytest.raises(ManualMergeError, match="另一个手动合并正在进行"):
            publish_collection(scan, _u8("新"))
        assert _snapshot(d) == before
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_publish_blocked_by_thread_lock(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)
    before = _snapshot(d)
    monkeypatch.setattr(mm, "_LOCK_TIMEOUT", 0.3)
    errors = []
    assert mm._THREAD_LOCK.acquire(timeout=5)
    try:
        def worker():
            try:
                publish_collection(scan, _u8("新"))
            except ManualMergeError as exc:
                errors.append(exc)
        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()
    finally:
        mm._THREAD_LOCK.release()
    assert len(errors) == 1 and "另一个手动合并正在进行" in str(errors[0])
    assert _snapshot(d) == before


def test_concurrent_threads_serialized(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧总集")
    target.write_bytes(old)
    scan = scan_library(d)
    v = _group(scan, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    barrier = threading.Barrier(2)
    results, errors = [], []
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=10)
        try:
            r = run_manual_merge(scan, [v], ts)
            with lock:
                results.append(r)
        except ManualMergeError as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads)
    assert len(results) == 1 and len(errors) == 1
    assert target.read_bytes() == results[0].path.read_bytes()
    trash = list((d / ".trash").iterdir())
    assert len(trash) == 1 and trash[0].read_bytes() == old
    assert not list(d.glob(".tmp-*"))


def test_target_modified_after_backup_rejected(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)
    real_backup = mm._backup_verified
    modified = _u8("# PixivDesk 导出\n被改长了的内容")

    def wrapper(t, trash_dir, expected):
        copy_path, st0 = real_backup(t, trash_dir, expected)
        target.write_bytes(modified)
        os.utime(target, ns=(st0.st_atime_ns, st0.st_mtime_ns + 10**9))
        return copy_path, st0

    monkeypatch.setattr(mm, "_backup_verified", wrapper)
    with pytest.raises(ManualMergeError, match="目录已变化"):
        publish_collection(scan, _u8("新"))
    assert target.read_bytes() == modified
    assert not list(d.glob(".tmp-*"))
    trash = d / ".trash"
    assert not trash.exists() or not list(trash.iterdir())


def test_target_swapped_by_rename_after_backup_rejected(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)
    real_backup = mm._backup_verified
    swapped = _u8("# PixivDesk 导出\n替换")

    def wrapper(t, trash_dir, expected):
        copy_path, st0 = real_backup(t, trash_dir, expected)
        newfile = d / ".swap-new.txt"
        newfile.write_bytes(swapped)
        os.replace(newfile, target)
        return copy_path, st0

    monkeypatch.setattr(mm, "_backup_verified", wrapper)
    with pytest.raises(ManualMergeError, match="目录已变化"):
        publish_collection(scan, _u8("新"))
    assert target.read_bytes() == swapped
    assert not list(d.glob(".tmp-*"))
    trash = d / ".trash"
    assert not trash.exists() or not list(trash.iterdir())


def test_target_modified_during_copy_rejected(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧总集内容足够长以便分块读取")
    target.write_bytes(old)
    scan = scan_library(d)
    monkeypatch.setattr(mm, "_CHUNK", 4)
    real_read = os.read
    calls = {"n": 0}
    modified = _u8("# PixivDesk 导出\n被改")

    def spy_read(fd, n):
        data = real_read(fd, n)
        calls["n"] += 1
        if calls["n"] == 2:
            target.write_bytes(modified)
            os.utime(target, ns=(10**9, 10**9))
        return data

    monkeypatch.setattr(mm.os, "read", spy_read)
    with pytest.raises(ManualMergeError, match="目录已变化"):
        publish_collection(scan, _u8("新"))
    assert not list(d.glob(".tmp-*"))
    trash = d / ".trash"
    assert not trash.exists() or not list(trash.iterdir())


def test_first_create_link_unsupported_fallback(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.collection_digest is None

    link_calls = []

    def no_link(*a, **k):
        link_calls.append(1)
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(mm.os, "link", no_link)
    data = _u8("# PixivDesk 导出\n新总集")
    result = publish_collection(scan, data)
    assert link_calls, "应尝试 os.link 原子创建"
    assert result.path.read_bytes() == data
    assert result.trashed is None
    assert not list(d.glob(".tmp-*"))


def test_first_create_fallback_target_appeared(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    target = d / "【总集】测试作品.txt"
    manual = _u8("手动创建的内容")
    target.write_bytes(manual)

    def no_link(*a, **k):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(mm.os, "link", no_link)
    with pytest.raises(ManualMergeError, match="总集已被创建"):
        publish_collection(scan, _u8("新"))
    assert target.read_bytes() == manual
    assert not list(d.glob(".tmp-*"))


@pytest.mark.skipif(mm.fcntl is None, reason="需要 POSIX fcntl")
def test_flock_unsupported_degrades(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)

    def no_flock(*a, **k):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(mm.fcntl, "flock", no_flock)
    data = _u8("# PixivDesk 导出\n新")
    result = publish_collection(scan, data)
    assert result.path.read_bytes() == data
    assert result.trashed.read_bytes() == old


def test_publish_chapter_count_kwarg(tmp_path):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    data = _u8("# PixivDesk 导出\n新")
    assert publish_collection(scan, data).chapter_count == 0
    scan2 = scan_library(d)
    assert publish_collection(scan2, data, chapter_count=5).chapter_count == 5
    scan3 = scan_library(d)
    v = _group(scan3, ("ch", 1)).versions[0]
    r = run_manual_merge(scan3, [v], "2026-12-06 10:00:00")
    assert r.chapter_count == 1


# ---- P1-2 目标选择 ----

def test_no_marker_renamed_backup_not_target(tmp_path):
    d = tmp_path / "无标识作品"
    d.mkdir()
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    backup = d / "备份.txt"
    backup_bytes = _u8("# PixivDesk 导出\n改名旧总集")
    backup.write_bytes(backup_bytes)
    scan = scan_library(d)
    assert scan.collection_stem == "【总集】" + d.name
    assert backup in scan.collections
    assert all(backup not in [f.path for v in g.versions for f in v.files]
               for g in scan.groups)
    assert any("不会被替换" in n for n in scan.notes)
    v = _group(scan, ("ch", 1)).versions[0]
    run_manual_merge(scan, [v], "2026-12-06 10:00:00")
    assert backup.read_bytes() == backup_bytes
    trash = d / ".trash"
    assert not trash.exists() or backup.name not in [p.name for p in trash.iterdir()]


def test_no_marker_named_collection_reused_case_insensitive(tmp_path):
    d = tmp_path / "无标识"
    d.mkdir()
    coll = d / "【总集】旧名.TXT"
    old = _u8("# PixivDesk 导出\n旧")
    coll.write_bytes(old)
    scan = scan_library(d)
    assert scan.collection_name == "【总集】旧名.TXT"
    assert scan.collection_stem == "【总集】旧名"
    result = publish_collection(scan, _u8("# PixivDesk 导出\n新"))
    assert result.path == coll
    assert coll.read_bytes() == _u8("# PixivDesk 导出\n新")
    assert result.trashed == d / ".trash" / "【总集】旧名.TXT"
    assert result.trashed.read_bytes() == old


def test_marker_target_case_insensitive_match(tmp_path):
    d = _series_dir(tmp_path)
    coll = d / "【总集】测试作品.TXT"
    coll.write_bytes(_u8("# PixivDesk 导出\n旧"))
    scan = scan_library(d)
    assert scan.collection_name == "【总集】测试作品.TXT"
    result = publish_collection(scan, _u8("# PixivDesk 导出\n新"))
    assert result.path == coll
    tops = [p.name for p in d.iterdir() if p.name.startswith("【总集】")]
    assert tops == ["【总集】测试作品.TXT"]


def test_target_symlink_rejected_at_scan(tmp_path):
    d = _series_dir(tmp_path)
    elsewhere = tmp_path / "别处.txt"
    elsewhere_bytes = _u8("别处内容")
    elsewhere.write_bytes(elsewhere_bytes)
    link = d / "【总集】测试作品.txt"
    link.symlink_to(elsewhere)
    with pytest.raises(ManualMergeError, match="目标总集不是普通文件"):
        scan_library(d)
    assert elsewhere.read_bytes() == elsewhere_bytes


def test_target_directory_rejected_at_scan(tmp_path):
    d = _series_dir(tmp_path)
    target_dir = d / "【总集】测试作品.txt"
    target_dir.mkdir()
    with pytest.raises(ManualMergeError, match="目标总集不是普通文件"):
        scan_library(d)
    assert target_dir.is_dir()


# ---- P1-3 相对目录 ----

def test_relative_dir_resolved_and_written_in_place(tmp_path, monkeypatch):
    d = tmp_path / "相对作品"
    d.mkdir()
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    monkeypatch.chdir(d)
    scan = scan_library(".")
    assert scan.directory.is_absolute()
    assert scan.meta.title == d.name
    assert scan.collection_stem == "【总集】" + d.name
    monkeypatch.chdir(tmp_path)
    v = _group(scan, ("ch", 1)).versions[0]
    result = run_manual_merge(scan, [v], "2026-12-06 10:00:00")
    assert result.path == d / scan.collection_name
    assert result.path.exists()
    assert not list(tmp_path.glob("【总集】*"))


def test_scan_unreadable_dir_raises_manual_merge_error(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)

    def boom(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "iterdir", boom)
    with pytest.raises(ManualMergeError):
        scan_library(d)


# ---- 顺手修复项 ----

def test_uppercase_txt_classified(tmp_path):
    d = _series_dir(tmp_path)
    (d / "【001】A.TXT").write_bytes(_u8("1 A\n\n正文A"))
    (d / "【番外】X.TxT").write_bytes(_u8("番外X"))
    (d / "【总集】X.TXT").write_bytes(_u8("# PixivDesk 导出\n总集"))
    (d / ".trash").mkdir()
    (d / ".trash" / "【002】B (2).TXT").write_bytes(_u8("2 B\n\n正文B"))
    scan = scan_library(d)
    keys = {g.key for g in scan.groups}
    assert ("ch", 1) in keys and ("ch", 2) in keys and ("extra", 1) in keys
    assert _group(scan, ("ch", 1)).kind is EntryKind.CHAPTER
    assert _group(scan, ("ch", 2)).kind is EntryKind.CHAPTER
    assert _group(scan, ("ch", 2)).versions[0].files[0].path.name == "【002】B (2).TXT"
    assert (d / "【总集】X.TXT") in scan.collections


def test_utf16_renamed_collection_excluded(tmp_path):
    d = _series_dir(tmp_path)
    header_text = "# PixivDesk 导出\n旧总集"
    (d / "旧.txt").write_bytes(header_text.encode("utf-16"))
    (d / "gb.txt").write_bytes(header_text.encode("gb18030"))
    (d / "crlf.txt").write_bytes("# PixivDesk 导出\r\n旧总集".encode("utf-8"))
    scan = scan_library(d)
    for name in ("旧.txt", "gb.txt", "crlf.txt"):
        assert (d / name) in scan.collections
    assert scan.groups == []


def test_dedup_representative_is_newest_current(tmp_path):
    d = _series_dir(tmp_path)
    body_text = "2 b\n\n相同正文"
    top = d / "【002】b.txt"
    top.write_bytes(body_text.encode("utf-8"))
    (d / ".trash").mkdir()
    hist = d / ".trash" / "【002】b.txt"
    hist.write_bytes(body_text.encode("gb18030"))
    os.utime(top, (3000, 3000))
    os.utime(hist, (1000, 1000))
    g = _group(scan_library(d), ("ch", 2))
    assert len(g.versions) == 1
    v = g.versions[0]
    assert v.files[0].path == top
    assert v.encoding == "utf-8"
    assert g.default_checked is True
    assert "已从 GB18030 转码，请核对" not in g.flags

    d2 = tmp_path / "第二"
    d2.mkdir()
    write_marker(d2, WorkMeta(WorkType.SERIES, "1", "第二", "作者", 3))
    (d2 / ".trash").mkdir()
    older = d2 / ".trash" / "【003】c.txt"
    newer = d2 / ".trash" / "【003】c (2).txt"
    older.write_bytes(_u8("3 c\n\n正文"))
    newer.write_bytes(_u8("3 c\n\n正文"))
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    g2 = _group(scan_library(d2), ("ch", 3))
    assert len(g2.versions) == 1
    assert g2.versions[0].files[0].path == newer

    # 暴露代表选择：字母序在前但 mtime 更旧的 GB18030 副本不得成为代表。
    d3 = tmp_path / "第三"
    d3.mkdir()
    write_marker(d3, WorkMeta(WorkType.SERIES, "2", "第三", "作者", 3))
    older_gb = d3 / "【002】b (2).txt"
    newer_u8 = d3 / "【002】b.txt"
    older_gb.write_bytes("2 b\n\n相同正文".encode("gb18030"))
    newer_u8.write_bytes("2 b\n\n相同正文".encode("utf-8"))
    os.utime(older_gb, (1000, 1000))
    os.utime(newer_u8, (2000, 2000))
    g3 = _group(scan_library(d3), ("ch", 2))
    assert len(g3.versions) == 1
    assert g3.versions[0].files[0].path == newer_u8
    assert g3.versions[0].encoding == "utf-8"
    assert g3.default_checked is True
    assert "已从 GB18030 转码，请核对" not in g3.flags


@pytest.mark.parametrize("variant",
                         ["array", "bad_utf8", "non_str_fields", "deep", "dir", "symlink"])
def test_marker_corrupt_variants_fallback(tmp_path, variant):
    d = tmp_path / "损坏目录"
    d.mkdir()
    marker = d / MARKER_NAME
    if variant == "array":
        marker.write_bytes(b"[1,2]")
    elif variant == "bad_utf8":
        marker.write_bytes(b"\xff\xfe{")
    elif variant == "non_str_fields":
        marker.write_bytes(b'{"title": 123, "author": ["x"], "work_id": null}')
    elif variant == "deep":
        marker.write_bytes(b"[" * 100000)
    elif variant == "dir":
        marker.mkdir()
    elif variant == "symlink":
        other = tmp_path / "other.json"
        other.write_bytes('{"title": "别的"}'.encode("utf-8"))
        marker.symlink_to(other)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.meta.title == "损坏目录"
    assert any("作品标识损坏" in n for n in scan.notes)


def test_natural_sort_superscript_and_fullwidth(tmp_path):
    d = _series_dir(tmp_path)
    for name in ("1².txt", "1²2.txt", "².txt", "１２.txt", "a10.txt", "a9.txt"):
        (d / name).write_bytes(_u8("正文"))
    scan = scan_library(d)
    others = [g.key[1] for g in scan.groups if g.key[0] == "other"]
    assert "a9.txt" in others and "a10.txt" in others
    assert others.index("a9.txt") < others.index("a10.txt")


@pytest.mark.parametrize("mode", ["fsync", "replace"])
def test_backup_cleanup_failure_reports_residual(tmp_path, monkeypatch, mode):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    scan = scan_library(d)
    copy_path = d / ".trash" / "【总集】测试作品.txt"
    real_unlink = os.unlink

    def bad_unlink(p):
        if ".trash" in str(p):
            raise OSError("unlink failed")
        return real_unlink(p)

    monkeypatch.setattr(mm.os, "unlink", bad_unlink)
    if mode == "fsync":
        real_fsync = os.fsync
        n = {"c": 0}

        def bad_fsync(fd):
            n["c"] += 1
            if n["c"] >= 2:
                raise OSError("fsync failed")
            return real_fsync(fd)

        monkeypatch.setattr(mm.os, "fsync", bad_fsync)
    else:
        def bad_replace(*a, **k):
            raise OSError("replace failed")

        monkeypatch.setattr(mm.os, "replace", bad_replace)
    with pytest.raises(ManualMergeError) as ei:
        publish_collection(scan, _u8("新"))
    assert str(copy_path) in str(ei.value)
    assert "残留副本未能删除" in str(ei.value)
    assert target.read_bytes() == old


def test_large_target_hashed_in_chunks(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    content = b"x" * 100
    target.write_bytes(content)
    monkeypatch.setattr(mm, "_MAX_FILE_BYTES", 16)
    monkeypatch.setattr(mm, "_CHUNK", 8)
    reads = []
    real_read = os.read

    def spy(fd, n):
        data = real_read(fd, n)
        reads.append(len(data))
        return data

    monkeypatch.setattr(mm.os, "read", spy)
    scan = scan_library(d)
    assert scan.collection_digest == hashlib.sha256(content).hexdigest()
    assert reads and max(reads) <= 8
    reads.clear()
    result = publish_collection(scan, _u8("新"))
    assert result.path.read_bytes() == _u8("新")
    assert reads and max(reads) <= 8


def test_trash_symlink_rejected_on_publish(tmp_path):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    elsewhere = tmp_path / "别处目录"
    elsewhere.mkdir()
    (d / ".trash").symlink_to(elsewhere, target_is_directory=True)
    scan = scan_library(d)
    before_elsewhere = set(p.name for p in elsewhere.iterdir())
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    assert set(p.name for p in elsewhere.iterdir()) == before_elsewhere
    assert target.read_bytes() == old


# ==== 回归测试（二）====

def _old_collection_bytes(size=4124):
    header = "# PixivDesk 导出\n".encode("utf-8")
    return header + b"x" * (size - len(header))


# ---- W1/W2 备份短写 ----

def test_backup_short_write_then_success(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _old_collection_bytes()
    target.write_bytes(old)
    monkeypatch.setattr(mm, "_CHUNK", 1024)
    scan = scan_library(d)
    real_write = os.write
    state = {"first": True}

    def short_first(fd, data):
        if state["first"]:
            state["first"] = False
            return real_write(fd, data[:len(data) // 2])
        return real_write(fd, data)

    monkeypatch.setattr(mm.os, "write", short_first)
    new_data = _u8("# PixivDesk 导出\n新总集")
    result = publish_collection(scan, new_data)
    assert result.path.read_bytes() == new_data
    assert result.trashed is not None
    assert result.trashed.read_bytes() == old


@pytest.mark.parametrize("mode", ["efbig", "zero"])
def test_backup_short_write_then_failure(tmp_path, monkeypatch, mode):
    d = _series_dir(tmp_path, title="作品")
    target = d / "【总集】作品.txt"
    old = _old_collection_bytes()
    target.write_bytes(old)
    (d / ".trash").mkdir()
    existing = d / ".trash" / "【总集】作品.txt"
    existing_bytes = _u8("占位历史")
    existing.write_bytes(existing_bytes)
    monkeypatch.setattr(mm, "_CHUNK", 1024)
    scan = scan_library(d)
    real_write = os.write
    calls = {"n": 0}

    def short_then_fail(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_write(fd, data[:len(data) // 2])
        if mode == "efbig":
            raise OSError(errno.EFBIG, "File too large")
        return 0

    monkeypatch.setattr(mm.os, "write", short_then_fail)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    assert target.read_bytes() == old
    assert existing.read_bytes() == existing_bytes
    assert not (d / ".trash" / "【总集】作品 (2).txt").exists()
    assert not list(d.glob(".tmp-*"))


# ---- L1/L2/L3/L4 提交后解锁 / 收尾异常 ----

@pytest.mark.skipif(mm.fcntl is None, reason="需要 POSIX fcntl")
def test_unlock_error_after_commit_reports_success(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    target = d / "【总集】测试作品.txt"
    old = _old_collection_bytes()
    target.write_bytes(old)
    monkeypatch.setattr(mm, "_CHUNK", 1024)
    monkeypatch.setattr(mm, "_LOCK_TIMEOUT", 0.3)
    scan = scan_library(d)
    v = _group(scan, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    expected = merge_manual([v], scan.meta, ts)
    real_flock = mm.fcntl.flock

    def bad_unlock(fd, op):
        if op == mm.fcntl.LOCK_UN:
            raise OSError(errno.EIO, "unlock failed")
        return real_flock(fd, op)

    monkeypatch.setattr(mm.fcntl, "flock", bad_unlock)
    result = run_manual_merge(scan, [v], ts)
    assert result.chapter_count == 1
    assert target.read_bytes() == expected
    assert result.trashed is not None
    assert result.trashed.read_bytes() == old
    assert mm._THREAD_LOCK.acquire(blocking=False)
    mm._THREAD_LOCK.release()
    scan2 = scan_library(d)
    v2 = _group(scan2, ("ch", 1)).versions[0]
    result2 = run_manual_merge(scan2, [v2], ts)
    assert result2.trashed == d / ".trash" / "【总集】测试作品 (2).txt"
    assert result2.trashed.read_bytes() == expected
    assert mm._THREAD_LOCK.acquire(blocking=False)
    mm._THREAD_LOCK.release()


@pytest.mark.skipif(mm.fcntl is None, reason="需要 POSIX fcntl")
def test_unlock_error_on_first_create(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    monkeypatch.setattr(mm, "_LOCK_TIMEOUT", 0.3)
    scan = scan_library(d)
    assert scan.collection_digest is None
    v = _group(scan, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    expected = merge_manual([v], scan.meta, ts)
    real_flock = mm.fcntl.flock

    def bad_unlock(fd, op):
        if op == mm.fcntl.LOCK_UN:
            raise OSError(errno.EIO, "unlock failed")
        return real_flock(fd, op)

    monkeypatch.setattr(mm.fcntl, "flock", bad_unlock)
    result = run_manual_merge(scan, [v], ts)
    assert result.trashed is None
    assert result.path.read_bytes() == expected
    assert mm._THREAD_LOCK.acquire(blocking=False)
    mm._THREAD_LOCK.release()


@pytest.mark.skipif(mm.fcntl is None, reason="需要 POSIX fcntl")
def test_lock_close_error_still_releases(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    target = d / "【总集】测试作品.txt"
    old = _old_collection_bytes()
    target.write_bytes(old)
    monkeypatch.setattr(mm, "_CHUNK", 1024)
    monkeypatch.setattr(mm, "_LOCK_TIMEOUT", 0.3)
    scan = scan_library(d)
    v = _group(scan, ("ch", 1)).versions[0]
    ts = "2026-12-06 10:00:00"
    expected = merge_manual([v], scan.meta, ts)
    real_close = os.close

    def bad_close(fd):
        try:
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        except OSError:
            is_dir = False
        real_close(fd)
        if is_dir:
            raise OSError(errno.EIO, "close failed")

    monkeypatch.setattr(mm.os, "close", bad_close)
    result = run_manual_merge(scan, [v], ts)
    assert result.chapter_count == 1
    assert target.read_bytes() == expected
    assert result.trashed is not None
    assert result.trashed.read_bytes() == old
    assert mm._THREAD_LOCK.acquire(blocking=False)
    mm._THREAD_LOCK.release()
    scan2 = scan_library(d)
    v2 = _group(scan2, ("ch", 1)).versions[0]
    result2 = run_manual_merge(scan2, [v2], ts)
    assert result2.trashed.read_bytes() == expected
    assert mm._THREAD_LOCK.acquire(blocking=False)
    mm._THREAD_LOCK.release()


def test_committed_guard_keeps_backup(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _old_collection_bytes()
    target.write_bytes(old)
    monkeypatch.setattr(mm, "_CHUNK", 1024)
    scan = scan_library(d)

    @contextmanager
    def bad_lock(directory):
        yield
        raise OSError(errno.EIO, "post-commit failure")

    monkeypatch.setattr(mm, "_publish_lock", bad_lock)
    new_data = _u8("# PixivDesk 导出\n新总集")
    result = publish_collection(scan, new_data)
    assert result.path == target
    assert target.read_bytes() == new_data
    assert result.trashed is not None
    assert result.trashed.read_bytes() == old


# ---- E1/E2 统一 ManualMergeError ----

@pytest.mark.parametrize("variant", ["monkeypatch", "chmod"])
def test_scan_target_unreadable_raises_manual_merge_error(tmp_path, monkeypatch, variant):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    target.write_bytes(_u8("# PixivDesk 导出\n旧"))
    if variant == "chmod":
        if os.name != "posix" or os.geteuid() == 0:
            pytest.skip("chmod 000 需要非 root 的 POSIX 平台")
        os.chmod(target, 0o000)
    else:
        def boom(path):
            raise PermissionError(errno.EACCES, "denied")
        monkeypatch.setattr(mm, "_sha256_file", boom)
    try:
        with pytest.raises(ManualMergeError) as ei:
            scan_library(d)
        assert str(target) in str(ei.value)
    finally:
        if variant == "chmod":
            os.chmod(target, 0o644)


def test_mkstemp_failure_raises_manual_merge_error(tmp_path, monkeypatch):
    d = _series_dir(tmp_path)
    target = d / "【总集】测试作品.txt"
    old = _u8("# PixivDesk 导出\n旧")
    target.write_bytes(old)
    (d / ".trash").mkdir()
    (d / ".trash" / "已有.txt").write_bytes(_u8("已有历史"))
    scan = scan_library(d)
    before = _snapshot(d)

    def boom(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(mm.tempfile, "mkstemp", boom)
    with pytest.raises(ManualMergeError):
        publish_collection(scan, _u8("新"))
    assert _snapshot(d) == before


# ---- B1 大总集按名字识别 ----

def test_oversized_named_collection_still_target(tmp_path, monkeypatch):
    d = tmp_path / "大总集作品"
    d.mkdir()
    monkeypatch.setattr(mm, "_MAX_FILE_BYTES", 64)
    coll = d / "【总集】旧名.txt"
    old = _old_collection_bytes(200)
    coll.write_bytes(old)
    _write_chapter(d, "【001】a.txt", "1", "a", b"y")
    scan = scan_library(d)
    assert scan.collection_name == "【总集】旧名.txt"
    assert coll in scan.collections
    assert coll not in [p for p, _ in scan.skipped]
    assert scan.collection_digest == hashlib.sha256(old).hexdigest()
    v = _group(scan, ("ch", 1)).versions[0]
    result = run_manual_merge(scan, [v], "2026-12-06 10:00:00")
    assert result.trashed is not None
    assert result.trashed.read_bytes() == old
    tops = [p.name for p in d.iterdir() if p.name.startswith("【总集】")]
    assert tops == ["【总集】旧名.txt"]


# ---- M1 marker 孤立代理码元 ----

@pytest.mark.parametrize("field", ["title", "author", "work_id"])
def test_marker_lone_surrogate_fallback(tmp_path, field):
    d = tmp_path / "代理作品"
    d.mkdir()
    marker = {"title": "正常标题", "work_id": "123", "author": "正常作者", "work_type": "series"}
    marker[field] = "\ud800"
    (d / MARKER_NAME).write_bytes(json.dumps(marker, ensure_ascii=True).encode("utf-8"))
    _write_chapter(d, "【001】a.txt", "1", "a", _u8("正文"))
    scan = scan_library(d)
    assert scan.meta.title == "代理作品"
    assert scan.meta.author == ""
    assert any("作品标识损坏" in n for n in scan.notes)
    v = _group(scan, ("ch", 1)).versions[0]
    result = run_manual_merge(scan, [v], "2026-12-06 10:00:00")
    assert result.path.exists()
