"""下载引擎集成测试（不联网、不启真实第三方 CLI）。

用假 CLI 替换 DownloaderAdapter.run：执行真实的下载前清理，再为缺失 / 被刷新
的章节落盘新正文与完成记录，从而端到端验证刷新判定与令牌记录规则、
原始标题流与总集合并集成。
"""

import csv
import hashlib
import os
import re
import threading
import time
from pathlib import Path

import pytest
import requests

from pixivdesk.core import engine as engine_module
from pixivdesk.core.adapter import (
    AdapterResult,
    Artifacts,
    DownloaderAdapter,
    _read_log_slice,
    _redact_log,
    collect_artifacts,
    effective_chapter_numbers,
    load_cache_versions,
    load_digests,
    load_record_rows,
    load_refresh_tokens,
    resume_valid_numbers,
    save_refresh_tokens,
    save_version_sidecar,
)
from pixivdesk.core.auth import AuthService, CatalogEntry, CookieReadResult, CookieReadStatus
from pixivdesk.core.cli_log import mark_log
from pixivdesk.core.cookie_file import CookieFileError
from pixivdesk.core.engine import DownloadEngine
from pixivdesk.core.manual_merge import (
    MergeSelectionModel,
    run_manual_merge,
    scan_library,
)
from pixivdesk.core.merge import parse_chapter_filename
from pixivdesk.core.filenames import MARKER_NAME, marker_payload
from pixivdesk.core.models import (
    ErrorCategory,
    LoginStatus,
    TaskStatus,
    WorkMeta,
    WorkRef,
    WorkType,
)


def _simulate_download(adapter, work_ref, work, expected_ids, redownload, only=None):
    """模拟第三方 CLI：按「章节文件是否存在」续传（与固定 CLI 一致），为缺失章
    落盘正文并按章号替换完成记录（save_chapter_record 语义），再重建系列 info。
    only 限定本次允许下载的章号（模拟部分成功）；返回本次实际写盘的章号列表。"""
    scope = "series" if work_ref.work_type is WorkType.SERIES else "novel"
    record_file = work / f"{scope}_{work_ref.work_id}_records.csv"
    by_num: dict[int, str] = {}
    for num_str, novel_id in load_record_rows(str(record_file)):
        try:
            by_num[int(num_str)] = str(novel_id)
        except ValueError:
            continue
    chapters_dir = work / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)
    existing_nums = set()
    for name in os.listdir(chapters_dir):
        if not name.lower().endswith(".txt"):
            continue
        number, _ = parse_chapter_filename(name)
        if number.isdigit():
            existing_nums.add(int(number))
    total = len(expected_ids) if expected_ids else 1
    written = []
    for num in range(1, total + 1):
        if num in existing_nums:
            continue
        if only is not None and num not in only:
            continue
        novel_id = expected_ids[num - 1] if expected_ids else work_ref.work_id
        content = redownload.get(num, f"正文{num}\n".encode("utf-8"))
        (chapters_dir / f"{num:03d} 清洗{num}.txt").write_bytes(content)
        by_num[num] = str(novel_id)
        written.append(num)
    with open(record_file, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        for num in sorted(by_num):
            writer.writerow([f"{num:03d}", by_num[num]])
    if work_ref.work_type is WorkType.SERIES:
        (work / f"series_{work_ref.work_id}_info.txt").write_text(
            f"系列名称: 系列\n作者: 作者\n章节数: {total}\n", encoding="utf-8"
        )
    return written


def _fake_cli(redownload=None, fail=False, only=None, half=None, cancel=False,
              raise_exc=None, truncate_csv=False):
    """返回替换 DownloaderAdapter.run 的假 CLI（保留真实清理与快照语义）。

    only：本次允许下载的章号集合（模拟部分成功）；
    half：{章号: (文件名, 字节)} 只写半截 / 改名文件、不写完成记录；
    cancel：写入后返回已取消；raise_exc：写入后抛出该异常（模拟 I/O 错误）；
    truncate_csv：落盘正文后把 records.csv 截断为空再报错（模拟固定版 CLI 写坏
    CSV）；fail：不落盘任何新正文。异常时与真实 run 一致：先恢复
    受保护章再抛出。
    """
    calls = []
    redownload = redownload or {}

    def spy_run(self, work_ref, cookie, *, cancel_event, on_progress=None,
                on_log=None, expected_chapter_ids=None, refresh_numbers=None,
                on_notice=None, timeline=None, replay_records=None):
        refresh = set(refresh_numbers or set())
        work = self.work_dir(work_ref)
        stale = self._stale_chapter_numbers(work_ref, work, expected_chapter_ids)
        pre = collect_artifacts(str(self.clone_root), work_ref)
        shrink = set()
        if work_ref.work_type is WorkType.SERIES and expected_chapter_ids is not None:
            total = len(expected_chapter_ids)
            for name in pre.chapters:
                number, _ = parse_chapter_filename(name)
                if number.isdigit() and int(number) > total:
                    shrink.add(int(number))
            for num_str, _ in pre.record_rows:
                try:
                    num = int(num_str)
                except ValueError:
                    continue
                if num > total:
                    shrink.add(num)
        protected = refresh | stale | shrink
        prior_valid = resume_valid_numbers(work_ref, pre, expected_chapter_ids, work)
        backup = self._snapshot_refresh(work_ref, protected)
        written = []
        prior_records = None
        try:
            errors = self.clean_work_dir(work_ref, expected_chapter_ids, refresh_numbers)
            assert errors == []
            prior = self._completed_record_map(work_ref, work)
            prior_records = load_record_rows(str(self._record_file(work_ref, work)))
            if half:
                chapters_dir = work / "chapters"
                chapters_dir.mkdir(parents=True, exist_ok=True)
                for name, content in half.values():
                    (chapters_dir / name).write_bytes(content)
            elif not fail:
                written = _simulate_download(
                    self, work_ref, work, expected_chapter_ids, redownload, only
                )
            artifacts = collect_artifacts(str(self.clone_root), work_ref)
            calls.append({
                "expected": expected_chapter_ids,
                "refresh": refresh,
                "written": written,
                "cookie": cookie,
            })
            if truncate_csv:
                self._record_file(work_ref, work).write_text("", encoding="utf-8")
                raise OSError("模拟 CLI 写 CSV 截断后报错")
            if raise_exc is not None:
                raise raise_exc
            return AdapterResult(
                exit_code=-1 if cancel else 0,
                cancelled=cancel,
                artifacts=artifacts,
                prior_completed=prior,
                refresh_backup=backup,
                protected_numbers=protected,
                prior_valid=prior_valid,
                prior_records=prior_records,
            )
        except Exception:
            self.restore_refresh_backup(
                work_ref, backup, protected, baseline_records=prior_records
            )
            raise

    spy_run.calls = calls
    return spy_run


def _setup(tmp_path, monkeypatch, work_type, work_id, meta, entries=None,
           disk_chapters=None, records=None, old_tokens=None):
    auth = AuthService()
    monkeypatch.setattr(auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.OK, cookie="c"))
    monkeypatch.setattr(auth, "fetch_meta", lambda *a, **k: (LoginStatus.OK, meta, ""))
    if work_type is WorkType.SERIES:
        monkeypatch.setattr(auth, "fetch_series_catalog", lambda *a, **k: entries)
    adapter = DownloaderAdapter(
        "python", str(tmp_path / "clone" / "cli.py"), state_dir=tmp_path / "state"
    )
    work = adapter.work_dir(WorkRef(work_type, work_id))
    if disk_chapters:
        (work / "chapters").mkdir(parents=True, exist_ok=True)
        for name, content in disk_chapters.items():
            (work / "chapters" / name).write_bytes(content)
    if records is not None:
        scope = "series" if work_type is WorkType.SERIES else "novel"
        with open(work / f"{scope}_{work_id}_records.csv", "w",
                  encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            for row in records:
                writer.writerow(row)
    if old_tokens is not None:
        # 侧车一并写入已验证正文摘要：续传判据据此核对正文完整性。
        digests: dict[str, str] = {}
        if disk_chapters and records:
            num_to_id: dict[int, str] = {}
            for num_str, novel_id in records:
                try:
                    num_to_id[int(num_str)] = str(novel_id)
                except ValueError:
                    continue
            for name, content in disk_chapters.items():
                number, _ = parse_chapter_filename(name)
                if number.isdigit() and int(number) in num_to_id:
                    digests[num_to_id[int(number)]] = hashlib.sha256(content).hexdigest()
        # 夹具里缓存正文即已发布正文，缓存版本与已发布版本一致
        # （判定基线取缓存版本，须如实反映当前缓存正文对应的版本）。
        save_version_sidecar(work, old_tokens, old_tokens, digests)
    return DownloadEngine(auth, adapter), adapter, work


def _series_meta(n, title="系列名"):
    return WorkMeta(WorkType.SERIES, "600001", title, "作者", n)


def _download(engine, work_ref, tmp_path, events=None):
    return engine.download(
        work_ref, str(tmp_path / "out"),
        cancel_event=threading.Event(),
        on_event=(events.append if events is not None else None),
    )


# ---- 认证阶段连接复用（Session 建 / 传 / 关）----


def test_series_task_shares_one_session_and_closes_after_auth(tmp_path, monkeypatch):
    # 连接复用：同一系列任务的总览与目录共用一个 Session，
    # 认证阶段结束即关闭；第三方 run 不碰它。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
    )
    seen = {}

    def fake_meta(ref, cookie, *, session=None, recorder=None):
        seen["meta"] = session
        return LoginStatus.OK, _series_meta(2), ""

    def fake_catalog(series_id, cookie, cancel_event=None, *, session=None, on_page=None, recorder=None):
        seen["catalog"] = session
        return entries

    monkeypatch.setattr(engine.auth, "fetch_meta", fake_meta)
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", fake_catalog)
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    closed = []
    real_close = requests.Session.close

    def spy_close(self):
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(requests.Session, "close", spy_close)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert seen["meta"] is not None
    assert seen["meta"] is seen["catalog"]
    assert closed == [seen["meta"]]


