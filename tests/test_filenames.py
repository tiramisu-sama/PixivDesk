"""安全文件名与保存目录冲突处理测试。"""

from pixivdesk.core.filenames import (
    prefixed_name,
    purge_trash,
    read_marker,
    resolve_save_dir,
    safe_name,
    sanitize,
    scan_trash,
    write_atomic_replace,
    write_marker,
)
from pixivdesk.core.models import WorkMeta, WorkType


def test_sanitize_illegal_chars():
    assert sanitize('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_sanitize_trailing_space_and_dot():
    assert sanitize("标题 ") == "标题"
    assert sanitize("标题.") == "标题"
    assert sanitize("  标题  ") == "标题"


def test_sanitize_control_chars():
    assert sanitize("a\x00b\tc") == "a_b_c"


def test_safe_name_multibyte_truncation():
    # 100 个中文字符 = 300 字节，需截断到 200 字节且不切断多字节字符。
    name = "字" * 100
    result = safe_name(name)
    assert len(result.encode("utf-8")) <= 200
    # 截断结果必须是合法 UTF-8（能正常 encode/decode）。
    result.encode("utf-8").decode("utf-8")


def test_prefixed_name_truncation_keeps_prefix():
    # 截断只作用于标题：前缀完整保留，总字节数不超上限。
    result = prefixed_name("【总集】", "字" * 100)
    assert result.startswith("【总集】")
    assert len(result.encode("utf-8")) <= 200


def test_prefixed_name_sanitizes_title():
    assert prefixed_name("【001】", "a/b ") == "【001】a_b"


def test_resolve_save_dir_new(tmp_path):
    meta = WorkMeta(WorkType.NOVEL, "1", "作品A", "作者")
    d = resolve_save_dir(str(tmp_path), meta)
    assert d == tmp_path / "作品A"


def test_resolve_save_dir_same_work_reuses(tmp_path):
    meta = WorkMeta(WorkType.SERIES, "600001", "作品A", "作者")
    d1 = resolve_save_dir(str(tmp_path), meta)
    d1.mkdir(parents=True)
    write_marker(d1, meta)
    d2 = resolve_save_dir(str(tmp_path), meta)
    assert d2 == d1


def test_resolve_save_dir_conflict_distinguishes_by_id(tmp_path):
    meta1 = WorkMeta(WorkType.SERIES, "111", "同名", "作者")
    meta2 = WorkMeta(WorkType.SERIES, "222", "同名", "作者")
    d1 = resolve_save_dir(str(tmp_path), meta1)
    d1.mkdir(parents=True)
    write_marker(d1, meta1)
    d2 = resolve_save_dir(str(tmp_path), meta2)
    assert d2 != d1
    assert d2.name.startswith("同名")
    assert "222" in d2.name


def test_resolve_save_dir_distinguishes_work_type(tmp_path):
    # 同数字 ID 但类型不同（单篇 1 vs 系列 1），不得视为同一作品。
    novel = WorkMeta(WorkType.NOVEL, "1", "同名", "作者")
    series = WorkMeta(WorkType.SERIES, "1", "同名", "作者")
    d1 = resolve_save_dir(str(tmp_path), novel)
    d1.mkdir(parents=True)
    write_marker(d1, novel)
    d2 = resolve_save_dir(str(tmp_path), series)
    assert d2 != d1
    assert "1" in d2.name


def test_resolve_save_dir_long_title_conflict_terminates(tmp_path):
    # 超长标题截断后仍能通过追加 ID 区分，不得陷入死循环。
    long_title = "字" * 100  # 300 字节，超过单组件上限
    meta1 = WorkMeta(WorkType.SERIES, "600001", long_title, "作者")
    meta2 = WorkMeta(WorkType.SERIES, "999999", long_title, "作者")
    d1 = resolve_save_dir(str(tmp_path), meta1)
    d1.mkdir(parents=True)
    write_marker(d1, meta1)
    d2 = resolve_save_dir(str(tmp_path), meta2)
    assert d2 != d1
    assert "999999" in d2.name


def test_write_atomic_replace_overwrites(tmp_path):
    (tmp_path / "作品.txt").write_text("原版", encoding="utf-8")
    path = write_atomic_replace(tmp_path, "作品", "新内容".encode("utf-8"))
    assert path == tmp_path / "作品.txt"
    assert path.read_text(encoding="utf-8") == "新内容"  # 覆盖旧内容（永远最新）
    # 不残留临时文件。
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".tmp-")] == []


def test_write_atomic_replace_new_uses_plain_name(tmp_path):
    path = write_atomic_replace(tmp_path, "作品", "正文".encode("utf-8"))
    assert path == tmp_path / "作品.txt"
    assert path.read_text(encoding="utf-8") == "正文"


# ---- .trash 安全清理 ----


def _make_engine_trash(tmp_path, scope="series", work_id="1"):
    """构造引擎工作目录 chapters/.trash，返回 (clone_root, work, trash)。"""
    clone_root = tmp_path / "clone"
    sub = "series" if scope == "series" else "novels"
    prefix = "series" if scope == "series" else "novel"
    work = clone_root / sub / f"{prefix}_{work_id}"
    chapters = work / "chapters"
    trash = chapters / ".trash"
    trash.mkdir(parents=True)
    return clone_root, work, trash


