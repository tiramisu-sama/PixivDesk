"""macOS 系统代理补缺测试。

不读真实系统代理、不联网：系统来源由 read_system 注入，代理端点是本机录制
服务器（收到请求即记录首行并返回 403），目标主机用 .invalid 保证直连时只会
DNS 失败。补值后环境代理表非空，CPython 在 macOS 上与其他平台一样只按环境
变量选代理、按 no_proxy 判绕过，所以这里的 Requests 行为与 macOS 一致。
"""

import os
import socket
import sys
import textwrap
import threading
import urllib.request
from unittest import mock

import pytest
from requests.utils import get_environ_proxies, select_proxy

from pixivdesk.core import proxy
from pixivdesk.core.adapter import DownloaderAdapter
from pixivdesk.core.auth import AuthService
from pixivdesk.core.models import WorkRef, WorkType
from pixivdesk.core.proxy import fill_macos_system_proxies

PIXIV = "https://www.pixiv.net/ajax/novel/80000003"
DEFAULT_SETTINGS = {"exclude_simple": False, "exceptions": ["*.local", "169.254/16"]}


class _RecordingProxy:
    """记录收到的请求首行（如 ``CONNECT host:443``），回 403 后断开。"""

    def __init__(self):
        self.lines: list[str] = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self._sock.settimeout(0.2)
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                data = b""
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                except OSError:
                    pass
                if data:
                    self.lines.append(data.split(b"\r\n", 1)[0].decode())
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

    def close(self):
        self._stop.set()
        self._thread.join()
        self._sock.close()


@pytest.fixture
def servers():
    made = {name: _RecordingProxy() for name in ("sys_http", "sys_https", "user")}
    yield made
    for server in made.values():
        server.close()


@pytest.fixture
def clean_env():
    """去掉所有 *_proxy 变量（任意大小写），模拟「全部清空」的起点。"""
    base = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    base.pop("REQUEST_METHOD", None)
    with mock.patch.dict(os.environ, base, clear=True):
        yield


def _proxy_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.lower().endswith("_proxy")}


def _fill(env=None, *, system=None, settings=None, platform="darwin"):
    os.environ.update(env or {})
    system = (
        {"http": "http://sys-http:1", "https": "http://sys-https:2"}
        if system is None
        else system
    )
    settings = DEFAULT_SETTINGS if settings is None else settings
    return fill_macos_system_proxies(
        platform=platform, read_system=lambda: (dict(system), settings)
    )


def _selected(url: str) -> str | None:
    return select_proxy(url, get_environ_proxies(url))


# ---- 补值规则（选择层） ----


def test_all_empty_keeps_native_fallback(clean_env):
    assert _fill() == []
    assert _proxy_env() == {}


def test_non_macos_untouched(clean_env):
    assert _fill({"NO_PROXY": "localhost"}, platform="linux") == []
    assert _proxy_env() == {"NO_PROXY": "localhost"}


def test_no_proxy_localhost_fills_both_schemes_and_merges_bypass(clean_env):
    written = _fill({"NO_PROXY": "localhost"})
    assert sorted(written) == ["http_proxy", "https_proxy", "no_proxy"]
    assert os.environ["https_proxy"] == "http://sys-https:2"
    assert os.environ["http_proxy"] == "http://sys-http:1"
    assert os.environ["no_proxy"] == "localhost,.local,169.254.0.0/16"
    assert _selected(PIXIV) == "http://sys-https:2"
    assert _selected("http://www.pixiv.net/") == "http://sys-http:1"
    assert _selected("https://localhost/") is None  # 用户绕过
    assert _selected("https://printer.local/") is None  # 系统绕过
    assert _selected("https://169.254.3.4/") is None  # 系统绕过（网段）


def test_only_http_proxy_fills_https_keeps_user_http(clean_env):
    written = _fill({"HTTP_PROXY": "http://user:9"})
    assert sorted(written) == ["https_proxy", "no_proxy"]
    assert "http_proxy" not in os.environ
    assert _selected(PIXIV) == "http://sys-https:2"
    assert _selected("http://www.pixiv.net/") == "http://user:9"


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy"])
def test_explicit_https_proxy_kept(clean_env, name):
    _fill({name: "http://user:9"})
    assert os.environ[name] == "http://user:9"
    assert _selected(PIXIV) == "http://user:9"
    assert _selected("http://www.pixiv.net/") == "http://sys-http:1"


def test_lowercase_priority_preserved(clean_env):
    _fill({"HTTPS_PROXY": "http://upper:1", "https_proxy": "http://lower:2"})
    assert os.environ["HTTPS_PROXY"] == "http://upper:1"
    assert _selected(PIXIV) == "http://lower:2"


def test_cancelled_case_pair_alone_keeps_native_fallback(clean_env):
    # 大小写互相抵消后环境表为空：macOS 原生会回退到系统代理，这里不插手。
    env = {"HTTPS_PROXY": "http://upper:1", "https_proxy": ""}
    assert _fill(env) == []
    assert _proxy_env() == env


