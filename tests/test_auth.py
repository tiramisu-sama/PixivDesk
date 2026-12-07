"""AuthService Cookie 白名单、登录态与元数据测试（不访问 Keychain / 网络）。"""

import ctypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from pixivdesk.core.adapter import AdapterResult, DownloaderAdapter
from pixivdesk.core.auth import (
    AuthService,
    CatalogEntry,
    CookieReadResult,
    CookieReadStatus,
    CookieReplaceLostError,
    _parse_update_token,
    filter_cookie,
    new_session,
)
from pixivdesk.core.engine import DownloadEngine
from pixivdesk.core.models import (
    ErrorCategory,
    LoginStatus,
    TaskStatus,
    WorkMeta,
    WorkRef,
    WorkType,
)


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


def test_classify_ok():
    assert AuthService.classify(_FakeResponse(200)) is LoginStatus.OK


def test_classify_invalid_cookie():
    assert AuthService.classify(_FakeResponse(401)) is LoginStatus.INVALID_COOKIE


def test_classify_maintenance():
    assert AuthService.classify(_FakeResponse(503)) is LoginStatus.MAINTENANCE


def test_classify_network_error():
    assert AuthService.classify(None) is LoginStatus.NETWORK_ERROR


@pytest.mark.parametrize("code", [400, 404, 429, 500, 502, 504])
def test_classify_unexpected_code_not_network_error(code):
    # 拿到响应但状态码非预期：不是网络错误，归 UNEXPECTED。
    assert AuthService.classify(_FakeResponse(code)) is LoginStatus.UNEXPECTED


# ---- Keychain 凭证写入安全（mock Security framework 调用，不真正访问钥匙串）----

from pixivdesk.core import auth as auth_module

# C-6 需要验证库句柄缓存本身，这里在护栏替换模块属性之前保存原始引用。
_REAL_SECURITY_LIB = auth_module._security_lib


def _forbidden_keychain(*_args, **_kwargs):
    raise AssertionError("单测不得访问真实钥匙串")


@pytest.fixture(autouse=True)
def _forbid_real_keychain(monkeypatch):
    """默认把库加载器换成守卫：任何漏 mock 的单测都会立刻失败，而不是穿透到
    真实钥匙串（在干净机器 / Linux 上表现为假绿或环境相关失败）。"""
    monkeypatch.setattr(auth_module, "_security_lib", _forbidden_keychain)
    monkeypatch.setattr(auth_module, "_cf_lib", _forbidden_keychain)


def test_set_cookie_uses_keychain_not_cli():
    # Cookie 经 ctypes 内存指针传入，绝不经过 subprocess / 命令行参数。
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_add", return_value=0) as add, \
         mock.patch("pixivdesk.core.auth.subprocess", create=True) as sp:
        auth.set_cookie("PHPSESSID=secret_value")

        service, account, password = add.call_args.args
        assert service == auth_module._KEYCHAIN_SERVICE
        assert account == auth_module._KEYCHAIN_ACCOUNT
        assert password == "PHPSESSID=secret_value"
        sp.run.assert_not_called()


def test_set_cookie_raises_on_keychain_failure():
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_add", return_value=-25293):
        with pytest.raises(RuntimeError):
            auth.set_cookie("PHPSESSID=secret_value")


def test_get_cookie_reads_from_keychain():
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc")):
        result = auth.get_cookie()
    assert result.status is CookieReadStatus.OK
    assert result.cookie == "PHPSESSID=abc"
    assert result.osstatus == 0


def test_get_cookie_not_found_on_missing_item():
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(auth_module._ERR_ITEM_NOT_FOUND, "")
    ):
        result = auth.get_cookie()
    assert result.status is CookieReadStatus.NOT_FOUND
    assert result.cookie == ""
    assert result.osstatus == auth_module._ERR_ITEM_NOT_FOUND


def test_get_cookie_filters_raw_to_allowlist():
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc; __cf_bm=x; _ga=y")
    ):
        result = auth.get_cookie()
    assert result.status is CookieReadStatus.OK
    assert result.cookie == "PHPSESSID=abc"


def test_get_cookie_invalid_format_when_filter_empty():
    # 条目存在但无白名单字段 / 空数据 → INVALID_FORMAT（提示重新登录），不转匿名。
    # 每轮独立实例：K1 会缓存 INVALID_FORMAT，复用实例会让后两轮跳过过滤逻辑。
    for raw in ("__cf_bm=x; _ga=y", "", "PHPSESSID="):
        auth = AuthService()
        with mock.patch.object(auth_module, "_keychain_find", return_value=(0, raw)):
            result = auth.get_cookie()
        assert result.status is CookieReadStatus.INVALID_FORMAT
        assert result.cookie == ""


def test_get_cookie_read_error_on_other_osstatus():
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_find", return_value=(-25293, "")):
        result = auth.get_cookie()
    assert result.status is CookieReadStatus.READ_ERROR
    assert result.cookie == ""
    assert result.osstatus == -25293


def test_get_cookie_read_error_on_decode_failure():
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find",
        side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
    ):
        result = auth.get_cookie()
    assert result.status is CookieReadStatus.READ_ERROR
    assert result.cookie == ""


def test_clear_cookie_accepts_missing_item():
    # errSecItemNotFound 视为已清除，不抛异常。
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_delete", return_value=auth_module._ERR_ITEM_NOT_FOUND):
        auth.clear_cookie()


def test_clear_cookie_raises_on_failure():
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_delete", return_value=-25293):
        with pytest.raises(RuntimeError):
            auth.clear_cookie()


def test_set_cookie_overwrites_existing_item():
    # 条目已存在时改为「删旧 → 当前 App 新建」，不再原地
    # Modify；删除成功或条目已被并发删掉都直接继续 Add。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM, 0],
    ) as add, mock.patch.object(
        auth_module, "_keychain_delete", return_value=0
    ) as delete, mock.patch.object(
        auth_module, "_keychain_update"
    ) as update:
        auth.set_cookie("PHPSESSID=new_secret")

    assert add.call_count == 2
    delete.assert_called_once_with(
        auth_module._KEYCHAIN_SERVICE, auth_module._KEYCHAIN_ACCOUNT
    )
    update.assert_not_called()