@pytest.mark.parametrize(
    "status",
    [
        LoginStatus.INVALID_COOKIE,
        LoginStatus.RESTRICTED,
        LoginStatus.MAINTENANCE,
        LoginStatus.CONTENT_ERROR,
        LoginStatus.UNEXPECTED,
        LoginStatus.NETWORK_ERROR,
    ],
)
def test_session_closed_when_meta_early_returns(tmp_path, monkeypatch, status):
    # 总览早退（失效 / 受限 / 维护 / 正文异常 / 非预期码 / 网络）也保证关闭
    # Session，不泄漏连接。whoami 一并 mock，保持离线。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1),
        [CatalogEntry("101", "一", "1000")],
    )
    seen = {}

    def fake_meta(ref, cookie, *, session=None, recorder=None):
        seen["session"] = session
        return status, None, ""

    monkeypatch.setattr(engine.auth, "fetch_meta", fake_meta)
    monkeypatch.setattr(
        engine.auth, "whoami", lambda cookie: (LoginStatus.INVALID_COOKIE, "", "")
    )
    closed = []
    real_close = requests.Session.close

    def spy_close(self):
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(requests.Session, "close", spy_close)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert seen["session"] is not None
    assert closed == [seen["session"]]


def test_session_closed_when_catalog_fails(tmp_path, monkeypatch):
    # 目录抓取失败早退也关闭 Session，且与总览用的是同一个。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1),
        [CatalogEntry("101", "一", "1000")],
    )
    seen = {}

    def fake_meta(ref, cookie, *, session=None, recorder=None):
        seen["session"] = session
        return LoginStatus.OK, _series_meta(1), ""

    def fake_catalog(series_id, cookie, cancel_event=None, *, session=None, on_page=None, recorder=None):
        assert session is seen["session"]
        return None

    monkeypatch.setattr(engine.auth, "fetch_meta", fake_meta)
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", fake_catalog)
    closed = []
    real_close = requests.Session.close

    def spy_close(self):
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(requests.Session, "close", spy_close)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert closed == [seen["session"]]


# ---- 钥匙串单一凭证源 ----


def test_keychain_source_still_uses_keychain(tmp_path, monkeypatch):
    # Cookie 取自 get_cookie，贯穿 fetch_meta / catalog / run。
    entries = [CatalogEntry("101", "一", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["cookie"] == "c"  # _setup 把 get_cookie mock 为 "c"


def test_anonymous_notice_and_public_download(tmp_path, monkeypatch):
    # §8.1：未登录发出「当前未登录…」提示，并正常完成公开作品下载。
    entries = [CatalogEntry("101", "一", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
    )
    monkeypatch.setattr(engine.auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.NOT_FOUND))
    events = []
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)

    assert result.status is TaskStatus.SUCCESS
    assert any(e.message and "当前未登录" in e.message for e in events)
    assert fake.calls[0]["cookie"] == ""


def test_read_error_stops_task_preserves_login(tmp_path, monkeypatch):
    # C2：READ_ERROR → 停止任务（CREDENTIAL），不转匿名、不调 run、OSStatus 进技术日志。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "1",
        WorkMeta(WorkType.NOVEL, "1", "标题", "作者", 1),
    )
    monkeypatch.setattr(
        engine.auth, "get_cookie",
        lambda: CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=-25293),
    )
    events = []
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path, events)

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.CREDENTIAL
    assert fake.calls == []
    assert not any(e.message and "当前未登录" in e.message for e in events)
    assert any(e.tech_log and "OSStatus=-25293" in e.tech_log for e in events)


def test_invalid_format_stops_task_asks_relogin(tmp_path, monkeypatch):
    # C2：INVALID_FORMAT → 停止任务（INVALID_COOKIE），提示重新登录，不调 run。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "1",
        WorkMeta(WorkType.NOVEL, "1", "标题", "作者", 1),
    )
    monkeypatch.setattr(
        engine.auth, "get_cookie",
        lambda: CookieReadResult(CookieReadStatus.INVALID_FORMAT),
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.INVALID_COOKIE
    assert "重新登录" in result.message
    assert fake.calls == []


def _status_engine(tmp_path, monkeypatch, status, *, logged_in, who):
    """构造 fetch_meta 返回指定状态的引擎；whoami 记录调用。"""
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "1",
        WorkMeta(WorkType.NOVEL, "1", "标题", "作者", 1),
    )
    monkeypatch.setattr(
        engine.auth, "get_cookie",
        lambda: (CookieReadResult(CookieReadStatus.OK, cookie="c") if logged_in
                 else CookieReadResult(CookieReadStatus.NOT_FOUND)),
    )
    monkeypatch.setattr(engine.auth, "fetch_meta", lambda *a, **k: (status, None, ""))
    who_calls = []

    def fake_whoami(cookie):
        who_calls.append(cookie)
        return who

    monkeypatch.setattr(engine.auth, "whoami", fake_whoami)
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    return engine, fake, who_calls


@pytest.mark.parametrize(
    "logged_in,status,who,expected",
    [
        # 未登录 + 401（INVALID_COOKIE）/ RESTRICTED → LOGIN_REQUIRED，不调 whoami。
        (False, LoginStatus.INVALID_COOKIE, None, ErrorCategory.LOGIN_REQUIRED),
        (False, LoginStatus.RESTRICTED, None, ErrorCategory.LOGIN_REQUIRED),
        # 已登录 + 401 + whoami OK → NO_ACCESS；whoami INVALID → INVALID_COOKIE。
        (True, LoginStatus.INVALID_COOKIE, (LoginStatus.OK, "42", "用户"), ErrorCategory.NO_ACCESS),
        (True, LoginStatus.INVALID_COOKIE, (LoginStatus.INVALID_COOKIE, "", ""), ErrorCategory.INVALID_COOKIE),
        # 已登录 + RESTRICTED + whoami OK → NO_ACCESS。
        (True, LoginStatus.RESTRICTED, (LoginStatus.OK, "42", "用户"), ErrorCategory.NO_ACCESS),
        # 503 → MAINTENANCE（登录与否都不调 whoami）。
        (True, LoginStatus.MAINTENANCE, None, ErrorCategory.MAINTENANCE),
        (False, LoginStatus.MAINTENANCE, None, ErrorCategory.MAINTENANCE),
        # 200 空正文/解析失败 → CONTENT_ERROR（登录与否都不调 whoami）。
        (True, LoginStatus.CONTENT_ERROR, None, ErrorCategory.CONTENT_ERROR),
        (False, LoginStatus.CONTENT_ERROR, None, ErrorCategory.CONTENT_ERROR),
        # 非预期 HTTP 码 → UNKNOWN（诚实呈现原始码，登录与否都不调 whoami）。
        (True, LoginStatus.UNEXPECTED, None, ErrorCategory.UNKNOWN),
        (False, LoginStatus.UNEXPECTED, None, ErrorCategory.UNKNOWN),
    ],
)
def test_meta_error_mapping(tmp_path, monkeypatch, logged_in, status, who, expected):
    engine, fake, who_calls = _status_engine(
        tmp_path, monkeypatch, status, logged_in=logged_in, who=who
    )
    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)
    assert result.status is TaskStatus.FAILED
    assert result.category is expected
    assert fake.calls == []
    if logged_in and status in (LoginStatus.INVALID_COOKIE, LoginStatus.RESTRICTED):
        assert who_calls == ["c"]
    else:
        assert who_calls == []


def test_unexpected_http_code_message_not_network_error(tmp_path, monkeypatch):
    # B2：404 等非预期码诚实呈现原始 HTTP 码，绝不显示「网络错误，无法连接 Pixiv」。
    engine, fake, who_calls = _status_engine(
        tmp_path, monkeypatch, LoginStatus.UNEXPECTED, logged_in=False, who=None
    )
    monkeypatch.setattr(
        engine.auth, "fetch_meta",
        lambda *a, **k: (LoginStatus.UNEXPECTED, None, "HTTP 404"),
    )
    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)
    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.UNKNOWN
    assert "HTTP 404" in result.message
    assert "网络错误" not in result.message
    assert fake.calls == []
    assert who_calls == []


def test_whoami_temporary_advises_retry_not_relogin(tmp_path, monkeypatch):
    # 429/5xx 经 whoami 归 MAINTENANCE：下载复查建议「请稍后重试」，绝不叫重登。
    engine, fake, _ = _status_engine(
        tmp_path, monkeypatch, LoginStatus.RESTRICTED, logged_in=True,
        who=(LoginStatus.MAINTENANCE, "", ""),
    )
    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)
    assert result.category is ErrorCategory.MAINTENANCE
    assert "请稍后重试" in result.message
    assert "重新登录" not in result.message
    assert fake.calls == []


def test_whoami_invalid_advises_relogin(tmp_path, monkeypatch):
    # 凭证失效（400/401）：建议「请重新登录」，不是干等重试。
    engine, fake, _ = _status_engine(
        tmp_path, monkeypatch, LoginStatus.RESTRICTED, logged_in=True,
        who=(LoginStatus.INVALID_COOKIE, "", ""),
    )
    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)
    assert result.category is ErrorCategory.INVALID_COOKIE
    assert "重新登录" in result.message
    assert fake.calls == []


