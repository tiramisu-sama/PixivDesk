"""临时凭证文件生命周期：注入、删除、启动恢复与孤儿进程处理。

不依赖 Qt。Cookie 只写入 0600 目标文件（O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC，
直接对 clone_root/pixiv_cookie.txt 创建，无中转、无 os.replace）；状态文件只记录
路径与 inode，不含 Cookie 或其派生值。所有删除都以 (dev, ino) 匹配为前提，绝不
穿透软链；归属未知的文件一律保留原样并停止下载（防护 A）。
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from .third_party_runner import cleanup_residual

COOKIE_NAME = "pixiv_cookie.txt"
STATE_NAME = "inject_state.json"        # 位于 config._app_support_dir()
CLI_PROC_NAME = "cli_proc.json"         # CLI 进程登记（不含 Cookie），同目录


class CookieFileError(RuntimeError):
    """凭证文件操作失败；消息只含路径与原因，绝不含 Cookie。"""


@dataclass(frozen=True)
class InjectHandle:
    """一次成功注入的归属凭证：删除文件前必须核对 (dev, ino)。"""

    cookie_file: Path
    dev: int
    ino: int


# ---- 状态文件（不含 Cookie）----

def _state_path(state_dir: Path) -> Path:
    return Path(state_dir) / STATE_NAME


def _cli_proc_path(state_dir: Path) -> Path:
    return Path(state_dir) / CLI_PROC_NAME


def _atomic_write_0600(target: Path, payload: dict, prefix: str) -> None:
    """原子写入 0600 JSON 文件：同目录临时文件 → fsync → chmod → os.replace。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(target.parent), prefix=prefix, suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _write_state(state_dir: Path, payload: dict) -> None:
    """原子写入凭证清理记录（0600）。"""
    _atomic_write_0600(_state_path(state_dir), payload, ".inject-state.")


def _load_state(state_dir: Path) -> tuple[dict | None, bool]:
    """读取状态文件，返回 (state, corrupt)。缺失 → (None, False)。"""
    path = _state_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False
    except (OSError, UnicodeDecodeError):
        return None, True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, True
    if not isinstance(data, dict) or data.get("v") != 1:
        return None, True
    if not isinstance(data.get("cookie_file"), str) or not data["cookie_file"]:
        return None, True
    dev, ino = data.get("dev"), data.get("ino")
    if isinstance(dev, bool) or isinstance(ino, bool):
        return None, True
    if not isinstance(dev, int) or not isinstance(ino, int):
        return None, True
    return data, False


def _remove_state(state_dir: Path) -> None:
    try:
        os.unlink(_state_path(state_dir))
    except OSError:
        pass


def _timestamped_path(base: Path, suffix: str) -> Path:
    """生成不撞名的时间戳备份路径（重名时加 -1、-2 序号）。"""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = base.with_name(f"{base.name}.{suffix}.{ts}")
    index = 1
    while os.path.lexists(candidate):
        candidate = base.with_name(f"{base.name}.{suffix}.{ts}-{index}")
        index += 1
    return candidate


# ---- 注入与释放 ----

