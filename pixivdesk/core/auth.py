"""登录态（Cookie）与作品元数据。

- Cookie 唯一存储于 macOS Keychain（txt 来源已移除）；
- 第三方 CLI 需要 Cookie 文件时，由 Adapter 调用 cookie_file 模块的
  临时凭证文件工具（0600 权限、防软链、任务后清理）；
- 登录态探测区分 401（失效）/ 403·error（受限）/ 503（维护·风控）/ 网络错误；
- 单篇小说作者信息直连 Pixiv 接口获取（第三方单篇产物不含作者）。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import functools
import threading
from dataclasses import dataclass
from enum import Enum
from http.cookiejar import DefaultCookiePolicy
from typing import Callable

import requests

from .models import LoginStatus, WorkMeta, WorkRef, WorkType


@dataclass(frozen=True)
class CatalogEntry:
    """系列目录中的一条章节记录。

    - novel_id：该章对应的作品 ID（双射检验与刷新判定的依据）；
    - title：Pixiv 返回的原始章节标题（未清洗，用于保留原标题）；
    - update_token：该章最后更新时间（reuploadTimestamp 归一化为字符串），
      无法取得可靠值时为 None（保留现有续传行为，不强制刷新）。
    """

    novel_id: str
    title: str = ""
    update_token: str | None = None


def _parse_update_token(value: object) -> str | None:
    """把 reuploadTimestamp 归一化为字符串令牌；无效值返回 None。

    仅接受正整数 epoch（int 或纯数字字符串）；0 / 负数 / 布尔 / 其他类型
    都视为不可靠。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            num = int(text)
            return str(num) if num > 0 else None
    return None


_KEYCHAIN_SERVICE = "PixivDesk"
_KEYCHAIN_ACCOUNT = "pixiv-cookie"

# Keychain 错误码（Security framework OSStatus）。
_ERR_SUCCESS = 0
_ERR_ITEM_NOT_FOUND = -25300  # errSecItemNotFound
_ERR_DUPLICATE_ITEM = -25299  # errSecDuplicateItem（条目已存在，Add 不覆盖）


@functools.cache
def _security_lib():
    """惰性加载 Security framework 并声明函数签名（句柄与签名只初始化一次）。"""
    lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library("Security"))

    lib.SecKeychainAddGenericPassword.restype = ctypes.c_int32
    lib.SecKeychainAddGenericPassword.argtypes = [
        ctypes.c_void_p,  # SecKeychainRef（NULL = 默认钥匙串）
        ctypes.c_uint32,  # serviceNameLength
        ctypes.c_char_p,  # serviceName
        ctypes.c_uint32,  # accountNameLength
        ctypes.c_char_p,  # accountName
        ctypes.c_uint32,  # passwordLength
        ctypes.c_void_p,  # passwordData
        ctypes.POINTER(ctypes.c_void_p),  # itemRef（输出）
    ]

    lib.SecKeychainFindGenericPassword.restype = ctypes.c_int32
    lib.SecKeychainFindGenericPassword.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_uint32),  # passwordLength（输出）
        ctypes.POINTER(ctypes.c_void_p),  # passwordData（输出）
        ctypes.POINTER(ctypes.c_void_p),  # itemRef（输出）
    ]

    lib.SecKeychainItemDelete.restype = ctypes.c_int32
    lib.SecKeychainItemDelete.argtypes = [ctypes.c_void_p]

    lib.SecKeychainItemModifyAttributesAndData.restype = ctypes.c_int32
    lib.SecKeychainItemModifyAttributesAndData.argtypes = [
        ctypes.c_void_p,  # itemRef
        ctypes.c_void_p,  # attrList（NULL = 不改属性）
        ctypes.c_uint32,  # data 长度
        ctypes.c_void_p,  # data
    ]

    lib.SecKeychainItemFreeContent.restype = ctypes.c_int32
    lib.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    return lib


