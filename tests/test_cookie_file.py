"""临时凭证文件生命周期测试：注入 / 释放 / 残留清理 / 启动恢复 / 孤儿进程。

不联网；孤儿进程用 start_new_session=True 的假 CLI（内部 sleep）验证。
"""

import json
import os
import subprocess
import sys
import time

import pytest

from pixivdesk.core.cookie_file import (
    CLI_PROC_NAME,
    COOKIE_NAME,
    STATE_NAME,
    CookieFileError,
    inject_cookie,
    prepare_slot,
    probe_cli_proc,
    record_cli_proc,
    recover_cli_proc,
    recover_on_startup,
    release_cookie,
    settle_residual,
    terminate_pgid,
)

COOKIE = "PHPSESSID=secret-abc123"


def _dirs(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    return clone, state


def _state_file(state_dir):
    return state_dir / STATE_NAME


# ---- 注入 ----


def test_inject_writes_0600_and_state_contains_no_cookie(tmp_path):
    clone, state = _dirs(tmp_path)
    handle, notes = inject_cookie(clone, COOKIE, state)

    target = clone / COOKIE_NAME
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() == COOKIE.encode("utf-8")
    assert (target.stat().st_mode & 0o777) == 0o600
    assert notes == []

    st = _state_file(state)
    assert (st.stat().st_mode & 0o777) == 0o600
    text = st.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["dev"] == handle.dev and data["ino"] == handle.ino
    assert "pgid" not in data and "cli_path" not in data
    assert "tmp_file" not in data  # 无中转文件
    # 状态文件不含 Cookie 的任何子串（逐个子串断言；≥4 字符避免与 JSON
    # 字段名的无害短碎片撞车）。
    value = COOKIE.split("=", 1)[1]
    fragments = {COOKIE, "PHPSESSID", value}
    fragments |= {
        value[i:j] for i in range(len(value)) for j in range(i + 4, len(value) + 1)
    }
    for fragment in fragments:
        assert fragment not in text


def test_inject_state_written_before_cookie_bytes(tmp_path, monkeypatch):
    # 记录先于正文落盘：os.write 时状态文件已存在且 inode 与目标一致。
    clone, state = _dirs(tmp_path)
    real_write = os.write
    seen = {}

    def _write(fd, data):
        if "state" not in seen:
            seen["state"] = _state_file(state).exists()
            seen["ino"] = json.loads(
                _state_file(state).read_text(encoding="utf-8")
            )["ino"]
            seen["target_ino"] = (clone / COOKIE_NAME).stat().st_ino
        return real_write(fd, data)

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.write", _write)
    inject_cookie(clone, COOKIE, state)

    assert seen["state"] is True
    assert seen["ino"] == seen["target_ino"]


def test_prepare_slot_symlink_kept_not_followed(tmp_path):
    clone, state = _dirs(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"external=bytes\n")
    target = clone / COOKIE_NAME
    target.symlink_to(outside)

    with pytest.raises(CookieFileError) as exc:
        prepare_slot(clone, state)

    assert str(target) in str(exc.value)  # 完整路径
    assert outside.read_bytes() == b"external=bytes\n"  # 外部目标未被穿透
    assert target.is_symlink()  # 软链原样保留，不改名、不删除
    assert os.readlink(target) == str(outside)
    assert not _state_file(state).exists()


def test_prepare_slot_user_file_kept_preserves_bytes_and_mode(tmp_path):
    clone, state = _dirs(tmp_path)
    target = clone / COOKIE_NAME
    original = b"  user=own-file  \n"
    target.write_bytes(original)
    os.chmod(target, 0o644)

    with pytest.raises(CookieFileError) as exc:
        prepare_slot(clone, state)

    assert str(target) in str(exc.value)
    assert target.read_bytes() == original  # 原文件保留
    assert (target.stat().st_mode & 0o777) == 0o644
    assert list(clone.glob(f"{COOKIE_NAME}.*")) == []  # 不产生备份
    assert not _state_file(state).exists()


def test_prepare_slot_empty_file_no_record_stops_with_hint(tmp_path):
    # 记录前崩溃留下的空文件：无法证明归属，不自动删，提示可安全删除。
    clone, state = _dirs(tmp_path)
    target = clone / COOKIE_NAME
    target.write_bytes(b"")

    with pytest.raises(CookieFileError) as exc:
        prepare_slot(clone, state)

    assert str(target) in str(exc.value)
    assert "空文件" in str(exc.value) and "可安全删除" in str(exc.value)
    assert target.exists() and target.read_bytes() == b""
    assert not _state_file(state).exists()


def test_prepare_slot_directory_raises_without_changes(tmp_path):
    clone, state = _dirs(tmp_path)
    target = clone / COOKIE_NAME
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")

    with pytest.raises(CookieFileError):
        prepare_slot(clone, state)

    assert target.is_dir()
    assert (target / "keep.txt").read_text(encoding="utf-8") == "x"
    assert not _state_file(state).exists()


def test_prepare_slot_removes_own_leftover(tmp_path):
    # 本程序残留（inode 与状态一致）：直接删除并清状态，不产生备份。
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)

    notes = prepare_slot(clone, state)

    assert notes == []
    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()
    assert list(clone.glob(f"{COOKIE_NAME}.*")) == []


