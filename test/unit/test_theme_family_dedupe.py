from __future__ import annotations

import importlib
from types import SimpleNamespace


theme_helper = importlib.import_module("src.service.bigdata.主题组去重")
lln_module = importlib.import_module("src.service.bigdata.add_law_of_large_numbers")
frequent_module = importlib.import_module("src.service.bigdata.high_freq_increase_query")
wind_add_module = importlib.import_module("src.business.optimal_profit.add_new_algorithm")


def test_build_theme_family_map_groups_prefix_themes():
    theme_name_map = {
        "BK000105": "房地产",
        "BK000106": "房地产开发",
        "BK000107": "房地产服务",
        "BK000200": "汽车",
        "BK000201": "汽车零部件",
        "BK000300": "创新药",
    }

    family_map = theme_helper.build_theme_family_map(theme_name_map)

    assert family_map == {
        "BK000105": "房地产",
        "BK000106": "房地产",
        "BK000107": "房地产",
        "BK000200": "汽车",
        "BK000201": "汽车",
        "BK000300": "创新药",
    }


def test_lln_theme_family_dedup_prefers_existing_held_fund():
    theme_name_map = {
        "BK000105": "房地产",
        "BK000106": "房地产开发",
        "BK000107": "房地产服务",
    }
    family_map = theme_helper.build_theme_family_map(theme_name_map)
    indices = [
        {
            "index_code": "399965",
            "index_name": "800地产",
            "track_fund_code": "015674",
            "track_fund_name": "鹏华中证800地产指数(LOF)C",
            "sec_code": "BK000105,BK000106",
            "sec_name": "房地产,房地产开发",
            "avg_return_q": 18.0,
        },
        {
            "index_code": "931775",
            "index_name": "房地产",
            "track_fund_code": "010989",
            "track_fund_name": "南方中证房地产ETF发起联接E",
            "sec_code": "BK000105,BK000107",
            "sec_name": "房地产,房地产服务",
            "avg_return_q": 22.0,
        },
    ]

    result = lln_module._dedup_indices_by_theme_family(
        indices,
        theme_name_map,
        family_map,
        existing_funds={"015674"},
    )

    assert [row["track_fund_code"] for row in result] == ["015674"]
    assert result[0]["theme_families"][0]["theme_family"] == "房地产"


def test_frequent_theme_family_dedup_keeps_highest_count_candidate():
    theme_name_map = {
        "BK000053": "电子",
        "BK000054": "半导体",
        "BK000059": "电子化学品",
    }
    family_map = theme_helper.build_theme_family_map(theme_name_map)
    funds = [
        {
            "fund_code": "020465",
            "fund_name": "招商中证半导体产业ETF发起式联接C",
            "index_code": "931865",
            "index_name": "半导体产业",
            "sec_code": "BK000053,BK000054",
            "sec_name": "电子,半导体",
            "cnt": 15,
        },
        {
            "fund_code": "018999",
            "fund_name": "某电子ETF联接C",
            "index_code": "931000",
            "index_name": "电子产业",
            "sec_code": "BK000053,BK000059",
            "sec_name": "电子,电子化学品",
            "cnt": 12,
        },
    ]

    result = frequent_module._dedup_funds_by_theme_family(funds, theme_name_map, family_map)

    assert [row["fund_code"] for row in result] == ["020465"]
    assert result[0]["theme_families"][0]["theme_family"] == "电子"


def test_wind_add_theme_family_entries_merge_prefix_themes():
    theme_name_map = {
        "BK000105": "房地产",
        "BK000106": "房地产开发",
        "BK000107": "房地产服务",
    }
    family_map = theme_helper.build_theme_family_map(theme_name_map)
    fund_info = SimpleNamespace(
        theme_infos=[
            SimpleNamespace(sec_code="BK000106", sec_name="房地产开发", isshow=True),
            SimpleNamespace(sec_code="BK000107", sec_name="房地产服务", isshow=True),
        ],
        relate_themes=[],
        index_code="931775",
    )

    entries = wind_add_module._get_theme_family_entries_from_fund_info(fund_info, theme_name_map, family_map)

    assert entries == [{
        "theme_family": "房地产",
        "theme_codes": ["BK000106", "BK000107"],
        "theme_names": ["房地产开发", "房地产服务"],
    }]


def test_wind_add_index_only_uses_highest_corr_theme_family_for_dedup():
    theme_name_map = {
        "BK000053": "电子",
        "BK000054": "半导体",
        "BK000728": "通信设备",
    }
    family_map = theme_helper.build_theme_family_map(theme_name_map)
    fund_info = SimpleNamespace(
        fund_type="000",
        theme_infos=[
            SimpleNamespace(sec_code="BK000053", sec_name="电子", isshow=True),
            SimpleNamespace(sec_code="BK000728", sec_name="通信设备", isshow=True),
        ],
        relate_themes=[
            SimpleNamespace(sec_code="BK000053", sec_name="电子", corr_1y=61.5),
            SimpleNamespace(sec_code="BK000728", sec_name="通信设备", corr_1y=88.2),
            SimpleNamespace(sec_code="BK000054", sec_name="半导体", corr_1y=73.1),
        ],
        index_code="931160",
    )

    entries = wind_add_module._get_theme_family_entries_from_fund_info(fund_info, theme_name_map, family_map)

    assert entries == [{
        "theme_family": "通信设备",
        "theme_codes": ["BK000728"],
        "theme_names": ["通信设备"],
    }]
