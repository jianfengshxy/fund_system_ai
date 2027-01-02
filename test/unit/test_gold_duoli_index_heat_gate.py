from __future__ import annotations

from types import SimpleNamespace

from src.service.公共服务.estimated_profit_service import compound_profit_rate


def _setup_common_monkeypatch(
    monkeypatch,
    *,
    asset,
    fund_info,
    estimated_change,
    nav5_gate_result=True,
    latest_heat_score=None,
    latest_main_net_inflow=100_000_000.0,
    inflow_snapshot=None,
):
    from src.service.黄金多利组合算法 import 黄金多利加仓 as service_module
    from src.service.公共服务 import fund_flow_filter_service

    commit_calls = []
    if inflow_snapshot is None:
        inflow_snapshot = {
            "positive_days_available": False,
            "positive_days_count": 0,
            "inflow_sum_available": False,
            "recent_inflow_sum": None,
        }

    monkeypatch.setattr(service_module, "getSubAccountNoByName", lambda user, sub_account_name: "sub-001")
    monkeypatch.setattr(service_module, "get_sub_account_asset_by_name", lambda user, sub_account_name: [asset])
    monkeypatch.setattr(service_module, "has_buy_submission_on_dates", lambda *args, **kwargs: False)
    monkeypatch.setattr(service_module, "get_all_fund_info", lambda user, fund_code: fund_info)
    monkeypatch.setattr(
        service_module,
        "calc_estimated_profit_rate",
        lambda current_profit_rate, fund_info: (
            compound_profit_rate(current_profit_rate, estimated_change),
            estimated_change,
            "估值测试",
        ),
    )
    monkeypatch.setattr(service_module, "nav5_gate", lambda *args, **kwargs: nav5_gate_result)
    monkeypatch.setattr(service_module, "check_hqb_risk_allowed", lambda user, threshold=None: True)
    monkeypatch.setattr(
        service_module,
        "get_latest_realtime_index_heat",
        lambda user, index_code, cache=None, range_type="w": latest_heat_score,
    )
    # 资金面过滤取数已收口到公共服务，需在公共服务模块内打桩
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_latest_realtime_index_heat",
        lambda user, index_code, cache=None: latest_heat_score,
    )
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_latest_realtime_index_main_net_inflow",
        lambda user, index_code, cache=None: latest_main_net_inflow,
    )
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_index_main_net_inflow_filter_snapshot",
        lambda user, index_code, cache=None, **kwargs: inflow_snapshot,
    )
    monkeypatch.setattr(
        service_module,
        "commit_order",
        lambda user, sub_account_no, fund_code, amount: commit_calls.append((sub_account_no, fund_code, amount))
        or SimpleNamespace(amount=amount, busin_serial_no=f"order-{len(commit_calls):03d}"),
    )

    return service_module, commit_calls


def _build_asset(
    *,
    fund_code="000001",
    fund_name="测试基金",
    asset_value=3000.0,
    constant_profit_rate=-2.0,
):
    return SimpleNamespace(
        fund_code=fund_code,
        fund_name=fund_name,
        available_vol=100.0,
        asset_value=asset_value,
        constant_profit_rate=constant_profit_rate,
    )


def _build_fund_info(
    *,
    fund_name="测试基金",
    fund_type="000",
    fund_sub_type="000001",
    index_code="399001",
    nav_date="2026-10-20",
    week_return=1.5,
    month_return=2.5,
    max_purchase=5000.0,
    theme_infos=None,
    relate_themes=None,
):
    return SimpleNamespace(
        fund_name=fund_name,
        fund_type=fund_type,
        fund_sub_type=fund_sub_type,
        index_code=index_code,
        nav_date=nav_date,
        week_return=week_return,
        month_return=month_return,
        max_purchase=max_purchase,
        theme_infos=theme_infos or [],
        relate_themes=relate_themes or [],
    )


def _build_theme(*, sec_code: str, sec_name: str, isshow: bool = True, corr_1y: float = 0.0):
    return SimpleNamespace(
        sec_code=sec_code,
        sec_name=sec_name,
        isshow=isshow,
        corr_1y=corr_1y,
    )


