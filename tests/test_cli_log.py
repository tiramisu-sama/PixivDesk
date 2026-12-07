"""cli_log 纯逻辑测试：LogTail 增量读取、_read_log_slice
基于 LogMark 的轮转/截断判断、StageTracker 阶段状态机与重试文案映射、
脱敏保证、标记唯一来源快照。不联网、不依赖 Qt。
"""

import re
import shutil

import pytest

from pixivdesk.core import cli_log
from pixivdesk.core.adapter import _read_log_slice, _redact_log
from pixivdesk.core.engine import _CONTENT_LOG_EVIDENCE, _NETWORK_LOG_EVIDENCE
from pixivdesk.core.cli_log import (
    BENCH_MARKERS,
    CHAPTER_SKIP,
    COVER_DOWNLOADING,
    COVER_EXISTS,
    COVER_FAILED,
    COVER_NONE,
    COVER_SAVED,
    COVER_SKIPPED,
    FETCHING_CONTENT,
    SERIES_RESOLVED,
    SERIES_RESOLVING,
    LogMark,
    LogTail,
    Phase,
    RetryKind,
    StageTracker,
    _TEXTS,
    mark_log,
)
from pixivdesk.core.models import WorkType


# ---- LogTail：增量读取 ----


def test_logtail_incremental(tmp_path):
    # T-L1：先 mark 后写；poll 只得本次新增完整行，再追加只得新增行。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    tail = LogTail(p, mark)
    assert tail.poll() == []  # 文件尚未创建
    p.write_bytes(b"line1\nline2\n")
    assert tail.poll() == ["line1", "line2"]
    with p.open("ab") as f:
        f.write(b"line3\n")
    assert tail.poll() == ["line3"]
    assert tail.poll() == []


def test_logtail_only_this_task_increment(tmp_path):
    # T-L2：mark 之前已有旧内容 → poll 不返回旧行。
    p = tmp_path / "download.log"
    p.write_bytes(b"old1\nold2\nold3\n")
    mark = mark_log(p)
    tail = LogTail(p, mark)
    assert tail.poll() == []
    with p.open("ab") as f:
        f.write(b"new1\n")
    assert tail.poll() == ["new1"]


def test_logtail_half_line_and_crlf_split(tmp_path):
    # T-L3：末尾半行留缓冲，补齐后输出；\r\n 拆在两次写入之间只算一个换行。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    p.write_bytes(b"[INFO] Resol")
    assert tail.poll() == []
    with p.open("ab") as f:
        f.write(b"ving Pixiv series metadata\n")
    assert tail.poll() == ["[INFO] Resolving Pixiv series metadata"]

    q = tmp_path / "crlf.log"
    t2 = LogTail(q, mark_log(q))
    q.write_bytes(b"a\r")
    assert t2.poll() == ["a"]
    with q.open("ab") as f:
        f.write(b"\nb\n")
    assert t2.poll() == ["b"]  # 不产生多余空行


def test_logtail_rotation_over_1mb(tmp_path):
    # T-L4：旧文件 1.1MB 时 mark → move 走 → 新文件从 0 读，再追加只得新增。
    p = tmp_path / "download.log"
    p.write_bytes(b"x" * (1100 * 1024))
    mark = mark_log(p)
    tail = LogTail(p, mark)
    archive = tmp_path / "archive"
    archive.mkdir()
    shutil.move(str(p), str(archive / "download.log"))
    p.write_bytes(b"new1\nnew2\n")
    assert tail.poll() == ["new1", "new2"]
    with p.open("ab") as f:
        f.write(b"new3\n")
    assert tail.poll() == ["new3"]


def test_logtail_rotation_new_file_longer_than_old_offset(tmp_path):
    # T-L5：新文件已长过旧偏移仍从 0 读（inode 判据，大小判据在此失效）。
    p = tmp_path / "download.log"
    p.write_bytes(b"o" * 100)
    mark = mark_log(p)
    tail = LogTail(p, mark)
    archive = tmp_path / "archive"
    archive.mkdir()
    shutil.move(str(p), str(archive / "old.log"))
    line = b"a" * 99 + b"\n"  # 100B
    p.write_bytes(line * 3)  # 300B > 旧偏移 100B
    assert tail.poll() == ["a" * 99] * 3