def test_explicit_empty_lowercase_https_not_filled(clean_env):
    # 环境表非空时，小写空值视为用户显式取消 https，不补；http 照常补。
    written = _fill(
        {"HTTPS_PROXY": "http://upper:1", "https_proxy": "", "NO_PROXY": "localhost"}
    )
    assert "https_proxy" not in written and "http_proxy" in written
    assert os.environ["https_proxy"] == ""
    assert _selected(PIXIV) is None


@pytest.mark.parametrize("name", ["ALL_PROXY", "all_proxy"])
def test_all_proxy_not_overridden(clean_env, name):
    assert _fill({name: "http://user:9", "NO_PROXY": "localhost"}) == []
    assert _selected(PIXIV) == "http://user:9"
    assert _selected("http://www.pixiv.net/") == "http://user:9"


@pytest.mark.parametrize(
    "env",
    [
        {"NO_PROXY": "*"},
        {"no_proxy": "*"},
        {"NO_PROXY": "*", "HTTP_PROXY": "http://user:9"},
        # Requests 读 no_proxy or NO_PROXY，小写空值时取大写的 *。
        {"NO_PROXY": "*", "no_proxy": "", "HTTP_PROXY": "http://user:9"},
    ],
)
def test_no_proxy_star_keeps_direct(clean_env, env):
    assert _fill(env) == []
    assert _proxy_env() == env
    assert _selected(PIXIV) is None


def test_star_inside_list_is_not_global_bypass(clean_env):
    # 只有恰为 * 才全局绕过；"localhost,*" 照常补值，条目原样保留。
    _fill({"NO_PROXY": "localhost,*"})
    assert os.environ["no_proxy"] == "localhost,*,.local,169.254.0.0/16"
    assert _selected(PIXIV) == "http://sys-https:2"
    assert _selected("https://localhost/") is None


def test_requests_uppercase_no_proxy_kept_when_lowercase_empty(clean_env):
    # 小写空值让 urllib 撤掉大写项，但 Requests 初次匹配仍读大写；补值写入
    # 非空小写后，原来 Requests 绕过的主机必须继续绕过。
    env = {"NO_PROXY": "target.example", "no_proxy": "", "HTTP_PROXY": "http://user:9"}
    os.environ.update(env)
    assert _selected("https://target.example/") is None  # 补值前已绕过
    _fill()
    assert os.environ["no_proxy"] == "target.example,.local,169.254.0.0/16"
    assert _selected("https://target.example/") is None
    assert _selected(PIXIV) == "http://sys-https:2"


def test_user_no_proxy_kept_when_merging(clean_env):
    _fill({"NO_PROXY": "localhost", "no_proxy": " .example.com ,pixiv.net"})
    # 小写优先：生效值是小写那份，合并后用户条目仍在首位。
    assert os.environ["no_proxy"] == ".example.com,pixiv.net,.local,169.254.0.0/16"
    assert os.environ["NO_PROXY"] == "localhost"
    assert _selected(PIXIV) is None  # 用户把 pixiv.net 列为绕过


@pytest.mark.parametrize("system", [{}, {"ftp": "http://sys-ftp:3"}])
def test_no_system_proxy_untouched(clean_env, system):
    assert _fill({"NO_PROXY": "localhost"}, system=system) == []
    assert _proxy_env() == {"NO_PROXY": "localhost"}
    assert _selected(PIXIV) is None


def test_system_reader_failure_untouched(clean_env):
    def _boom():
        raise ImportError("_scproxy")

    os.environ["NO_PROXY"] = "localhost"
    assert fill_macos_system_proxies(platform="darwin", read_system=_boom) == []
    assert _proxy_env() == {"NO_PROXY": "localhost"}


def test_system_without_exceptions_leaves_no_proxy_alone(clean_env):
    _fill({"HTTP_PROXY": "http://user:9"}, settings={"exclude_simple": False})
    assert "no_proxy" not in os.environ and "NO_PROXY" not in os.environ


@pytest.mark.parametrize(
    "settings",
    [
        {"exclude_simple": True, "exceptions": []},
        {"exclude_simple": False, "exceptions": ["*pixiv*"]},
        {"exclude_simple": False, "exceptions": ["*"]},
        {"exclude_simple": False, "exceptions": ["www.pix?v.net"]},
        {"exclude_simple": False, "exceptions": ["0/0"]},
        # 数字开头的规则对非 IPv4 主机名同样按 fnmatch 匹配（如 nip.io 域名）。
        {"exclude_simple": False, "exceptions": ["192.168.*"]},
    ],
)
def test_untranslatable_system_bypass_untouched(clean_env, settings):
    # 无法保证「系统原本绕过的仍绕过」时不补，维持现状。
    assert _fill({"NO_PROXY": "localhost"}, settings=settings) == []
    assert _proxy_env() == {"NO_PROXY": "localhost"}