def prepare_slot(clone_root: Path, state_dir: Path) -> list[str]:
    """保证 clone_root/pixiv_cookie.txt 槽位为空，返回需要告知用户的提示。

    用 os.lstat 判断，不跟随软链：
    - 不存在 → 直接返回；
    - 普通文件且 (dev, ino) 与状态文件一致 → 本程序残留，删除并清状态；
    - 其他普通文件 / 软链 / 目录 → 保留原文件、抛 CookieFileError 停止下载，
      消息含完整路径（防护 A：归属未知绝不删除、不穿透、不改名）。
    """
    clone_root = Path(clone_root)
    target = clone_root / COOKIE_NAME
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise CookieFileError(f"无法检查凭证文件路径：{exc}") from exc

    if stat.S_ISREG(st.st_mode):
        state, _corrupt = _load_state(state_dir)
        if state is not None and st.st_dev == state["dev"] and st.st_ino == state["ino"]:
            try:
                os.unlink(target)
            except OSError as exc:
                raise CookieFileError(f"清理残留凭证文件失败：{exc}") from exc
            _remove_state(state_dir)
            return []
        # 归属未知：保留原文件并停止下载。空文件可能是记录前崩溃的残留，
        # 无法证明归属，不自动删除，提示用户可安全删除。
        if st.st_size == 0:
            raise CookieFileError(
                f"凭证文件路径存在无法确认归属的空文件：{target}。"
                "可能是异常退出残留的空文件，可安全删除。已停止下载，请手动处理后重试。"
            )
        raise CookieFileError(
            f"凭证文件路径被非本程序文件占用：{target}。"
            "已保留原文件并停止下载，请手动确认后重试。"
        )

    if stat.S_ISLNK(st.st_mode):
        raise CookieFileError(
            f"凭证文件路径被软链占用：{target}。"
            "已保留原文件并停止下载，请手动确认后重试。"
        )

    raise CookieFileError(f"凭证文件路径被目录或其他类型占用，未做改动：{target}")


