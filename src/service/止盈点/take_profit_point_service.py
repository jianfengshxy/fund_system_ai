# -*- coding: utf-8 -*-
"""
止盈点计算服务

按「实际执行策略」的优先级解析每只基金的止盈点：

  1. 基金级配置（任务 payload 中 fund_list[].stop_rate / fundcodelist[].stoprate）
     —— 只要该键存在即为已定义；留空（"" / None）表示按波动率口径止盈，同样优先于组合级
  2. 组合级配置（任务 payload 顶层的 stop_rate，目前仅黄金多利支持）
     —— 仅当基金级完全未定义（无 stop_rate 键）时才生效
  3. 策略内置动态值（波动率 clamp / 固定阈值）

未匹配到任何止盈任务时，仍按波动率默认口径给出参考止盈点，并在来源中标注。
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from src.API.登录接口.login import ensure_user_fresh
from src.common.constant import DEFAULT_USER
from src.common.logger import get_logger
from src.db.database_connection import DatabaseConnection
from src.service.公共服务.estimated_profit_service import calc_estimated_profit_rate
from src.service.公共服务.fund_theme_group_service import get_primary_theme
from src.service.基金信息.基金信息 import get_all_fund_info
from src.service.资产管理.get_fund_asset_detail import get_sub_account_asset_by_name

logger = get_logger(__name__)

# 单次请求内并发获取基金信息的线程数
TAKE_PROFIT_MAX_WORKERS = 6

STRATEGY_NAMES = {
    "src.task.optimal_profit.redeem": "最优止盈组合",
    "src.task.global_plans.redeem": "全局智能定投",
    "src.task.gold_duoli.redeem": "黄金多利组合",
    "src.task.custom_portfolio.redeem": "自定义组合",
    "src.task.jianlong.redeem": "见龙在田",
    "src.task.gold_dimension.redeem": "黄金异次元",
    "src.task.fixed_ratio_redeem.handler": "定投固定比率",
}

# 同一个组合存在多个止盈任务时的展示优先级（越靠前越优先）
HANDLER_PRIORITY = [
    "src.task.gold_duoli.redeem",
    "src.task.optimal_profit.redeem",
    "src.task.custom_portfolio.redeem",
    "src.task.jianlong.redeem",
    "src.task.gold_dimension.redeem",
    "src.task.global_plans.redeem",
    "src.task.fixed_ratio_redeem.handler",
]

SOURCE_FUND = "基金级配置"
SOURCE_FUND_VOLATILITY = "基金级配置(按波动率)"
SOURCE_PORTFOLIO = "组合级配置"
SOURCE_VOLATILITY = "波动率计算"
SOURCE_FIXED = "固定阈值"


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def _parse_payload(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return {}
    else:
        data = raw
    if not isinstance(data, dict):
        return {}
    nested = data.get("payload")
    return nested if isinstance(nested, dict) else data


def _gap_to_stop_rate(estimated_profit_rate: float, stop_rate: float) -> Optional[float]:
    """距离止盈点还需要的净值涨幅（%）。

    收益率以持仓成本为基准，不能直接相减：从当前收益率 p 涨到止盈率 s，
    净值需要上涨 (1 + s) / (1 + p) - 1。例如亏损 50% 时涨回 0% 需要上涨 100%。
    """
    current = 1 + float(estimated_profit_rate) / 100.0
    target = 1 + float(stop_rate) / 100.0
    if current <= 0:
        return None
    return round((target / current - 1) * 100, 2)


def _default_volatility_stop_rate(fund_type: str, volatility: float) -> float:
    """未配置策略时的默认口径，与黄金多利默认值一致。"""
    if fund_type == "000":
        return _clamp(volatility, 5.0, 10.0)
    return _clamp(volatility, 5.0, 15.0)


def _strategy_stop_rate(handler: Optional[str], fund_type: str, volatility: float) -> Tuple[float, str]:
    """各策略内置的止盈点计算方式。"""
    if handler == "src.task.jianlong.redeem":
        return _safe_float(os.environ.get("JIANLONG_PROFIT_THRESHOLD"), 5.0), SOURCE_FIXED
    if handler == "src.task.gold_dimension.redeem":
        return 1.0, SOURCE_FIXED
    if handler == "src.task.optimal_profit.redeem":
        if fund_type == "000":
            return _clamp(volatility, 3.0, 10.0), SOURCE_VOLATILITY
        return _clamp(volatility, 5.0, 15.0), SOURCE_VOLATILITY
    if handler == "src.task.gold_duoli.redeem":
        if fund_type == "000":
            return _clamp(volatility, 5.0, 10.0), SOURCE_VOLATILITY
        return _clamp(volatility, 5.0, 15.0), SOURCE_VOLATILITY
    if handler == "src.task.custom_portfolio.redeem":
        return _clamp(volatility, 5.0, 10.0), SOURCE_VOLATILITY
    if handler == "src.task.global_plans.redeem":
        return _clamp(volatility, 3.0, 10.0), SOURCE_VOLATILITY
    return _default_volatility_stop_rate(fund_type, volatility), SOURCE_VOLATILITY


class _TaskConfig:
    """止盈任务配置索引。"""

    def __init__(self) -> None:
        # 组合名 -> 关联的止盈任务
        self.portfolio_tasks: Dict[str, List[Dict[str, Any]]] = {}
        # 组合名 -> 组合级止盈配置
        self.portfolio_stop_rates: Dict[str, Dict[str, Any]] = {}
        # 基金代码 -> 基金级止盈配置列表
        self.fund_stop_rates: Dict[str, List[Dict[str, Any]]] = {}


def _load_task_config(user: Any) -> _TaskConfig:
    """加载当前账号下、已绑定组合的止盈任务。

    只保留 payload 中指定了组合名称（sub_account_name / sub_account_list）且
    归属当前账号的任务；未指定组合的止盈任务不参与展示。
    """
    cfg = _TaskConfig()
    rows = DatabaseConnection().execute_query(
        "SELECT task_name, handler, payload FROM scheduled_tasks "
        "WHERE is_deleted = 0 AND is_enabled = 1 AND handler LIKE %s ORDER BY task_name",
        ("%redeem%",),
    )

    account = str(getattr(user, "account", "") or "")
    for row in rows:
        handler = str(row.get("handler") or "").strip()
        task_name = str(row.get("task_name") or "")
        payload = _parse_payload(row.get("payload"))
        # 任务必须归属当前账号，避免同名组合串用其他账号的止盈配置
        if account and str(payload.get("account") or "") != account:
            continue
        task = {
            "task_name": task_name,
            "handler": handler,
            "strategy": STRATEGY_NAMES.get(handler, handler or "未知策略"),
        }

        portfolio_names: List[str] = []
        sub_account_name = payload.get("sub_account_name")
        if sub_account_name:
            portfolio_names.append(str(sub_account_name))
        for sub in payload.get("sub_account_list") or []:
            if isinstance(sub, dict) and sub.get("sub_account_name"):
                portfolio_names.append(str(sub["sub_account_name"]))
        # 未绑定组合的任务不参与展示
        if not portfolio_names:
            continue
        for name in portfolio_names:
            cfg.portfolio_tasks.setdefault(name, []).append(task)

        portfolio_stop_rate = _safe_float(payload.get("stop_rate"))
        if portfolio_stop_rate is not None:
            for name in portfolio_names:
                cfg.portfolio_stop_rates[name] = {"stop_rate": portfolio_stop_rate, **task}

        fund_items: List[Any] = []
        for key in ("fund_list", "funds", "fundcodelist"):
            items = payload.get(key)
            if isinstance(items, list):
                fund_items.extend(items)
        for fund in fund_items:
            if not isinstance(fund, dict):
                continue
            code = fund.get("fund_code") or fund.get("fundcode") or fund.get("FundCode") or fund.get("code")
            if not code:
                continue
            if "stop_rate" in fund:
                raw_stop_rate = fund.get("stop_rate")
            elif "stoprate" in fund:
                raw_stop_rate = fund.get("stoprate")
            else:
                # 基金级未定义 stop_rate，回退到组合级配置
                continue
            # 留空（"" / None）时记为 None，表示该基金按策略内置的波动率口径止盈
            cfg.fund_stop_rates.setdefault(str(code), []).append(
                {"stop_rate": _safe_float(raw_stop_rate), "portfolios": portfolio_names, **task}
            )

    return cfg


def _task_sort_key(task: Dict[str, Any]) -> int:
    handler = task.get("handler")
    try:
        return HANDLER_PRIORITY.index(handler)
    except ValueError:
        return len(HANDLER_PRIORITY)


def _resolve_stop_rate(
    cfg: _TaskConfig,
    portfolio_name: str,
    fund_code: str,
    fund_type: str,
    volatility: float,
) -> Tuple[float, str, Optional[Dict[str, Any]]]:
    """按 基金级 > 组合级 > 策略默认 的顺序解析止盈点。

    基金级 stop_rate 只要键存在即为已定义：留空（"" / None）表示按波动率口径止盈，
    仍优先于组合级配置。
    """
    candidates = cfg.fund_stop_rates.get(str(fund_code)) or []
    # 仅采用绑定当前组合的任务配置
    fund_config = next(
        (item for item in candidates if portfolio_name in item.get("portfolios", [])),
        None,
    )
    if fund_config:
        if fund_config["stop_rate"] is None:
            # 基金级显式留空：按策略内置的波动率口径止盈，且优先于组合级配置
            stop_rate, _ = _strategy_stop_rate(fund_config.get("handler"), fund_type, volatility)
            return stop_rate, SOURCE_FUND_VOLATILITY, fund_config
        return fund_config["stop_rate"], SOURCE_FUND, fund_config

    portfolio_config = cfg.portfolio_stop_rates.get(portfolio_name)
    if portfolio_config:
        return portfolio_config["stop_rate"], SOURCE_PORTFOLIO, portfolio_config

    tasks = sorted(cfg.portfolio_tasks.get(portfolio_name) or [], key=_task_sort_key)
    task = tasks[0] if tasks else None
    handler = task.get("handler") if task else None
    stop_rate, source = _strategy_stop_rate(handler, fund_type, volatility)
    return stop_rate, source, task


def get_take_profit_points(
    portfolio_name: str,
    user: Any = None,
    index_snapshot_getter: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    获取指定组合下每只基金的止盈点。

    Args:
        portfolio_name: 组合（子账户）名称
        user: 已登录用户，缺省时自动获取
        index_snapshot_getter: 可选的跟踪指数快照查询函数 (index_code, fund_code) -> dict

    Returns:
        {"portfolio_name", "items": [...], "strategies": [...]}
    """
    if user is None:
        user = ensure_user_fresh(DEFAULT_USER)

    assets = get_sub_account_asset_by_name(user, portfolio_name) or []
    cfg = _load_task_config(user)
    matched_tasks = sorted(cfg.portfolio_tasks.get(portfolio_name) or [], key=_task_sort_key)
    strategies = [
        {"task_name": t["task_name"], "handler": t["handler"], "strategy": t["strategy"]}
        for t in matched_tasks
    ]
    primary_task = matched_tasks[0] if matched_tasks else None

    def _build(asset) -> Optional[Dict[str, Any]]:
        fund_code = str(getattr(asset, "fund_code", "") or "")
        if not fund_code:
            return None

        fund_info = get_all_fund_info(user, fund_code)
        fund_type = str(getattr(fund_info, "fund_type", None) or getattr(asset, "fund_type", "") or "")
        volatility = _safe_float(getattr(fund_info, "volatility", None), 0.0) if fund_info else 0.0

        current_profit_rate = _safe_float(getattr(asset, "constant_profit_rate", None), 0.0) or 0.0
        estimated_profit_rate = current_profit_rate
        estimated_change = 0.0
        estimate_label = ""
        if fund_info:
            try:
                estimated_profit_rate, estimated_change, estimate_label = calc_estimated_profit_rate(
                    current_profit_rate, fund_info
                )
            except Exception as exc:  # 估值失败不影响止盈点展示
                logger.warning(f"[止盈点] {fund_code} 预估收益率计算失败: {exc}")
                estimated_profit_rate = current_profit_rate

        stop_rate, source, task = _resolve_stop_rate(cfg, portfolio_name, fund_code, fund_type, volatility)
        strategy = task.get("strategy") if task else "未配置止盈任务"

        # 主题与跟踪指数信息，保持与组合看板一致
        theme_info = get_primary_theme(fund_info) if fund_info else None
        index_snapshot = None
        if index_snapshot_getter:
            try:
                index_snapshot = index_snapshot_getter(getattr(fund_info, "index_code", None), fund_code)
            except Exception as exc:  # 指数快照失败不影响止盈点展示
                logger.warning(f"[止盈点] {fund_code} 指数快照获取失败: {exc}")

        return {
            "fund_code": fund_code,
            "fund_name": getattr(fund_info, "fund_name", None) or getattr(asset, "fund_name", ""),
            "fund_type": fund_type,
            "asset_value": _safe_float(getattr(asset, "asset_value", None), 0.0),
            "hold_profit_rate": _safe_float(getattr(asset, "hold_profit_rate", None), 0.0),
            "constant_profit_rate": current_profit_rate,
            "estimated_profit_rate": round(float(estimated_profit_rate), 2),
            "estimated_change": round(float(estimated_change or 0.0), 2),
            "estimate_label": estimate_label,
            "volatility": round(float(volatility or 0.0), 2),
            "stop_rate": round(float(stop_rate), 2),
            "stop_rate_source": source,
            "strategy": strategy,
            "task_name": task.get("task_name") if task else None,
            "primary_theme_code": theme_info[0] if theme_info else None,
            "primary_theme_name": theme_info[1] if theme_info else None,
            "tracked_index_code": (index_snapshot or {}).get("index_code"),
            "tracked_index_name": (index_snapshot or {}).get("index_name"),
            "latest_heat_score": _safe_float((index_snapshot or {}).get("heat_score"), None),
            "reached": float(estimated_profit_rate) >= float(stop_rate),
            "gap": _gap_to_stop_rate(estimated_profit_rate, stop_rate),
        }

    items: List[Dict[str, Any]] = []
    if assets:
        with ThreadPoolExecutor(max_workers=TAKE_PROFIT_MAX_WORKERS) as executor:
            futures = [executor.submit(_build, asset) for asset in assets]
            for future in as_completed(futures):
                try:
                    item = future.result()
                except Exception as exc:  # 单只基金失败不影响整体
                    logger.warning(f"[止盈点] 计算失败: {exc}")
                    continue
                if item:
                    items.append(item)

    items.sort(key=lambda row: row.get("asset_value") or 0.0, reverse=True)

    return {
        "portfolio_name": portfolio_name,
        "items": items,
        "strategies": strategies,
        "primary_strategy": (
            {"task_name": primary_task["task_name"], "handler": primary_task["handler"], "strategy": primary_task["strategy"]}
            if primary_task
            else None
        ),
    }