def test_set_cookie_delete_missing_item_still_adds():
    # 并发下旧条目可能已被别处删掉：delete 返回 errSecItemNotFound 时继续
    # Add，不得误退回 _keychain_update。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM, 0],
    ), mock.patch.object(
        auth_module, "_keychain_delete", return_value=auth_module._ERR_ITEM_NOT_FOUND
    ) as delete, mock.patch.object(
        auth_module, "_keychain_update"
    ) as update:
        auth.set_cookie("PHPSESSID=new_secret")

    delete.assert_called_once()
    update.assert_not_called()


def test_set_cookie_delete_failure_falls_back_to_modify():
    # 删除失败（用户拒绝授权等）：退回原子 Modify，旧值保持不变。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM],
    ), mock.patch.object(
        auth_module, "_keychain_delete", return_value=-25293
    ), mock.patch.object(
        auth_module, "_keychain_update", return_value=-25293
    ) as update:
        with pytest.raises(RuntimeError) as excinfo:
            auth.set_cookie("PHPSESSID=new_secret")

    assert not isinstance(excinfo.value, CookieReplaceLostError)
    update.assert_called_once()
    assert auth._cached is None


def test_set_cookie_delete_failure_modify_success():
    # 删除失败、Modify 成功：正常返回，缓存为过滤后的新值。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM],
    ), mock.patch.object(
        auth_module, "_keychain_delete", return_value=-25293
    ), mock.patch.object(
        auth_module, "_keychain_update", return_value=0
    ):
        auth.set_cookie("PHPSESSID=new_secret; __cf_bm=x")

    assert auth._cached == CookieReadResult(
        CookieReadStatus.OK, cookie="PHPSESSID=new_secret"
    )


# ---- 会话级缓存（mock _keychain_find / _keychain_exists）----


def test_k1_cache_hit_uses_exists_not_find():
    # 第一次解密读取；第二次命中缓存，只做不解密的存在性检查。
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc; __cf_bm=x")
    ) as find, mock.patch.object(
        auth_module, "_keychain_exists", return_value=0
    ) as exists:
        first = auth.get_cookie()
        second = auth.get_cookie()

    assert first == second
    assert first.status is CookieReadStatus.OK
    assert first.cookie == "PHPSESSID=abc"
    assert find.call_count == 1
    assert exists.call_count == 1


def test_k1_cache_invalidated_when_item_deleted():
    # 缓存命中后发现条目被删：返回 NOT_FOUND、缓存作废，下次重新解密读取。
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc")
    ) as find, mock.patch.object(
        auth_module, "_keychain_exists", return_value=auth_module._ERR_ITEM_NOT_FOUND
    ):
        assert auth.get_cookie().status is CookieReadStatus.OK
        result = auth.get_cookie()
        assert result.status is CookieReadStatus.NOT_FOUND
        assert auth._cached is None
        auth.get_cookie()
    assert find.call_count == 2


def test_k1_cache_invalidated_on_exists_error_never_anonymous():
    # 存在性检查异常：READ_ERROR、缓存作废，绝不降级为匿名。
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc")
    ), mock.patch.object(
        auth_module, "_keychain_exists", return_value=-25293
    ):
        assert auth.get_cookie().status is CookieReadStatus.OK
        result = auth.get_cookie()

    assert result.status is CookieReadStatus.READ_ERROR
    assert result.cookie == ""
    assert auth._cached is None


def test_k1_set_cookie_populates_cache_with_filtered_value():
    # set_cookie 成功后缓存过滤后的结果：get_cookie 不再解密，且不含非白名单字段。
    auth = AuthService()
    with mock.patch.object(auth_module, "_keychain_add", return_value=0), mock.patch.object(
        auth_module, "_keychain_exists", return_value=0
    ), mock.patch.object(auth_module, "_keychain_find") as find:
        auth.set_cookie("PHPSESSID=abc; __cf_bm=drop")
        result = auth.get_cookie()

    find.assert_not_called()
    assert result.status is CookieReadStatus.OK
    assert result.cookie == "PHPSESSID=abc"


def test_k1_clear_cookie_invalidates_cache_even_on_failure():
    # clear_cookie 无论成功还是失败，之后的读取都不得再命中缓存。
    for delete_status in (0, -25293):
        auth = AuthService()
        with mock.patch.object(
            auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc")
        ):
            assert auth.get_cookie().status is CookieReadStatus.OK
        with mock.patch.object(
            auth_module, "_keychain_delete", return_value=delete_status
        ), mock.patch.object(
            auth_module, "_keychain_find", return_value=(auth_module._ERR_ITEM_NOT_FOUND, "")
        ) as find:
            if delete_status == 0:
                auth.clear_cookie()
            else:
                with pytest.raises(RuntimeError):
                    auth.clear_cookie()
            assert auth.get_cookie().status is CookieReadStatus.NOT_FOUND
        assert find.call_count == 1


def test_k1_only_ok_and_invalid_format_are_cached():
    # NOT_FOUND / READ_ERROR / 解码失败都不缓存；INVALID_FORMAT 缓存且 cookie 为空。
    cases = [
        ((auth_module._ERR_ITEM_NOT_FOUND, ""), None),
        ((-25293, ""), None),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), None),
        ((0, "__cf_bm=only"), CookieReadStatus.INVALID_FORMAT),
    ]
    for outcome, expected_cached in cases:
        auth = AuthService()
        kwargs = (
            {"side_effect": outcome}
            if isinstance(outcome, UnicodeDecodeError)
            else {"return_value": outcome}
        )
        with mock.patch.object(auth_module, "_keychain_find", **kwargs):
            result = auth.get_cookie()
        if expected_cached is None:
            assert auth._cached is None
        else:
            assert auth._cached is not None
            assert auth._cached.status is expected_cached
            assert auth._cached.cookie == ""
            assert result.status is expected_cached


def test_k1_shared_service_reads_keychain_once_per_process():
    # 实机「下载 4 次弹窗」场景：启动刷新、GUI 防护 D、引擎读取共享实例，
    # 只有第一次需要解密钥匙串。
    auth = AuthService()
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(0, "PHPSESSID=abc")
    ) as find, mock.patch.object(
        auth_module, "_keychain_exists", return_value=0
    ) as exists:
        assert auth.get_cookie().status is CookieReadStatus.OK
        assert auth.get_cookie().status is CookieReadStatus.OK
        assert auth.get_cookie().status is CookieReadStatus.OK

    assert find.call_count == 1
    assert exists.call_count == 2