@functools.cache
def _cf_lib():
    """惰性加载 CoreFoundation 并声明 CFRelease（只缓存库句柄与函数签名）。"""
    lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
    lib.CFRelease.restype = None
    lib.CFRelease.argtypes = [ctypes.c_void_p]
    return lib


def _keychain_add(service: str, account: str, password: str) -> int:
    """写入通用密码项，返回 OSStatus。密码经内存指针传入，不进命令行。"""
    lib = _security_lib()
    service_b = service.encode("utf-8")
    account_b = account.encode("utf-8")
    password_b = password.encode("utf-8")
    password_buf = ctypes.create_string_buffer(password_b)
    return lib.SecKeychainAddGenericPassword(
        None,
        len(service_b),
        service_b,
        len(account_b),
        account_b,
        len(password_b),
        password_buf,
        None,  # itemRef 输出：本函数不需要，传 NULL 避免 CF 对象泄漏
    )


def _keychain_find(service: str, account: str) -> tuple[int, str]:
    """读取通用密码项，返回 (OSStatus, password)。"""
    lib = _security_lib()
    service_b = service.encode("utf-8")
    account_b = account.encode("utf-8")
    pw_len = ctypes.c_uint32()
    pw_data = ctypes.c_void_p()
    status = lib.SecKeychainFindGenericPassword(
        None,
        len(service_b),
        service_b,
        len(account_b),
        account_b,
        ctypes.byref(pw_len),
        ctypes.byref(pw_data),
        None,  # itemRef 输出：本函数不需要，传 NULL 避免 CF 对象泄漏
    )
    if status != _ERR_SUCCESS:
        return status, ""
    try:
        if pw_data.value and pw_len.value:
            return status, ctypes.string_at(pw_data, pw_len.value).decode("utf-8")
        return status, ""
    finally:
        lib.SecKeychainItemFreeContent(None, pw_data)


def _keychain_exists(service: str, account: str) -> int:
    """只查询条目是否存在，返回 OSStatus。

    三个输出参数（口令长度 / 口令数据 / itemRef）全部传 NULL，不取数据、
    不解密，因此不会触发钥匙串的数据访问授权弹窗。
    """
    lib = _security_lib()
    service_b = service.encode("utf-8")
    account_b = account.encode("utf-8")
    return lib.SecKeychainFindGenericPassword(
        None,
        len(service_b),
        service_b,
        len(account_b),
        account_b,
        None,
        None,
        None,
    )


def _keychain_update(service: str, account: str, password: str) -> int:
    """原地更新已有通用密码项的数据，返回 OSStatus。

    与「先删旧条目再重写」不同，本函数通过 SecKeychainItemModifyAttributesAndData
    直接改写已有条目的密码数据，是一次原子操作：失败时旧值原样保留，不会出现
    「删旧成功、写新失败」导致凭证丢失的窗口。仅在条目已存在时调用（Add 返回
    errSecDuplicateItem 后）。
    """
    lib = _security_lib()
    service_b = service.encode("utf-8")
    account_b = account.encode("utf-8")
    item_ref = ctypes.c_void_p()
    # 只取条目引用，不取口令数据：避免一次多余的解密（及其授权弹窗）。
    status = lib.SecKeychainFindGenericPassword(
        None,
        len(service_b),
        service_b,
        len(account_b),
        account_b,
        None,
        None,
        ctypes.byref(item_ref),
    )
    if status != _ERR_SUCCESS:
        return status
    try:
        password_b = password.encode("utf-8")
        password_buf = ctypes.create_string_buffer(password_b)
        return lib.SecKeychainItemModifyAttributesAndData(
            item_ref, None, len(password_b), password_buf
        )
    finally:
        if item_ref.value:
            _cf_lib().CFRelease(item_ref)


def _keychain_delete(service: str, account: str) -> int:
    """删除通用密码项，返回 OSStatus。"""
    lib = _security_lib()
    service_b = service.encode("utf-8")
    account_b = account.encode("utf-8")
    item_ref = ctypes.c_void_p()
    # 只取条目引用，不取口令数据（同 _keychain_update）。
    status = lib.SecKeychainFindGenericPassword(
        None,
        len(service_b),
        service_b,
        len(account_b),
        account_b,
        None,
        None,
        ctypes.byref(item_ref),
    )
    if status != _ERR_SUCCESS:
        return status
    try:
        return lib.SecKeychainItemDelete(item_ref)
    finally:
        if item_ref.value:
            _cf_lib().CFRelease(item_ref)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://www.pixiv.net/",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


