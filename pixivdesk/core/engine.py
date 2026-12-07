"""下载引擎：编排第三方下载、产物判定、合并与落盘，与 GUI 完全解耦。

引擎不依赖任何 Qt 类型，仅通过回调向上层报告进度 / 消息 / 技术日志，
由 GUI 层的 QThread Worker 转发为信号。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .adapter import (
    AdapterResult,
    DownloaderAdapter,
    collect_artifacts,
    effective_chapter_numbers,
    load_cache_versions,
    load_digests,
    load_refresh_tokens,
    resume_valid_numbers,
    save_version_sidecar,
)
from .auth import AuthService, CatalogEntry, CookieReadStatus, new_session
from .cookie_file import CookieFileError
from .filenames import (
    MARKER_NAME,
    marker_payload,
    move_to_trash,
    prefixed_name,
    resolve_save_dir,
    safe_name,
    safe_work_title,
)
from .merge import Chapter, merge_chapters, merge_for_output_full, parse_chapter_filename
from .timeline import Timeline
from .models import (
    DownloadEvent,
    DownloadProgress,
    DownloadResult,
    ErrorCategory,
    LoginStatus,
    TaskStatus,
    WorkMeta,
    WorkRef,
    WorkType,
)
from .urls import parse_work_ref


class PublishError(Exception):
    """成品发布失败；rolled_back 表示旧成品是否已保留 / 自动恢复。"""

    def __init__(self, message: str, rolled_back: bool):
        super().__init__(message)
        self.rolled_back = rolled_back


class PublishCancelled(Exception):
    """暂存完成后、移动旧成品前收到取消信号：旧成品未受影响。"""


class DownloadEngine:
    """编排一次下载任务（同步执行，需在后台线程调用）。"""

    def __init__(
        self,
        auth: AuthService,
        adapter: DownloaderAdapter,
    ):
        self.auth = auth
        self.adapter = adapter

    @staticmethod
    def parse(url: str, forced_type: WorkType | None = None) -> WorkRef:
        return parse_work_ref(url, forced_type)

    def download(
        self,
        work_ref: WorkRef,
        save_root: str,
        *,
        cancel_event: threading.Event,
        on_event: Callable[[DownloadEvent], None] | None = None,
    ) -> DownloadResult:
        """执行一次下载，并在最外层 finally 中恰好输出一行 `[计时]`。

        覆盖成功、失败、取消与各类早退；计时器只收集打点，不改变下载路径。
        """
        timeline = Timeline()
        try:
            return self._download(
                work_ref,
                save_root,
                cancel_event=cancel_event,
                on_event=on_event,
                timeline=timeline,
            )
        finally:
            if on_event:
                on_event(DownloadEvent(tech_log=timeline.line()))

    def _download(
        self,
        work_ref: WorkRef,
        save_root: str,
        *,
        cancel_event: threading.Event,
        on_event: Callable[[DownloadEvent], None] | None = None,
        timeline: Timeline,
    ) -> DownloadResult:
        # 任务开始时间：远端更新时间缺失时，本次实际下载成功的正文
        # 以此作为备用时间记录。
        task_start = str(int(time.time()))

        def emit(
            progress: DownloadProgress | None = None,
            message: str | None = None,
            tech_log: str | None = None,
        ) -> None:
            if on_event:
                on_event(
                    DownloadEvent(progress=progress, message=message, tech_log=tech_log)
                )

        emit(message=f"解析目标：{_describe(work_ref)}")

        # 钥匙串是唯一凭证源：未登录允许匿名下载公开作品，不写
        # 凭证文件；受限作品细化为 LOGIN_REQUIRED / NO_ACCESS / INVALID_COOKIE。
        # 四态读取（C2）：READ_ERROR 保留凭证与登录态并停止任务，绝不转匿名；
        # INVALID_FORMAT 提示重新登录；只有 NOT_FOUND 才走匿名。
        read = self.auth.get_cookie()
        # 凭证段单独计时（放在任何状态判断之前，READ_ERROR 早退也有打点）。
        timeline.mark("cookie")
        if read.status is CookieReadStatus.READ_ERROR:
            emit(tech_log=f"钥匙串读取失败：OSStatus={read.osstatus}（凭证与登录状态保留，任务停止）")
            return _failed(
                work_ref, ErrorCategory.CREDENTIAL,
                "读取钥匙串凭证失败，已保留登录状态；请检查钥匙串访问权限后重试",
            )
        if read.status is CookieReadStatus.INVALID_FORMAT:
            return _failed(
                work_ref, ErrorCategory.INVALID_COOKIE,
                "钥匙串中的登录凭证无效，请重新登录 Pixiv",
            )
        cookie = read.cookie
        logged_in = read.status is CookieReadStatus.OK
        if not logged_in:
            emit(message="当前未登录，仅可下载公开作品（登录后可下载 R-18 / 限定内容）")

        # 登录态探测 + 元数据（标题 / 作者）。同一系列下载任务的总览与目录
        # 分页共用一个 requests.Session（连接复用）：首个
        # 请求建连接，后续目录页复用保活连接，省掉重复 TCP/TLS 握手。认证阶段
        # 结束（含各早退 / 取消）即关闭——其后的第三方子进程自带 cookie 文件、
        # 不碰这个 Session，不让它在长下载期间挂着空闲连接。Cookie / 超时 /
        # 错误分类 / 完整目录校验 / 每页 30 / 串行均不变；Session 不跨独立
        # 请求保存或回放响应 Cookie（见 auth.new_session）。
        session = new_session()
        try:
            emit(message="检测登录态与作品信息…")
            # 系列任务记录被采纳的总览 / 目录响应正文，供
            # 第三方 runner 在本任务内回放（零跨任务缓存，未命中自动联网）。
            replay_records: list[tuple[str, bytes]] = []
            status, meta, server_msg = self.auth.fetch_meta(
                work_ref,
                cookie,
                session=session,
                recorder=replay_records if work_ref.work_type is WorkType.SERIES else None,
            )
            timeline.mark("meta")
            if server_msg:
                emit(tech_log=f"Pixiv 服务端消息：{server_msg}")
            if status in (LoginStatus.INVALID_COOKIE, LoginStatus.RESTRICTED):
                if not logged_in:
                    return _failed(
                        work_ref, ErrorCategory.LOGIN_REQUIRED,
                        "该作品需要登录才能访问，请先「登录 Pixiv」",
                    )
                # 已登录但被拒：懒调用 whoami 区分「Cookie 失效」与「无权访问」。
                # 成功路径不调用 whoami。
                who_status, user_id, user_name = self.auth.whoami(cookie)
                if who_status is LoginStatus.OK:
                    account = user_name or user_id
                    return _failed(
                        work_ref, ErrorCategory.NO_ACCESS,
                        f"当前账号（{account}）无权访问该作品：可能未开启 R-18 显示、"
                        "仅限特定用户可见，或作品已删除",
                    )
                if who_status is LoginStatus.INVALID_COOKIE:
                    return _failed(work_ref, ErrorCategory.INVALID_COOKIE, "登录已失效，请重新登录 Pixiv")
                if who_status is LoginStatus.MAINTENANCE:
                    return _failed(work_ref, ErrorCategory.MAINTENANCE, "Pixiv 维护或访问受限，请稍后重试")
                return _failed(work_ref, ErrorCategory.NETWORK_ERROR, "网络错误，无法连接 Pixiv")
            if status is LoginStatus.MAINTENANCE:
                return _failed(work_ref, ErrorCategory.MAINTENANCE, "Pixiv 维护或访问受限，请稍后重试")
            if status is LoginStatus.CONTENT_ERROR:
                return _failed(
                    work_ref, ErrorCategory.CONTENT_ERROR,
                    "正文获取失败：服务器返回空内容或数据异常，请稍后重试",
                )
            if status is LoginStatus.UNEXPECTED:
                # 非预期 HTTP 码（404/429/5xx 等）：诚实呈现原始码，不误报网络错误。
                return _failed(
                    work_ref, ErrorCategory.UNKNOWN,
                    f"下载失败：服务器返回 {server_msg or '未预期的响应'}",
                )
            if status is LoginStatus.NETWORK_ERROR or meta is None:
                return _failed(work_ref, ErrorCategory.NETWORK_ERROR, "网络错误，无法连接 Pixiv")

            emit(message=f"开始下载：{meta.title}（作者：{meta.author or '未知'}）")

            # 系列目录权威映射：抓取「章节顺序 → novel_id」，用于续传/判定时核对
            # 章节是否已换到别的作品（否则会导出旧正文）。抓取失败时既不能把本地
            # 旧章节当可信成品，也不删除本地已有内容，直接报错让用户稍后重试。
            work_dir = self.adapter.work_dir(work_ref)
            expected_chapter_ids: list[str] | None = None
            entries: list[CatalogEntry] = []
            if work_ref.work_type is WorkType.SERIES:
                # 每次任务重新获取完整系列目录（取消跨任务缓存，提速方案
                # 延期）；同一任务内复用 entries。章节数量相同不足以确认目录未变，
                # 故不凭旧缓存判定，结构性变化（增章 / 缩章 / 换 ID）每次都以最新
                # 权威目录核对。
                catalog = self.auth.fetch_series_catalog(
                    work_ref.work_id,
                    cookie,
                    cancel_event=cancel_event,
                    session=session,
                    on_page=timeline.count_page,
                    recorder=replay_records,
                )
                timeline.mark("catalog_done")
                if catalog is None:
                    return _failed(
                        work_ref,
                        ErrorCategory.NETWORK_ERROR,
                        "找不到目标网址的章节目录，未改动本地文件，请稍后重试",
                    )
                entries = catalog
                expected_chapter_ids = [entry.novel_id for entry in entries]
                # 拿到权威目录后立即把总章节数告诉进度条，让界面从「解析目录」切换
                # 为「0/N 下载章节」，而不是等第三方在下载正文前重建 series_info.txt
                # （第三方还会再抓一遍目录，导致长时间转圈）。
                emit(
                    progress=DownloadProgress(
                        completed=0, total=len(expected_chapter_ids), stage="下载章节"
                    )
                )
                # 防护 B：匿名模式缩章护栏。目录比本地有效缓存短、
                # 或缺少已有作品 ID 时，可能是未登录返回的过滤目录：中止任务、
                # 不改动本地文件（不做快照、不清理），提示登录后重试。
                if not logged_in:
                    guard_artifacts = collect_artifacts(str(self.adapter.clone_root), work_ref)
                    record_map: dict[int, str] = {}
                    for num_str, novel_id in guard_artifacts.record_rows:
                        try:
                            num = int(num_str)
                        except ValueError:
                            continue
                        if num >= 1:
                            record_map[num] = str(novel_id)
                    if record_map:
                        max_local = max(record_map)
                        local_expected = [""] * max_local
                        for num, novel_id in record_map.items():
                            local_expected[num - 1] = novel_id
                        local_valid = resume_valid_numbers(
                            work_ref, guard_artifacts, local_expected, work_dir
                        )
                        new_ids = set(expected_chapter_ids)
                        if len(expected_chapter_ids) < max(local_valid, default=0) or any(
                            record_map[num] not in new_ids for num in local_valid
                        ):
                            return _failed(
                                work_ref,
                                ErrorCategory.LOGIN_REQUIRED,
                                "目录比本地已下载内容少，可能因未登录看不到受限章节；"
                                "已中止，本地文件未改动。请登录后重试",
                            )
            else:
                # 单篇视为只有一个章节的特殊情况，复用同一套刷新 / 标题判据。
                entries = [
                    CatalogEntry(work_ref.work_id, meta.title, meta.update_token or None)
                ]

            if cancel_event.is_set():
                return _result(work_ref, meta, TaskStatus.CANCELLED, "已取消下载")
        finally:
            session.close()

        # 增量刷新判定：作品 ID 相同但可靠更新时间变化的章节需重下。
        # 判定基线只取「已校验缓存版本」old_cache：版本必须对应当前保留的缓存
        # 正文。已发布版本 old_published 对应的是成品正文，发布
        # 失败后工作目录可能保留的是另一份新正文（如无可靠更新时间、未记版本的
        # V2），若把 old_published 混入基线，会把旧成品 V1 的版本错写给 V2。
        # 缓存版本缺失 / 无法确认的章保持未知，按「记录缺失即重下」处理；
        # old_published 仅用于写入侧车的已发布版本记录。
        old_published = load_refresh_tokens(work_dir)
        old_cache = load_cache_versions(work_dir)
        old_digests = load_digests(work_dir)
        base_versions = dict(old_cache)
        # 清理前的有效章节：正文在但版本记录缺失 / 无法确认 / 正文摘要不匹配的章
        # 也须重下（版本判据 + 正文摘要核对），不依赖恢复标记。
        pre_valid = resume_valid_numbers(
            work_ref,
            collect_artifacts(str(self.adapter.clone_root), work_ref),
            expected_chapter_ids,
            work_dir,
        )
        refresh_numbers: set[int] = set()
        missing_tokens = 0
        for idx, entry in enumerate(entries, start=1):
            old = base_versions.get(entry.novel_id)
            if entry.update_token is None:
                missing_tokens += 1
            elif old is not None:
                # 统一判定（不分远端 / 本地来源）：归一化为 epoch 后比大小，
                # 仅远端比记录新才重下；远端 ≤ 记录说明正文已覆盖该更新，不重下，
                # 记录阶段补记真实远端时间。任一侧无法归一化时退回不等即重下。
                remote_epoch = _epoch(entry.update_token)
                old_epoch = _epoch(old)
                if remote_epoch is not None and old_epoch is not None:
                    if remote_epoch > old_epoch:
                        refresh_numbers.add(idx)
                elif old != entry.update_token:
                    refresh_numbers.add(idx)
            if idx in pre_valid and not old:
                refresh_numbers.add(idx)
        if missing_tokens:
            emit(
                tech_log=(
                    f"{missing_tokens} 个章节缺少可靠更新时间：有记录的保留续传，"
                    "无记录的下载后记本地下载时间。"
                )
            )

        try:
            timeline.mark("adapter")
            result = self.adapter.run(
                work_ref,
                cookie,
                cancel_event=cancel_event,
                on_progress=lambda p: emit(progress=p),
                on_log=lambda line: emit(tech_log=line),
                on_notice=lambda m: emit(message=m),
                expected_chapter_ids=expected_chapter_ids,
                refresh_numbers=refresh_numbers,
                timeline=timeline,
                replay_records=replay_records,
            )
        except CookieFileError as exc:
            return _failed(
                work_ref, ErrorCategory.CREDENTIAL,
                f"凭证注入失败，任务已终止：{exc}",
            )
        except Exception as exc:
            # 适配器内部已恢复受保护章；这里统一报失败，不向 GUI 抛异常。
            return _failed(work_ref, ErrorCategory.UNKNOWN, str(exc))

        def attach_warnings(res: DownloadResult) -> DownloadResult:
            # 凭证告警在失败和成功路径都透传给 GUI。
            res.warnings = list(result.warnings)
            return res

        # 缓存版本：记录「正文已包含截至该时刻的所有更新」。本次实际
        # 下载成功的章（在刷新集合中、或清理前不属于有效章节）优先记远端令牌；
        # 远端缺失则记任务开始时间兜底。未变化续传章远端可用即补记真实远端时间
        # （远端 ≤ 记录只补记不重下），远端缺失沿用原记录。整部作品发布成功后才
        # 提交为已发布版本。
        artifacts = result.artifacts
        valid_post = effective_chapter_numbers(work_ref, artifacts, expected_chapter_ids)
        new_cache: dict[str, str] = {}
        # 与 new_cache 对应的已验证正文摘要：新下载 / 刷新章读
        # 正文哈希；未变化续传章沿用旧摘要。成功提交时写入侧车，供下次续传核对。
        new_digests: dict[str, str] = {}
        chapters_dir = Path(artifacts.work_dir) / "chapters"
        name_by_num: dict[int, str] = {}
        for name in artifacts.chapters:
            number, _ = parse_chapter_filename(name)
            if number.isdigit():
                name_by_num[int(number)] = name
        for idx, entry in enumerate(entries, start=1):
            if idx not in valid_post:
                continue
            if idx in refresh_numbers or idx not in result.prior_valid:
                if entry.update_token is not None:
                    new_cache[entry.novel_id] = entry.update_token
                else:
                    # 远端缺失：本次实际下载成功的正文记任务开始时间兜底，
                    # 供下次比大小 / 续传（备用时间仅用于实下且缺远端时间的章）。
                    new_cache[entry.novel_id] = task_start
                name = name_by_num.get(idx)
                if name:
                    try:
                        body = (chapters_dir / name).read_bytes()
                    except OSError:
                        body = b""
                    if body:
                        new_digests[entry.novel_id] = hashlib.sha256(body).hexdigest()
            else:
                # 未变化续传章：远端可用即补记真实远端时间（远端 ≤ 记录只补记
                # 不重下）；远端缺失沿用原记录。
                if entry.update_token is not None:
                    new_cache[entry.novel_id] = entry.update_token
                else:
                    old = base_versions.get(entry.novel_id)
                    if old is not None:
                        new_cache[entry.novel_id] = old
                old_digest = old_digests.get(entry.novel_id)
                if old_digest is not None:
                    new_digests[entry.novel_id] = old_digest
        untracked = sum(
            1
            for idx, entry in enumerate(entries, start=1)
            if idx in valid_post and entry.novel_id not in new_cache
        )

        def save_cache() -> str:
            """写缓存版本侧车。写失败仅提示：下次按「记录缺失/不一致即重下」
            判据自动补下载，不维护恢复标记。"""
            try:
                save_version_sidecar(work_dir, old_published, new_cache, new_digests)
            except OSError as exc:
                emit(tech_log=f"保存更新时间记录失败（下次将重新校验并补下载）：{exc}")
            return ""

        def restore_refresh() -> None:
            errs = self.adapter.restore_refresh_backup(
                work_ref, result.refresh_backup, result.protected_numbers,
                baseline_records=result.prior_records,
            )
            if errs:
                emit(tech_log="刷新中止后恢复下载缓存出错：" + "；".join(errs))

        def rollback_cache() -> None:
            # 受保护章回滚后正文已是旧版。两遍处理避免换序丢版本：
            # 先清掉所有受影响章的目录新 ID 版本，再统一按快照旧 ID 回填旧令牌。
            old_id_by_num: dict[int, str] = {}
            for _name, _content, num_str, novel_id in result.refresh_backup:
                if novel_id:
                    try:
                        old_id_by_num[int(num_str)] = novel_id
                    except ValueError:
                        continue
            for idx in result.protected_numbers:
                if 1 <= idx <= len(entries):
                    new_cache.pop(entries[idx - 1].novel_id, None)
            # 缩章号越界只回填不 pop；换序时两章旧版本都能保留。
            for old_id in old_id_by_num.values():
                old_token = base_versions.get(old_id)
                if old_token is not None:
                    new_cache[old_id] = old_token

        def rollback_digests() -> None:
            # 与 rollback_cache 同步：受保护章回滚后正文是旧版，摘要回填旧值；
            # 非保护章保留本次新下载摘要。回滚写坏的半截正文因哈希不符旧摘要，
            # 下次续传自动排除重下。
            old_id_by_num: dict[int, str] = {}
            for _name, _content, num_str, novel_id in result.refresh_backup:
                if novel_id:
                    try:
                        old_id_by_num[int(num_str)] = novel_id
                    except ValueError:
                        continue
            for idx in result.protected_numbers:
                if 1 <= idx <= len(entries):
                    new_digests.pop(entries[idx - 1].novel_id, None)
            for old_id in old_id_by_num.values():
                old_digest = old_digests.get(old_id)
                if old_digest is not None:
                    new_digests[old_id] = old_digest

        def abort_refresh() -> str:
            notes: list[str] = []
            errs = self.adapter.restore_refresh_backup(
                work_ref, result.refresh_backup, result.protected_numbers,
                baseline_records=result.prior_records,
            )
            if errs:
                notes.append("刷新中止后恢复下载缓存出错：" + "；".join(errs))
            rollback_cache()
            rollback_digests()
            save_note = save_cache()
            if save_note:
                notes.append(save_note)
            return "；".join(notes)

        if result.cancelled:
            restore_refresh()
            # 清理前即取消（无产物）时磁盘未变，侧车保持原样。
            if result.artifacts.exists:
                rollback_cache()
                rollback_digests()
                note = save_cache()
                if note:
                    emit(tech_log=note)
            return attach_warnings(_result(work_ref, meta, TaskStatus.CANCELLED, "已取消下载"))

        if result.arg_error:
            note = abort_refresh()
            return attach_warnings(_failed(
                work_ref, ErrorCategory.ARG_ERROR,
                "链接类型与所选类型不符" + (f"；{note}" if note else ""),
            ))

        # 产物判定。
        category, message = _evaluate(
            work_ref, artifacts, result.log_slice, expected_chapter_ids, logged_in
        )
        emit(tech_log=result.log_slice)

        # 成功时 _evaluate 返回 (UNKNOWN, "")；UNKNOWN 带非空消息是「未知原因」
        # 通用下载失败，不得当成功。
        if category is not ErrorCategory.UNKNOWN or message:
            abort_note = abort_refresh()
            return attach_warnings(_failed(
                work_ref, category, message + (f"；{abort_note}" if abort_note else "")
            ))

        if cancel_event.is_set():
            abort_note = abort_refresh()
            if abort_note:
                emit(tech_log=abort_note)
            return attach_warnings(_result(work_ref, meta, TaskStatus.CANCELLED, "已取消下载"))

        # 成功：补齐元数据、读正文并合并。任一阶段失败都恢复受保护章旧版本，
        # 不把已校验缓存当成已发布。
        try:
            meta = _finalize_meta(meta, artifacts, work_ref)
            # 原始章节标题：优先用目录元数据里的未清洗标题，缺失时
            # 回退到清洗后的文件名标题。文件名仍只做文件系统安全处理。
            raw_titles = {
                idx: entry.title for idx, entry in enumerate(entries, start=1)
                if entry.title
            }
            chapters = _load_chapters(artifacts, work_ref, raw_titles)
            emit(message=f"合并 {len(chapters)} 个章节…")
            timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

            output_dir = resolve_save_dir(save_root, meta)
            # 总集检测只作用于系列合并；单篇仅一章，无重复可排除，
            # 直接普通合并，避免对标题含合集关键词的单篇产生误导性提示。
            if work_ref.work_type is WorkType.SERIES:
                merged_bytes, note, extra_bytes = merge_for_output_full(chapters, meta, timestamp)
            else:
                merged_bytes, note, extra_bytes = merge_chapters(chapters, meta, timestamp), "", []
        except Exception as exc:
            abort_note = abort_refresh()
            return attach_warnings(_failed(
                work_ref, ErrorCategory.UNKNOWN,
                f"读取或合并章节失败：{exc}" + (f"；{abort_note}" if abort_note else ""),
            ))

        # 成品提交前再检查一次取消：进入合并阶段后取消不得仍发布。
        if cancel_event.is_set():
            abort_note = abort_refresh()
            if abort_note:
                emit(tech_log=abort_note)
            return attach_warnings(_result(work_ref, meta, TaskStatus.CANCELLED, "已取消下载"))

        try:
            merged_path = _write_outputs(
                output_dir, meta, chapters, timestamp, merged_bytes=merged_bytes,
                extra_bytes=extra_bytes, cancel_event=cancel_event,
            )
        except PublishCancelled:
            # 暂存后、移旧成品前取消：旧成品未受影响，恢复受保护章后按取消处理。
            abort_note = abort_refresh()
            if abort_note:
                emit(tech_log=abort_note)
            return attach_warnings(_result(work_ref, meta, TaskStatus.CANCELLED, "已取消下载"))
        except PublishError as exc:
            # 成品发布失败：恢复受保护章旧正文与缓存版本；旧成品按保留结果如实提示。
            abort_note = abort_refresh()
            prefix = (
                "成品发布失败，已保留旧版本："
                if exc.rolled_back
                else "成品发布失败，未能自动回滚旧版本："
            )
            return attach_warnings(_failed(
                work_ref, ErrorCategory.UNKNOWN,
                prefix + str(exc) + (f"；{abort_note}" if abort_note else ""),
            ))
        except Exception as exc:
            abort_note = abort_refresh()
            return attach_warnings(_failed(
                work_ref, ErrorCategory.UNKNOWN,
                f"成品发布失败，已保留旧版本：{exc}"
                + (f"；{abort_note}" if abort_note else ""),
            ))

        # 整部作品发布成功：把已校验缓存版本提交为已发布版本。
        # 写失败仅提示：成品已保存，下次按判据对记录缺失/不一致章补下载，
        # 不维护恢复标记。
        try:
            save_version_sidecar(work_dir, new_cache, new_cache, new_digests)
        except OSError as exc:
            emit(tech_log=f"保存更新时间记录失败（成品已保存，下次将重新校验并补下载）：{exc}")
        if untracked:
            emit(tech_log=f"{untracked} 个章节无法确认本地版本，未更新其更新时间记录。")

        if note:
            emit(message=note)
        emit(message=f"完成：{len(chapters)}/{meta.chapter_count} 章已保存")
        return DownloadResult(
            status=TaskStatus.SUCCESS,
            work_meta=meta,
            merged_txt=str(merged_path),
            output_dir=str(output_dir),
            chapter_count=len(chapters),
            expected_count=meta.chapter_count,
            message="下载完成",
            category=ErrorCategory.UNKNOWN,
            tech_log=result.log_slice,
            warnings=list(result.warnings),
        )


def _describe(work_ref: WorkRef) -> str:
    label = "系列" if work_ref.work_type is WorkType.SERIES else "单篇"
    return f"{label} #{work_ref.work_id}"


def _epoch(token: str | None) -> int | None:
    """把更新时间归一化为 epoch 秒，仅用于比大小；侧车仍存原值。

    系列令牌本就是 epoch 秒，单篇 uploadDate 是 ISO 串。无法解析返回 None，
    由调用方退回不等判定（保守重下）。
    """
    if not token:
        return None
    text = token.strip()
    if text.isdigit():
        return int(text)
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        return None


def _failed(work_ref: WorkRef, category: ErrorCategory, message: str) -> DownloadResult:
    return DownloadResult(
        status=TaskStatus.FAILED,
        category=category,
        message=message,
    )


def _result(
    work_ref: WorkRef,
    meta: WorkMeta,
    status: TaskStatus,
    message: str,
    category: ErrorCategory = ErrorCategory.UNKNOWN,
) -> DownloadResult:
    return DownloadResult(status=status, work_meta=meta, message=message, category=category)


# 第三方 CLI 失败时吞异常仅记日志、退出码恒 0，故按日志证据分类。
# 网络证据：http.py 连接/超时类重试警告 + scraper 超时终态（真网络失败必现重试警告）。
_NETWORK_LOG_EVIDENCE = (
    "timed out on attempt",
    "Connection error occurred during",
    "Request error occurred during",
    "timed out after multiple attempts",
)
# 正文证据：JSON 解析失败、业务 error、空正文导致的解析异常（scraper ValueError/
# NovelApiError/SeriesApiError/generic Exception 终态）。scraper「A network request
# failed」「A network error occurred while fetching series data」含 HTTPError 歧义，
# 不单独作网络证据；401/503 由上方 Status code 主路径优先判定。
_CONTENT_LOG_EVIDENCE = (
    "Invalid JSON received during",
    "Failed to parse API response",
    "Failed to parse series metadata response",
    "Failed to fetch novel metadata",
    "Failed to resolve series metadata",
    "A network or parsing error occurred",
)


def _evaluate(
    work_ref: WorkRef,
    artifacts,
    log_slice: str,
    expected_chapter_ids: list[str] | None = None,
    logged_in: bool = True,
) -> tuple[ErrorCategory, str]:
    """判定下载是否成功，返回 (错误分类, 消息)；成功时分类为 UNKNOWN。

    以章节 ID 为依据做双射判定：有效章节编号集合须与预期集合完全相等（不多不少、
    一一对应），统一覆盖缺章 / 重复 / 额外章节 / 记录缺失 / novel_id 不符 / 空文件
    等所有不完整情形，而非逐项堆叠判定。
    """
    downloaded = len(artifacts.chapters)
    if not artifacts.exists or downloaded == 0:
        if "Status code: 401" in log_slice:
            if not logged_in:
                return ErrorCategory.LOGIN_REQUIRED, "该作品需要登录才能访问，请先「登录 Pixiv」"
            return ErrorCategory.INVALID_COOKIE, "登录已失效，请重新登录 Pixiv"
        if "Status code: 503" in log_slice:
            return ErrorCategory.MAINTENANCE, "Pixiv 维护或访问受限，请稍后重试"
        # 兜底按日志证据三分：网络 / 正文获取 / 未知（通用提示）。
        if any(p in log_slice for p in _NETWORK_LOG_EVIDENCE):
            return ErrorCategory.NETWORK_ERROR, "网络错误，无法连接 Pixiv 或请求超时"
        if any(p in log_slice for p in _CONTENT_LOG_EVIDENCE):
            return ErrorCategory.CONTENT_ERROR, "正文获取失败：服务器返回空内容或数据异常，请稍后重试"
        return ErrorCategory.UNKNOWN, "下载失败：未获取到任何非空章节"

    if work_ref.work_type is WorkType.SERIES:
        expected = artifacts.expected
        if expected <= 0:
            return (
                ErrorCategory.PARTIAL,
                "无法确认系列章节总数（series_info.txt 缺失或无效），未生成成品文件",
            )
        # 目录获取失败或不完整时，直接报告目录获取失败，不再做后续判定。
        if expected_chapter_ids is None or len(expected_chapter_ids) != expected:
            return (
                ErrorCategory.NETWORK_ERROR,
                "系列目录获取失败或不完整，未生成成品文件",
            )
        # 双射判定：有效章节编号集合须恰好等于 {1..N}，且非空章节文件数等于 N。
        # 缺章 / 重复 / 额外章节 / 记录缺失 / novel_id 不符 / 空文件一律判为不完整。
        valid = effective_chapter_numbers(work_ref, artifacts, expected_chapter_ids)
        if valid != set(range(1, expected + 1)) or len(artifacts.chapters) != expected:
            return (
                ErrorCategory.PARTIAL,
                "章节与预期目录未一一对应（缺章/重复/额外章节/作品ID不符），未生成成品文件",
            )
    else:
        # 单篇双射判定：有效章节编号集合须恰好为 {1}。
        valid = effective_chapter_numbers(work_ref, artifacts, None)
        if valid != {1} or len(artifacts.chapters) != 1:
            return ErrorCategory.PARTIAL, "单篇应仅包含第 1 章，未生成成品文件"

    return ErrorCategory.UNKNOWN, ""


def _finalize_meta(meta: WorkMeta, artifacts, work_ref: WorkRef) -> WorkMeta:
    """补齐标题 / 作者 / 章节数。

    标题优先真实总览标题；总览暂缺标题（fetch_meta 回退为占位名）时用下载器
    产物补回的真实标题，再回退占位名，避免同一作品被导出到两个目录。
    """
    placeholder = f"{work_ref.work_type.value}_{work_ref.work_id}"
    real_title = meta.title if meta.title and meta.title != placeholder else ""
    title = real_title or artifacts.title or meta.title or placeholder
    author = meta.author or artifacts.author
    if work_ref.work_type is WorkType.SERIES:
        chapter_count = artifacts.expected or len(artifacts.chapters)
    else:
        chapter_count = len(artifacts.chapters)
    return WorkMeta(
        work_type=work_ref.work_type,
        work_id=work_ref.work_id,
        title=title,
        author=author,
        chapter_count=chapter_count,
        update_token=meta.update_token,
    )


def _load_chapters(
    artifacts, work_ref: WorkRef, raw_titles: dict[int, str] | None = None
) -> list[Chapter]:
    """读取第三方 chapters 目录下的非空章节文件为字节。

    章节标题优先取目录元数据的原始标题（raw_titles，按章节编号），缺失时
    回退到清洗后的文件名标题（文件名与标题分离）。
    """
    chapters_dir = Path(artifacts.work_dir) / "chapters"
    chapters: list[Chapter] = []
    for name in artifacts.chapters:
        path = chapters_dir / name
        content = path.read_bytes()
        if not content:
            continue
        number, title = parse_chapter_filename(name)
        if raw_titles and number.isdigit():
            raw = raw_titles.get(int(number))
            if raw:
                title = raw
        chapters.append(Chapter(number=number, title=title, content_bytes=content))
    return chapters


def _write_outputs(
    output_dir: Path,
    meta: WorkMeta,
    chapters: list[Chapter],
    timestamp: str,
    merged_bytes: bytes | None = None,
    extra_bytes: bytes | list[bytes] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """导出成品到保存目录，返回成品（总集 / 单篇正文）文件路径。

    系列输出「【总集】<作品名>.txt」（合并全部章节）+ 每章一个「【编号】<标题>.txt」
    分章文件（编号补零三位），全部平铺在输出目录根；单篇只输出单个「<作品名>.txt」。
    分章与总集固定前缀不同，命名空间天然隔离，无需撞名判定；超长标题截断时
    保留前缀（见 filenames.prefixed_name）。

    导出分两步保证「全成或不动」（成品 TXT 与作品 marker 同进退）：
    1. staging：先把全部成品与 marker 写入同目录临时文件并 fsync，任一失败即
       清理临时文件、旧成品与旧 marker 原样不动；
    2. publish：把成品目录里已有的旧 .txt（被替换的 + 缩章失效的）统一移入
       .trash 保留旧版，再把新成品原子改名到位，marker 最后 os.replace 作为
       提交点；任一失败经预检门后逐文件原子恢复旧成品（见 _rollback_publish），
       旧 marker 全程不被覆盖。
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    writes: list[tuple[str, bytes]] = []
    if meta.work_type is WorkType.SERIES:
        # 固定前缀命名：分章【编号】标题（编号补零三位）、总集【总集】作品名，
        # 两类名字前缀不同，天然不撞名；截断超长标题时保留前缀。
        for chapter in chapters:
            num = (
                f"{int(chapter.number):03d}"
                if chapter.number.isdigit()
                else chapter.number
            )
            name = prefixed_name(f"【{num}】", chapter.title)
            # 分章 TXT 写入原始章节标题作为独立标题行，正文原始字节
            # 逐字节保留；标题与总集内的章节标题一致（编号 + 原始标题）。
            heading = chapter.number + (" " if chapter.number else "") + chapter.title
            data = (heading + "\n\n").encode("utf-8") + chapter.content_bytes
            writes.append((name, data))
        merged_name = prefixed_name(
            "【总集】", safe_work_title(meta.title, meta.work_id)
        )
    else:
        merged_name = safe_name(safe_work_title(meta.title, meta.work_id))
    # 总集字节流可由调用方按总集检测结果预先算好（merge_for_output）；
    # 未提供时回退为普通全章合并，保持既有行为。
    if merged_bytes is None:
        merged_bytes = merge_chapters(chapters, meta, timestamp)
    writes.append((merged_name, merged_bytes))
    # 番外副本：入选合集章间、卷末满 100 归一化字符的剩余正文，逐字节单独存盘，
    # 无标题包裹；依次命名【番外】、【番外2】…，与分章【编号】、总集【总集】前缀
    # 不同，命名空间天然隔离。
    if isinstance(extra_bytes, bytes):
        extra_bytes = [extra_bytes]
    for n, extra in enumerate(extra_bytes or [], start=1):
        prefix = "【番外】" if n == 1 else f"【番外{n}】"
        extra_name = prefixed_name(prefix, safe_work_title(meta.title, meta.work_id))
        writes.append((extra_name, extra))
    merged_path = output_dir / f"{merged_name}.txt"

    # 1. staging：全部成品与 marker 先写同目录临时文件并 fsync，任一失败旧成品
    # 与旧 marker 保持原样。
    staged: list[tuple[Path, Path]] = []

    def stage(data: bytes, final: Path, suffix: str) -> None:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(output_dir), prefix=".tmp-", suffix=suffix
        )
        # 创建即登记：写入/fsync 失败时该临时文件也能被清理，不留 .tmp 残留。
        staged.append((Path(tmp_path), final))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    try:
        for name, data in writes:
            stage(data, output_dir / f"{name}.txt", ".txt")
        # marker 最后入队，publish 时最后 os.replace —— 整套发布的提交点。
        stage(marker_payload(meta), output_dir / MARKER_NAME, ".json")
    except Exception as exc:
        for tmp, _ in staged:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        # staging 失败旧成品与旧 marker 原样不动，视为已保留旧版本。
        raise PublishError(str(exc), True) from exc

    # 暂存完成后、移动旧成品前再查取消：此时旧成品未受影响，
    # 清理本次临时文件后按取消处理，不得继续发布。
    if cancel_event is not None and cancel_event.is_set():
        for tmp, _ in staged:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise PublishCancelled()

    # 2. publish：旧成品（被替换 / 失效）移入 .trash，再把新成品原子改名到位，
    # marker 最后 os.replace 作为提交点。注意排除本次 staging 的临时文件
    # （.tmp- 前缀，属隐藏文件也会被 glob 匹配）。
    # moved / published 两本账供失败时逐文件恢复；marker 失败同样回滚：
    # 旧 TXT 原子换回，旧 marker 全程未被覆盖、天然原样。
    trash_dir = output_dir / ".trash"
    moved: list[tuple[Path, Path]] = []
    published: list[Path] = []
    try:
        for entry in sorted(output_dir.glob("*.txt", case_sensitive=False)):
            if entry.name.startswith(".tmp-"):
                continue
            moved.append((entry, move_to_trash(entry, trash_dir)))
        for tmp, final in staged:
            os.replace(tmp, final)
            published.append(final)
    except OSError as exc:
        try:
            _rollback_publish(staged, moved, published)
        except RuntimeError as rb:
            # 自动回滚不可行：旧版仍在 .trash，提示用户手动恢复。
            raise PublishError(str(rb), False) from rb
        raise PublishError(str(exc), True) from exc

    return merged_path


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _rollback_publish(
    staged: list[tuple[Path, Path]],
    moved: list[tuple[Path, Path]],
    published: list[Path],
) -> None:
    """publish 失败时恢复旧成品：预检门 + 逐文件原子恢复。

    moved 记录 (原路径, .trash 实际落点，含重名序号)，published 记录已成功
    就位的新文件。先预检每个恢复操作的可行性（源在、目标父目录可写、同设备、
    卷非只读），任一不过则一点不动、抛错并附 .trash 中各旧文件的可复制路径，
    交由用户手动恢复；预检通过则用单次 os.replace 把每个旧文件原子换回（顺带
    丢弃占位的新文件），无旧版对应的新文件删除，剩余临时文件清理。
    """
    blockers: list[str] = []
    for original, trash_path in moved:
        if not trash_path.is_file():
            blockers.append(f"旧文件缺失：{trash_path}")
            continue
        parent = original.parent
        if not os.access(parent, os.W_OK):
            blockers.append(f"目录不可写：{parent}")
            continue
        try:
            if os.statvfs(parent).f_flag & os.ST_RDONLY:
                blockers.append(f"卷只读：{parent}")
            elif os.stat(trash_path).st_dev != os.stat(parent).st_dev:
                blockers.append(f"跨设备无法原子恢复：{trash_path}")
        except OSError as exc:
            blockers.append(f"无法检查恢复条件：{exc}")
    if blockers:
        locations = "；".join(
            f"{original.name} -> {trash_path}" for original, trash_path in moved
        )
        raise RuntimeError(
            "成品发布失败且无法自动回滚（"
            + "；".join(blockers)
            + "）。旧版文件保留在 .trash，请手动复制回原目录："
            + locations
        )

    failures: list[str] = []
    for original, trash_path in moved:
        try:
            os.replace(trash_path, original)
        except OSError as exc:
            failures.append(f"{original.name}：{exc}")
    restored = {original for original, _ in moved}
    # 无旧版对应的新成品须删除；删除失败的文件仍留在成品目录，收集其具体路径
    # 计入回滚结果，如实上报，不得谎报已干净保留旧版本。
    residual: list[str] = []
    for final in published:
        if final in restored or any(_same_file(final, o) for o in restored):
            continue
        try:
            os.unlink(final)
        except OSError:
            residual.append(str(final))
    done = set(published)
    for tmp, final in staged:
        if final not in done:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if failures or residual:
        parts: list[str] = []
        if failures:
            parts.append("部分旧成品未能恢复（" + "；".join(failures) + "）")
        if residual:
            parts.append(
                "以下新增成品未能清除，仍留在成品目录，请手动删除："
                + "；".join(residual)
            )
        raise RuntimeError(
            "成品发布失败，" + "；".join(parts) + "；其余旧文件仍在 .trash，可手动复制恢复"
        )