def test_inject_target_symlink_not_followed(tmp_path):
    clone, state = _dirs(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"external=bytes")
    target = clone / COOKIE_NAME
    target.symlink_to(outside)

    with pytest.raises(CookieFileError):
        inject_cookie(clone, COOKIE, state)

    assert outside.read_bytes() == b"external=bytes"
    assert target.is_symlink()  # 非普通文件不碰
    assert not _state_file(state).exists()


def test_inject_fsync_failure_leaves_no_residue(tmp_path, monkeypatch):
    clone, state = _dirs(tmp_path)

    def bad_fsync(fd):
        raise OSError("模拟 fsync 失败")

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.fsync", bad_fsync)
    with pytest.raises(CookieFileError):
        inject_cookie(clone, COOKIE, state)

    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()


def test_inject_write_failure_leaves_no_residue(tmp_path, monkeypatch):
    clone, state = _dirs(tmp_path)

    def bad_write(fd, data):
        raise OSError("模拟写入失败")

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.write", bad_write)
    with pytest.raises(CookieFileError):
        inject_cookie(clone, COOKIE, state)

    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()


def test_inject_cleanup_failure_keeps_state_and_warns_full_path(tmp_path, monkeypatch):
    # fsync 失败后 unlink 也失败：临时凭证仍在，必须保留清理记录供启动恢复按
    # inode 重试，报错含完整路径（不能清记录导致重启找不到）。
    clone, state = _dirs(tmp_path)

    # 状态文件原子写自身也 fsync（第 1 次），凭证文件 fsync 是第 2 次；
    # 只让第 2 次失败，确保记录已落盘后再触发凭证 fsync 失败。
    fsync_calls = {"n": 0}

    def bad_fsync(fd):
        fsync_calls["n"] += 1
        if fsync_calls["n"] >= 2:
            raise OSError("模拟 fsync 失败")

    real_unlink = os.unlink

    def bad_unlink(path):
        if str(path) == str(clone / COOKIE_NAME):
            raise OSError("模拟删除失败")
        return real_unlink(path)

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.fsync", bad_fsync)
    monkeypatch.setattr("pixivdesk.core.cookie_file.os.unlink", bad_unlink)
    with pytest.raises(CookieFileError) as ei:
        inject_cookie(clone, COOKIE, state)

    assert (clone / COOKIE_NAME).exists()
    assert _state_file(state).exists()  # 记录保留供启动恢复重试
    assert str(clone / COOKIE_NAME) in str(ei.value)
    assert COOKIE not in str(ei.value)