def test_success_path_never_calls_whoami(tmp_path, monkeypatch):
    # §8.1：成功路径不调用 whoami（懒探测只在被拒时发生）。
    entries = [CatalogEntry("101", "一", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
    )
    calls = []
    monkeypatch.setattr(
        engine.auth, "whoami",
        lambda *a, **k: calls.append(1) or (LoginStatus.OK, "42", "用户"),
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert calls == []


def _two_chapter_series(tmp_path, monkeypatch, entries):
    return _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(len(entries)),
        entries,
        disk_chapters={"001 一.txt": "正文1\n".encode(), "002 二.txt": "正文2\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "2000"},
    )


def _snapshot_files(work):
    return {p: p.read_bytes() for p in work.rglob("*") if p.is_file()}


def test_anonymous_guard_shrink_aborts_without_changes(tmp_path, monkeypatch):
    # §8.1 防护 B：匿名 + 目录比本地有效缓存短 → LOGIN_REQUIRED，run 未调用，
    # 工作目录逐字节不变。
    engine, adapter, work = _two_chapter_series(
        tmp_path, monkeypatch, [CatalogEntry("101", "一", "1000")]
    )
    monkeypatch.setattr(engine.auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.NOT_FOUND))
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    before = _snapshot_files(work)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.LOGIN_REQUIRED
    assert fake.calls == []
    assert _snapshot_files(work) == before


def test_anonymous_guard_missing_id_aborts_without_changes(tmp_path, monkeypatch):
    # §8.1 防护 B：匿名 + 目录缺少已有作品 ID（章数相同但换 ID）→ 同样中止。
    engine, adapter, work = _two_chapter_series(
        tmp_path, monkeypatch,
        [CatalogEntry("101", "一", "1000"), CatalogEntry("999", "二", "2000")],
    )
    monkeypatch.setattr(engine.auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.NOT_FOUND))
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    before = _snapshot_files(work)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.LOGIN_REQUIRED
    assert fake.calls == []
    assert _snapshot_files(work) == before


def test_logged_in_shrink_still_trims(tmp_path, monkeypatch):
    # §8.1：已登录时相同缩章场景照常执行原有缩章逻辑（不受防护 B 影响）。
    engine, adapter, work = _two_chapter_series(
        tmp_path, monkeypatch, [CatalogEntry("101", "一", "1000")]
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert not (work / "chapters" / "002 二.txt").exists()
    assert (work / "chapters" / ".trash" / "002 二.txt").exists()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [("001", "101")]


def test_cookie_file_error_maps_credential(tmp_path, monkeypatch):
    # §8.1：CookieFileError → CREDENTIAL，消息透传。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "1",
        WorkMeta(WorkType.NOVEL, "1", "标题", "作者", 1),
    )

    def boom(self, work_ref, cookie, **kwargs):
        raise CookieFileError("凭证注入失败：模拟路径被占用")

    monkeypatch.setattr(DownloaderAdapter, "run", boom)
    result = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path)
    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.CREDENTIAL
    assert "凭证注入失败" in result.message


def test_warnings_passed_through_to_result(tmp_path, monkeypatch):
    # §8.1：adapter 的凭证告警透传到 DownloadResult.warnings。
    entries = [CatalogEntry("101", "一", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
    )
    fake = _fake_cli()
    warning = "凭证文件已被替换为非本程序文件，未删除：/x/pixiv_cookie.txt"

    def with_warning(self, work_ref, cookie, **kwargs):
        res = fake(self, work_ref, cookie, **kwargs)
        res.warnings = [warning]
        return res

    monkeypatch.setattr(DownloaderAdapter, "run", with_warning)
    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert result.status is TaskStatus.SUCCESS
    assert result.warnings == [warning]


# ---- 取消跨任务系列目录缓存 ----


def test_series_catalog_refetched_each_task(tmp_path, monkeypatch):
    # 每次任务重新获取完整目录（无跨任务缓存）：同章数同 ID 的作者编辑立即
    # 检出刷新，不写目录缓存侧车。
    entries_v1 = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries_v1
    )
    calls = []
    monkeypatch.setattr(engine.auth, "fetch_series_catalog",
                        lambda *a, **k: calls.append(1) or entries_v1)
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.SUCCESS
    assert not (work / "pixivdesk_catalog.json").exists()

    # 章数与 ID 不变，仅第 1 章编辑（1000→2000）→ 立即刷新。
    entries_v2 = [CatalogEntry("101", "一", "2000"), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog",
                        lambda *a, **k: calls.append(1) or entries_v2)
    fake2 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert calls == [1, 1]  # 每个任务各抓一次
    assert fake2.calls[0]["refresh"] == {1}
    assert not (work / "pixivdesk_catalog.json").exists()


# ---- 刷新判定与令牌记录 ----


def test_first_download_records_all_tokens(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}