def inject_cookie(
    clone_root: Path, cookie: str, state_dir: Path
) -> tuple[InjectHandle, list[str]]:
    """把 Cookie 注入 clone_root/pixiv_cookie.txt，返回归属句柄与提示。

    顺序：prepare_slot 保证槽位空 → O_EXCL|O_NOFOLLOW|O_CLOEXEC 0600 直接创建
    目标 → fstat 取 dev/ino → 先原子写清理记录（状态文件）→ 写 Cookie 字节并
    fsync → close。记录先于正文落盘：记录后崩溃可按 inode 清理；记录前崩溃
    留下的空文件无法证明归属，不自动删。任一步失败：删除 inode 匹配的目标与
    状态文件后抛 CookieFileError。
    """
    clone_root = Path(clone_root)
    state_dir = Path(state_dir)
    notes = prepare_slot(clone_root, state_dir)
    target = clone_root / COOKIE_NAME

    fd = -1
    dev = ino = -1
    data = cookie.encode("utf-8")
    try:
        fd = os.open(
            str(target),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        # 立刻记录 inode：写入 / fsync 失败时也能按归属清理目标，不留残留。
        fst = os.fstat(fd)
        dev, ino = fst.st_dev, fst.st_ino
        # 先写清理记录，再写 Cookie 字节。
        _write_state(state_dir, {
            "v": 1,
            "cookie_file": str(target),
            "dev": dev,
            "ino": ino,
            "size": len(data),
            "created_at": int(time.time()),
        })
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
    except Exception as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        # 只删除 inode 匹配的目标；无法确认归属时一律不碰。
        if dev >= 0 and ino >= 0:
            outcome, warning = _unlink_if_ours(target, dev, ino)
            if outcome == "failed":
                # 删除失败：保留清理记录供启动恢复按 inode 重试，报错给完整路径。
                raise CookieFileError(f"凭证注入失败：{exc}；{warning}") from exc
        _remove_state(state_dir)
        raise CookieFileError(f"凭证注入失败：{exc}") from exc

    return InjectHandle(cookie_file=target, dev=dev, ino=ino), notes


def _unlink_if_ours(path: Path, dev: int, ino: int) -> tuple[str, str | None]:
    """inode 匹配才删除。返回 (结果, 告警)：gone / replaced / failed。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "gone", None
    except OSError as exc:
        return "failed", f"临时凭证文件删除失败，请手动删除：{path}（{exc}）"
    if not stat.S_ISREG(st.st_mode) or st.st_dev != dev or st.st_ino != ino:
        return "replaced", f"凭证文件已被替换为非本程序文件，未删除：{path}"
    try:
        os.unlink(path)
    except OSError as exc:
        return "failed", f"临时凭证文件删除失败，请手动删除：{path}（{exc}）"
    return "gone", None


def release_cookie(handle: InjectHandle, state_dir: Path) -> list[str]:
    """任务结束删除临时凭证文件（成功 / 失败 / 取消 / 异常都调用）。

    只删除 (dev, ino) 匹配的文件；被替换的不碰并告警。unlink 失败时保留
    状态文件（下次启动 / 下次任务前重试）并告警；其余情况删除状态文件。
    """
    outcome, warning = _unlink_if_ours(handle.cookie_file, handle.dev, handle.ino)
    warnings = [warning] if warning else []
    if outcome != "failed":
        _remove_state(state_dir)
    return warnings


def settle_residual(state_dir: Path) -> list[str]:
    """按状态记录清理残留凭证文件（任务前 / 退出登录 / 换引擎 / 退出时调用）。

    有记录则按 (dev, ino) 匹配删除残留凭证文件：成功（gone / replaced）清记录；
    失败保留记录并返回含完整路径的告警，供后续重试。无记录返回空。幂等。
    状态文件损坏不在此处理（由 recover_on_startup 备份告警）。
    """
    state_dir = Path(state_dir)
    state, _corrupt = _load_state(state_dir)
    if state is None:
        return []
    outcome, warning = _unlink_if_ours(
        Path(state["cookie_file"]), state["dev"], state["ino"]
    )
    notes = [warning] if warning else []
    if outcome != "failed":
        _remove_state(state_dir)
    return notes


# ---- CLI 进程登记（不含 Cookie）----


def _process_start_time(pid: int) -> str:
    """进程启动时间（ps lstart，空白归一）；进程不在 / ps 失败 → 空串。"""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return " ".join(proc.stdout.split())


def _process_command(pid: int) -> str:
    """进程命令行（ps command=）；失败 → 空串。"""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def record_cli_proc(state_dir: Path, pid: int, cli_path: str) -> None:
    """Popen 成功后立刻登记 CLI 进程（尽力而为，失败不中止下载）。

    start_new_session=True 使 pgid 恒等于 pid；start_time 供启动恢复强核验
    归属（防 PID 复用），cli_path 辅助核验。登录与匿名都登记。
    """
    payload = {
        "v": 1,
        "pid": int(pid),
        "pgid": int(pid),
        "start_time": _process_start_time(pid),
        "cli_path": os.path.realpath(cli_path),
        "created_at": int(time.time()),
    }
    try:
        _atomic_write_0600(_cli_proc_path(state_dir), payload, ".cli-proc.")
    except OSError:
        pass


def clear_cli_proc(state_dir: Path) -> None:
    """删除 CLI 进程登记（任务结束 / 恢复完成后调用）。"""
    try:
        os.unlink(_cli_proc_path(state_dir))
    except OSError:
        pass


def _load_cli_proc(state_dir: Path) -> tuple[dict | None, bool]:
    """读取 CLI 进程登记，返回 (data, corrupt)。缺失 → (None, False)。"""
    path = _cli_proc_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False
    except (OSError, UnicodeDecodeError):
        return None, True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, True
    if not isinstance(data, dict) or data.get("v") != 1:
        return None, True
    for key in ("pid", "pgid"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None, True
    if not isinstance(data.get("start_time"), str):
        return None, True
    if not isinstance(data.get("cli_path"), str) or not data["cli_path"]:
        return None, True
    return data, False


# ---- 启动恢复与孤儿进程 ----

def recover_on_startup(clone_root: Path | None, state_dir: Path) -> list[str]:
    """单实例锁之后调用：清理上次崩溃残留的凭证文件与孤儿 CLI 进程组。

    - 先处理 cli_proc.json 登记（先杀孤儿再删凭证，避免凭证已删而进程仍在
      运行的窗口）；
    - 状态文件损坏：不删除任何凭证文件，状态文件改名备份并告警；
    - 无状态文件：无残留可清理；
    - 有记录：复用 settle_residual 按 (dev, ino) 删除凭证文件；unlink 失败
      保留状态文件供下次重试；函数可重复执行。
    """
    state_dir = Path(state_dir)
    notes = recover_cli_proc(state_dir)
    # 孤儿 CLI 清理之后，兜底删除上次异常退出残留的计划 /
    # runner 文件（只删本程序命名的普通文件，不跟随软链，与 Cookie 状态无关）。
    notes += cleanup_residual(state_dir)
    state, corrupt = _load_state(state_dir)

    if state is None:
        if corrupt:
            backup = _timestamped_path(_state_path(state_dir), "corrupt")
            hint = str(Path(clone_root) / COOKIE_NAME) if clone_root else str(state_dir)
            try:
                os.rename(_state_path(state_dir), backup)
                notes.append(
                    f"无法确认残留凭证归属，请手动检查 {hint}"
                    f"（状态文件已备份为 {backup.name}）"
                )
            except OSError:
                notes.append(f"无法确认残留凭证归属，请手动检查 {hint}")
        return notes

    notes += settle_residual(state_dir)
    return notes


def recover_cli_proc(state_dir: Path) -> list[str]:
    """按登记恢复残留 CLI 进程：强核验（PID + 启动时间）确认归属才终止。

    corrupt → 改名备份 + 告警（完整路径）；none → 清记录；ours → 终止 + 清；
    foreign → 清 + 告警；unknown → 保留记录 + 告警手动检查。幂等。
    """
    state_dir = Path(state_dir)
    data, corrupt = _load_cli_proc(state_dir)
    if data is None:
        if corrupt:
            path = _cli_proc_path(state_dir)
            backup = _timestamped_path(path, "corrupt")
            try:
                os.rename(path, backup)
                return [f"无法确认残留下载进程归属，请手动检查（进程登记已备份为 {backup}）"]
            except OSError:
                return [f"无法确认残留下载进程归属，请手动检查 {path}"]
        return []
    verdict = probe_cli_proc(
        data["pid"], data["pgid"], data["start_time"], data["cli_path"]
    )
    if verdict == "none":
        clear_cli_proc(state_dir)
        return []
    if verdict == "ours":
        terminate_pgid(data["pgid"])
        clear_cli_proc(state_dir)
        return ["已终止上次异常退出残留的下载进程"]
    if verdict == "foreign":
        clear_cli_proc(state_dir)
        return [f"残留进程组（pgid {data['pgid']}）不属于 PixivDesk，未终止"]
    return [
        f"无法确认残留下载进程（pid {data['pid']}）归属，未终止，"
        f"请手动检查 {_cli_proc_path(state_dir)}"
    ]


def probe_cli_proc(
    pid: int, pgid: int, start_time: str, cli_path: str
) -> Literal["none", "ours", "foreign", "unknown"]:
    """强核验残留进程归属：PID + 启动时间必须一致，CLI 路径辅助。

    组已消失 → none；无权限 → foreign；组活但登记启动时间为空 / 组长已死
    或 ps 失败 / 启动时间不等（PID 复用）/ 命令行不含 CLI → unknown（不杀）。
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return "none"
    except PermissionError:
        return "foreign"
    except OSError:
        return "unknown"
    if not start_time:
        return "unknown"
    current = _process_start_time(pid)
    if not current or current != start_time:
        return "unknown"
    if os.path.realpath(cli_path) in _process_command(pid):
        return "ours"
    return "unknown"


def _pg_alive(pgid: int) -> bool:
    """进程组是否仍存在（信号 0 探测）。"""
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def terminate_pgid(pgid: int) -> None:
    """SIGTERM → SIGKILL 终止整个进程组，并确认其消失。

    主进程可能已自行退出但同组孙进程仍存活，因此以进程组是否消失为准，
    不能因主进程退出就提前返回。
    """
    if pgid <= 0:
        return

    def _signal(sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    _signal(signal.SIGTERM)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and _pg_alive(pgid):
        time.sleep(0.05)
    _signal(signal.SIGKILL)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and _pg_alive(pgid):
        time.sleep(0.05)