def test_translated_bypass_covers_native_rules(clean_env):
    # 对系统判定为绕过的每个主机，补值后的 Requests 也必须判为绕过。
    exceptions = [
        "*.local", "169.254/16", "10", "10.1", "172.16.0.0/12",
        "127.0.0.1", "localhost", "Corp.Example.com", "1password.com",
        "fe80::1", "bad mask/99", "10.0.0.0/40", "a b",
    ]
    settings = {"exclude_simple": False, "exceptions": exceptions}
    _fill({"NO_PROXY": "x.invalid"}, settings=settings)
    hosts = [
        "printer.local", "a.b.local", "169.254.0.1", "169.254.255.255",
        "169.255.0.1", "10.1.2.3", "11.0.0.1", "10", "10.1",
        "172.20.1.1", "172.32.0.1", "127.0.0.1", "localhost", "corp.example.com",
        "1password.com", "1.2.3.4", "www.pixiv.net", "local", "notlocal",
    ]
    native = [h for h in hosts if urllib.request._proxy_bypass_macosx_sysconf(h, settings)]
    # 固定系统判定结果，防止它失效导致下面的断言空跑。
    assert native == [
        "printer.local", "a.b.local", "169.254.0.1", "169.254.255.255",
        "10.1.2.3", "10", "10.1", "172.20.1.1", "127.0.0.1", "localhost",
        "1password.com", "1.2.3.4",
    ]
    for host in native:
        assert _selected(f"https://{host}/") is None, host
    assert _selected(PIXIV) == "http://sys-https:2"
    assert _selected("https://[fe80::1]/") is None


# ---- 真实请求：主进程 AuthService 与外部 CLI 子进程 ----

_CHILD = textwrap.dedent(
    """
    import requests
    try:
        requests.get("https://child.pixiv.invalid/", timeout=5)
    except requests.RequestException:
        pass
    """
)


def _main_request(host: str) -> None:
    assert AuthService()._get(f"https://{host}/", "", timeout=5) is None


def _child_request(tmp_path) -> None:
    cli = tmp_path / "engine" / "cli.py"
    cli.parent.mkdir(exist_ok=True)
    cli.write_text(_CHILD, encoding="utf-8")
    adapter = DownloaderAdapter(sys.executable, str(cli), state_dir=tmp_path / "state")
    with mock.patch("pixivdesk.core.adapter.time.sleep", lambda _s: None):
        adapter.run(WorkRef(WorkType.NOVEL, "1"), "", cancel_event=threading.Event())


@pytest.mark.parametrize(
    ("env", "expect"),
    [
        ({"NO_PROXY": "localhost"}, "sys_https"),
        ({"HTTP_PROXY": "{sys_http}"}, "sys_https"),
        ({"HTTPS_PROXY": "{user}"}, "user"),
        ({"ALL_PROXY": "{user}", "NO_PROXY": "localhost"}, "user"),
        ({"NO_PROXY": "*", "HTTP_PROXY": "{sys_http}"}, None),
    ],
)
def test_main_and_child_requests_follow_filled_env(clean_env, servers, tmp_path, env, expect):
    urls = {name: server.url for name, server in servers.items()}
    env = {k: v.format(**urls) for k, v in env.items()}
    _fill(env, system={"http": urls["sys_http"], "https": urls["sys_https"]})

    _main_request("main.pixiv.invalid")
    _child_request(tmp_path)

    seen = {name: server.lines for name, server in servers.items()}
    if expect is None:
        assert seen == {"sys_http": [], "sys_https": [], "user": []}
    else:
        assert seen.pop(expect) == [
            "CONNECT main.pixiv.invalid:443 HTTP/1.1",
            "CONNECT child.pixiv.invalid:443 HTTP/1.1",
        ]
        assert all(lines == [] for lines in seen.values())


def test_system_bypass_stays_direct_in_main_and_child(clean_env, servers, tmp_path):
    settings = {"exclude_simple": False, "exceptions": ["*.invalid"]}
    _fill(
        {"NO_PROXY": "localhost"},
        system={"https": servers["sys_https"].url},
        settings=settings,
    )
    assert os.environ["no_proxy"] == "localhost,.invalid"
    _main_request("main.pixiv.invalid")
    _child_request(tmp_path)
    assert servers["sys_https"].lines == []


def test_gui_main_fills_before_anything_else(monkeypatch):
    from pixivdesk.gui import app

    calls = []

    class _Stop(Exception):
        pass

    def _qapp(*_a, **_k):
        calls.append("qapp")
        raise _Stop

    monkeypatch.setattr(app, "fill_macos_system_proxies", lambda: calls.append("fill"))
    monkeypatch.setattr(app, "QApplication", _qapp)
    with pytest.raises(_Stop):
        app.main()
    assert calls == ["fill", "qapp"]


def test_default_reader_is_scproxy_not_environment():
    # 系统来源必须独立于环境变量（getproxies() 在环境表非空时不读系统）。
    fake = mock.Mock()
    fake._get_proxies.return_value = {"https": "http://sys:1"}
    fake._get_proxy_settings.return_value = {"exclude_simple": False}
    with mock.patch.dict(sys.modules, {"_scproxy": fake}):
        assert proxy._read_macos_system() == (
            {"https": "http://sys:1"},
            {"exclude_simple": False},
        )