def test_unchanged_chapters_not_refreshed(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode(), "002 二.txt": "乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "2000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()  # 未变化不重下
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    # 旧正文未被移动（无刷新清理）。
    assert (work / "chapters" / "001 一.txt").read_bytes() == "甲\n".encode()
    assert not (work / "chapters" / ".trash").exists()


def test_changed_token_triggers_refresh_and_updates_token(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode(), "002 二.txt": "旧乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "999"},  # 第 2 章令牌变化
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == {2}
    # 仅第 2 章令牌更新，第 1 章沿用。
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    # 旧版正文移入工作目录 .trash。
    assert (work / "chapters" / ".trash" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    # 成品含新正文。
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新乙" in merged and "旧乙" not in merged


def test_refresh_failure_preserves_old_token_and_output(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode(), "002 二.txt": "旧乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "999"},
    )
    # 预置旧成品。
    out_dir = tmp_path / "out" / "系列名"
    out_dir.mkdir(parents=True)
    (out_dir / "【总集】系列名.txt").write_text("旧成品\n", encoding="utf-8")

    fake = _fake_cli(fail=True)  # 刷新章未能重下 → 产物不完整
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.PARTIAL
    # 刷新失败不得把旧正文标记为最新：令牌保持旧值。
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}
    # 旧成品原样。
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"


def test_missing_token_keeps_resume_and_reports_limit(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", None)]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode(), "002 二.txt": "乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "888"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    events = []

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()  # 令牌缺失不强制刷新
    # 第 2 章保留旧侧车值，第 1 章沿用。
    assert load_refresh_tokens(work) == {"101": "1000", "102": "888"}
    assert any("缺少可靠更新时间" in (e.tech_log or "") for e in events)


def test_novel_refresh_uses_same_criteria(tmp_path, monkeypatch):
    meta = WorkMeta(WorkType.NOVEL, "80000001", "晚钟", "作者", 1,
                    update_token="2026-11-29T10:00:00+09:00")
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "80000001", meta,
        disk_chapters={"1 晚钟.txt": "旧正文\n".encode()},
        records=[("001", "80000001")],
        old_tokens={"80000001": "2026-01-01T00:00:00+09:00"},
    )
    fake = _fake_cli(redownload={1: "新正文\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.NOVEL, "80000001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == {1}
    assert load_refresh_tokens(work) == {"80000001": "2026-11-29T10:00:00+09:00"}
    out = (tmp_path / "out" / "晚钟" / "晚钟.txt").read_text(encoding="utf-8")
    assert "新正文" in out


def test_novel_unchanged_skips_refresh(tmp_path, monkeypatch):
    meta = WorkMeta(WorkType.NOVEL, "80000001", "晚钟", "作者", 1,
                    update_token="2026-11-29T10:00:00+09:00")
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "80000001", meta,
        disk_chapters={"1 晚钟.txt": "正文\n".encode()},
        records=[("001", "80000001")],
        old_tokens={"80000001": "2026-11-29T10:00:00+09:00"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.NOVEL, "80000001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()


def test_missing_token_no_record_local_fallback_then_resume_backfill_refresh(
    tmp_path, monkeypatch
):
    # 远端缺更新时间且无记录：下载后记本地下载时间兜底（epoch 秒）；再次远端仍缺
    # → 凭兜底记录 + 摘要续传不重下；远端给出 ≤ 兜底的时间 → 不重下、只补记真实
    # 远端时间；远端给出 > 记录的时间 → 重下并记录新远端时间。
    entries = [CatalogEntry("101", "一", None)]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    before = int(time.time())
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    after = int(time.time())
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["written"] == [1]
    rec = load_cache_versions(work)["101"]
    assert rec.isdigit() and before <= int(rec) <= after  # 本地下载时间兜底
    assert load_refresh_tokens(work) == {"101": rec}

    # 远端仍缺：续传不重下，保留兜底记录。
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == set()
    assert fake2.calls[0]["written"] == []
    assert load_cache_versions(work) == {"101": rec}

    # 远端给出 ≤ 兜底的时间（1000）：不重下，只补记真实远端时间。
    entries3 = [CatalogEntry("101", "一", "1000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries3)
    fake3 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake3)
    r3 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r3.status is TaskStatus.SUCCESS
    assert fake3.calls[0]["refresh"] == set()
    assert fake3.calls[0]["written"] == []
    assert load_cache_versions(work) == {"101": "1000"}
    assert load_refresh_tokens(work) == {"101": "1000"}

    # 远端给出 > 记录的时间（2000）：重下并记录新远端时间。
    entries4 = [CatalogEntry("101", "一", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries4)
    fake4 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake4)
    r4 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r4.status is TaskStatus.SUCCESS
    assert fake4.calls[0]["refresh"] == {1}
    assert fake4.calls[0]["written"] == [1]
    assert load_cache_versions(work) == {"101": "2000"}


def test_missing_token_redownload_uses_task_start_fallback(tmp_path, monkeypatch):
    # 远端缺更新时间、已有远端记录 1000，但缓存正文损坏（摘要不符）须重下；
    # 本次实际下载成功且缺远端时间 → 记任务开始时间兜底（覆盖旧记录），摘要
    # 对应新正文。
    entries = [CatalogEntry("101", "一", None)]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 一.txt": "甲\n".encode()},
        records=[("001", "101")],
        old_tokens={"101": "1000"},
    )
    (work / "chapters" / "001 一.txt").write_bytes("半截".encode())  # 摘要不符
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    before = int(time.time())
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    after = int(time.time())
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["written"] == [1]  # 损坏正文重下
    rec = load_cache_versions(work)["101"]
    assert rec.isdigit() and before <= int(rec) <= after  # 任务开始时间兜底
    assert rec != "1000"
    assert load_digests(work)["101"] == hashlib.sha256("正文1\n".encode()).hexdigest()


def test_novel_remote_older_backfills_without_refresh(tmp_path, monkeypatch):
    # 单篇 ISO 时间归一化比大小：远端编辑时间早于记录 → 不重下，只补记远端值。
    meta = WorkMeta(WorkType.NOVEL, "80000001", "晚钟", "作者", 1,
                    update_token="2026-01-01T00:00:00+09:00")
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "80000001", meta,
        disk_chapters={"1 晚钟.txt": "正文\n".encode()},
        records=[("001", "80000001")],
        old_tokens={"80000001": "2026-11-29T10:00:00+09:00"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.NOVEL, "80000001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()
    assert fake.calls[0]["written"] == []
    assert load_refresh_tokens(work) == {"80000001": "2026-01-01T00:00:00+09:00"}


# ---- 原始章节标题流 ----


def test_raw_title_used_in_heading_and_filename(tmp_path, monkeypatch):
    raw = "第一章「特殊」标点/空格 日本語"
    entries = [CatalogEntry("101", raw, "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 第一章特殊标点空格 日本語.txt": "甲正文_AAA_甲尾\n".encode()},
        records=[("001", "101")],
        old_tokens={"101": "1000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    out_dir = tmp_path / "out" / "系列名"
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    # TXT 内标题保留原始内容（含非法文件名字符 /）。
    assert f"1 {raw}" in merged
    # 分章文件名做文件系统安全处理（/ 被替换），不含原始非法字符。
    chapter_files = list(out_dir.glob("【001】*.txt"))
    assert len(chapter_files) == 1
    assert "/" not in chapter_files[0].name
    # 分章 TXT 含原始标题独立标题行 + 原始正文字节。
    assert chapter_files[0].read_bytes() == (
        f"001 {raw}\n\n".encode() + "甲正文_AAA_甲尾\n".encode()
    )


def test_empty_raw_title_falls_back_to_filename(tmp_path, monkeypatch):
    entries = [CatalogEntry("101", "", "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 文件名标题.txt": "甲\n".encode()},
        records=[("001", "101")],
        old_tokens={"101": "1000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert result.status is TaskStatus.SUCCESS
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "1 文件名标题" in merged


# ---- 总集合并集成 ----


def test_full_collection_adopted_and_chapters_preserved(tmp_path, monkeypatch):
    a, b = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n"
    entries = [
        CatalogEntry("101", "一", "1000"),
        CatalogEntry("102", "二", "1000"),
        CatalogEntry("103", "总集", "1000"),
    ]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(3), entries,
        disk_chapters={
            "001 一.txt": a.encode(),
            "002 二.txt": b.encode(),
            "003 总集.txt": (a + b).encode(),
        },
        records=[("001", "101"), ("002", "102"), ("003", "103")],
        old_tokens={"101": "1000", "102": "1000", "103": "1000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    events = []

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)

    assert result.status is TaskStatus.SUCCESS
    out_dir = tmp_path / "out" / "系列名"
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert merged.count("甲正文") == 1  # 采用作者总集，不重复合并
    assert any("检测到作者完整总集" in (e.message or "") for e in events)
    # 原始分章文件全部保留（含原始标题行 + 原始正文字节）。
    assert (out_dir / "【001】一.txt").read_bytes() == "001 一\n\n".encode() + a.encode()
    assert (out_dir / "【002】二.txt").read_bytes() == "002 二\n\n".encode() + b.encode()
    assert (out_dir / "【003】总集.txt").read_bytes() == "003 总集\n\n".encode() + (a + b).encode()


def test_staged_collection_kept_in_output(tmp_path, monkeypatch):
    a, b, c = "甲正文_AAA_甲尾\n", "乙正文_BBB_乙尾\n", "丙正文_CCC_丙尾\n"
    entries = [
        CatalogEntry("101", "一", "1000"),
        CatalogEntry("102", "二", "1000"),
        CatalogEntry("103", "1-2合集", "1000"),
        CatalogEntry("104", "四", "1000"),
    ]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(4), entries,
        disk_chapters={
            "001 一.txt": a.encode(),
            "002 二.txt": b.encode(),
            "003 1-2合集.txt": ("【合集】" + a + b).encode(),
            "004 四.txt": c.encode(),
        },
        records=[("001", "101"), ("002", "102"), ("003", "103"), ("004", "104")],
        old_tokens={"101": "1000", "102": "1000", "103": "1000", "104": "1000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    events = []

    result = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)

    assert result.status is TaskStatus.SUCCESS
    out_dir = tmp_path / "out" / "系列名"
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    # 阶段合集替换其覆盖的一、二章后自身保留，【合集】标记进入总集。
    assert "【合集】" in merged
    assert "甲正文" in merged and "乙正文" in merged and "丙正文" in merged
    assert any("已替换" in (e.message or "") for e in events)
    # 阶段合集的原始分章文件仍保留（不因检测丢失）。
    assert (out_dir / "【003】1-2合集.txt").exists()


# ---- 换 ID 令牌 / 刷新失败保护 / 分章标题 ----


def test_changed_id_chapter_records_token_then_refreshes_again(tmp_path, monkeypatch):
    # P1-1：第 1 章 101→104，新正文发布后须写入 104 的令牌；同一新 ID 再编辑时
    # 第二次只请求该章并导出新正文。
    entries1 = [CatalogEntry("104", "一", "T104"), CatalogEntry("102", "二", "T102")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries1,
        disk_chapters={"001 一.txt": "旧101\n".encode(), "002 二.txt": "乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "T101", "102": "T102"},
    )
    fake1 = _fake_cli(redownload={1: "新104\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.SUCCESS
    # 换 ID 章节的新令牌已写入（旧 101 的完成记录不再算到新作品头上）。
    assert load_refresh_tokens(work) == {"104": "T104", "102": "T102"}

    # run2：同一新 ID 104 再次编辑（T104→T104b）。
    entries2 = [CatalogEntry("104", "一", "T104b"), CatalogEntry("102", "二", "T102")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries2)
    fake2 = _fake_cli(redownload={1: "新104b\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == {1}  # 只刷新第 1 章
    assert load_refresh_tokens(work) == {"104": "T104b", "102": "T102"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新104b" in merged and "新104\n" not in merged


def test_refresh_failure_restores_cache_and_records_then_retry(tmp_path, monkeypatch):
    # P1-2：刷新失败须保留有效缓存正文与 CSV 记录；恢复响应后重试只下载应刷新章。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode(), "002 二.txt": "旧乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "999"},
    )
    out_dir = tmp_path / "out" / "系列名"
    out_dir.mkdir(parents=True)
    (out_dir / "【总集】系列名.txt").write_text("旧成品\n", encoding="utf-8")
    # 预置归属标记，使重试复用同一成品目录（真实成品目录均带标记）。
    (out_dir / MARKER_NAME).write_bytes(marker_payload(_series_meta(2)))
    record_file = work / "series_600001_records.csv"

    fake_fail = _fake_cli(fail=True)
    monkeypatch.setattr(DownloaderAdapter, "run", fake_fail)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    # 令牌、旧成品原样。
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    # 有效缓存正文与 CSV 记录恢复原样。
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_record_rows(str(record_file)) == [("001", "101"), ("002", "102")]

    # 恢复响应后重试：只刷新第 2 章。
    fake_ok = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake_ok)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake_ok.calls[0]["refresh"] == {2}
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新乙" in merged and "旧乙" not in merged


def test_chapter_txt_preserves_title_and_body_whitespace(tmp_path, monkeypatch):
    # P2-4：正文自身无标题、含空行与行尾空白；分章 TXT 须含原标题独立行且正文逐字节保留。
    raw = "第二章 空白/测试"
    body = "\n甲正文\n\n乙正文  \n"
    entries = [CatalogEntry("101", raw, "1000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 第二章空白测试.txt": body.encode()},
        records=[("001", "101")],
        old_tokens={"101": "1000"},
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    out_dir = tmp_path / "out" / "系列名"
    chapter_files = list(out_dir.glob("【001】*.txt"))
    assert len(chapter_files) == 1
    assert "/" not in chapter_files[0].name  # 文件名清洗
    assert chapter_files[0].read_bytes() == f"001 {raw}\n\n".encode() + body.encode()
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert f"001 {raw}" in merged  # 总集含原标题
    assert body in merged  # 正文空白逐字节保留


# ---- 旧版本保护覆盖「清理 → 发布」全窗口 ----


def _published_series(tmp_path, monkeypatch, old_tokens):
    """两章已下载并已发布的基线：缓存正文 + records + 令牌 + 旧成品 + 标记。"""
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "旧甲\n".encode(), "002 二.txt": "旧乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens=old_tokens,
    )
    out_dir = tmp_path / "out" / "系列名"
    out_dir.mkdir(parents=True)
    (out_dir / "【总集】系列名.txt").write_text("旧成品\n", encoding="utf-8")
    (out_dir / MARKER_NAME).write_bytes(marker_payload(_series_meta(2)))
    return engine, adapter, work, entries, out_dir


def test_cancel_midwrite_restores_old_then_missing_token_retry(tmp_path, monkeypatch):
    # 复现：刷新章写入半截正文后取消；恢复须清走半截文件、补回旧正文与记录。
    # 随后目录暂缺该章更新时间重试：续传跳过正文请求，成品是完整旧正文而非半截。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "900", "102": "2000"}
    )
    record_file = work / "series_600001_records.csv"
    fake = _fake_cli(half={1: ("001 一.txt", "半截".encode())}, cancel=True)
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert r.status is TaskStatus.CANCELLED
    assert (work / "chapters" / "001 一.txt").read_bytes() == "旧甲\n".encode()
    assert load_record_rows(str(record_file)) == [("001", "101"), ("002", "102")]
    assert load_refresh_tokens(work) == {"101": "900", "102": "2000"}
    assert load_cache_versions(work) == {"101": "900", "102": "2000"}
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"

    # 目录暂缺第 1 章更新时间：不强制刷新，续传命中旧正文，半截文件已过不了校验。
    entries_retry = [CatalogEntry("101", "一", None), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == set()
    assert fake2.calls[0]["written"] == []  # 零正文请求
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "旧甲" in merged and "半截" not in merged


def test_error_midwrite_restores_old_cache(tmp_path, monkeypatch):
    # 写入中途 I/O 错误：与取消同等待遇，受保护章旧正文 / 记录 / 版本全部恢复。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "900", "102": "2000"}
    )
    fake = _fake_cli(half={1: ("001 一.txt", "半截".encode())},
                     raise_exc=OSError("模拟写入中断"))
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    # 引擎不再向 GUI 抛异常：报失败并保留旧版本。
    assert r.status is TaskStatus.FAILED
    assert "模拟写入中断" in r.message
    assert (work / "chapters" / "001 一.txt").read_bytes() == "旧甲\n".encode()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert load_refresh_tokens(work) == {"101": "900", "102": "2000"}
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"

    # 健康重试：只重下被刷新章，导出新正文。
    fake_ok = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake_ok)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake_ok.calls[0]["written"] == [1]
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged and "半截" not in merged


def test_two_chapter_partial_refresh_failure_no_mixed_cache(tmp_path, monkeypatch):
    # 两章同时刷新只成功一章：整体判失败后两章都回滚旧版，活动缓存不得混版；
    # 目录暂缺令牌重试时续传发布完整旧正文。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "900", "102": "999"}
    )
    fake = _fake_cli(redownload={1: "新甲\n".encode()}, only={1})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert r.status is TaskStatus.FAILED
    assert fake.calls[0]["refresh"] == {1, 2}
    assert (work / "chapters" / "001 一.txt").read_bytes() == "旧甲\n".encode()
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert not (work / "chapters" / "001 清洗1.txt").exists()  # 未提交新正文被清走
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert load_refresh_tokens(work) == {"101": "900", "102": "999"}
    assert load_cache_versions(work) == {"101": "900", "102": "999"}

    entries_retry = [CatalogEntry("101", "一", None), CatalogEntry("102", "二", None)]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == []
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "旧甲" in merged and "旧乙" in merged and "新甲" not in merged


def test_renamed_refresh_failure_removes_uncommitted_file(tmp_path, monkeypatch):
    # 改名刷新失败：同一章号留下改名新文件时，恢复须清走它并写回旧名旧正文。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(half={2: ("002 新标题.txt", "新乙全文\n".encode())})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert r.status is TaskStatus.FAILED
    assert not (work / "chapters" / "002 新标题.txt").exists()
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}

    entries_retry = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", None)]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "旧乙" in merged and "新乙全文" not in merged


def test_publish_failure_rolls_back_cache_and_output(tmp_path, monkeypatch):
    # 成品发布失败：旧成品经发布回滚保留；受保护章缓存回滚旧版，已发布版本不变；
    # 目录暂缺令牌重试时续传发布旧正文，未发布的新版本不得混入成品。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_replace = os.replace
    state = {"failed": False}

    def bad_replace(src, dst):
        if not state["failed"] and str(dst).startswith(str(out_dir)):
            state["failed"] = True
            raise OSError("模拟成品发布失败")
        return real_replace(src, dst)

    # bad_replace 只失败一次，之后透传真实 os.replace，重试发布不受影响。
    monkeypatch.setattr(os, "replace", bad_replace)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert r.status is TaskStatus.FAILED
    assert state["failed"] is True
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}
    assert load_cache_versions(work) == {"101": "1000", "102": "999"}

    entries_retry = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", None)]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == []
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "旧乙" in merged and "新乙" not in merged


# ---- 缓存版本与已发布版本分离 ----


def test_partial_first_download_then_complete_then_edit(tmp_path, monkeypatch):
    # 首次第 1 章成功、第 2 章失败：第 1 章版本记入缓存；原样补齐只请求第 2 章；
    # 发布后提交全部版本；作者再改第 1 章时能检出并只刷新第 1 章。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries
    )
    fake1 = _fake_cli(only={1})
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.FAILED
    assert fake1.calls[0]["written"] == [1]
    assert load_refresh_tokens(work) == {}  # 未发布，不提交已发布版本
    assert load_cache_versions(work) == {"101": "1000"}  # 已成功章保留版本跟踪

    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == set()
    assert fake2.calls[0]["written"] == [2]  # 作者未改第 1 章，只补第 2 章
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "正文1" in merged and "正文2" in merged

    entries3 = [CatalogEntry("101", "一", "1000b"), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries3)
    fake3 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake3)
    r3 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r3.status is TaskStatus.SUCCESS
    assert fake3.calls[0]["refresh"] == {1}
    assert fake3.calls[0]["written"] == [1]
    assert load_refresh_tokens(work) == {"101": "1000b", "102": "2000"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged and "正文1" not in merged and "正文2" in merged


def test_partial_first_download_author_edits_before_retry(tmp_path, monkeypatch):
    # 首次部分成功后作者先改第 1 章：重试补齐须按缓存版本检出刷新，发布新正文。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries
    )
    fake1 = _fake_cli(only={1})
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.FAILED
    assert load_cache_versions(work) == {"101": "1000"}

    entries2 = [CatalogEntry("101", "一", "1000b"), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries2)
    fake2 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == {1}
    assert fake2.calls[0]["written"] == [1, 2]
    assert load_refresh_tokens(work) == {"101": "1000b", "102": "2000"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged and "正文1" not in merged and "正文2" in merged


def test_csv_present_body_missing_redownload_tracks_version(tmp_path, monkeypatch):
    # CSV 在但正文缺失：续传实际重下该章，即使令牌未变也须记录其版本；
    # 同 ID 再编辑时能正常检出刷新。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"002 二.txt": "乙\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "2000"},
    )
    fake1 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.SUCCESS
    assert fake1.calls[0]["refresh"] == set()
    assert fake1.calls[0]["written"] == [1]  # 正文缺失 → 实际重下
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}

    entries2 = [CatalogEntry("101", "一", "1000b"), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries2)
    fake2 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == {1}
    assert load_refresh_tokens(work) == {"101": "1000b", "102": "2000"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged


# ---- 总览暂缺标题复用原成品目录 ----


def test_missing_overview_title_reuses_real_series_dir(tmp_path, monkeypatch):
    # 总览缺标题（fetch_meta 占位名）时，用下载器补回的真实系列名，
    # 复用原成品目录与标记，不另建占位名目录。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    meta = WorkMeta(WorkType.SERIES, "600001", "series_600001", "作者", 2)
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", meta, entries
    )
    real_dir = tmp_path / "out" / "系列"
    real_dir.mkdir(parents=True)
    (real_dir / "【总集】系列.txt").write_text("旧成品\n", encoding="utf-8")
    (real_dir / MARKER_NAME).write_bytes(
        marker_payload(WorkMeta(WorkType.SERIES, "600001", "系列", "作者", 2))
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)

    assert r.status is TaskStatus.SUCCESS
    assert r.output_dir == str(real_dir)
    assert not (tmp_path / "out" / "series_600001").exists()
    merged = (real_dir / "【总集】系列.txt").read_text(encoding="utf-8")
    assert "正文1" in merged and "正文2" in merged
    import json
    marker = json.loads((real_dir / MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["title"] == "系列"


# ---- 正文与完成记录脱节（半截文件不得过成功判定） ----


def test_csv_present_body_missing_halfwrite_failure_then_retry(tmp_path, monkeypatch):
    # 有 CSV、缺正文：重下写半截后报错，旧完成记录已在启动前被修剪，半截文件
    # 过不了校验 → 失败、旧成品原样；健康重试只补该章并导出完整正文。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={"001 一.txt": "甲\n".encode()},
        records=[("001", "101"), ("002", "102")],
        old_tokens={"101": "1000", "102": "2000"},
    )
    out_dir = tmp_path / "out" / "系列名"
    out_dir.mkdir(parents=True)
    (out_dir / "【总集】系列名.txt").write_text("旧成品\n", encoding="utf-8")
    (out_dir / MARKER_NAME).write_bytes(marker_payload(_series_meta(2)))

    fake_fail = _fake_cli(half={2: ("002 二.txt", "半截十三字节".encode())},
                          raise_exc=OSError("模拟写入中断"))
    monkeypatch.setattr(DownloaderAdapter, "run", fake_fail)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}

    fake_ok = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake_ok)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake_ok.calls[0]["written"] == [2]  # 只补半截章
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "正文2" in merged and "半截" not in merged


def test_novel_first_download_halfwrite_cancel_then_retry(tmp_path, monkeypatch):
    # 有正文、缺 CSV：单篇首下半截取消，重试不得跳过半截文件，须重下完整正文。
    meta = WorkMeta(WorkType.NOVEL, "80000001", "晚钟", "作者", 1, update_token="T")
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "80000001", meta
    )
    fake1 = _fake_cli(half={1: ("001 标题.txt", "半截".encode())}, cancel=True)
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    r = _download(engine, WorkRef(WorkType.NOVEL, "80000001"), tmp_path)
    assert r.status is TaskStatus.CANCELLED

    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.NOVEL, "80000001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == [1]
    out = (tmp_path / "out" / "晚钟" / "晚钟.txt").read_text(encoding="utf-8")
    assert "正文1" in out and "半截" not in out


# ---- 失败 / 取消覆盖到成品真正提交 ----


def test_cancel_after_merge_before_publish(tmp_path, monkeypatch):
    # 进入合并阶段后取消：不得仍发布；受保护章缓存 / 记录 / 版本恢复，旧成品原样。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    cancel = threading.Event()

    def on_event(e):
        if e.message and e.message.startswith("合并"):
            cancel.set()

    r = engine.download(
        WorkRef(WorkType.SERIES, "600001"), str(tmp_path / "out"),
        cancel_event=cancel, on_event=on_event,
    )
    assert r.status is TaskStatus.CANCELLED
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102")
    ]
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}
    assert load_cache_versions(work) == {"101": "1000", "102": "999"}


def test_load_chapters_error_restores_then_retry(tmp_path, monkeypatch):
    # 刷新后读新正文报错：旧成品还在、活动缓存不得已是新版；恢复后重试只下该章。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_load = engine_module._load_chapters
    state = {"n": 0}

    def bad_load(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("模拟读取正文失败")
        return real_load(*a, **k)

    monkeypatch.setattr(engine_module, "_load_chapters", bad_load)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert "读取或合并章节失败" in r.message
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"

    fake2 = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == [2]
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新乙" in merged and "旧乙" not in merged


def test_shrink_and_refresh_publish_failure_restores_shrunk(tmp_path, monkeypatch):
    # 缩章与刷新同次发生、发布失败：被缩章节的活动正文与记录须恢复，不丢缓存。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries,
        disk_chapters={
            "001 一.txt": "旧甲\n".encode(),
            "002 二.txt": "旧乙\n".encode(),
            "003 三.txt": "旧丙\n".encode(),
        },
        records=[("001", "101"), ("002", "102"), ("003", "103")],
        old_tokens={"101": "900", "102": "2000", "103": "3000"},
    )
    out_dir = tmp_path / "out" / "系列名"
    out_dir.mkdir(parents=True)
    (out_dir / "【总集】系列名.txt").write_text("旧成品\n", encoding="utf-8")
    (out_dir / MARKER_NAME).write_bytes(marker_payload(_series_meta(2)))

    fake = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    real_replace = os.replace
    state = {"failed": False}

    def bad_replace(src, dst):
        if not state["failed"] and str(dst).startswith(str(out_dir)):
            state["failed"] = True
            raise OSError("模拟成品发布失败")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bad_replace)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert (work / "chapters" / "001 一.txt").read_bytes() == "旧甲\n".encode()
    assert (work / "chapters" / "003 三.txt").read_bytes() == "旧丙\n".encode()
    assert load_record_rows(str(work / "series_600001_records.csv")) == [
        ("001", "101"), ("002", "102"), ("003", "103")
    ]
    assert load_cache_versions(work) == {"101": "900", "102": "2000", "103": "3000"}

    # 缺令牌重试：续传发布当前目录的完整旧正文（2 章），不含新甲 / 被缩章。
    entries_retry = [CatalogEntry("101", "一", None), CatalogEntry("102", "二", None)]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == []
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "旧甲" in merged and "旧乙" in merged
    assert "新甲" not in merged and "旧丙" not in merged


def test_restore_write_failure_no_record_then_retry(tmp_path, monkeypatch):
    # 恢复旧正文写一半报错：该章不得重新获得完成记录；缺令牌重试不发布半截。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(half={2: ("002 二.txt", "半截".encode())},
                     raise_exc=OSError("模拟写入中断"))
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_write = Path.write_bytes

    def bad_write(self, data):
        if self.name.startswith("002") and data == "旧乙\n".encode():
            real_write(self, data[:2])  # 写一半再报错
            raise OSError("模拟恢复写入失败")
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", bad_write)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert ("002", "102") not in load_record_rows(str(work / "series_600001_records.csv"))

    entries_retry = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", None)]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == [2]
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "半截" not in merged and "正文2" in merged