def test_logtail_truncation_same_inode(tmp_path):
    # T-L6：同一 inode 截断到 0 后再写（短于旧偏移）→ 从 0 读。
    p = tmp_path / "download.log"
    p.write_bytes(b"first line\n")  # 11B
    mark = mark_log(p)
    tail = LogTail(p, mark)
    assert tail.poll() == []
    with p.open("r+b") as f:
        f.truncate(0)
        f.write(b"new\n")  # 4B < 11B
    assert tail.poll() == ["new"]


def test_logtail_missing_at_start(tmp_path):
    # T-L7：起始文件不存在 mark=(None,None,0)；前几次 poll 得 []；创建后从 0 读。
    p = tmp_path / "missing.log"
    mark = mark_log(p)
    assert mark == LogMark(None, None, 0)
    tail = LogTail(p, mark)
    assert tail.poll() == []
    assert tail.poll() == []
    p.write_bytes(b"hello\n")
    assert tail.poll() == ["hello"]


def test_logtail_max_bytes_cap(tmp_path):
    # T-L8：单次追加 600KiB（6144×100B 行），max_bytes=256KiB → 3 次 poll 读完，
    # 行不丢、不重复。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    line = b"a" * 99 + b"\n"
    p.write_bytes(line * 6144)  # 614400B = 600KiB
    r1 = tail.poll()
    r2 = tail.poll()
    r3 = tail.poll()
    assert r1 and r2 and r3
    assert r1 + r2 + r3 == ["a" * 99] * 6144
    assert tail.poll() == []


def test_logtail_cross_block_utf8(tmp_path):
    # T-L9：多字节字符恰好落在 max_bytes 边界 → 增量解码拼接后无 U+FFFD。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p), max_bytes=8)
    p.write_bytes("abcdef界\n".encode("utf-8"))  # 10B，界 占 3B 跨 8B 边界
    r1 = tail.poll()
    r2 = tail.poll()
    assert r1 == []
    assert r2 == ["abcdef界"]
    assert all("\ufffd" not in s for s in r1 + r2)


def test_logtail_overlong_line_protection(tmp_path):
    # T-L10：70KiB 无换行 → 缓冲清空并丢弃到下一个换行；再下一行正常输出。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    p.write_bytes(b"x" * (70 * 1024))
    assert tail.poll() == []
    with p.open("ab") as f:
        f.write(b"tail\n")  # 超长行的换行：丢弃段不作为行输出
    assert tail.poll() == []
    with p.open("ab") as f:
        f.write(b"next\n")
    assert tail.poll() == ["next"]


def test_logtail_oserror_returns_empty(tmp_path, monkeypatch):
    # T-L11：open 抛 PermissionError → 返回 []，不向外抛。
    p = tmp_path / "download.log"
    p.write_bytes(b"data\n")
    tail = LogTail(p, mark_log(p))

    def _deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(cli_log, "open", _deny, raising=False)
    assert tail.poll() == []


def test_logtail_overlong_complete_line_lf(tmp_path):
    # T-L12：默认参数，一次写入 70KiB + \n + next\n，一次 poll 只返回 ['next']。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    p.write_bytes(b"x" * (70 * 1024) + b"\nnext\n")
    assert tail.poll() == ["next"]


def test_logtail_overlong_complete_line_crlf(tmp_path):
    # T-L13：同上，换行改为 \r\n。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    p.write_bytes(b"x" * (70 * 1024) + b"\r\nnext\r\n")
    assert tail.poll() == ["next"]


def test_logtail_overlong_complete_line_cr(tmp_path):
    # T-L14：同上，换行改为 \r。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p))
    p.write_bytes(b"x" * (70 * 1024) + b"\rnext\r")
    assert tail.poll() == ["next"]


def test_logtail_overlong_boundary_max_line(tmp_path):
    # T-L15：max_line=16，16 字符 + \n 保留、17 字符 + \n 丢弃；其后 ok\n 均正常。
    p = tmp_path / "keep.log"
    tail = LogTail(p, mark_log(p), max_line=16)
    p.write_bytes(b"a" * 16 + b"\nok\n")
    assert tail.poll() == ["a" * 16, "ok"]
    q = tmp_path / "drop.log"
    t2 = LogTail(q, mark_log(q), max_line=16)
    q.write_bytes(b"a" * 17 + b"\nok\n")
    assert t2.poll() == ["ok"]


def test_logtail_overlong_complete_no_discarding_spillover(tmp_path):
    # T-L16：max_line=16，一次读入「超长\n短\n」返回 ['短']，_discarding 仍 False；
    # 再追加 x\n 返回 ['x']（完整超长行不设 discarding，不连坐下一行）。
    p = tmp_path / "download.log"
    tail = LogTail(p, mark_log(p), max_line=16)
    p.write_bytes(b"a" * 17 + b"\nshort\n")
    assert tail.poll() == ["short"]
    assert tail._discarding is False
    with p.open("ab") as f:
        f.write(b"x\n")
    assert tail.poll() == ["x"]


