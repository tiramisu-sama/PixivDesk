"""URL / 目标作品标识解析测试。"""

import pytest

from pixivdesk.core.models import WorkType
from pixivdesk.core.urls import parse_novel_id, parse_series_id, parse_work_ref


def test_parse_show_php_url():
    ref = parse_work_ref("https://www.pixiv.net/novel/show.php?id=80000001")
    assert ref.work_type is WorkType.NOVEL
    assert ref.work_id == "80000001"


def test_parse_novel_path_url():
    ref = parse_work_ref("https://www.pixiv.net/novel/80000001")
    assert ref.work_type is WorkType.NOVEL
    assert ref.work_id == "80000001"


def test_parse_series_url():
    ref = parse_work_ref("https://www.pixiv.net/novel/series/600001")
    assert ref.work_type is WorkType.SERIES
    assert ref.work_id == "600001"


def test_parse_series_url_without_protocol():
    ref = parse_work_ref("www.pixiv.net/novel/series/600001")
    assert ref.work_type is WorkType.SERIES
    assert ref.work_id == "600001"


def test_parse_pure_digits_defaults_novel():
    ref = parse_work_ref("12345678")
    assert ref.work_type is WorkType.NOVEL
    assert ref.work_id == "12345678"


def test_parse_pure_digits_forced_series():
    ref = parse_work_ref("12345678", forced_type=WorkType.SERIES)
    assert ref.work_type is WorkType.SERIES
    assert ref.work_id == "12345678"


def test_parse_invalid_host_raises():
    with pytest.raises(ValueError):
        parse_work_ref("https://example.com/novel/1")


def test_parse_empty_raises():
    with pytest.raises(ValueError):
        parse_work_ref("   ")


def test_parse_novel_id_helpers():
    assert parse_novel_id("80000001") == "80000001"
    assert parse_series_id("600001") == "600001"