def test_k3_delete_success_add_twice_failed_raises_replace_lost():
    # 旧值已删、两次新增都失败：抛专用异常，缓存作废，下次读到 NOT_FOUND。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM, -25293, -25293],
    ) as add, mock.patch.object(auth_module, "_keychain_delete", return_value=0):
        with pytest.raises(CookieReplaceLostError):
            auth.set_cookie("PHPSESSID=new_secret")

    assert add.call_count == 3
    assert auth._cached is None
    with mock.patch.object(
        auth_module, "_keychain_find", return_value=(auth_module._ERR_ITEM_NOT_FOUND, "")
    ):
        assert auth.get_cookie().status is CookieReadStatus.NOT_FOUND


def test_k3_delete_success_add_retry_succeeds():
    # 第一次新增失败、重试成功：正常返回，缓存为新值。
    auth = AuthService()
    with mock.patch.object(
        auth_module,
        "_keychain_add",
        side_effect=[auth_module._ERR_DUPLICATE_ITEM, -25293, 0],
    ), mock.patch.object(auth_module, "_keychain_delete", return_value=0):
        auth.set_cookie("PHPSESSID=new_secret")

    assert auth._cached == CookieReadResult(
        CookieReadStatus.OK, cookie="PHPSESSID=new_secret"
    )


# ---- itemRef / CFRelease（假 lib 对象，记录参数）----


class _FakeSecurityLib:
    """模拟 Security framework：记录各调用参数，可按需写入输出参数。"""

    def __init__(self, find_status=0, item_ptr=0x1234, password=b"PHPSESSID=abc"):
        self.find_status = find_status
        self.item_ptr = item_ptr
        self.password = password
        self.find_calls: list[tuple] = []
        self.free_calls: list[tuple] = []
        self.modify_calls: list[tuple] = []
        self.delete_calls: list[tuple] = []
        self.add_calls: list[tuple] = []
        self.SecKeychainFindGenericPassword = self._find
        self.SecKeychainItemFreeContent = self._free
        self.SecKeychainItemModifyAttributesAndData = self._modify
        self.SecKeychainItemDelete = self._delete
        self.SecKeychainAddGenericPassword = self._add
        self._pw_buf = ctypes.create_string_buffer(self.password)

    def _find(self, _keychain, _slen, _s, _alen, _a, pw_len, pw_data, item_ref):
        self.find_calls.append((pw_len, pw_data, item_ref))
        if self.find_status == 0:
            if item_ref is not None:
                ctypes.cast(item_ref, ctypes.POINTER(ctypes.c_void_p)).contents.value = (
                    self.item_ptr
                )
            if pw_len is not None and pw_data is not None:
                ctypes.cast(pw_len, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(
                    self.password
                )
                ctypes.cast(
                    pw_data, ctypes.POINTER(ctypes.c_void_p)
                ).contents.value = ctypes.cast(self._pw_buf, ctypes.c_void_p).value
        return self.find_status

    def _free(self, _attr, data):
        self.free_calls.append((_attr, data))
        return 0

    def _modify(self, item_ref, attr_list, length, data):
        self.modify_calls.append((item_ref, attr_list, length, data))
        return 0

    def _delete(self, item_ref):
        self.delete_calls.append(item_ref)
        return 0

    def _add(self, _keychain, _slen, _s, _alen, _a, _plen, _pdata, item_ref):
        self.add_calls.append(item_ref)
        return 0


class _FakeCFLib:
    def __init__(self):
        self.released: list = []
        self.CFRelease = self._release

    def _release(self, item_ref):
        self.released.append(item_ref)


def test_c1_find_passes_item_ref_none_and_frees_content_once():
    lib = _FakeSecurityLib(password=b"PHPSESSID=abc")
    with mock.patch.object(auth_module, "_security_lib", return_value=lib):
        status, password = auth_module._keychain_find("s", "a")

    assert status == 0
    assert password == "PHPSESSID=abc"
    assert len(lib.find_calls) == 1
    assert lib.find_calls[0][2] is None  # itemRef 传 NULL
    assert len(lib.free_calls) == 1


def test_c2_exists_passes_all_outputs_none_without_free():
    lib = _FakeSecurityLib()
    with mock.patch.object(auth_module, "_security_lib", return_value=lib):
        assert auth_module._keychain_exists("s", "a") == 0

    assert lib.find_calls == [(None, None, None)]
    assert lib.free_calls == []


def test_c3_update_finds_without_password_and_releases_exactly_once():
    for modify_status in (0, -25293):
        lib = _FakeSecurityLib()
        lib._modify = lambda *a, modify_status=modify_status: (
            lib.modify_calls.append(a) or modify_status
        )
        lib.SecKeychainItemModifyAttributesAndData = lib._modify
        cf = _FakeCFLib()
        with mock.patch.object(auth_module, "_security_lib", return_value=lib), \
             mock.patch.object(auth_module, "_cf_lib", return_value=cf):
            assert auth_module._keychain_update("s", "a", "PHPSESSID=new") == modify_status

        assert lib.find_calls == [(None, None, mock.ANY)]
        assert len(lib.free_calls) == 0
        assert len(cf.released) == 1
        assert cf.released[0].value == 0x1234


def test_c3_update_find_failure_does_not_release():
    lib = _FakeSecurityLib(find_status=-25293)
    cf = _FakeCFLib()
    with mock.patch.object(auth_module, "_security_lib", return_value=lib), \
         mock.patch.object(auth_module, "_cf_lib", return_value=cf):
        assert auth_module._keychain_update("s", "a", "PHPSESSID=new") == -25293

    assert cf.released == []


def test_c4_delete_finds_without_password_and_releases_exactly_once():
    lib = _FakeSecurityLib()
    cf = _FakeCFLib()
    with mock.patch.object(auth_module, "_security_lib", return_value=lib), \
         mock.patch.object(auth_module, "_cf_lib", return_value=cf):
        assert auth_module._keychain_delete("s", "a") == 0

    assert lib.find_calls == [(None, None, mock.ANY)]
    assert len(lib.delete_calls) == 1
    assert len(lib.free_calls) == 0
    assert len(cf.released) == 1
    assert cf.released[0].value == 0x1234


def test_c4_delete_find_failure_does_not_release():
    lib = _FakeSecurityLib(find_status=auth_module._ERR_ITEM_NOT_FOUND)
    cf = _FakeCFLib()
    with mock.patch.object(auth_module, "_security_lib", return_value=lib), \
         mock.patch.object(auth_module, "_cf_lib", return_value=cf):
        assert (
            auth_module._keychain_delete("s", "a") == auth_module._ERR_ITEM_NOT_FOUND
        )

    assert cf.released == []


def test_c5_add_passes_item_ref_none():
    lib = _FakeSecurityLib()
    with mock.patch.object(auth_module, "_security_lib", return_value=lib):
        assert auth_module._keychain_add("s", "a", "PHPSESSID=abc") == 0

    assert lib.add_calls == [None]


def test_c6_security_lib_is_cached():
    fake = mock.MagicMock()
    with mock.patch.object(auth_module.ctypes.cdll, "LoadLibrary", return_value=fake) as load:
        _REAL_SECURITY_LIB.cache_clear()
        try:
            assert _REAL_SECURITY_LIB() is fake
            assert _REAL_SECURITY_LIB() is fake
        finally:
            _REAL_SECURITY_LIB.cache_clear()
    assert load.call_count == 1


# ---- 系列目录分页（mock _get，不联网）----


class _CatalogResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload

    @property
    def content(self):
        import json

        return json.dumps(self._payload).encode("utf-8")


def _catalog_page(ids, last_order=None, with_order=True):
    contents = []
    for order, novel_id in enumerate(ids, start=1):
        item = {"id": novel_id}
        if with_order:
            item["order"] = order
        contents.append(item)
    body = {"seriesContents": contents}
    if last_order is not None:
        body["page"] = {"lastOrder": last_order}
    return {"error": False, "body": body}


def test_fetch_series_chapter_ids_paginates_to_completion():
    # 正常分页：满页 30 + 游标前进 → 续抓；末页不足 30 → 正常终止，返回全量。
    auth = AuthService()
    page1 = _catalog_page([str(i) for i in range(1, 31)], last_order=30)
    page2 = _catalog_page([str(i) for i in range(31, 36)])
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(page2)]
    ):
        ids = auth.fetch_series_chapter_ids("600001", "c")
    assert ids == [str(i) for i in range(1, 36)]