def test_publish_rollback_failure_message_not_claim_rolled_back(tmp_path, monkeypatch):
    # 旧成品无法自动恢复：提示不得说「已回滚」，须保留 .trash 恢复位置。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_replace = os.replace

    def bad_replace(src, dst):
        if str(dst).startswith(str(out_dir)):
            raise OSError("模拟成品发布失败")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bad_replace)

    def bad_rollback(*a, **k):
        raise RuntimeError("成品发布失败且无法自动回滚（目录不可写）。旧版文件保留在 .trash")

    monkeypatch.setattr(engine_module, "_rollback_publish", bad_rollback)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert "未能自动回滚旧版本" in r.message
    assert ".trash" in r.message
    assert "已回滚" not in r.message


# ---- 版本写失败不维护恢复标记，按判据补下载 ----


def test_sidecar_write_failure_published_next_run_redownloads(tmp_path, monkeypatch):
    # 已发布态：最终提交写失败一次 → 本次仍成功、不留恢复标记；下次同目录因
    # 记录与远端不一致自动重下该章，不漏更新。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_save = engine_module.save_version_sidecar
    state = {"n": 0}

    def bad_save(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("模拟侧车写入失败")
        return real_save(*a, **k)

    monkeypatch.setattr(engine_module, "save_version_sidecar", bad_save)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}

    fake2 = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == {2}
    assert fake2.calls[0]["written"] == [2]
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新乙" in merged