def test_index_fund_heat_missing_allows_normal_increase(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(),
        fund_info=_build_fund_info(),
        estimated_change=-0.5,
        latest_heat_score=None,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利热度空值",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 2000.0)]


def test_index_fund_heat_gate_disabled_keeps_original_logic(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(),
        fund_info=_build_fund_info(),
        estimated_change=-0.5,
        latest_heat_score=10.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利默认关闭",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 2000.0)]


def test_index_fund_low_heat_blocks_increase_when_portfolio_gate_enabled(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(),
        fund_info=_build_fund_info(),
        estimated_change=-0.5,
        latest_heat_score=19.9,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利低热度拦截",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == []


def test_index_fund_heat_ge_20_allows_normal_increase(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(constant_profit_rate=-3.0),
        fund_info=_build_fund_info(),
        estimated_change=-1.5,
        latest_heat_score=20.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利热度20双倍",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 2000.0)]


def test_non_index_fund_uses_theme_gate(monkeypatch):
    """主动权益基金不走指数热度口径，而走 BK 主题口径：主题热度/净流入达标即放行。"""
    from src.service.公共服务 import fund_flow_filter_service

    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(fund_code="110001", fund_name="主动基金"),
        fund_info=_build_fund_info(
            fund_name="主动基金",
            fund_type="001",
            index_code="",
            theme_infos=[_build_theme(sec_code="BK000388", sec_name="TMT")],
        ),
        estimated_change=-0.5,
        latest_heat_score=1.0,
    )
    monkeypatch.setattr(
        service_module,
        "get_latest_realtime_theme_heat",
        lambda user, theme_code, **kwargs: 50.0,
    )
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_latest_realtime_theme_heat",
        lambda user, theme_code, **kwargs: 50.0,
    )
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_latest_realtime_theme_flow",
        lambda user, theme_code, **kwargs: 100_000_000.0,
    )
    monkeypatch.setattr(
        fund_flow_filter_service,
        "get_theme_flow_filter_snapshot",
        lambda theme_code, **kwargs: {
            "positive_days_window": 10,
            "min_positive_days": 5,
            "positive_days_available": True,
            "positive_days_count": 8,
            "inflow_sum_window": 3,
            "inflow_sum_available": True,
            "recent_inflow_sum": 100_000_000.0,
        },
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利非指数",
        amount=2000.0,
        fund_list=[{"fund_code": "110001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "110001", 2000.0)]


def test_unsupported_index_sub_type_skips_heat_gate(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(fund_code="021540", fund_name="华安法国CAC40ETF发起式联接(QDII)C"),
        fund_info=_build_fund_info(
            fund_name="华安法国CAC40ETF发起式联接(QDII)C",
            fund_type="000",
            fund_sub_type="000003",
            index_code="FCHI",
        ),
        estimated_change=-0.5,
        latest_heat_score=1.0,
        latest_main_net_inflow=-100.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利海外指数放行",
        amount=2000.0,
        fund_list=[{"fund_code": "021540", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "021540", 2000.0)]


def test_index_fund_low_heat_blocks_deep_rebound_increase(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(asset_value=6000.0, constant_profit_rate=-4.5),
        fund_info=_build_fund_info(),
        estimated_change=-1.0,
        nav5_gate_result=True,
        latest_heat_score=10.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利深反低热度",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == []


def test_index_fund_high_heat_allows_deep_rebound_increase(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(asset_value=6000.0, constant_profit_rate=-4.5),
        fund_info=_build_fund_info(),
        estimated_change=-1.0,
        nav5_gate_result=True,
        latest_heat_score=45.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利深反高热度",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 4000.0)]


def test_fund_level_heat_gate_overrides_portfolio_level(monkeypatch):
    service_module, commit_calls = _setup_common_monkeypatch(
        monkeypatch,
        asset=_build_asset(),
        fund_info=_build_fund_info(),
        estimated_change=-0.5,
        latest_heat_score=10.0,
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利基金级覆盖",
        amount=2000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0, "index_heat_filter_enabled": False}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 2000.0)]


def test_init_buy_ignores_heat_gate(monkeypatch):
    from src.service.黄金多利组合算法 import 黄金多利加仓 as service_module

    commit_calls = []
    monkeypatch.setattr(service_module, "getSubAccountNoByName", lambda user, sub_account_name: "sub-001")
    monkeypatch.setattr(service_module, "get_sub_account_asset_by_name", lambda user, sub_account_name: [])
    monkeypatch.setattr(service_module, "has_buy_submission_on_dates", lambda *args, **kwargs: False)
    monkeypatch.setattr(service_module, "check_hqb_risk_allowed", lambda user, threshold=None: True)
    monkeypatch.setattr(
        service_module,
        "get_all_fund_info",
        lambda user, fund_code: _build_fund_info(fund_name="新仓指数基金"),
    )
    monkeypatch.setattr(
        service_module,
        "get_latest_realtime_index_heat",
        lambda user, index_code, cache=None, range_type="w": 1.0,
    )
    monkeypatch.setattr(
        service_module,
        "commit_order",
        lambda user, sub_account_no, fund_code, amount: commit_calls.append((sub_account_no, fund_code, amount))
        or SimpleNamespace(amount=amount, busin_serial_no="order-init-001"),
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利初始化",
        amount=2000.0,
        init_amount=3000.0,
        fund_list=[{"fund_code": "000001", "amount": 2000.0, "init_amount": 3000.0}],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "000001", 3000.0)]


def test_init_buy_same_theme_prefers_higher_heat_index(monkeypatch):
    from src.service.黄金多利组合算法 import 黄金多利加仓 as service_module

    commit_calls = []
    heat_map = {"IDX_LOW": 18.0, "IDX_HIGH": 58.0}
    fund_info_map = {
        "LOW": _build_fund_info(
            fund_name="低热度TMT指数",
            index_code="IDX_LOW",
            theme_infos=[_build_theme(sec_code="BK000388", sec_name="TMT", isshow=True)],
        ),
        "HIGH": _build_fund_info(
            fund_name="高热度TMT指数",
            index_code="IDX_HIGH",
            theme_infos=[_build_theme(sec_code="BK000388", sec_name="TMT", isshow=True)],
        ),
    }

    monkeypatch.setattr(service_module, "getSubAccountNoByName", lambda user, sub_account_name: "sub-001")
    monkeypatch.setattr(service_module, "get_sub_account_asset_by_name", lambda user, sub_account_name: [])
    monkeypatch.setattr(service_module, "has_buy_submission_on_dates", lambda *args, **kwargs: False)
    monkeypatch.setattr(service_module, "check_hqb_risk_allowed", lambda user, threshold=None: True)
    monkeypatch.setattr(service_module, "get_all_fund_info", lambda user, fund_code: fund_info_map[fund_code])
    monkeypatch.setattr(
        service_module,
        "get_latest_realtime_index_heat",
        lambda user, index_code, cache=None, range_type="w": heat_map.get(index_code),
    )
    monkeypatch.setattr(
        service_module,
        "commit_order",
        lambda user, sub_account_no, fund_code, amount: commit_calls.append((sub_account_no, fund_code, amount))
        or SimpleNamespace(amount=amount, busin_serial_no=f"order-{len(commit_calls):03d}"),
    )

    user = SimpleNamespace(account="13052919137")
    result = service_module.increase_gold_funds(
        user=user,
        sub_account_name="黄金多利初始化热度优先",
        amount=2000.0,
        init_amount=3000.0,
        fund_list=[
            {"fund_code": "LOW", "amount": 2000.0, "init_amount": 3000.0},
            {"fund_code": "HIGH", "amount": 2000.0, "init_amount": 3000.0},
        ],
        index_heat_filter_enabled=True,
    )

    assert result is True
    assert commit_calls == [("sub-001", "HIGH", 3000.0)]