def test_fetch_series_chapter_ids_stalled_offset_returns_none():
    # 满页 30 但服务端未按偏移前进（第二页与第一页相同）：目录不可信，
    # 返回 None 而不是截断列表，避免把漏页目录当权威。
    auth = AuthService()
    page = _catalog_page([str(i) for i in range(1, 31)])
    with mock.patch.object(auth, "_get", return_value=_CatalogResponse(page)) as get:
        assert auth.fetch_series_chapter_ids("600001", "c") is None
    assert get.call_count == 2


def test_fetch_series_chapter_ids_full_pages_without_cursor_succeed():
    # 实测接口无 order/lastOrder 游标，last_order 实为偏移量：满页 30 后按
    # 偏移续抓，末页不足 30 / 空页正常终止。31 章（30+1）与恰好 30 章
    # （30+空页）都不得误判失败。
    auth = AuthService()
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    page2 = _catalog_page(["31"], with_order=False)
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(page2)]
    ):
        ids = auth.fetch_series_chapter_ids("600001", "c")
    assert ids == [str(i) for i in range(1, 32)]

    empty = _catalog_page([], with_order=False)
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(empty)]
    ):
        ids = auth.fetch_series_chapter_ids("600001", "c")
    assert ids == [str(i) for i in range(1, 31)]


def test_fetch_series_chapter_ids_null_list_fallback_and_page_empty_terminus():
    # body 层列表为 null 时回退 page 层有效列表，正常返回；page 层真实
    # 空列表仍作为分页终点（与「整页无列表」的失败形态区分）。
    auth = AuthService()
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    page2 = {
        "error": False,
        "body": {"seriesContents": None, "page": {"seriesContents": [{"id": "31"}]}},
    }
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(page2)]
    ):
        ids = auth.fetch_series_chapter_ids("600001", "c")
    assert ids == [str(i) for i in range(1, 32)]

    empty_page = {"error": False, "body": {"page": {"seriesContents": []}}}
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(empty_page)]
    ):
        ids = auth.fetch_series_chapter_ids("600001", "c")
    assert ids == [str(i) for i in range(1, 31)]


def test_engine_stalled_catalog_fails_without_touching_local(tmp_path, monkeypatch):
    # 首页 30 + 游标停滞 + 本地已有第 31 章：任务 FAILED，不清理、不启 CLI，
    # 旧章节 / records / 索引文件原状。
    auth = AuthService()
    monkeypatch.setattr(auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.OK, cookie="c"))
    monkeypatch.setattr(
        auth,
        "fetch_meta",
        lambda *a, **k: (
            LoginStatus.OK,
            WorkMeta(WorkType.SERIES, "600001", "测试", "作者", 31),
            "",
        ),
    )
    page = _catalog_page([str(i) for i in range(1, 31)])
    monkeypatch.setattr(auth, "_get", lambda *a, **k: _CatalogResponse(page))

    clone = tmp_path / "clone"
    adapter = DownloaderAdapter("python", str(clone / "cli.py"))
    work = adapter.work_dir(WorkRef(WorkType.SERIES, "600001"))
    (work / "chapters").mkdir(parents=True)
    (work / "chapters" / "031 三十一.txt").write_text("旧正文\n", encoding="utf-8")
    (work / "series_600001_records.csv").write_text("031,31\n", encoding="utf-8")
    (work / "series_600001_info.txt").write_text("章节数: 31\n", encoding="utf-8")

    run_calls = []

    def spy_run(self, *args, **kwargs):
        run_calls.append(1)
        return AdapterResult()

    monkeypatch.setattr(DownloaderAdapter, "run", spy_run)

    engine = DownloadEngine(auth, adapter)
    result = engine.download(
        WorkRef(WorkType.SERIES, "600001"),
        str(tmp_path / "out"),
        cancel_event=threading.Event(),
    )

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.NETWORK_ERROR
    assert "未改动本地文件" in result.message
    assert run_calls == []
    assert (work / "chapters" / "031 三十一.txt").read_text(encoding="utf-8") == "旧正文\n"
    assert (work / "series_600001_records.csv").read_text(encoding="utf-8") == "031,31\n"
    # 清理会删除索引文件 / 移动无记录章节；这里都必须原样。
    assert (work / "series_600001_info.txt").exists()
    assert not (work / "chapters" / ".trash").exists()