def test_sidecar_write_failure_partial_next_run_redownloads_missing_record(
    tmp_path, monkeypatch
):
    # 部分下载态：缓存写失败 → 无版本记录；下次正文在但记录缺失的章按判据重下，
    # 作者编辑仍能被检出，不依赖恢复标记。
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries
    )
    fake1 = _fake_cli(only={1})
    monkeypatch.setattr(DownloaderAdapter, "run", fake1)
    real_save = engine_module.save_version_sidecar
    state = {"n": 0}

    def bad_save(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("模拟侧车写入失败")
        return real_save(*a, **k)

    monkeypatch.setattr(engine_module, "save_version_sidecar", bad_save)
    r1 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r1.status is TaskStatus.FAILED
    assert load_refresh_tokens(work) == {}

    entries2 = [CatalogEntry("101", "一", "1000b"), CatalogEntry("102", "二", "2000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries2)
    fake2 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == {1}
    assert fake2.calls[0]["written"] == [1, 2]
    assert load_refresh_tokens(work) == {"101": "1000b", "102": "2000"}
    merged = (tmp_path / "out" / "系列名" / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged and "正文2" in merged


# ---- 暂存后 / 移旧成品前再查取消 ----


def test_cancel_after_staging_before_moving_old(tmp_path, monkeypatch):
    # 暂存完成、移动旧成品前收到取消：旧成品原样、不发布，受保护章恢复。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(redownload={2: "新乙\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    cancel = threading.Event()
    real_fsync = os.fsync
    state = {"n": 0}

    def fsync_set_cancel(fd):
        state["n"] += 1
        # 清理 records 1 次 + 暂存（2 分章 + 总集 + marker）4 次 = 5；末次后取消。
        if state["n"] == 5:
            cancel.set()
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync_set_cancel)
    r = engine.download(
        WorkRef(WorkType.SERIES, "600001"), str(tmp_path / "out"), cancel_event=cancel
    )
    assert r.status is TaskStatus.CANCELLED
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    assert sorted(p.name for p in out_dir.glob("*.txt")) == ["【总集】系列名.txt"]
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert load_refresh_tokens(work) == {"101": "1000", "102": "999"}


# ---- 单章刷新失败不破坏他章续传 ----


def test_csv_restore_write_failure_preserves_unaffected_records(tmp_path, monkeypatch):
    # 恢复时 records 写失败：未受影响章的完成记录保留、续传不重下；刷新章重下；
    # 不得错误报告成功。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "999"}
    )
    fake = _fake_cli(half={2: ("002 二.txt", "半截".encode())},
                     raise_exc=OSError("模拟写入中断"))
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_replace = os.replace
    state = {"n": 0}

    def bad_replace(src, dst):
        if str(dst).endswith("_records.csv"):
            state["n"] += 1
            if state["n"] == 2:  # 第 1 次清理修剪，第 2 次失败恢复
                raise OSError("模拟 records 写入失败")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bad_replace)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    rows = load_record_rows(str(work / "series_600001_records.csv"))
    assert ("001", "101") in rows  # 未受影响章记录保留
    assert ("002", "102") not in rows

    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == [2]  # 001 续传不重下


# ---- 换序回滚不丢缓存版本 ----


def test_swap_two_chapters_failure_keeps_both_cache_versions(tmp_path, monkeypatch):
    # 两章交换位置后失败：先清所有受影响新 ID 再统一回填，两章旧缓存版本都在。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "T1", "102": "T2"}
    )
    entries_swap = [CatalogEntry("102", "二", "T2new"), CatalogEntry("101", "一", "T1new")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_swap)
    fake = _fake_cli(fail=True)
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert load_cache_versions(work) == {"101": "T1", "102": "T2"}
    assert load_refresh_tokens(work) == {"101": "T1", "102": "T2"}


# ---------- 正文摘要核对 / 回滚残留 / CLI 写坏 CSV ----------


def test_p1_half_body_old_record_missing_token_redownloads(tmp_path, monkeypatch):
    # 复现1：回滚写坏留下半截正文 + 旧完成记录，目录暂缺更新时间。摘要核对须
    # 排除半截正文重下，不得凭旧记录跳过正文请求发布半截内容。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "2000"}
    )
    # 模拟回滚写坏后的磁盘状态：第1章正文截短，CSV 与侧车（含旧摘要）保持原样。
    (work / "chapters" / "001 一.txt").write_bytes("半截正文".encode())
    entries_retry = [
        CatalogEntry("101", "一", None),  # 远端暂缺更新时间
        CatalogEntry("102", "二", "2000"),
    ]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries_retry)
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["written"] == [1]  # 半截章被重下，而非跳过
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "正文1" in merged and "半截" not in merged
    assert load_digests(work)["101"] == hashlib.sha256("正文1\n".encode()).hexdigest()


def test_p1_truncated_cache_matching_token_redownloads(tmp_path, monkeypatch):
    # 复现2：CSV 与版本记录保留，只截短缓存正文；远端版本号与记录一致时仍须经
    # 摘要核对发现正文损坏并重下，不得跳过正文请求发布截短内容。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "2000"}
    )
    full = (work / "chapters" / "002 二.txt").read_bytes()
    (work / "chapters" / "002 二.txt").write_bytes(full[:2])  # 截短缓存正文
    fake = _fake_cli()  # 令牌未变 → 无令牌刷新
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["refresh"] == set()
    assert fake.calls[0]["written"] == [2]  # 摘要不符 → 重下
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "正文2" in merged
    assert load_digests(work)["102"] == hashlib.sha256("正文2\n".encode()).hexdigest()