# Cookie 白名单：P0 实测只带 PHPSESSID 即可访问公开单篇与系列目录；
# 如需扩充必须按具体字段名补充，禁止整域 Cookie 全带。
COOKIE_ALLOWLIST: tuple[str, ...] = ("PHPSESSID",)


def filter_cookie(raw: str) -> str:
    """只保留白名单字段，按白名单顺序拼成 'name=value; ...'。

    按 ';' 拆成 name=value；同名字段出现多次取第一个。白名单字段缺失、
    值为空、或值里含 CR/LF/';'/空白 → 返回 ""。不记录日志。
    """
    values: dict[str, str] = {}
    for part in (raw or "").split(";"):
        name, sep, value = part.partition("=")
        if not sep:
            continue
        name = name.strip()
        if name in COOKIE_ALLOWLIST and name not in values:
            values[name] = value.strip()
    parts: list[str] = []
    for name in COOKIE_ALLOWLIST:
        value = values.get(name, "")
        if not value or any(c in value for c in "\r\n;") or any(c.isspace() for c in value):
            return ""
        parts.append(f"{name}={value}")
    return "; ".join(parts)


class CookieReadStatus(str, Enum):
    """钥匙串凭证读取的四态结果。"""

    NOT_FOUND = "not_found"  # errSecItemNotFound：无凭证 → 匿名
    OK = "ok"  # 读到有效凭证（已按白名单过滤）
    INVALID_FORMAT = "invalid_format"  # 条目在但过滤后为空 → 提示重新登录
    READ_ERROR = "read_error"  # 其他 OSStatus / 解码失败 → 保留凭证与登录态、停止任务


@dataclass(frozen=True)
class CookieReadResult:
    """get_cookie 的结构化返回。

    cookie 仅在 OK 时为白名单过滤后的串，其余状态一律为空（绝不外泄原始凭证）；
    osstatus 为 Security framework 原始返回码，仅供技术日志，不作分级文案判据。
    """

    status: CookieReadStatus
    cookie: str = ""
    osstatus: int = 0


# P0-1 实测选定：登录态判据为「2xx 且响应头 x-userid 为有效数字」。
# 作品接口 body.userId 是作者 ID（匿名也返回），不可用于 whoami。
_WHOAMI_URL = "https://www.pixiv.net/ajax/user/extra"


class CookieReplaceLostError(RuntimeError):
    """登录时旧凭证已删除、但新凭证两次写入均失败。

    此时钥匙串中已无有效条目，用户处于未登录状态；调用方必须提示重新登录，
    并清空 config 中的用户名 / ID，不能沿用「原有登录状态未改变」的文案。
    """


def _novel_url(novel_id: str) -> str:
    return f"https://www.pixiv.net/ajax/novel/{novel_id}"


class _RejectAllCookies(DefaultCookiePolicy):
    """拒绝 Session 保存 / 回放响应 Cookie（重定向链内仍由 requests 处理）。"""

    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


def new_session() -> requests.Session:
    """新建不跨独立请求保存 / 回放响应 Cookie 的 Session。

    requests.Session 默认会把响应里的 Set-Cookie 存入 jar，并在后续独立
    请求中回放：匿名时总览响应会带出 PHPSESSID / __cf_bm 等，目录请求就
    不再是纯匿名请求（只允许显式传入的 Cookie）。这里
    禁掉 jar 存取，独立请求之间不携带响应 Cookie；同一次重定向链内仍按
    requests 默认行为携带服务端设置的 Cookie（与每请求 `requests.get`
    一致）。
    """
    session = requests.Session()
    session.cookies.set_policy(_RejectAllCookies())
    return session