def test_fetch_series_chapter_ids_partial_overlap_returns_none():
    # 第一页 1–30、第二页短页只重复第 30 章：跨页重叠目录不可信，返回 None。
    # 旧守卫只查满页首项重复，短页重叠会漏过并误清理本地第 31 章。
    auth = AuthService()
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    page2 = _catalog_page(["30"], with_order=False)
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(page2)]
    ):
        assert auth.fetch_series_chapter_ids("600001", "c") is None


def test_engine_overlapped_catalog_fails_without_touching_local(tmp_path, monkeypatch):
    # 第一页 1–30 + 第二页短页重复第 30 章 + 本地已有第 31 章：任务 FAILED，
    # 不清理、不启 CLI，旧章节 / records / 索引原状。
    auth = AuthService()
    monkeypatch.setattr(auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.OK, cookie="c"))
    monkeypatch.setattr(
        auth,
        "fetch_meta",
        lambda *a, **k: (
            LoginStatus.OK,
            WorkMeta(WorkType.SERIES, "600001", "测试", "作者", 31),
            "",
        ),
    )
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    page2 = _catalog_page(["30"], with_order=False)
    pages = iter([page1, page2])
    monkeypatch.setattr(auth, "_get", lambda *a, **k: _CatalogResponse(next(pages)))

    clone = tmp_path / "clone"
    adapter = DownloaderAdapter("python", str(clone / "cli.py"))
    work = adapter.work_dir(WorkRef(WorkType.SERIES, "600001"))
    (work / "chapters").mkdir(parents=True)
    (work / "chapters" / "031 三十一.txt").write_text("旧正文\n", encoding="utf-8")
    (work / "series_600001_records.csv").write_text("031,31\n", encoding="utf-8")
    (work / "series_600001_info.txt").write_text("章节数: 31\n", encoding="utf-8")

    run_calls = []

    def spy_run(self, *args, **kwargs):
        run_calls.append(1)
        return AdapterResult()

    monkeypatch.setattr(DownloaderAdapter, "run", spy_run)

    engine = DownloadEngine(auth, adapter)
    result = engine.download(
        WorkRef(WorkType.SERIES, "600001"),
        str(tmp_path / "out"),
        cancel_event=threading.Event(),
    )

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.NETWORK_ERROR
    assert "未改动本地文件" in result.message
    assert run_calls == []
    assert (work / "chapters" / "031 三十一.txt").read_text(encoding="utf-8") == "旧正文\n"
    assert (work / "series_600001_records.csv").read_text(encoding="utf-8") == "031,31\n"
    assert (work / "series_600001_info.txt").exists()
    assert not (work / "chapters" / ".trash").exists()


@pytest.mark.parametrize(
    "last_page",
    [
        {"error": False, "body": {"seriesContents": [{"id": "31"}, {"id": "31"}]}},
        {"error": False, "body": {"seriesContents": [{"id": "31"}, {"title": "无ID"}]}},
        {"error": False, "body": {"seriesContents": [{"id": "31"}, {"id": "   "}]}},
        {"error": False, "body": {"seriesContents": [{"id": "31"}, "garbage"]}},
        {"error": False, "body": {"seriesContents": {"id": "31"}}},
        {"error": False},
        {"error": False, "body": {}},
        {"error": False, "body": {"seriesContents": None}},
        {"error": False, "body": {"page": {}}},
        {"error": False, "body": {"page": {"seriesContents": None}}},
    ],
    ids=[
        "same-page-duplicate",
        "missing-id",
        "blank-id",
        "unparsable-item",
        "unparsable-contents",
        "missing-body",
        "missing-list",
        "null-list",
        "missing-list-in-page",
        "null-list-in-page",
    ],
)
def test_fetch_series_chapter_ids_invalid_last_page_returns_none(last_page):
    # 第一页正常 1–30，末页逐条校验不过（同页重复 / 缺失 / 空白 ID /
    # 无法解析的条目或页 / 缺失 body / 整页列表缺失或 null）：整份目录
    # 校验失败，返回 None，不得把半截目录当缩章。
    auth = AuthService()
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    with mock.patch.object(
        auth, "_get", side_effect=[_CatalogResponse(page1), _CatalogResponse(last_page)]
    ):
        assert auth.fetch_series_chapter_ids("600001", "c") is None


@pytest.mark.parametrize(
    "last_page",
    [
        _catalog_page(["31", "31"], with_order=False),
        {"error": False, "body": {"seriesContents": [{"id": "31"}, {"title": "无ID"}]}},
        {"error": False, "body": {}},
        {"error": False, "body": {"seriesContents": None}},
    ],
    ids=["same-page-duplicate", "missing-id", "missing-list", "null-list"],
)
def test_engine_invalid_last_page_fails_without_touching_local(
    tmp_path, monkeypatch, last_page
):
    # 本地已有 32 章，第一页正常 1–30，末页「两条 ID 都是 31」/「31 + 无 ID」/
    # 整页无列表 / 列表 null：目录获取失败，不清理、不启 CLI，旧章 / records /
    # 索引原状（不得当缩章）。
    auth = AuthService()
    monkeypatch.setattr(auth, "get_cookie", lambda: CookieReadResult(CookieReadStatus.OK, cookie="c"))
    monkeypatch.setattr(
        auth,
        "fetch_meta",
        lambda *a, **k: (
            LoginStatus.OK,
            WorkMeta(WorkType.SERIES, "600001", "测试", "作者", 32),
            "",
        ),
    )
    page1 = _catalog_page([str(i) for i in range(1, 31)], with_order=False)
    pages = iter([page1, last_page])
    monkeypatch.setattr(auth, "_get", lambda *a, **k: _CatalogResponse(next(pages)))

    clone = tmp_path / "clone"
    adapter = DownloaderAdapter("python", str(clone / "cli.py"))
    work = adapter.work_dir(WorkRef(WorkType.SERIES, "600001"))
    (work / "chapters").mkdir(parents=True)
    records = []
    for num in range(1, 33):
        (work / "chapters" / f"{num:03d} 第{num}章.txt").write_text(
            "旧正文\n", encoding="utf-8"
        )
        records.append(f"{num:03d},{num}")
    records_text = "\n".join(records) + "\n"
    (work / "series_600001_records.csv").write_text(records_text, encoding="utf-8")
    (work / "series_600001_info.txt").write_text("章节数: 32\n", encoding="utf-8")

    run_calls = []

    def spy_run(self, *args, **kwargs):
        run_calls.append(1)
        return AdapterResult()

    monkeypatch.setattr(DownloaderAdapter, "run", spy_run)

    engine = DownloadEngine(auth, adapter)
    result = engine.download(
        WorkRef(WorkType.SERIES, "600001"),
        str(tmp_path / "out"),
        cancel_event=threading.Event(),
    )

    assert result.status is TaskStatus.FAILED
    assert result.category is ErrorCategory.NETWORK_ERROR
    assert "未改动本地文件" in result.message
    assert run_calls == []
    assert len(list((work / "chapters").glob("*.txt"))) == 32
    assert (work / "chapters" / "032 第32章.txt").read_text(encoding="utf-8") == "旧正文\n"
    assert (work / "series_600001_records.csv").read_text(encoding="utf-8") == records_text
    assert (work / "series_600001_info.txt").exists()
    assert not (work / "chapters" / ".trash").exists()


