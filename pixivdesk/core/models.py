"""核心数据模型：任务、进度、结果与状态枚举。

这些类型只描述数据，不依赖 GUI 与第三方源码，便于单独测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class WorkType(str, Enum):
    """作品类型：单篇（novel）或系列（series）。"""

    NOVEL = "novel"
    SERIES = "series"


class TaskStatus(str, Enum):
    """下载任务生命周期状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


class LoginStatus(str, Enum):
    """登录态探测结果分类。"""

    OK = "ok"  # 可访问（公开作品或 Cookie 有效）
    INVALID_COOKIE = "invalid_cookie"  # 401：Cookie 失效或 R-18 无有效 Cookie
    RESTRICTED = "restricted"  # 403 或 200+error：需要登录或当前账号无权访问
    MAINTENANCE = "maintenance"  # 503：Pixiv 维护 / 风控
    NETWORK_ERROR = "network_error"  # 真·连接失败/超时（response 为 None）
    # 200 但正文/元数据为空或 JSON 解析失败：正文获取失败，非网络错误。
    # 仅 fetch_meta 返回；classify/probe/whoami 不返回此态。
    CONTENT_ERROR = "content_error"
    # 拿到 HTTP 响应但状态码非预期（非 2xx/401/403/503）：诚实呈现原始码，
    # 不误报为网络错误。NETWORK_ERROR 仅用于真·连接失败。
    UNEXPECTED = "unexpected"


class ErrorCategory(str, Enum):
    """下载失败的分类，用于 GUI 呈现针对性提示。"""

    INVALID_COOKIE = "invalid_cookie"
    LOGIN_REQUIRED = "login_required"  # 未登录，作品需要登录才能访问
    NO_ACCESS = "no_access"  # 已登录但当前账号无权访问该作品
    CREDENTIAL = "credential"  # 凭证文件注入失败
    MAINTENANCE = "maintenance"
    NETWORK_ERROR = "network_error"
    CONTENT_ERROR = "content_error"  # 正文获取/解析失败（空正文、JSON 异常、业务 error）
    ARG_ERROR = "arg_error"  # URL 类型不符等参数错误
    PARTIAL = "partial"  # 部分章节下载失败
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class WorkRef:
    """一次下载任务的目标作品标识。"""

    work_type: WorkType
    work_id: str
    url: str | None = None


@dataclass
class WorkMeta:
    """作品元数据（标题 / 作者 / 章节数）。"""

    work_type: WorkType
    work_id: str
    title: str
    author: str = ""
    chapter_count: int = 1
    # 单篇正文的最后更新时间（Pixiv uploadDate 原始字符串）；系列总览的
    # updateDate 是系列级、不可用于逐章刷新，故系列保持空串。
    update_token: str = ""


@dataclass
class DownloadProgress:
    """真实进度：来自磁盘上已落盘的章节文件数与解析出的预期章节总数。"""

    completed: int = 0
    total: int = 0
    stage: str = ""  # 人类可读阶段描述

    def ratio(self) -> float:
        return self.completed / self.total if self.total else 0.0


@dataclass
class DownloadResult:
    """一次下载任务的最终结果。"""

    status: TaskStatus
    work_meta: WorkMeta | None = None
    merged_txt: str | None = None  # 合并后 TXT 的绝对路径
    output_dir: str | None = None  # 最终保存目录
    chapter_count: int = 0  # 实际成功落盘的章节数
    expected_count: int = 0  # 预期章节数
    message: str = ""  # 用户可读消息
    category: ErrorCategory = ErrorCategory.UNKNOWN
    tech_log: str = ""  # 详细技术日志（CLI 输出摘要）
    # 需要弹窗告知用户的凭证告警（仅路径与原因，不含 Cookie）。
    warnings: list[str] = field(default_factory=list)


@dataclass
class DownloadEvent:
    """引擎通过回调向上（GUI）传递的进度事件。"""

    progress: DownloadProgress | None = None
    message: str | None = None  # 用户可读状态行
    tech_log: str | None = None  # 追加到技术日志的片段
