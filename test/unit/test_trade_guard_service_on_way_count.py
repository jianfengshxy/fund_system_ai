from __future__ import annotations

import datetime
from types import SimpleNamespace


def _build_trade(
    *,
    fund_code: str = "021031",
    app_state_text: str = "已受理(无需支付)",
    business_type: str = "转入投资账户",
    strike_start_date: str = "2026-11-06 20:58:39",
):
    return SimpleNamespace(
        fund_code=fund_code,
        app_state_text=app_state_text,
        status=app_state_text,
        business_type=business_type,
        display_business_code=None,
        strike_start_date=strike_start_date,
        apply_work_day=strike_start_date,
        cash_bag_app_time=strike_start_date,
        raw={},
    )


def test_has_buy_submission_on_dates_falls_back_to_asset_on_way_count(monkeypatch):
    from src.service.common import trade_guard_service as service_module

    late_trade = _build_trade()
    asset = SimpleNamespace(
        fund_code="021031",
        fund_name="汇添富国证港股通创新药ETF发起式联接C",
        on_way_transaction_count=1,
        available_vol=0.0,
        asset_value=0.0,
    )

    monkeypatch.setattr(
        service_module,
        "get_trades_list",
        lambda *args, **kwargs: [late_trade],
    )
    monkeypatch.setattr(
        service_module,
        "get_asset_list_of_sub",
        lambda user, sub_account_no: [asset],
    )

    result = service_module.has_buy_submission_on_dates(
        user=SimpleNamespace(account="13052919137"),
        sub_account_no="10005780",
        fund_code="021031",
        trans_date=datetime.date(2026, 11, 6),
    )

    assert result is asset


def test_has_buy_submission_on_dates_ignores_failed_trade(monkeypatch):
    """失败的交易（受理失败(支付失败)）不构成有效提交，不应阻断次日补投。"""
    from src.service.common import trade_guard_service as service_module

    failed_trade = _build_trade(
        fund_code="012734",
        app_state_text="受理失败(支付失败)",
        business_type="活期宝转入基金",
        strike_start_date="2026-11-27 14:51:09",
    )

    monkeypatch.setattr(
        service_module,
        "get_trades_list",
        lambda *args, **kwargs: [failed_trade],
    )
    monkeypatch.setattr(
        service_module,
        "get_asset_list_of_sub",
        lambda user, sub_account_no: [
            SimpleNamespace(
                fund_code="012734",
                fund_name="测试基金",
                on_way_transaction_count=1,
                available_vol=0.0,
                asset_value=0.0,
            )
        ],
    )

    result = service_module.has_buy_submission_on_dates(
        user=SimpleNamespace(account="13052919137"),
        sub_account_no="10005780",
        fund_code="012734",
        trans_date=datetime.date(2026, 11, 27),
    )

    assert result is None


def test_has_buy_submission_on_dates_ignores_canceled_trade_even_if_asset_is_on_way(monkeypatch):
    """撤回交易不构成有效提交，不应再被资产在途数误判为在途。"""
    from src.service.common import trade_guard_service as service_module

    canceled_trade = _build_trade(
        fund_code="012735",
        app_state_text="已撤单",
        business_type="活期宝转入基金",
        strike_start_date="2026-11-27 10:21:09",
    )

    monkeypatch.setattr(
        service_module,
        "get_trades_list",
        lambda *args, **kwargs: [canceled_trade],
    )
    monkeypatch.setattr(
        service_module,
        "get_asset_list_of_sub",
        lambda user, sub_account_no: [
            SimpleNamespace(
                fund_code="012735",
                fund_name="测试基金",
                on_way_transaction_count=1,
                available_vol=0.0,
                asset_value=0.0,
            )
        ],
    )

    result = service_module.has_buy_submission_on_dates(
        user=SimpleNamespace(account="13052919137"),
        sub_account_no="10005780",
        fund_code="012735",
        trans_date=datetime.date(2026, 11, 27),
    )

    assert result is None


def test_has_buy_submission_on_dates_counts_successful_trade(monkeypatch):
    """成功的交易仍应被识别为有效提交。"""
    from src.service.common import trade_guard_service as service_module

    successful_trade = _build_trade(
        fund_code="004371",
        app_state_text="申请成功",
        business_type="卖出回活期宝(极速)",
        strike_start_date="2026-11-27 14:59:04",
    )

    monkeypatch.setattr(
        service_module,
        "get_trades_list",
        lambda *args, **kwargs: [successful_trade],
    )
    monkeypatch.setattr(
        service_module,
        "get_asset_list_of_sub",
        lambda user, sub_account_no: [],
    )

    result = service_module.has_buy_submission_on_dates(
        user=SimpleNamespace(account="13052919137"),
        sub_account_no="10005780",
        fund_code="004371",
        trans_date=datetime.date(2026, 11, 27),
    )

    assert result is successful_trade