def test_p1_corrupt_utf8_sidecar_redownloads(tmp_path, monkeypatch):
    # 版本文件含无效 UTF-8：不得抛解码错误，按损坏记录重下；健康重试后核对正文
    # 请求、最终字节与版本记录。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "2000"}
    )
    (work / "pixivdesk_refresh.json").write_bytes(b"\xff\xfe\x00invalid")
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    assert fake.calls[0]["written"] == [1, 2]  # 损坏 → 全部重下
    assert load_refresh_tokens(work) == {"101": "1000", "102": "2000"}
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "正文1" in merged and "正文2" in merged


def test_p2_rollback_delete_failure_reports_residual_path(tmp_path, monkeypatch):
    # 新增第3章后发布失败，回滚删除第3章报错：提示须列出仍留在成品目录的具体
    # 路径，与实际目录一致；健康重试后正常发布。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "1000", "102": "2000"}
    )
    entries3 = entries + [CatalogEntry("103", "三", "3000")]
    monkeypatch.setattr(engine.auth, "fetch_series_catalog", lambda *a, **k: entries3)
    real_replace = engine_module.os.replace
    state = {"failed": False}

    def bad_replace(src, dst):
        # 新合并成品替换时失败一次（第1/2/3章已发布），触发回滚。
        if not state["failed"] and str(dst) == str(out_dir / "【总集】系列名.txt"):
            state["failed"] = True
            raise OSError("模拟成品发布失败")
        return real_replace(src, dst)

    real_unlink = engine_module.os.unlink
    residual = out_dir / "【003】三.txt"

    def bad_unlink(path):
        if str(path) == str(residual):
            raise OSError("模拟删除新增成品失败")
        return real_unlink(path)

    monkeypatch.setattr(engine_module.os, "replace", bad_replace)
    monkeypatch.setattr(engine_module.os, "unlink", bad_unlink)
    fake = _fake_cli(redownload={3: "正文3\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    meta3 = WorkMeta(work_id="600001", work_type=WorkType.SERIES, title="系列名", chapter_count=3)
    monkeypatch.setattr(engine.auth, "fetch_meta", lambda *a, **k: (LoginStatus.OK, meta3, ""))
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert "未能自动回滚" in r.message
    assert str(residual) in r.message  # 报告具体残留路径
    assert residual.exists()  # 提示与实际目录一致：第3章仍留在成品目录
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"

    # 健康重试：发布成功，残留的第3章被正常纳入成品。
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert "正文3" in (out_dir / "【003】三.txt").read_text(encoding="utf-8")
    assert "正文3" in (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")


def test_p3_cli_truncates_csv_preserves_unaffected_then_retry(tmp_path, monkeypatch):
    # 只刷新第1章，固定版 CLI 写 CSV 截断后报错：第2章正文完整，用启动前已验证
    # 记录保住第2章；首任务报错、旧成品完整；健康重试只请求第1章。
    engine, adapter, work, entries, out_dir = _published_series(
        tmp_path, monkeypatch, {"101": "900", "102": "2000"}
    )
    fake = _fake_cli(redownload={1: "新甲\n".encode()}, truncate_csv=True)
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    assert (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8") == "旧成品\n"
    rows = load_record_rows(str(work / "series_600001_records.csv"))
    assert ("002", "102") in rows  # 未受影响章记录保住
    assert (work / "chapters" / "002 二.txt").read_bytes() == "旧乙\n".encode()
    assert (work / "chapters" / "001 一.txt").read_bytes() == "旧甲\n".encode()

    fake2 = _fake_cli(redownload={1: "新甲\n".encode()})
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["written"] == [1]  # 只重下被刷新章
    merged = (out_dir / "【总集】系列名.txt").read_text(encoding="utf-8")
    assert "新甲" in merged and "旧乙" in merged


# ---- 版本记录必须对应实际保留的正文 ----


def test_p1_missing_token_task_start_fallback_then_remote_corrects(tmp_path, monkeypatch):
    # 单篇 V1 已发布（版本 100）但本地缓存正文缺失；总览暂缺更新时间时下载了
    # V2。本次实下且缺远端时间 → 记任务开始时间 T 兜底（不把旧正文版本 100 赋给
    # 新正文），摘要对应 V2；发布失败不提交已发布版本（仍是 100）。重试远端仍缺
    # → 凭 T + 摘要续传不重下；远端给出 200 < T → 跳过下载、把记录修正为 200。
    v1 = "旧成品V1\n".encode()
    v2 = "新正文V2\n".encode()
    meta = WorkMeta(WorkType.NOVEL, "101", "晚钟", "作者", 1, update_token=None)
    # 本地工作目录无 V1 正文与完成记录，仅留已发布版本侧车。
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "101", meta,
        old_tokens={"101": "100"},
    )
    out_dir = tmp_path / "out" / "晚钟"
    out_dir.mkdir(parents=True)
    (out_dir / "晚钟.txt").write_bytes(v1)
    (out_dir / MARKER_NAME).write_bytes(marker_payload(meta))
    fake = _fake_cli(redownload={1: v2})
    monkeypatch.setattr(DownloaderAdapter, "run", fake)

    real_replace = os.replace
    state = {"failed": False}

    def bad_replace(src, dst):
        if not state["failed"] and str(dst).startswith(str(out_dir)):
            state["failed"] = True
            raise OSError("模拟成品发布失败")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bad_replace)
    before = int(time.time())
    r = _download(engine, WorkRef(WorkType.NOVEL, "101"), tmp_path)
    after = int(time.time())

    # 发布失败：旧成品 V1 保留；工作目录留下 V2，缓存版本记任务开始时间 T
    # （非旧正文版本 100），摘要对应 V2；已发布记录仍是 100。
    assert r.status is TaskStatus.FAILED
    assert fake.calls[0]["written"] == [1]
    assert (out_dir / "晚钟.txt").read_bytes() == v1
    assert (work / "chapters" / "001 清洗1.txt").read_bytes() == v2
    assert load_refresh_tokens(work) == {"101": "100"}
    rec = load_cache_versions(work)["101"]
    assert rec.isdigit() and before <= int(rec) <= after and rec != "100"
    assert load_digests(work) == {"101": hashlib.sha256(v2).hexdigest()}

    # 总览仍缺更新时间：记录 T + 摘要核对通过 → 续传不重下，成品是完整 V2。
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r2 = _download(engine, WorkRef(WorkType.NOVEL, "101"), tmp_path)
    assert r2.status is TaskStatus.SUCCESS
    assert fake2.calls[0]["refresh"] == set()
    assert fake2.calls[0]["written"] == []
    assert load_refresh_tokens(work) == {"101": rec}
    assert load_cache_versions(work) == {"101": rec}
    out = (out_dir / "晚钟.txt").read_text(encoding="utf-8")
    assert "新正文V2" in out and "旧成品V1" not in out

    # 远端恢复可靠更新时间 200 < T → 跳过正文下载，把记录修正为远端时间 200。
    meta_v3 = WorkMeta(WorkType.NOVEL, "101", "晚钟", "作者", 1, update_token="200")
    monkeypatch.setattr(
        engine.auth, "fetch_meta", lambda *a, **k: (LoginStatus.OK, meta_v3, "")
    )
    fake3 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake3)
    r3 = _download(engine, WorkRef(WorkType.NOVEL, "101"), tmp_path)
    assert r3.status is TaskStatus.SUCCESS
    assert fake3.calls[0]["refresh"] == set()
    assert fake3.calls[0]["written"] == []
    assert load_refresh_tokens(work) == {"101": "200"}
    assert load_cache_versions(work) == {"101": "200"}


# ---- 旧成品大小写不敏感枚举 + 回滚不误删同一文件别名 ----


def _manual_merge_baseline(tmp_path, monkeypatch, *, uppercase):
    """首次下载 →（可选改名 .TXT）→ 手动合并重排，返回基线。

    手动合并后旧总集已在 .trash（字节 auto），顶层总集为 manual。
    """
    entries = [CatalogEntry("101", "一", "1000"), CatalogEntry("102", "二", "2000")]
    engine, adapter, work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(2), entries
    )
    fake = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    out_dir = tmp_path / "out" / "系列名"
    auto_path = out_dir / "【总集】系列名.txt"
    auto = auto_path.read_bytes()
    if uppercase:
        auto_path.rename(out_dir / "【总集】系列名.TXT")
    scan = scan_library(out_dir)
    model = MergeSelectionModel(scan)
    model.move(1, -1)  # 第 2 章挪到前面，保证 manual != auto
    result = run_manual_merge(scan, model.selected(), timestamp="2026-12-06 10:00:00")
    manual = result.path.read_bytes()
    assert manual != auto
    trash = out_dir / ".trash"
    backup_name = "【总集】系列名.TXT" if uppercase else "【总集】系列名.txt"
    assert (trash / backup_name).read_bytes() == auto
    return engine, out_dir, auto, manual


def _top_collection_casefold(out_dir):
    """顶层名字 casefold 等于【总集】系列名.txt 的普通文件（排除隐藏与 .trash）。"""
    want = "【总集】系列名.txt".casefold()
    return [
        p for p in out_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name.casefold() == want
    ]


def test_redownload_moves_uppercase_manual_collection_to_trash(tmp_path, monkeypatch):
    # E1：.TXT 手动总集须在再次下载时被枚举并移入 .trash，旧备份 auto 不被覆盖，
    # 顶层只剩一个新自动总集。旧实现 glob 区分大小写，.TXT 留在顶层 → 拦截。
    engine, out_dir, auto, manual = _manual_merge_baseline(
        tmp_path, monkeypatch, uppercase=True
    )
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    trash = out_dir / ".trash"
    assert (trash / "【总集】系列名 (2).TXT").read_bytes() == manual
    assert (trash / "【总集】系列名.TXT").read_bytes() == auto
    top = _top_collection_casefold(out_dir)
    assert len(top) == 1
    assert top[0].read_bytes() != manual