# ---- 释放 ----


def test_release_deletes_matching_file(tmp_path):
    clone, state = _dirs(tmp_path)
    handle, _ = inject_cookie(clone, COOKIE, state)

    assert release_cookie(handle, state) == []
    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()


def test_release_replaced_file_not_deleted_and_warns(tmp_path):
    clone, state = _dirs(tmp_path)
    handle, _ = inject_cookie(clone, COOKIE, state)
    target = clone / COOKIE_NAME
    target.unlink()
    target.write_bytes(b"someone=else")

    warnings = release_cookie(handle, state)

    assert target.read_bytes() == b"someone=else"
    assert warnings and "已被替换" in warnings[0]
    assert COOKIE not in warnings[0]
    assert not _state_file(state).exists()


def test_release_unlink_failure_keeps_state_and_warns(tmp_path, monkeypatch):
    clone, state = _dirs(tmp_path)
    handle, _ = inject_cookie(clone, COOKIE, state)
    real_unlink = os.unlink

    def bad_unlink(path):
        if str(path) == str(clone / COOKIE_NAME):
            raise OSError("模拟删除失败")
        return real_unlink(path)

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.unlink", bad_unlink)
    warnings = release_cookie(handle, state)

    assert (clone / COOKIE_NAME).exists()
    assert _state_file(state).exists()  # 保留状态供下次启动重试
    assert warnings and "删除失败" in warnings[0]
    assert COOKIE not in warnings[0]


# ---- 残留清理 settle_residual ----


def test_settle_deletes_matching_file_and_clears_state(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)

    assert settle_residual(state) == []
    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()


def test_settle_no_record_returns_empty(tmp_path):
    _clone, state = _dirs(tmp_path)
    assert settle_residual(state) == []


def test_settle_failure_keeps_state_and_warns_full_path(tmp_path, monkeypatch):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)
    real_unlink = os.unlink

    def bad_unlink(path):
        if str(path) == str(clone / COOKIE_NAME):
            raise OSError("模拟删除失败")
        return real_unlink(path)

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.unlink", bad_unlink)
    warnings = settle_residual(state)

    assert (clone / COOKIE_NAME).exists()
    assert _state_file(state).exists()  # 记录仍在 → 后续重试 / 阻止新下载
    assert warnings and str(clone / COOKIE_NAME) in warnings[0]
    assert COOKIE not in warnings[0]


def test_settle_idempotent(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)

    assert settle_residual(state) == []
    snapshot = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert settle_residual(state) == []
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == snapshot


# ---- 启动恢复 ----


def test_recover_deletes_matching_file_and_state(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)

    notes = recover_on_startup(clone, state)

    assert notes == []
    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()


def test_recover_replaced_file_kept_and_warns(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)
    target = clone / COOKIE_NAME
    target.unlink()
    target.write_bytes(b"user=file")

    notes = recover_on_startup(clone, state)

    assert target.read_bytes() == b"user=file"
    assert notes and "已被替换" in notes[0]
    assert not _state_file(state).exists()


def test_recover_no_state_no_residue_returns_empty(tmp_path):
    clone, state = _dirs(tmp_path)
    assert recover_on_startup(clone, state) == []


def test_recover_corrupt_state_keeps_credential_and_warns(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)
    _state_file(state).write_text("{corrupt", encoding="utf-8")

    notes = recover_on_startup(clone, state)

    assert (clone / COOKIE_NAME).exists()  # 无法确认归属，不删凭证
    assert notes and "手动检查" in notes[0]
    assert len(list(state.glob(f"{STATE_NAME}.corrupt.*"))) == 1


def test_recover_idempotent(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)

    first = recover_on_startup(clone, state)
    snapshot = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    second = recover_on_startup(clone, state)

    assert first == []
    assert second == []
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == snapshot


# ---- 孤儿进程 ----