# ---- 目录原始标题与更新时间令牌提取 ----


@pytest.mark.parametrize(
    "value,expected",
    [
        (1700000000, "1700000000"),
        ("1700000000", "1700000000"),
        ("  1700000000  ", "1700000000"),
        ("0001700000000", "1700000000"),
        (0, None),
        (-5, None),
        ("0", None),
        (True, None),
        (False, None),
        (1.5, None),
        ("abc", None),
        ("12x", None),
        ("", None),
        (None, None),
        ([1], None),
    ],
    ids=[
        "int", "str", "padded-str", "leading-zero", "zero-int", "negative",
        "zero-str", "true", "false", "float", "alpha", "mixed", "empty",
        "none", "list",
    ],
)
def test_parse_update_token(value, expected):
    assert _parse_update_token(value) == expected


def _rich_catalog_page(items):
    return {"error": False, "body": {"seriesContents": items}}


def test_fetch_series_catalog_extracts_raw_title_and_token():
    # 目录顺带提取原始标题（未清洗）与 reuploadTimestamp，零额外请求。
    auth = AuthService()
    page = _rich_catalog_page([
        {"id": "101", "title": "第一章「特殊」标点/空格 日本語", "reuploadTimestamp": 1700000000},
        {"id": "102", "title": "第二章", "reuploadTimestamp": "1700000001"},
    ])
    with mock.patch.object(auth, "_get", return_value=_CatalogResponse(page)):
        entries = auth.fetch_series_catalog("600001", "c")
    assert entries == [
        CatalogEntry("101", "第一章「特殊」标点/空格 日本語", "1700000000"),
        CatalogEntry("102", "第二章", "1700000001"),
    ]


def test_fetch_series_catalog_on_page_counts_pages_including_empty():
    # T-2：on_page 每成功校验一页回调一次，真实空末页也计入。
    auth = AuthService()
    full = _rich_catalog_page([{"id": str(i)} for i in range(1, 31)])
    empty = _rich_catalog_page([])
    pages = iter([_CatalogResponse(full), _CatalogResponse(empty)])
    calls: list[int] = []
    with mock.patch.object(auth, "_get", side_effect=lambda *a, **k: next(pages)):
        entries = auth.fetch_series_catalog("1", "c", on_page=lambda: calls.append(1))
    assert len(entries) == 30
    assert len(calls) == 2


def test_fetch_series_catalog_missing_title_or_token_does_not_fail():
    # 标题缺失 / 非字符串记为空串；更新时间无效记为 None；都不使目录校验失败。
    auth = AuthService()
    page = _rich_catalog_page([
        {"id": "101"},  # 无标题、无时间
        {"id": "102", "title": 123, "reuploadTimestamp": 0},
        {"id": "103", "title": "正常", "reuploadTimestamp": "bad"},
    ])
    with mock.patch.object(auth, "_get", return_value=_CatalogResponse(page)):
        entries = auth.fetch_series_catalog("600001", "c")
    assert entries == [
        CatalogEntry("101", "", None),
        CatalogEntry("102", "", None),
        CatalogEntry("103", "正常", None),
    ]


def test_fetch_series_chapter_ids_still_returns_ids_only():
    # 薄包装保持原契约：只返回 novel_id 列表。
    auth = AuthService()
    page = _rich_catalog_page([
        {"id": "101", "title": "甲", "reuploadTimestamp": 1},
        {"id": "102", "title": "乙", "reuploadTimestamp": 2},
    ])
    with mock.patch.object(auth, "_get", return_value=_CatalogResponse(page)):
        assert auth.fetch_series_chapter_ids("600001", "c") == ["101", "102"]


# ---- _get 传输层：session 复用 vs 每请求 requests.get ----


def test_get_uses_session_when_provided(monkeypatch):
    # 传入 session 走 session.get（连接复用），不碰 requests.get；
    # headers / Cookie / timeout 原样透传。
    auth = AuthService()
    calls = {}

    class _FakeSession:
        def get(self, url, headers=None, timeout=None):
            calls["session"] = (url, headers, timeout)
            return _FakeResponse(200)

    def fake_get(url, headers=None, timeout=None):
        calls["requests"] = (url, headers, timeout)
        return _FakeResponse(200)

    monkeypatch.setattr(auth_module.requests, "get", fake_get)
    resp = auth._get("https://x", "ck", timeout=25, session=_FakeSession())
    assert resp.status_code == 200
    assert "session" in calls and "requests" not in calls
    assert calls["session"][1]["Cookie"] == "ck"
    assert calls["session"][2] == 25


def test_get_without_session_uses_requests_get(monkeypatch):
    # 不传 session 保持原行为：requests.get，默认 timeout=20。
    auth = AuthService()
    calls = {}

    def fake_get(url, headers=None, timeout=None):
        calls["requests"] = (url, headers, timeout)
        return _FakeResponse(200)

    monkeypatch.setattr(auth_module.requests, "get", fake_get)
    resp = auth._get("https://x", "ck")
    assert resp.status_code == 200
    assert calls["requests"][1]["Cookie"] == "ck"
    assert calls["requests"][2] == 20