# ---- _read_log_slice：基于 LogMark 的判断 ----


def test_read_log_slice_normal_offset(tmp_path):
    # T-S1：从 offset 开始读。
    p = tmp_path / "download.log"
    p.write_bytes(b"old\n")
    mark = mark_log(p)
    with p.open("ab") as f:
        f.write(b"new\n")
    assert _read_log_slice(p, mark) == "new\n"


def test_read_log_slice_rotation_includes_head(tmp_path):
    # T-S2：轮转且新文件比旧偏移长 → 从 0 读，包含开头 401 证据。
    p = tmp_path / "download.log"
    p.write_bytes(b"o" * 100)
    mark = mark_log(p)
    archive = tmp_path / "archive"
    archive.mkdir()
    shutil.move(str(p), str(archive / "old.log"))
    p.write_bytes(b"Status code: 401\n" + b"z" * 200)
    s = _read_log_slice(p, mark)
    assert s.startswith("Status code: 401\n")
    assert "o" * 100 not in s


def test_read_log_slice_truncation(tmp_path):
    # T-S3：截断 → 从 0 读。
    p = tmp_path / "download.log"
    p.write_bytes(b"first line\n")
    mark = mark_log(p)
    with p.open("r+b") as f:
        f.truncate(0)
        f.write(b"new\n")
    assert _read_log_slice(p, mark) == "new\n"


def test_read_log_slice_missing(tmp_path):
    # T-S4：文件不存在 → ""。
    p = tmp_path / "nope.log"
    assert _read_log_slice(p, mark_log(p)) == ""


# ---- _read_log_slice：头尾切片 ----


def test_read_log_slice_small_increment_byte_identical(tmp_path):
    # S-1：增量 ≤ 64KiB 与旧实现逐字节相同（等于完整增量，含非法 UTF-8 replace）。
    p = tmp_path / "download.log"
    p.write_bytes(b"old\n")
    mark = mark_log(p)
    payload = b"[INFO] line\n" * 5000 + b"\xff\xfe tail\n"
    with p.open("ab") as f:
        f.write(payload)
    assert _read_log_slice(p, mark) == payload.decode("utf-8", errors="replace")


def test_read_log_slice_head_tail_200kib(tmp_path):
    # S-2：200KiB 增量 → 以第一行开头、以最后一行（终态 ERROR）结尾，省略标记
    # 字节数正确，总长度 ≤ 64KiB + 标记长度。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    first = b"[INFO] first line\n"
    last = b"[ERROR] final failure\n"
    filler = b"x" * 99 + b"\n"
    n = (200 * 1024 - len(first) - len(last)) // len(filler)
    payload = first + filler * n + last
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    assert s.startswith("[INFO] first line\n")
    assert s.endswith("[ERROR] final failure\n")
    head = payload[: 16 * 1024]
    head = head[: head.rfind(b"\n") + 1]
    tail = payload[-48 * 1024 :]
    tail = tail[tail.find(b"\n") + 1 :]
    omitted = len(payload) - len(head) - len(tail)
    marker = f"\n[…中间已省略 {omitted} 字节…]\n"
    assert s == head.decode("utf-8") + marker + tail.decode("utf-8")
    assert len(s.encode("utf-8")) <= 64 * 1024 + len(marker.encode("utf-8"))


def test_read_log_slice_line_aligned(tmp_path):
    # S-3：头部末尾与尾部开头都是完整行，没有半行。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    lines = [f"[INFO] line {i:06d}\n".encode("utf-8") for i in range(12000)]
    payload = b"".join(lines)
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    head = payload[: 16 * 1024]
    head = head[: head.rfind(b"\n") + 1]
    tail = payload[-48 * 1024 :]
    tail = tail[tail.find(b"\n") + 1 :]
    omitted = len(payload) - len(head) - len(tail)
    assert s == head.decode() + f"\n[…中间已省略 {omitted} 字节…]\n" + tail.decode()
    assert head.endswith(b"\n")
    assert tail.split(b"\n", 1)[0] + b"\n" in lines