def test_purge_only_trash_regular_files(tmp_path):
    clone_root, work, trash = _make_engine_trash(tmp_path)
    chapters = work / "chapters"
    (trash / "001 旧章.txt").write_bytes(b"old1")
    (trash / "002 旧章.txt").write_bytes(b"old22")
    # 续传必需 / 引擎侧车（绝不可清）。
    (chapters / "003 现行.txt").write_bytes(b"current")
    (work / "series_1_records.csv").write_text("003,103\n", encoding="utf-8")
    (work / "pixivdesk_refresh.json").write_text("{}", encoding="utf-8")
    (work / "cover.jpg").write_bytes(b"img")

    preview = scan_trash(clone_root)
    assert preview["files"] == 2
    assert preview["bytes"] == len(b"old1") + len(b"old22")

    report = purge_trash(clone_root)
    assert report["files"] == 2
    assert report["bytes"] == len(b"old1") + len(b"old22")
    assert report["dirs_removed"] == 1  # 删空后 rmdir
    assert not trash.exists()
    assert (chapters / "003 现行.txt").read_bytes() == b"current"
    assert (work / "series_1_records.csv").read_text(encoding="utf-8") == "003,103\n"
    assert (work / "pixivdesk_refresh.json").read_bytes() == b"{}"
    assert (work / "cover.jpg").read_bytes() == b"img"


def test_purge_keeps_nested_dirs_and_symlinks(tmp_path):
    clone_root, work, trash = _make_engine_trash(tmp_path)
    (trash / "file.txt").write_bytes(b"x")
    nested = trash / "nested"
    nested.mkdir()
    (nested / "keep.txt").write_bytes(b"keep")
    target = work / "target.txt"
    target.write_bytes(b"target")
    (trash / "link.txt").symlink_to(target)

    report = purge_trash(clone_root)
    assert report["files"] == 1  # 只删普通文件 file.txt
    assert nested.exists() and (nested / "keep.txt").read_bytes() == b"keep"
    assert (trash / "link.txt").is_symlink()
    assert target.read_bytes() == b"target"
    assert trash.exists()  # 仍有嵌套目录 / 符号链接 → 不 rmdir
    assert report["dirs_removed"] == 0


def test_purge_skips_symlinked_trash_dir(tmp_path):
    clone_root, work, trash = _make_engine_trash(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    (real / "precious.txt").write_bytes(b"precious")
    trash.rmdir()
    trash.symlink_to(real, target_is_directory=True)

    report = purge_trash(clone_root)
    assert report["files"] == 0
    assert (real / "precious.txt").read_bytes() == b"precious"


def test_purge_preserves_product_dir_and_trash(tmp_path):
    # 清理只作用于下载工作目录；最终成品目录及其 .trash 一律保留，
    # 即便含有效 marker 也不清。
    clone_root = tmp_path / "clone"
    clone_root.mkdir()
    save_root = tmp_path / "out"
    save_root.mkdir()
    meta = WorkMeta(WorkType.SERIES, "1", "作品", "作者")
    marked = save_root / "作品"
    marked.mkdir()
    write_marker(marked, meta)
    (marked / ".trash").mkdir()
    (marked / ".trash" / "old.txt").write_bytes(b"old")
    (marked / "【总集】作品.txt").write_bytes(b"product")

    preview = scan_trash(clone_root)
    assert preview["files"] == 0  # 成品 .trash 不在清理范围
    report = purge_trash(clone_root)
    assert report["files"] == 0
    assert (marked / ".trash" / "old.txt").read_bytes() == b"old"
    assert (marked / "【总集】作品.txt").read_bytes() == b"product"


def test_purge_empty_missing_noop(tmp_path):
    clone_root = tmp_path / "clone"
    clone_root.mkdir()
    report = purge_trash(clone_root)
    assert report["files"] == 0 and report["dirs_removed"] == 0
    _, work, trash = _make_engine_trash(tmp_path)
    report = purge_trash(clone_root)
    assert report["files"] == 0
    assert report["dirs_removed"] == 1  # 空 .trash 删空后 rmdir
    assert not trash.exists()


def test_purge_novel_workdir_whitelist(tmp_path):
    clone_root, work, trash = _make_engine_trash(tmp_path, scope="novel", work_id="9")
    (trash / "old.txt").write_bytes(b"old")
    (work / "novel_9_records.csv").write_text("", encoding="utf-8")  # 空 records 也保留
    report = purge_trash(clone_root)
    assert report["files"] == 1
    assert (work / "novel_9_records.csv").exists()


def test_purge_skips_symlinked_intermediate_path(tmp_path):
    # 整条路径防符号链接越界：chapters 是指向工作目录外的符号链接时，
    # 其 .trash 不得被清理。
    clone_root, work, trash = _make_engine_trash(tmp_path)
    outside = tmp_path / "outside"
    (outside / ".trash").mkdir(parents=True)
    (outside / ".trash" / "precious.txt").write_bytes(b"precious")
    trash.rmdir()
    (work / "chapters").rmdir()
    (work / "chapters").symlink_to(outside, target_is_directory=True)

    report = purge_trash(clone_root)
    assert report["files"] == 0
    assert (outside / ".trash" / "precious.txt").read_bytes() == b"precious"