def _series_url(series_id: str) -> str:
    return f"https://www.pixiv.net/ajax/novel/series/{series_id}?lang=zh"


class AuthService:
    """Cookie 存取与登录态 / 元数据探测。"""

    def __init__(self) -> None:
        # 会话级缓存：只存白名单过滤后的 OK / INVALID_FORMAT 结果，
        # 不落盘；READ_ERROR / NOT_FOUND 不缓存。锁防止并发读写缓存。
        self._lock = threading.Lock()
        self._cached: CookieReadResult | None = None

    # ---- Keychain 存取（ctypes 直调 Security framework）----

    def set_cookie(self, cookie: str) -> None:
        cookie = (cookie or "").strip()
        if not cookie:
            self.clear_cookie()
            return
        # 直接调用 Security framework（ctypes），密码经内存指针传入，
        # 不经过 `security` CLI，既不出现在进程参数里，也避免 CLI 的
        # stdin 交互确认在无终端环境下读空密码的问题。
        with self._lock:
            self._cached = None
            status = _keychain_add(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, cookie)
            if status == _ERR_DUPLICATE_ITEM:
                # 条目已存在时改为「删除旧条目 → 由当前 App
                # 新建」，让新条目归属当前打包的 App，之后同一次打包内读写
                # 不再触发钥匙串授权弹窗。删除失败（用户拒绝授权等）时退回
                # 原子 Modify，旧值保持不变。
                del_status = _keychain_delete(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)
                # 删除成功，或并发下条目已被别处删掉，都直接继续新建。
                if del_status in (_ERR_SUCCESS, _ERR_ITEM_NOT_FOUND):
                    status = _keychain_add(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, cookie)
                    if status != _ERR_SUCCESS:
                        status = _keychain_add(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, cookie)
                        if status != _ERR_SUCCESS:
                            # 旧值已删、新值两次均未写入：凭证已丢失。
                            raise CookieReplaceLostError(status)
                else:
                    status = _keychain_update(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, cookie)
            if status != _ERR_SUCCESS:
                self._cached = None
                raise RuntimeError(f"写入钥匙串失败（{status}）")
            # 写入成功：缓存过滤后的结果，后续读取无需解密钥匙串。
            filtered = filter_cookie(cookie)
            if filtered:
                self._cached = CookieReadResult(CookieReadStatus.OK, cookie=filtered)
            else:
                self._cached = CookieReadResult(CookieReadStatus.INVALID_FORMAT)

    def _read_from_keychain(self) -> CookieReadResult:
        """实际读取钥匙串并做四态分类（调用方需持有 self._lock）。"""
        try:
            status, raw = _keychain_find(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)
        except UnicodeDecodeError:
            # 条目数据无法按 UTF-8 解码：读取失败，保留凭证与登录态。
            return CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=_ERR_SUCCESS)
        if status == _ERR_ITEM_NOT_FOUND:
            return CookieReadResult(CookieReadStatus.NOT_FOUND, osstatus=status)
        if status != _ERR_SUCCESS:
            return CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=status)
        filtered = filter_cookie(raw.strip())
        if not filtered:
            return CookieReadResult(CookieReadStatus.INVALID_FORMAT, osstatus=status)
        return CookieReadResult(CookieReadStatus.OK, cookie=filtered, osstatus=status)

    def get_cookie(self) -> CookieReadResult:
        """读取钥匙串凭证，返回四态结果。

        NOT_FOUND → 匿名；OK → 白名单过滤后的 Cookie；INVALID_FORMAT → 条目在
        但过滤后为空（提示重新登录）；READ_ERROR → 其他 OSStatus / 解码失败
        （保留凭证与登录状态，调用方须停止任务，绝不转匿名、绝不退登录）。
        不记录日志，原始 Cookie 不进异常。

        命中会话级缓存时只做不解密的存在性检查，避免每次
        下载都重复解密钥匙串（及其授权弹窗）；条目被删除或检查异常时作废缓存。
        """
        with self._lock:
            if self._cached is not None:
                status = _keychain_exists(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)
                if status == _ERR_SUCCESS:
                    return self._cached
                self._cached = None
                if status == _ERR_ITEM_NOT_FOUND:
                    return CookieReadResult(CookieReadStatus.NOT_FOUND, osstatus=status)
                return CookieReadResult(CookieReadStatus.READ_ERROR, osstatus=status)
            result = self._read_from_keychain()
            if result.status in (CookieReadStatus.OK, CookieReadStatus.INVALID_FORMAT):
                self._cached = result
            return result

    def clear_cookie(self) -> None:
        with self._lock:
            # 先作废缓存：即使删除失败，下次读取也必须重新落到真实钥匙串，
            # 不能继续返回可能已被外部删除的旧缓存。
            self._cached = None
            status = _keychain_delete(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)
            # errSecItemNotFound：该项本就不存在，视为已清除。
            if status not in (_ERR_SUCCESS, _ERR_ITEM_NOT_FOUND):
                raise RuntimeError(f"清除钥匙串失败（{status}）")

    # ---- 登录态 / 元数据探测 ----

    def _get(
        self,
        url: str,
        cookie: str,
        timeout: int = 20,
        *,
        session: requests.Session | None = None,
    ) -> requests.Response | None:
        headers = dict(_DEFAULT_HEADERS)
        if cookie:
            headers["Cookie"] = cookie
        try:
            # 传入 session 时复用其连接池（同一任务总览 + 目录各页共用一条
            # 保活连接）；否则保持每请求 requests.get 的原行为。headers /
            # timeout / 异常语义两条路径完全一致。
            if session is not None:
                return session.get(url, headers=headers, timeout=timeout)
            return requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException:
            return None

    @staticmethod
    def classify(response: requests.Response | None) -> LoginStatus:
        if response is None:
            return LoginStatus.NETWORK_ERROR
        if response.status_code == 401:
            return LoginStatus.INVALID_COOKIE
        if response.status_code == 503:
            return LoginStatus.MAINTENANCE
        if 200 <= response.status_code < 300:
            return LoginStatus.OK
        # 拿到响应但状态码非预期（404/429/5xx 等）：不是网络错误，诚实呈现原始码。
        return LoginStatus.UNEXPECTED

    def probe(self, cookie: str, work_ref: WorkRef) -> LoginStatus:
        """对目标作品接口做登录态探测。"""
        url = (
            _series_url(work_ref.work_id)
            if work_ref.work_type is WorkType.SERIES
            else _novel_url(work_ref.work_id)
        )
        return self.classify(self._get(url, cookie))

    def whoami(self, cookie: str) -> tuple[LoginStatus, str, str]:
        """校验登录态，返回 (状态, user_id, user_name)。

        cookie 为空直接返回 (INVALID_COOKIE, "", "")，不发请求。
        userId 取自 /ajax/user/extra 的响应头 x-userid；昵称需要额外
        GET /ajax/user/<id>（只在登录 / 粘贴或失败细化时调用，成功下载
        路径不调用本方法）。昵称获取失败不影响登录态判定。
        """
        if not cookie:
            return LoginStatus.INVALID_COOKIE, "", ""
        response = self._get(_WHOAMI_URL, cookie)
        if response is None:
            return LoginStatus.NETWORK_ERROR, "", ""
        code = response.status_code
        # 429 限流与 5xx 服务器/网关错误属临时异常，非凭证失效：归 MAINTENANCE
        # （文案「请稍后重试」），避免误导用户重登。400/401 等仍判 INVALID_COOKIE。
        if code == 429 or 500 <= code < 600:
            return LoginStatus.MAINTENANCE, "", ""
        if not (200 <= code < 300):
            return LoginStatus.INVALID_COOKIE, "", ""
        user_id = (response.headers.get("x-userid") or "").strip()
        if not user_id.isdigit():
            return LoginStatus.INVALID_COOKIE, "", ""
        name = ""
        profile = self._get(f"https://www.pixiv.net/ajax/user/{user_id}", cookie)
        if profile is not None and 200 <= profile.status_code < 300:
            try:
                payload = profile.json() or {}
            except ValueError:
                payload = {}
            if isinstance(payload, dict) and not payload.get("error"):
                body = payload.get("body")
                if isinstance(body, dict):
                    raw_name = body.get("name")
                    if isinstance(raw_name, str):
                        name = raw_name
        return LoginStatus.OK, user_id, name

    def fetch_meta(
        self,
        work_ref: WorkRef,
        cookie: str,
        *,
        session: requests.Session | None = None,
        recorder: list[tuple[str, bytes]] | None = None,
    ) -> tuple[LoginStatus, WorkMeta | None, str]:
        """探测登录态并获取标题 / 作者，第三个返回值为服务端消息。

        401 → INVALID_COOKIE（原始状态，由引擎进一步细化）；
        403 或 200+error:true → RESTRICTED（需要登录或无权访问）。
        服务端消息仅供技术日志，不含 Cookie。系列章节数后续从产物补齐。
        """
        url = (
            _series_url(work_ref.work_id)
            if work_ref.work_type is WorkType.SERIES
            else _novel_url(work_ref.work_id)
        )
        response = self._get(url, cookie, session=session)
        if response is None:
            return LoginStatus.NETWORK_ERROR, None, ""
        if response.status_code == 403:
            try:
                payload = response.json() or {}
            except ValueError:
                payload = {}
            message = payload.get("message") if isinstance(payload, dict) else None
            return LoginStatus.RESTRICTED, None, message if isinstance(message, str) else ""
        status = self.classify(response)
        if status is not LoginStatus.OK:
            if status is LoginStatus.UNEXPECTED:
                # 非预期状态码：把原始 HTTP 码带给上层诚实呈现，不误报网络错误。
                return status, None, f"HTTP {response.status_code}"
            return status, None, ""

        try:
            payload = response.json() or {}
        except ValueError:
            # JSON 解析失败属正文/数据异常，非网络错误。
            return LoginStatus.CONTENT_ERROR, None, ""
        if not isinstance(payload, dict):
            return LoginStatus.CONTENT_ERROR, None, ""
        # Pixiv ajax 用 error:true 表示业务错误（HTTP 仍为 200）：需要登录 / 无权访问。
        if payload.get("error"):
            message = payload.get("message")
            return LoginStatus.RESTRICTED, None, message if isinstance(message, str) else ""
        body = payload.get("body")
        # HTTP 200 但正文/元数据为空（body 缺失/null/非 dict/空 dict）：按正文获取
        # 失败处理，不再回退占位标题当成功。
        if not isinstance(body, dict) or not body:
            return LoginStatus.CONTENT_ERROR, None, ""

        if recorder is not None:
            recorder.append((url, response.content))

        title = (
            body.get("title")
            or body.get("seriesTitle")
            or body.get("name")
            or f"{work_ref.work_type.value}_{work_ref.work_id}"
        )
        author = (
            body.get("userName")
            or body.get("authorName")
            or (body.get("user") or {}).get("name")
            or ""
        )
        chapter_count = 1 if work_ref.work_type is WorkType.NOVEL else 0
        # 单篇正文的最后更新时间就在本请求的 body.uploadDate（编辑正文后会变），
        # 零额外请求即可作为增量刷新判据；系列总览无逐章更新时间，保持空串。
        update_token = ""
        if work_ref.work_type is WorkType.NOVEL:
            upload_date = body.get("uploadDate")
            if isinstance(upload_date, str) and upload_date.strip():
                update_token = upload_date.strip()
        return status, WorkMeta(
            work_type=work_ref.work_type,
            work_id=work_ref.work_id,
            title=str(title),
            author=str(author),
            chapter_count=chapter_count,
            update_token=update_token,
        ), ""

    def fetch_series_catalog(
        self,
        series_id: str,
        cookie: str,
        cancel_event: threading.Event | None = None,
        *,
        session: requests.Session | None = None,
        on_page: Callable[[], None] | None = None,
        recorder: list[tuple[str, bytes]] | None = None,
    ) -> list[CatalogEntry] | None:
        """抓取系列目录的「章节顺序 → (novel_id, 原始标题, 更新令牌)」记录。

        用于核对续传产物：系列某章换成别的作品时，仅凭章节编号无法察觉，
        必须比对每章对应的 novel_id。目录记录逐条校验：缺失 / 空白 / 重复的
        作品 ID（含同页内重复）、无法解析的页 / 条目、整页章节列表缺失或
        为 null 都使整份目录校验失败；仅真实空列表作为分页终点。返回 None
        表示抓取失败、被取消或中断（结果不可信），调用方应中止下载并提示
        用户，而不是删除本地内容。

        在 ID 校验之外顺带提取每条的原始标题与 reuploadTimestamp：
        标题缺失 / 非字符串记为空串（不因此使目录失败）；更新时间无效记为 None
        （保留现有续传行为）。两者都来自本已发起的同一请求，零额外网络开销。

        on_page：每成功校验一页后回调一次（含真实空末页），供分段
        计时统计页数；默认 None 时行为不变。
        """
        entries: list[CatalogEntry] = []
        seen: set[str] = set()
        last_order = 0
        limit = 30
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return None
            url = (
                f"https://www.pixiv.net/ajax/novel/series_content/{series_id}"
                f"?limit={limit}&last_order={last_order}&order_by=asc&lang=zh"
            )
            response = self._get(url, cookie, timeout=25, session=session)
            if response is None or not (200 <= response.status_code < 300):
                return None
            try:
                payload = response.json() or {}
            except ValueError:
                return None
            if not isinstance(payload, dict):
                return None
            # Pixiv ajax 用 error:true 表示业务错误（HTTP 仍为 200），不可当成功。
            if payload.get("error"):
                return None
            body = payload.get("body")
            if not isinstance(body, dict):
                return None
            page = body.get("page")
            contents = body.get("seriesContents")
            if contents is None and isinstance(page, dict):
                contents = page.get("seriesContents")
            # 两个支持位置都没有有效列表（键缺失或 null）不等于空末页：
            # 半截目录不可信，清理前早失败，避免误判缩章动本地章节。
            if contents is None:
                return None
            if not isinstance(contents, list):
                return None
            if not contents:
                if recorder is not None:
                    recorder.append((url, response.content))
                if on_page is not None:
                    on_page()
                break  # 真实空列表：正常分页终点
            # 实测接口不返回 order / lastOrder 游标，last_order 参数实为偏移量，
            # 按本页条数前进即可。逐条校验目录记录：读到有效 ID 立即登记，
            # 全目录（含同页内）统一判重；缺失 / 空白 / 重复 ID 或无法解析的
            # 条目一律返回 None 早失败，避免把异常响应当缩章而误清理本地
            # 已有章节。
            for item in contents:
                if not isinstance(item, dict):
                    return None
                novel_id = item.get("id")
                if not isinstance(novel_id, (str, int)):
                    return None
                sid = str(novel_id).strip()
                if not sid or sid in seen:
                    return None
                seen.add(sid)
                raw_title = item.get("title")
                title = raw_title if isinstance(raw_title, str) else ""
                entries.append(
                    CatalogEntry(
                        novel_id=sid,
                        title=title,
                        update_token=_parse_update_token(item.get("reuploadTimestamp")),
                    )
                )
            if recorder is not None:
                recorder.append((url, response.content))
            if on_page is not None:
                on_page()
            if len(contents) < limit:
                break
            last_order += len(contents)
        return entries or None

    def fetch_series_chapter_ids(
        self,
        series_id: str,
        cookie: str,
        cancel_event: threading.Event | None = None,
    ) -> list[str] | None:
        """抓取系列目录的「章节顺序 → novel_id」映射（fetch_series_catalog 薄包装）。"""
        entries = self.fetch_series_catalog(series_id, cookie, cancel_event=cancel_event)
        if entries is None:
            return None
        return [entry.novel_id for entry in entries]