def test_get_session_request_exception_returns_none():
    # session 路径异常语义不变：RequestException → None。
    auth = AuthService()

    class _BoomSession:
        def get(self, *a, **k):
            raise auth_module.requests.RequestException("boom")

    assert auth._get("https://x", "ck", session=_BoomSession()) is None


def test_new_session_never_stores_or_replays_server_cookies():
    """Session 不跨独立请求保存 / 回放响应 Cookie。

    裸 requests.Session 会把总览响应的 Set-Cookie（PHPSESSID /
    __cf_bm 等）回放到目录请求；#18 要求 Cookie 只来自显式输入。重定向链内
    的行为仍由 requests 默认处理，本测试只覆盖独立请求。
    """
    seen: list[str | None] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Set-Cookie", "PHPSESSID=server-side; Path=/")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/ajax"
    auth = AuthService()
    session = new_session()
    try:
        assert auth._get(url, "", session=session) is not None
        assert auth._get(url, "", session=session) is not None
        assert auth._get(url, "PHPSESSID=user", session=session) is not None
        assert auth._get(url, "PHPSESSID=user", session=session) is not None
    finally:
        session.close()
        server.shutdown()
        server.server_close()
    assert seen == [None, None, "PHPSESSID=user", "PHPSESSID=user"]


def test_new_session_redirect_chain_matches_per_request_get():
    """本地 302 链：new_session 与每请求 requests.get 链内逐请求一致，且不污染下一次独立请求。

    重定向链回归：链内 Cookie 走 requests 默认
    行为（prepared_request 自带的 jar），跨独立请求才被 _RejectAllCookies 拦下。
    匿名与「经白名单过滤的显式 Cookie」两种场景都必须两条路径一致。
    """
    seen: list[tuple[str, str | None]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Cookie")))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Set-Cookie", "PHPSESSID=chain; Path=/")
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Set-Cookie", "PHPSESSID=independent; Path=/")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    # 白名单：只保留 PHPSESSID，__cf_bm / _ga 一律丢弃。
    cookie = filter_cookie("PHPSESSID=user; __cf_bm=drop; _ga=drop")
    assert cookie == "PHPSESSID=user"
    session = new_session()
    try:
        for headers, expected_chain, expected_next in (
            ({}, [("/start", None), ("/final", "PHPSESSID=chain")], [("/final", None)]),
            (
                {"Cookie": cookie},
                [("/start", "PHPSESSID=user"), ("/final", "PHPSESSID=chain")],
                [("/final", "PHPSESSID=user")],
            ),
        ):
            seen.clear()
            assert session.get(f"{base}/start", headers=headers, timeout=10).status_code == 200
            chain_session = list(seen)
            seen.clear()
            assert auth_module.requests.get(
                f"{base}/start", headers=headers, timeout=10
            ).status_code == 200
            # 链内：302 的 Set-Cookie 带到 /final，两条路径逐请求一致。
            assert chain_session == list(seen) == expected_chain
            # 下一次独立请求：链内与服务端 Set-Cookie 都不回放，只剩显式 Cookie。
            seen.clear()
            assert session.get(f"{base}/final", headers=headers, timeout=10).status_code == 200
            assert seen == expected_next
    finally:
        session.close()
        server.shutdown()
        server.server_close()


class _MetaResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


def test_fetch_meta_novel_extracts_upload_date():
    # 单篇正文最后更新时间就在本请求 body.uploadDate，零额外请求。
    auth = AuthService()
    payload = {"error": False, "body": {
        "title": "晚钟", "userName": "作者",
        "uploadDate": "2026-11-29T10:00:00+09:00",
    }}
    with mock.patch.object(auth, "_get", return_value=_MetaResponse(payload)):
        status, meta, _message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "80000001"), "c")
    assert status is LoginStatus.OK
    assert meta.update_token == "2026-11-29T10:00:00+09:00"


def test_fetch_meta_novel_upload_date_stripped_and_invalid_empty():
    auth = AuthService()
    for upload, expected in [
        ("  2026-11-29T10:00:00+09:00  ", "2026-11-29T10:00:00+09:00"),
        ("", ""),
        ("   ", ""),
        (None, ""),
        (123, ""),
    ]:
        body = {"title": "t", "userName": "a"}
        if upload is not None:
            body["uploadDate"] = upload
        payload = {"error": False, "body": body}
        with mock.patch.object(auth, "_get", return_value=_MetaResponse(payload)):
            _, meta, _message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
        assert meta.update_token == expected


def test_fetch_meta_series_update_token_empty():
    # 系列总览无逐章更新时间，update_token 保持空串（逐章令牌来自目录）。
    auth = AuthService()
    payload = {"error": False, "body": {
        "seriesTitle": "系列名", "userName": "作者",
        "updateDate": "2026-11-29T10:00:00+09:00",
    }}
    with mock.patch.object(auth, "_get", return_value=_MetaResponse(payload)):
        _, meta, _message = auth.fetch_meta(WorkRef(WorkType.SERIES, "600001"), "c")
    assert meta.update_token == ""


# ---- Cookie 白名单过滤 ----


def test_filter_cookie_keeps_only_phpsessid():
    raw = (
        "__cf_bm=cf_token; PHPSESSID=12345_abcdef; cf_clearance=clearance; "
        "_ga=GA1.2.999; p_ab_id=7; device_token=dev"
    )
    assert filter_cookie(raw) == "PHPSESSID=12345_abcdef"


def test_filter_cookie_missing_phpsessid_returns_empty():
    assert filter_cookie("__cf_bm=abc; _ga=GA1.2.3") == ""
    assert filter_cookie("") == ""
    assert filter_cookie("PHPSESSID=") == ""


@pytest.mark.parametrize(
    "raw",
    [
        "PHPSESSID=abc\rdef",
        "PHPSESSID=abc\ndef",
        "PHPSESSID=abc def",
        "PHPSESSID=abc\tdef",
    ],
    ids=["cr", "lf", "space", "tab"],
)
def test_filter_cookie_rejects_control_and_whitespace(raw):
    assert filter_cookie(raw) == ""