def test_read_log_slice_multibyte_boundary_no_replacement(tmp_path):
    # S-4：头尾边界附近有中文多字节字符，按行对齐保证无 U+FFFD。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    line = "[INFO] 中文内容边界测试\n".encode("utf-8")
    payload = line * (100 * 1024 // len(line) + 1)
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    assert "\ufffd" not in s
    assert "…中间已省略 " in s


def test_read_log_slice_single_long_line_no_newline(tmp_path):
    # S-5：单行 200KiB、没有换行 → 不报错，头尾都保留原始块（不做对齐）。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    payload = b"y" * (200 * 1024)
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    omitted = len(payload) - 16 * 1024 - 48 * 1024
    assert s == (
        "y" * (16 * 1024)
        + f"\n[…中间已省略 {omitted} 字节…]\n"
        + "y" * (48 * 1024)
    )


def test_read_log_slice_rotation_long_log_head_tail(tmp_path):
    # S-6：轮转（inode 变化）与截断 + 超长日志 → 从 0 读，头加尾行为正确。
    p = tmp_path / "download.log"
    p.write_bytes(b"o" * 100)
    mark = mark_log(p)
    archive = tmp_path / "archive"
    archive.mkdir()
    shutil.move(str(p), str(archive / "old.log"))
    first = b"Status code: 401\n"
    last = b"[ERROR] terminal\n"
    payload = first + (b"z" * 99 + b"\n") * 2000 + last
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    assert s.startswith("Status code: 401\n")
    assert s.endswith("[ERROR] terminal\n")
    assert "o" * 100 not in s
    assert "…中间已省略 " in s
    # 同 inode 截断后重写更短（仍超预算）的内容 → 也从 0 读。
    mark2 = mark_log(p)
    payload2 = first + (b"z" * 99 + b"\n") * 1000 + last
    with p.open("r+b") as f:
        f.truncate(0)
        f.write(payload2)
    s2 = _read_log_slice(p, mark2)
    assert s2.startswith("Status code: 401\n")
    assert s2.endswith("[ERROR] terminal\n")
    assert "…中间已省略 " in s2


def test_read_log_slice_cookie_in_tail_fully_redacted(tmp_path):
    # S-7：Cookie 出现在尾部某一行 → 经 _redact_log 完全脱敏；安全切点保证
    # 任意截断位置都不会残留半截 Cookie。
    cookie = "PHPSESSID=abc123_secret; device_token=xyz789_secret"
    p = tmp_path / "download.log"
    mark = mark_log(p)
    payload = (
        b"[INFO] padding line\n" * 4000
        + f"[WARN] request with cookie {cookie}\n".encode("utf-8")
        + b"[ERROR] done\n"
    )
    p.write_bytes(payload)
    s = _redact_log(_read_log_slice(p, mark), cookie)
    # _redact_log 先整串替换为 ***，再按 key=value 片段兜底；整串命中后不留任何片段。
    assert "abc123" not in s
    assert "xyz789" not in s
    assert "PHPSESSID" not in s
    assert "device_token" not in s
    assert "request with cookie ***" in s


def test_read_log_slice_marker_contains_no_evidence(tmp_path):
    # S-8：省略标记不含任何失败分类证据子串（不得干扰 _evaluate 判定）。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    p.write_bytes((b"x" * 99 + b"\n") * 2000)
    s = _read_log_slice(p, mark)
    m = re.search(r"\n\[…中间已省略 \d+ 字节…\]\n", s)
    assert m is not None
    marker = m.group(0)
    for pattern in _NETWORK_LOG_EVIDENCE + _CONTENT_LOG_EVIDENCE + ("Status code",):
        assert pattern not in marker
    assert "error" not in marker.lower()


# ---- _read_log_slice：安全切点 ----

_R_COOKIE = (
    "PHPSESSID=12345_SECRETVALUE_abcdefghijklmnopqrstuvwxyz; "
    "device_token=TOKENVALUE_0123456789"
)
_R_VALUES = ("12345_SECRETVALUE_abcdefghijklmnopqrstuvwxyz", "TOKENVALUE_0123456789")


def _assert_no_secret_residue(text: str) -> None:
    """无残留判定：两个凭证值的任意 6 字符窗口都不出现在脱敏后文本中。"""
    for value in _R_VALUES:
        for i in range(len(value) - 5):
            assert value[i : i + 6] not in text, f"残留凭证片段 {value[i:i+6]!r}"


def _slice_parts(s: str) -> tuple[str, int, str]:
    m = re.search(r"\n\[…中间已省略 (\d+) 字节…\]\n", s)
    assert m is not None
    return s[: m.start()], int(m.group(1)), s[m.end() :]


@pytest.mark.parametrize("kind", ["full", "fragment"])
def test_read_log_slice_head_cut_avoids_secret(tmp_path, kind):
    # R-1：单行无换行，头切点穿过凭证（起点 = HEAD - k）→ 凭证整段被省略、
    # 无半截残留；标记之前的部分正好是凭证之前的 y。
    sec = _R_COOKIE if kind == "full" else "device_token=TOKENVALUE_0123456789"
    p = tmp_path / "download.log"
    mark = mark_log(p)
    for k in (1, 10, len(sec) // 2, len(sec) - 1):
        start = 16 * 1024 - k
        payload = b"y" * start + sec.encode() + b"y" * (200 * 1024 - start - len(sec))
        p.write_bytes(payload)
        s = _read_log_slice(p, mark, cookie=_R_COOKIE)
        _assert_no_secret_residue(_redact_log(s, _R_COOKIE))
        before, _omitted, _after = _slice_parts(s)
        assert before == "y" * start, f"k={k} 头部应退到凭证起点"


@pytest.mark.parametrize("kind", ["full", "fragment"])
def test_read_log_slice_tail_cut_avoids_secret(tmp_path, kind):
    # R-2：单行无换行，尾切点穿过凭证（起点 = size - TAIL - k）。
    # k=0：凭证恰好从切点开始 → 完整保留并被脱敏；k>0：凭证整段被省略，
    # 尾部以凭证之后的内容开头。
    sec = _R_COOKIE if kind == "full" else "device_token=TOKENVALUE_0123456789"
    p = tmp_path / "download.log"
    mark = mark_log(p)
    size = 200 * 1024
    for k in (0, 1, 10, len(sec) // 2, len(sec) - 1):
        start = size - 48 * 1024 - k
        payload = b"y" * start + sec.encode() + b"y" * (size - start - len(sec))
        p.write_bytes(payload)
        s = _read_log_slice(p, mark, cookie=_R_COOKIE)
        _assert_no_secret_residue(_redact_log(s, _R_COOKIE))
        _before, _omitted, after = _slice_parts(s)
        if k > 0:
            assert after == "y" * (size - start - len(sec)), f"k={k} 尾部应从凭证之后开始"
        else:
            expected = "***" if kind == "full" else "device_token=***"
            assert _redact_log(after, _R_COOKIE).startswith(expected)


def test_read_log_slice_long_line_with_newlines_no_residue(tmp_path):
    # R-3：凭证所在行长 20KiB 且跨过头切点，但预算内仍能找到更早的 \n →
    # 按行对齐与安全切点叠加正确，无残留。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    prefix = (b"x" * 99 + b"\n") * 120  # 12000B，含换行
    cred_line = b"y" * (10 * 1024) + _R_COOKIE.encode() + b"y" * (10 * 1024) + b"\n"
    filler = (b"z" * 99 + b"\n") * ((200 * 1024 - len(prefix) - len(cred_line)) // 100)
    payload = prefix + cred_line + filler
    p.write_bytes(payload)
    s = _read_log_slice(p, mark, cookie=_R_COOKIE)
    _assert_no_secret_residue(_redact_log(s, _R_COOKIE))
    before, _omitted, _after = _slice_parts(s)
    assert before == prefix.decode()  # 按行对齐仍优先


@pytest.mark.parametrize("pre", [0, 1, 2])
def test_read_log_slice_multibyte_cut_no_fffd(tmp_path, pre):
    # R-4：无换行，中文字符分别跨头/尾切点 → 不产生新 U+FFFD，
    # 头部字节数在 [HEAD-3, HEAD]、尾部字节数在 [TAIL-3, TAIL]。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    unit = "中文字符".encode()
    n = (200 * 1024 - pre) // len(unit)
    payload = b"a" * pre + unit * n
    p.write_bytes(payload)
    s = _read_log_slice(p, mark)
    assert "\ufffd" not in s
    before, _omitted, after = _slice_parts(s)
    assert 16 * 1024 - 3 <= len(before.encode()) <= 16 * 1024
    assert 48 * 1024 - 3 <= len(after.encode()) <= 48 * 1024


def test_read_log_slice_invalid_cont_bytes_bounded(tmp_path):
    # R-6：200KiB 非法续字节 + cookie → 不报错、不无限回退，输出有界。
    p = tmp_path / "download.log"
    mark = mark_log(p)
    p.write_bytes(b"\x80" * (200 * 1024))
    s = _read_log_slice(p, mark, cookie=_R_COOKIE)
    assert len(s) <= 64 * 1024 + 64


def test_read_log_slice_small_with_cookie_byte_identical(tmp_path):
    # R-7：≤64KiB 增量带 cookie 参数与不带逐字节相同（该分支代码不动）。
    p = tmp_path / "download.log"
    p.write_bytes(b"old\n")
    mark = mark_log(p)
    payload = b"[INFO] line\n" * 4000 + "中文\n".encode() + _R_COOKIE.encode() + b"\n\xff\n"
    with p.open("ab") as f:
        f.write(payload)
    a = _read_log_slice(p, mark, cookie=_R_COOKIE)
    b = _read_log_slice(p, mark)
    assert a == b == payload.decode("utf-8", errors="replace")


# ---- StageTracker：系列阶段 ----


def test_series_full_forward_sequence():
    # T-P1：全程正向，阶段文案依次推进。
    t = StageTracker(WorkType.SERIES)
    assert t.stage(0, "下载章节") == "启动第三方…"
    t.feed("===== 2026-01-01 =====")
    assert t.stage(0, "下载章节") == "解析系列…"
    t.feed("[INFO] Resolving Pixiv series metadata")
    assert t.stage(0, "下载章节") == "获取系列总览…"
    t.feed("[INFO] Cover image already exists. Skipping")
    assert t.stage(0, "下载章节") == "获取系列目录…"
    t.feed("[INFO] Series resolved successfully")
    assert t.stage(0, "下载章节") == "目录已解析…"
    t.feed("[INFO] Chapter 001 already exists locally. Skipping")
    assert t.stage(0, "下载章节") == "下载章节"


def test_series_phase_monotonic():
    # T-P2：CHAPTERS 后再喂 Resolving / Cover 行，文案不回退。
    t = StageTracker(WorkType.SERIES)
    for line in (SERIES_RESOLVING, COVER_EXISTS, SERIES_RESOLVED, CHAPTER_SKIP):
        t.feed(line)
    assert t.stage(0, "下载章节") == "下载章节"
    t.feed(SERIES_RESOLVING)
    assert t.stage(0, "下载章节") == "下载章节"
    t.feed(COVER_EXISTS)
    assert t.stage(0, "下载章节") == "下载章节"


def test_series_skip_levels():
    # T-P3：没有 Cover 行，直接 Resolving → resolved 正常前进。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    assert t.stage(0, "下载章节") == "获取系列总览…"
    t.feed(SERIES_RESOLVED)
    assert t.stage(0, "下载章节") == "目录已解析…"


def test_series_resume_baseline():
    # T-P4：续传首次 stage(completed=20) 无章节行 → 仍显示总览；21 → 下载章节。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    assert t.stage(20, "下载章节") == "获取系列总览…"
    assert t.stage(21, "下载章节") == "下载章节"


def test_series_completed_over_baseline_without_logs():
    # T-P5：completed > baseline 即使无任何日志行也进入 CHAPTERS。
    t = StageTracker(WorkType.SERIES)
    assert t.stage(5, "下载章节") == "启动第三方…"
    assert t.stage(6, "下载章节") == "下载章节"


def test_series_unknown_line_only_running():
    # T-P6：未知/乱码行只推进到 RUNNING，空行忽略，不抛异常。
    t = StageTracker(WorkType.SERIES)
    t.feed("\x00\xff random garbage 乱码")
    assert t.stage(0, "下载章节") == "解析系列…"
    t.feed("")
    assert t.stage(0, "下载章节") == "解析系列…"


# ---- 重试文案映射 ----


def test_retry_timeout_display_k_plus_one():
    # T-RT1：attempt 1/3 → 重试 2/3；attempt 2/3 → 重试 3/3。
    t = StageTracker(WorkType.SERIES)
    t.feed("Series overview request timed out on attempt 1/3. Retrying...")
    assert t.stage(0, "下载章节") == "请求超时，重试 2/3…"
    t.feed("Series overview request timed out on attempt 2/3. Retrying...")
    assert t.stage(0, "下载章节") == "请求超时，重试 3/3…"


def test_retry_connection():
    # T-RT2。
    t = StageTracker(WorkType.SERIES)
    t.feed(
        "Connection error occurred during series metadata request "
        "on attempt 1/3. Retrying..."
    )
    assert t.stage(0, "下载章节") == "连接出错，重试 2/3…"


def test_retry_request():
    # T-RT3。
    t = StageTracker(WorkType.SERIES)
    t.feed("Request error occurred during series overview on attempt 2/3: boom")
    assert t.stage(0, "下载章节") == "请求出错，重试 3/3…"


def test_retry_exhausted():
    # T-RT4：attempt 3/3 → 已用尽，不出现「重试 4/3」。
    t = StageTracker(WorkType.SERIES)
    t.feed("Series overview request timed out on attempt 3/3. Retrying...")
    assert t.stage(0, "下载章节") == "请求超时，重试已用尽"


def test_retry_out_of_range_ignored():
    # T-RT5：越界/非法 k/n 完全忽略（不动阶段、不清叠加态）。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    base = t.stage(0, "下载章节")
    for bad in ("on attempt 0/3", "on attempt 4/3", "on attempt 99/99"):
        t.feed(f"Request error occurred during x {bad}. Retrying...")
        assert t.stage(0, "下载章节") == base
    # 已有叠加态时越界行也不清除它。
    t2 = StageTracker(WorkType.SERIES)
    t2.feed("x timed out on attempt 1/3. Retrying...")
    assert t2.stage(0, "下载章节") == "请求超时，重试 2/3…"
    t2.feed("Request error occurred during x on attempt 0/3. Retrying...")
    assert t2.stage(0, "下载章节") == "请求超时，重试 2/3…"


def test_retry_cleared_by_forward_line():
    # T-RT6：重试后紧跟 Cover / resolved 行 → 叠加态清除，显示新阶段。
    t = StageTracker(WorkType.SERIES)
    t.feed("x timed out on attempt 1/3. Retrying...")
    assert t.stage(0, "下载章节") == "请求超时，重试 2/3…"
    t.feed(COVER_EXISTS)
    assert t.stage(0, "下载章节") == "获取系列目录…"
    t.feed("Connection error occurred during x on attempt 1/3. Retrying...")
    assert t.stage(0, "下载章节") == "连接出错，重试 2/3…"
    t.feed(SERIES_RESOLVED)
    assert t.stage(0, "下载章节") == "目录已解析…"


def test_retry_in_chapters_and_completed_clears():
    # T-RT7：CHAPTERS 阶段重试不再拼接 default 前缀；completed 增加后叠加态清除。
    t = StageTracker(WorkType.SERIES)
    t.feed(CHAPTER_SKIP)
    assert t.stage(0, "下载章节") == "下载章节"
    t.feed("Series overview request timed out on attempt 1/3. Retrying...")
    assert t.stage(0, "下载章节") == "请求超时，重试 2/3…"
    assert t.stage(1, "下载章节") == "下载章节"


# ---- 脱敏 ----


def test_stage_never_leaks_log_content():
    # T-X1：含路径/Cookie/URL/日文的恶意行，所有 stage 输出都不含敏感片段。
    malicious = [
        "[INFO] Cover image already exists. Skipping download: /Users/x/secret/cover.jpg",
        "[WARNING] Cookie PHPSESSID=abc123_secret injected",
        "[INFO] GET https://www.pixiv.net/ajax/series/123?token=xyz",
        "[INFO] 标题：日本語のタイトル秘密",
        "Request error occurred during https://pixiv.net PHPSESSID=abc123 "
        "on attempt 1/3. Retrying...",
    ]
    forbidden = ["/Users", "secret", "PHPSESSID", "abc123", "http", "pixiv.net", "日本語", "秘密"]
    for wt, default in ((WorkType.SERIES, "下载章节"), (WorkType.NOVEL, "下载正文")):
        for line in malicious:
            t = StageTracker(wt)
            t.feed(line)
            for completed in (0, 1, 5):
                out = t.stage(completed, default)
                for bad in forbidden:
                    assert bad not in out


def test_stage_output_always_from_fixed_texts():
    # T-X2：枚举所有状态组合，返回值永远属于 _TEXTS 取值 ∪ {default}，无拼接形式。
    retry_texts = set()
    for kind in RetryKind:
        retry_texts.add(_TEXTS[f"retry_{kind.value}_exhausted"])
        for n in range(1, 10):
            for k in range(1, n):  # 显示 k+1 ∈ 2..n
                retry_texts.add(_TEXTS[f"retry_{kind.value}"].format(k=k + 1, n=n))
    static = {v for v in _TEXTS.values() if "{k}" not in v}
    marker_lines = [
        "===== 2026-01-01 =====",
        SERIES_RESOLVING,
        COVER_EXISTS,
        COVER_SAVED,
        SERIES_RESOLVED,
        CHAPTER_SKIP,
        FETCHING_CONTENT,
        "unknown garbage 乱码",
    ]
    retry_lines = [
        f"{prefix} on attempt {k}/{n}. Retrying..."
        for prefix in (
            "x timed out",
            "Connection error occurred during x",
            "Request error occurred during x",
        )
        for n in range(1, 10)
        for k in range(1, n + 1)
    ]
    for wt, default in ((WorkType.SERIES, "下载章节"), (WorkType.NOVEL, "下载正文")):
        allowed = static | retry_texts | {default}
        t = StageTracker(wt)
        for line in marker_lines + retry_lines:
            t.feed(line)
            for completed in (0, 1, 20, 21):
                assert t.stage(completed, default) in allowed


# ---- 标记唯一来源 ----


def test_bench_markers_snapshot():
    # T-M1：BENCH_MARKERS 与第三方日志字面值快照一致。
    snapshot = {
        "d_start": "Resolving Pixiv series metadata",
        "cover_skip": "Cover image already exists",
        "d_end": "Series resolved successfully",
        "retry": ["Retrying...", "on attempt"],
        "contaminate": ["Fetching novel content"],
        "chapter_skip": "already exists locally. Skipping",
        "fatal": [
            "Failed to resolve series metadata",
            "timed out after multiple attempts",
            "A network error occurred",
        ],
    }
    assert BENCH_MARKERS == snapshot


# ---- 单篇 ----


def test_novel_stage_sequence():
    # T-N1：启动 → 头 → 获取作品信息 → Fetching → 获取正文 → completed=1 → 下载正文。
    t = StageTracker(WorkType.NOVEL)
    assert t.stage(0, "下载正文") == "启动第三方…"
    t.feed("===== 2026-01-01 =====")
    assert t.stage(0, "下载正文") == "获取作品信息…"
    t.feed("[INFO] Fetching novel content")
    assert t.stage(0, "下载正文") == "获取正文…"
    assert t.stage(1, "下载正文") == "下载正文"
    # 重试映射同系列。
    t2 = StageTracker(WorkType.NOVEL)
    t2.feed("Novel request timed out on attempt 1/3. Retrying...")
    assert t2.stage(0, "下载正文") == "请求超时，重试 2/3…"


# ---- 封面阶段 ----


@pytest.mark.parametrize(
    "end_line, expected",
    [
        (COVER_SAVED, "获取系列目录…"),
        (COVER_EXISTS, "获取系列目录…"),
        (COVER_NONE, "获取系列目录…"),
        (COVER_FAILED[0], "获取系列目录…"),
        (COVER_FAILED[1], "获取系列目录…"),
    ],
)
def test_cover_phase_then_catalog(end_line, expected):
    # T-3：封面下载中显示「下载封面…」，任一封面结束标记后进入目录阶段。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    assert t.stage(0, "下载正文") == "获取系列总览…"
    t.feed(f"[INFO] {COVER_DOWNLOADING}: https://example.invalid/cover.jpg")
    assert t.stage(0, "下载正文") == "下载封面…"
    t.feed(f"[INFO] {end_line}: /tmp/cover.jpg")
    assert t.stage(0, "下载正文") == expected


def test_no_cover_lines_still_advance():
    # T-3：只有 RESOLVING / RESOLVED、没有任何封面行时也不会卡在总览。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    t.feed(SERIES_RESOLVED)
    assert t.stage(0, "下载正文") == "目录已解析…"
    t.feed(FETCHING_CONTENT)
    assert t.stage(0, "下载正文") == "下载正文"
    assert t.phase is Phase.CHAPTERS


def test_cover_markers_do_not_enter_bench_markers():
    # T-3：BENCH_MARKERS 不因封面阶段新增键（T-M1 快照另行保证）。
    assert "cover_downloading" not in BENCH_MARKERS
    assert "cover_saved" not in BENCH_MARKERS
    assert "cover_none" not in BENCH_MARKERS


def test_replay_markers_do_not_change_phase_or_classification():
    # R-12：runner 回放命中 / 未命中标记不推进阶段、不落入失败分类。
    t = StageTracker(WorkType.SERIES)
    t.feed(SERIES_RESOLVING)
    t.feed("[INFO] [PixivDesk] catalog replay hit")
    t.feed("[INFO] [PixivDesk] catalog replay miss")
    assert t.phase is Phase.OVERVIEW
    # 跳过封面直接进入目录阶段。
    t.feed("[INFO] [PixivDesk] series cover skipped")
    assert t.stage(0, "下载正文") == "获取系列目录…"