def test_redownload_lowercase_control_unchanged(tmp_path, monkeypatch):
    # E2 对照组：不改名，小写 .txt 手动总集行为与旧实现一致。
    engine, out_dir, auto, manual = _manual_merge_baseline(
        tmp_path, monkeypatch, uppercase=False
    )
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.SUCCESS
    trash = out_dir / ".trash"
    assert (trash / "【总集】系列名 (2).txt").read_bytes() == manual
    assert (trash / "【总集】系列名.txt").read_bytes() == auto
    top = _top_collection_casefold(out_dir)
    assert len(top) == 1
    assert top[0].read_bytes() != manual


def _uppercase_publish_failure_case(tmp_path, monkeypatch):
    """E3/E5 共用：.TXT 手动合并后，第二次下载在 marker 提交点失败触发回滚。"""
    engine, out_dir, auto, manual = _manual_merge_baseline(
        tmp_path, monkeypatch, uppercase=True
    )
    real_replace = os.replace

    def bad_replace(src, dst):
        if str(dst).endswith(MARKER_NAME) and str(dst).startswith(str(out_dir)):
            raise OSError("模拟 marker 提交点失败")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bad_replace)
    fake2 = _fake_cli()
    monkeypatch.setattr(DownloaderAdapter, "run", fake2)
    r = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path)
    assert r.status is TaskStatus.FAILED
    top = _top_collection_casefold(out_dir)
    assert len(top) == 1
    assert top[0].read_bytes() == manual


def test_redownload_uppercase_publish_failure_restores_manual(tmp_path, monkeypatch):
    # E3：发布失败回滚后顶层恰好保留一个手动总集（casefold 匹配）。
    _uppercase_publish_failure_case(tmp_path, monkeypatch)


def test_rollback_keeps_restored_file_aliased_by_new_name(tmp_path, monkeypatch):
    # E4：区分大小写卷上用硬链接替身模拟「两名同一目录项」，回滚不得按新名
    # 删除已恢复的旧成品。大小写不敏感卷由 E5 实跑覆盖，此处 skip。
    probe = tmp_path / "Probe"
    probe.write_bytes(b"x")
    if (tmp_path / "probe").exists():
        pytest.skip("大小写不敏感卷由 E5 实跑覆盖")
    out = tmp_path / "out"
    out.mkdir()
    trash = out / ".trash"
    trash.mkdir()
    (trash / "a.TXT").write_bytes(b"OLD")
    (out / "a.txt").write_bytes(b"NEW")
    real_replace = engine_module.os.replace

    def wrapped_replace(src, dst):
        real_replace(src, dst)
        if Path(dst) == out / "a.TXT":
            # 恢复旧文件后把新名重建为指向它的硬链接，模拟同一目录项。
            if (out / "a.txt").exists():
                os.unlink(out / "a.txt")
            os.link(out / "a.TXT", out / "a.txt")

    monkeypatch.setattr(engine_module.os, "replace", wrapped_replace)
    engine_module._rollback_publish(
        [], [(out / "a.TXT", trash / "a.TXT")], [out / "a.txt"]
    )
    assert (out / "a.TXT").read_bytes() == b"OLD"
    assert (out / "a.txt").exists()


def test_rollback_case_insensitive_fs_real(tmp_path, monkeypatch):
    # E5：真实大小写不敏感卷（macOS APFS）上跑 E3 流程；区分大小写卷 skip。
    probe = tmp_path / "Probe"
    probe.write_bytes(b"x")
    if not (tmp_path / "probe").exists():
        pytest.skip("仅大小写不敏感卷实跑")
    _uppercase_publish_failure_case(tmp_path, monkeypatch)


def test_evaluate_tail_401_beyond_head_budget(tmp_path):
    # E-1：70KiB 普通行 + 尾部一行「Status code: 401」，downloaded==0
    # 且已登录。旧头部-only 64KiB 切片漏掉尾部证据 → UNKNOWN；头尾切片 → INVALID_COOKIE。
    # import 已补齐：Artifacts / _read_log_slice（adapter）、mark_log（cli_log）。
    p = tmp_path / "download.log"
    mark = mark_log(p)  # 文件不存在 → (None, None, 0)，从 0 读
    line = b"[INFO] downloading chapter content\n"
    payload = line * (70 * 1024 // len(line)) + b"Status code: 401\n"
    p.write_bytes(payload)
    log_slice = _read_log_slice(p, mark)
    artifacts = Artifacts(chapters=[], expected=0, exists=True, record_rows=[])
    cat, _msg = engine_module._evaluate(
        WorkRef(WorkType.NOVEL, "1"), artifacts, log_slice, logged_in=True
    )
    assert cat is ErrorCategory.INVALID_COOKIE


def test_evaluate_single_line_tail_401_secret_straddling(tmp_path):
    # R-5：200KiB 单行无换行，凭证横跨头尾两个切点，
    # 末尾「 Status code: 401」→ 脱敏后无残留、401 保留、输出有界、INVALID_COOKIE。
    cookie = (
        "PHPSESSID=12345_SECRETVALUE_abcdefghijklmnopqrstuvwxyz; "
        "device_token=TOKENVALUE_0123456789"
    )
    p = tmp_path / "download.log"
    mark = mark_log(p)
    size = 200 * 1024
    sec = cookie.encode()
    evidence = b" Status code: 401"
    payload = bytearray(b"y" * size)
    head_pos = 16 * 1024 - 10
    tail_pos = size - 48 * 1024 - 10
    payload[head_pos : head_pos + len(sec)] = sec
    payload[tail_pos : tail_pos + len(sec)] = sec
    payload[size - len(evidence) :] = evidence
    p.write_bytes(payload)
    log_slice = _read_log_slice(p, mark, cookie=cookie)
    redacted = _redact_log(log_slice, cookie)
    for value in ("12345_SECRETVALUE_abcdefghijklmnopqrstuvwxyz", "TOKENVALUE_0123456789"):
        for i in range(len(value) - 5):
            assert value[i : i + 6] not in redacted
    assert "Status code: 401" in log_slice
    m = re.search(r"\n\[…中间已省略 \d+ 字节…\]\n", log_slice)
    assert m is not None
    assert len(log_slice.encode()) <= 64 * 1024 + len(m.group(0).encode())
    artifacts = Artifacts(chapters=[], expected=0, exists=True, record_rows=[])
    cat, _msg = engine_module._evaluate(
        WorkRef(WorkType.NOVEL, "1"), artifacts, redacted, logged_in=True
    )
    assert cat is ErrorCategory.INVALID_COOKIE


# ---- `[计时]` 每个任务恰好一行 ----


def _timing_lines(events):
    return [e.tech_log for e in events if e.tech_log and e.tech_log.startswith("[计时]")]


def test_timing_line_once_on_meta_failure(tmp_path, monkeypatch):
    # T-4：总览失败早退也恰好输出一行。
    engine, _adapter, _work = _setup(
        tmp_path, monkeypatch, WorkType.NOVEL, "1", None
    )
    monkeypatch.setattr(
        engine.auth, "fetch_meta", lambda *a, **k: (LoginStatus.NETWORK_ERROR, None, "")
    )
    events = []
    res = _download(engine, WorkRef(WorkType.NOVEL, "1"), tmp_path, events)
    assert res.status is TaskStatus.FAILED
    assert len(_timing_lines(events)) == 1


def test_timing_line_once_on_catalog_failure(tmp_path, monkeypatch):
    # T-4：目录失败早退也恰好输出一行。
    engine, _adapter, _work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), []
    )
    monkeypatch.setattr(
        engine.auth, "fetch_series_catalog", lambda *a, **k: None
    )
    events = []
    res = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)
    assert res.status is TaskStatus.FAILED
    assert len(_timing_lines(events)) == 1


def test_timing_line_once_on_success(tmp_path, monkeypatch):
    # T-4：成功路径恰好输出一行，且包含目录页数。
    entries = [CatalogEntry("101", "一", "1000")]
    engine, _adapter, _work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 一.txt": b"text"},
        records=[("001", "101")],
    )
    monkeypatch.setattr(DownloaderAdapter, "run", _fake_cli())
    events = []
    res = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)
    assert res.status is TaskStatus.SUCCESS
    lines = _timing_lines(events)
    assert len(lines) == 1
    assert "目录" in lines[0]


def test_engine_marks_cookie_before_meta(tmp_path, monkeypatch):
    # EN-1：读钥匙串后立即打点，失败早退也留下「凭证」段。
    marks: list[str] = []

    class RecordingTimeline(engine_module.Timeline):
        def mark(self, name: str) -> None:
            marks.append(name)
            super().mark(name)

    monkeypatch.setattr(engine_module, "Timeline", RecordingTimeline)

    entries = [CatalogEntry("101", "一", "1000")]
    engine, _adapter, _work = _setup(
        tmp_path, monkeypatch, WorkType.SERIES, "600001", _series_meta(1), entries,
        disk_chapters={"001 一.txt": b"text"},
        records=[("001", "101")],
    )
    monkeypatch.setattr(DownloaderAdapter, "run", _fake_cli())
    events = []
    res = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)
    assert res.status is TaskStatus.SUCCESS
    assert marks[:3] == ["cookie", "meta", "catalog_done"]
    assert len(_timing_lines(events)) == 1

    # READ_ERROR 早退：只有凭证打点，仍然恰好一行。
    monkeypatch.setattr(
        engine.auth,
        "get_cookie",
        lambda: CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=-25293),
    )
    marks.clear()
    events = []
    res = _download(engine, WorkRef(WorkType.SERIES, "600001"), tmp_path, events)
    assert res.status is TaskStatus.FAILED
    assert marks == ["cookie"]
    assert len(_timing_lines(events)) == 1