def test_filter_cookie_duplicate_takes_first():
    assert filter_cookie("PHPSESSID=first; PHPSESSID=second") == "PHPSESSID=first"


def test_filter_cookie_strips_surrounding_whitespace():
    assert filter_cookie("  PHPSESSID = abc123  ; other=x") == "PHPSESSID=abc123"


# ---- whoami 登录态校验 ----


class _WhoamiResponse:
    def __init__(self, status_code, headers=None, payload=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_whoami_empty_cookie_makes_no_request():
    auth = AuthService()
    with mock.patch.object(auth, "_get") as get:
        assert auth.whoami("") == (LoginStatus.INVALID_COOKIE, "", "")
    get.assert_not_called()


def test_whoami_ok_reads_x_userid_and_name():
    auth = AuthService()
    extra = _WhoamiResponse(200, headers={"x-userid": "12345"})
    profile = _WhoamiResponse(200, payload={"error": False, "body": {"name": " Alice "}})
    with mock.patch.object(auth, "_get", side_effect=[extra, profile]) as get:
        status, user_id, name = auth.whoami("PHPSESSID=abc")
    assert (status, user_id, name) == (LoginStatus.OK, "12345", " Alice ")
    assert get.call_count == 2
    assert get.call_args_list[0].args[0] == "https://www.pixiv.net/ajax/user/extra"
    assert get.call_args_list[1].args[0] == "https://www.pixiv.net/ajax/user/12345"


@pytest.mark.parametrize(
    "response,expected",
    [
        (_WhoamiResponse(400), LoginStatus.INVALID_COOKIE),
        (_WhoamiResponse(401), LoginStatus.INVALID_COOKIE),
        (_WhoamiResponse(503), LoginStatus.MAINTENANCE),
        # 429 限流 / 5xx 服务器网关错误：临时异常归 MAINTENANCE（请稍后重试），非凭证失效。
        (_WhoamiResponse(429), LoginStatus.MAINTENANCE),
        (_WhoamiResponse(500), LoginStatus.MAINTENANCE),
        (_WhoamiResponse(502), LoginStatus.MAINTENANCE),
        (_WhoamiResponse(504), LoginStatus.MAINTENANCE),
        (None, LoginStatus.NETWORK_ERROR),
        (_WhoamiResponse(200, headers={}), LoginStatus.INVALID_COOKIE),
        (_WhoamiResponse(200, headers={"x-userid": "abc"}), LoginStatus.INVALID_COOKIE),
    ],
    ids=["400", "401", "503", "429", "500", "502", "504", "network", "no-header", "non-numeric"],
)
def test_whoami_status_mapping(response, expected):
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=response):
        status, user_id, name = auth.whoami("PHPSESSID=abc")
    assert status is expected
    assert user_id == ""
    assert name == ""


def test_whoami_profile_failure_keeps_ok():
    # 昵称获取失败不影响登录态判定。
    auth = AuthService()
    extra = _WhoamiResponse(200, headers={"x-userid": "777"})
    with mock.patch.object(auth, "_get", side_effect=[extra, None]):
        assert auth.whoami("PHPSESSID=abc") == (LoginStatus.OK, "777", "")


# ---- fetch_meta RESTRICTED 与服务端消息 ----


class _StatusResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_fetch_meta_403_restricted_with_message():
    auth = AuthService()
    response = _StatusResponse(403, {"message": "作品需要登录"})
    with mock.patch.object(auth, "_get", return_value=response):
        status, meta, message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.RESTRICTED
    assert meta is None
    assert message == "作品需要登录"


def test_fetch_meta_200_error_restricted_with_message():
    auth = AuthService()
    response = _StatusResponse(200, {"error": True, "message": "この作品は閲覧制限があります"})
    with mock.patch.object(auth, "_get", return_value=response):
        status, meta, message = auth.fetch_meta(WorkRef(WorkType.SERIES, "600001"), "")
    assert status is LoginStatus.RESTRICTED
    assert meta is None
    assert message == "この作品は閲覧制限があります"


def test_fetch_meta_restricted_without_message_empty_string():
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=_StatusResponse(403, {})):
        status, _meta, message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.RESTRICTED
    assert message == ""


# ---- fetch_meta 正文获取失败（非网络错误）----


def test_fetch_meta_json_parse_failure_is_content_error():
    # 200 但响应非 JSON：解析失败属正文/数据异常，不得当网络错误。
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=_StatusResponse(200, None)):
        status, meta, message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.CONTENT_ERROR
    assert meta is None
    assert message == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"error": False, "body": None},
        {"error": False, "body": {}},
        {"error": False},
        {"error": False, "body": "garbage"},
        {"error": False, "body": []},
        [1, 2],
    ],
)
def test_fetch_meta_200_empty_body_is_content_error(payload):
    # HTTP 200 但正文/元数据为空或形状异常：按正文获取失败，不回退占位标题当成功。
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=_StatusResponse(200, payload)):
        status, meta, _message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.CONTENT_ERROR
    assert meta is None


def test_fetch_meta_nonempty_body_still_ok():
    # 非空 body 正常提取标题（回归：空 body 判定不误伤正常元数据）。
    auth = AuthService()
    payload = {"error": False, "body": {"title": "晚钟", "userName": "作者"}}
    with mock.patch.object(auth, "_get", return_value=_StatusResponse(200, payload)):
        status, meta, _message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.OK
    assert meta.title == "晚钟"


# ---- fetch_meta 非预期状态码诚实呈现原始码（非网络错误）----


@pytest.mark.parametrize("code", [400, 404, 429, 500, 502, 504])
def test_fetch_meta_unexpected_code_carries_http_code(code):
    # 非预期码 → UNEXPECTED，第三返回值带原始 HTTP 码供上层诚实呈现，不误报网络错误。
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=_StatusResponse(code)):
        status, meta, message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.UNEXPECTED
    assert meta is None
    assert message == f"HTTP {code}"


def test_fetch_meta_none_still_network_error():
    # 真·连接失败（response 为 None）仍是 NETWORK_ERROR，与「拿到响应但码非预期」区分。
    auth = AuthService()
    with mock.patch.object(auth, "_get", return_value=None):
        status, meta, message = auth.fetch_meta(WorkRef(WorkType.NOVEL, "1"), "c")
    assert status is LoginStatus.NETWORK_ERROR
    assert meta is None
    assert message == ""