def _spawn_fake_cli(tmp_path):
    cli = tmp_path / "fake_cli.py"
    cli.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(cli)], start_new_session=True)
    return cli, proc


def _pg_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def _cli_proc_file(state_dir):
    return state_dir / CLI_PROC_NAME


def test_record_cli_proc_anonymous_no_inject_state(tmp_path):
    # 匿名下载（无凭证注入）同样登记 CLI 进程。
    _clone, state = _dirs(tmp_path)
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        record_cli_proc(state, proc.pid, str(cli))
        assert _cli_proc_file(state).exists()
        assert not _state_file(state).exists()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_record_cli_proc_0600_and_no_cookie(tmp_path):
    clone, state = _dirs(tmp_path)
    inject_cookie(clone, COOKIE, state)
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        record_cli_proc(state, proc.pid, str(cli))
        path = _cli_proc_file(state)
        assert (path.stat().st_mode & 0o777) == 0o600
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        assert data["v"] == 1
        assert data["pid"] == proc.pid and data["pgid"] == proc.pid
        assert data["start_time"]  # 归一化非空启动时间
        assert data["cli_path"] == os.path.realpath(str(cli))
        value = COOKIE.split("=", 1)[1]
        fragments = {COOKIE, "PHPSESSID", value}
        fragments |= {
            value[i:j] for i in range(len(value)) for j in range(i + 4, len(value) + 1)
        }
        for fragment in fragments:
            assert fragment not in text
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_probe_cli_proc_ours_recover_terminates_and_clears(tmp_path):
    # ours 端到端：强核验通过 → recover 终止残留进程组并清登记。
    _clone, state = _dirs(tmp_path)
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        record_cli_proc(state, proc.pid, str(cli))
        data = json.loads(_cli_proc_file(state).read_text(encoding="utf-8"))
        assert probe_cli_proc(
            data["pid"], data["pgid"], data["start_time"], data["cli_path"]
        ) == "ours"
        notes = recover_cli_proc(state)
        proc.wait(timeout=10)
        assert any("已终止" in n for n in notes)
        assert not _cli_proc_file(state).exists()
        assert _pg_gone(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_probe_cli_proc_start_time_mismatch_unknown_not_killed(tmp_path):
    # PID 复用防线：登记启动时间为空或与当前不等 → unknown，不杀。
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        assert probe_cli_proc(proc.pid, proc.pid, "", str(cli)) == "unknown"
        assert probe_cli_proc(
            proc.pid, proc.pid, "Thu Jan  1 00:00:00 1970", str(cli)
        ) == "unknown"
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_probe_cli_proc_leader_dead_group_alive_unknown_not_killed(tmp_path):
    # 组长已退出但同组孙进程仍活：无法核验启动时间 → unknown，不杀。
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    proc.wait(timeout=10)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists(), "孙进程 pid 未写出"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert probe_cli_proc(
            proc.pid, proc.pid, "x", str(tmp_path / "fake_cli.py")
        ) == "unknown"
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            pytest.fail("孙进程被误杀")
    finally:
        terminate_pgid(proc.pid)


def test_probe_cli_proc_process_gone_none(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait(timeout=10)
    assert probe_cli_proc(
        proc.pid, proc.pid, "x", str(tmp_path / "fake_cli.py")
    ) == "none"


def test_probe_cli_proc_ps_failure_unknown_not_killed(tmp_path, monkeypatch):
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        def bad_run(*a, **k):
            raise OSError("模拟 ps 失败")

        monkeypatch.setattr("pixivdesk.core.cookie_file.subprocess.run", bad_run)
        assert probe_cli_proc(proc.pid, proc.pid, "x", str(cli)) == "unknown"
        assert proc.poll() is None  # unknown 不杀
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_probe_cli_proc_cli_path_mismatch_unknown_not_killed(tmp_path):
    # 启动时间一致但命令行不含登记 CLI 路径 → unknown（辅助核验），不杀。
    _clone, state = _dirs(tmp_path)
    cli, proc = _spawn_fake_cli(tmp_path)
    try:
        record_cli_proc(state, proc.pid, str(cli))
        data = json.loads(_cli_proc_file(state).read_text(encoding="utf-8"))
        assert probe_cli_proc(
            data["pid"], data["pgid"], data["start_time"],
            str(tmp_path / "other_cli.py"),
        ) == "unknown"
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_recover_cli_proc_corrupt_backs_up_and_warns_full_path(tmp_path):
    _clone, state = _dirs(tmp_path)
    path = _cli_proc_file(state)
    path.write_text("{corrupt", encoding="utf-8")

    notes = recover_cli_proc(state)

    assert notes and "手动检查" in notes[0]
    assert not path.exists()
    backups = list(state.glob(f"{CLI_PROC_NAME}.corrupt.*"))
    assert len(backups) == 1
    assert str(backups[0]) in notes[0]  # 完整路径


def test_recover_cli_proc_no_record_returns_empty(tmp_path):
    _clone, state = _dirs(tmp_path)
    assert recover_cli_proc(state) == []


def test_recover_cli_proc_foreign_clears_and_warns(tmp_path, monkeypatch):
    _clone, state = _dirs(tmp_path)
    _cli_proc_file(state).write_text(json.dumps({
        "v": 1, "pid": 999999, "pgid": 999999,
        "start_time": "x", "cli_path": "/nonexistent/cli.py",
    }), encoding="utf-8")

    def eperm(pgid, sig):
        raise PermissionError("模拟无权限")

    monkeypatch.setattr("pixivdesk.core.cookie_file.os.killpg", eperm)
    notes = recover_cli_proc(state)

    assert notes and "不属于 PixivDesk" in notes[0]
    assert not _cli_proc_file(state).exists()


def test_recover_cli_proc_unknown_keeps_record_and_warns(tmp_path, monkeypatch):
    _clone, state = _dirs(tmp_path)
    _cli_proc_file(state).write_text(json.dumps({
        "v": 1, "pid": 999999, "pgid": 999999,
        "start_time": "x", "cli_path": "/nonexistent/cli.py",
    }), encoding="utf-8")
    monkeypatch.setattr(
        "pixivdesk.core.cookie_file.os.killpg", lambda pgid, sig: None
    )

    def bad_run(*a, **k):
        raise OSError("模拟 ps 失败")

    monkeypatch.setattr("pixivdesk.core.cookie_file.subprocess.run", bad_run)
    notes = recover_cli_proc(state)

    assert notes and "手动检查" in notes[0]
    assert _cli_proc_file(state).exists()  # unknown 保留记录


def test_recover_terminates_orphan_and_deletes_cookie(tmp_path):
    clone, state = _dirs(tmp_path)
    cli = clone / "cli.py"
    cli.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    inject_cookie(clone, COOKIE, state)
    proc = subprocess.Popen(
        [sys.executable, str(cli)], start_new_session=True, cwd=str(clone)
    )
    record_cli_proc(state, proc.pid, str(cli))

    notes = recover_on_startup(clone, state)

    proc.wait(timeout=10)
    assert any("已终止" in n for n in notes)
    assert not (clone / COOKIE_NAME).exists()
    assert not _state_file(state).exists()
    assert not _cli_proc_file(state).exists()
    assert _pg_gone(proc.pid)


def test_recover_on_startup_cleans_runner_residuals(tmp_path):
    # R-10：启动恢复兜底删除上次异常退出残留的计划 / runner 文件。
    from pixivdesk.core.third_party_runner import write_plan, write_runner

    plan = write_plan(tmp_path, None, True)
    runner = write_runner(tmp_path)
    notes = recover_on_startup(None, tmp_path)
    assert not plan.exists()
    assert not runner.exists()
    assert notes == []
