"""macOS 系统代理按协议补缺。

Python 的 ``urllib.request.getproxies()`` 在 macOS 上先读环境变量，只有整张
环境代理表为空时才回退到系统代理。GUI 进程若只继承了 ``NO_PROXY`` 或
``HTTP_PROXY``，系统的 HTTPS 代理就不会生效，Requests 与第三方 CLI 访问
Pixiv 的 HTTPS 接口会直连超时。

本模块在 GUI 启动时调用一次：只在环境代理表非空、却缺少 http / https 项时，
从 SystemConfiguration（``_scproxy``，与环境变量无关）读取手动配置的系统
代理补进 ``os.environ``。主进程的 Requests 与随后启动的外部 CLI（继承环境）
因此走同一套代理。规则：

- 环境代理表为空、非 macOS、无可用系统代理：不改动，保留 Python 原生行为；
- 用户显式设置的 ``<scheme>_proxy``（任意大小写，含空值）与 ``ALL_PROXY``
  原样保留，不补该协议（``ALL_PROXY`` 存在时一律不补，避免覆盖其优先级）；
- 用户的绕过规则原样保留（Requests 与 urllib 各自读到的生效值都保留）；
  生效值恰为 ``*``（全局绕过）时不补；
- 系统绕过规则并入 ``no_proxy``：只接受译文对系统判定为绕过的主机同样判为
  绕过的规则（精确名、``*.后缀``、IPv4 网段）。其余规则（勾选「排除简单主机
  名」、其他通配模式如 ``192.168.*``、单独的 ``*``、``/0`` 网段）出现时不补，
  维持现状。

只改本进程环境，不写系统代理设置、launchctl 或任何文件；不记录代理值。
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
import urllib.request
from typing import Callable

_SCHEMES = ("http", "https")
# 与 CPython _proxy_bypass_macosx_sysconf 相同的 IPv4 前缀识别（re.match 前缀匹配）。
_IPV4_PREFIX = re.compile(r"(\d+(?:\.\d+)*)(/\d+)?")
_GLOB_CHARS = frozenset("*?[]")

SystemReader = Callable[[], "tuple[dict[str, str], dict]"]


def _read_macos_system() -> tuple[dict[str, str], dict]:
    """读取系统代理与绕过设置；不经过环境变量。"""
    import _scproxy  # 仅 macOS CPython 提供

    return _scproxy._get_proxies(), _scproxy._get_proxy_settings()


class _Untranslatable(Exception):
    """系统绕过规则无法用 no_proxy 等价或更宽地表达。"""


def _ipv4_network(prefix: str, mask: str | None) -> str | None:
    """按 CPython ip2num 的规则把 ``169.254/16`` 规范成 ``169.254.0.0/16``。

    返回 None 表示该规则对任何 IPv4 主机都不生效（系统同样忽略）。
    """
    parts = [int(p) for p in prefix.split(".")]
    if len(parts) != 4:
        parts = (parts + [0, 0, 0, 0])[:4]
    base = (parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]
    bits = 8 * (prefix.count(".") + 1) if mask is None else int(mask[1:])
    if not 0 <= bits <= 32 or base >> 32:
        return None  # 无效前缀长度被系统忽略；超出 32 位的基址不会匹配任何地址
    if bits == 0:
        raise _Untranslatable  # 匹配全部 IPv4；Requests 的 no_proxy 不接受 /0
    host_bits = 32 - bits
    network = ipaddress.IPv4Network(((base >> host_bits) << host_bits, bits))
    return str(network.network_address) if bits == 32 else str(network)


def _translate_bypass(settings: dict) -> list[str] | None:
    """把系统绕过规则译成 no_proxy 条目。

    译文对每个主机的绕过判定必须覆盖系统原判定（只可更宽，不可更窄）；做不到
    时返回 None，由调用方放弃补值。
    """
    if settings.get("exclude_simple"):
        return None  # no_proxy 无法表达「无点主机名」
    entries: list[str] = []
    try:
        for value in settings.get("exceptions") or ():
            if not value or any(c.isspace() or c == "," for c in value):
                continue  # 合法主机名不含空白或逗号，系统规则同样匹配不到
            m = _IPV4_PREFIX.match(value)
            if m is not None:
                # IPv4 字面量主机按网段比较（Requests 支持 no_proxy 中的 CIDR）。
                network = _ipv4_network(m.group(1), m.group(2))
                if network:
                    entries.append(network)
            # 其余主机按 fnmatch(host, value) 比较（数字开头的规则同样如此）；
            # no_proxy 是后缀匹配，只能表达以下几类。
            if "/" in value and not _GLOB_CHARS.intersection(value):
                continue  # 主机名不含 /，系统规则匹配不到
            if not _GLOB_CHARS.intersection(value):
                entries.append(value)  # 精确名：no_proxy 还会匹配其子域，更宽
            elif value.startswith("*.") and not _GLOB_CHARS.intersection(value[2:]):
                entries.append(value[1:])  # *.local → .local
            else:
                return None
    except _Untranslatable:
        return None
    return list(dict.fromkeys(entries))


def fill_macos_system_proxies(
    *, platform: str = sys.platform, read_system: SystemReader | None = None
) -> list[str]:
    """按协议把缺失的 macOS 系统代理补进 ``os.environ``，返回写入的变量名。"""
    if platform != "darwin":
        return []
    current = urllib.request.getproxies_environment()
    if not current:
        return []  # 原生行为已回退到系统代理（含系统绕过规则）
    if "all" in current:
        return []
    # Requests 先按 no_proxy or NO_PROXY 自行匹配，再交给 urllib（小写空值会
    # 撤掉大写项）；两者读到的值可能不同，补值时都要保留。
    user_no = [
        value
        for value in (
            os.environ.get("no_proxy") or os.environ.get("NO_PROXY"),
            current.get("no"),
        )
        if value
    ]
    if "*" in user_no:
        return []  # 只有恰为 * 才是全局绕过（与 urllib 判定一致）
    present = {name.lower() for name in os.environ}
    missing = [s for s in _SCHEMES if f"{s}_proxy" not in present]
    if not missing:
        return []

    try:
        system_proxies, settings = (read_system or _read_macos_system)()
    except Exception:  # _scproxy 不可用或读取失败：维持现状
        return []
    fills = {f"{s}_proxy": system_proxies[s] for s in missing if system_proxies.get(s)}
    if not fills:
        return []
    bypass = _translate_bypass(settings or {})
    if bypass is None:
        return []

    if bypass:
        merged = [p.strip() for v in user_no for p in v.split(",") if p.strip()]
        fills["no_proxy"] = ",".join(dict.fromkeys(merged + bypass))
    os.environ.update(fills)
    return list(fills)
