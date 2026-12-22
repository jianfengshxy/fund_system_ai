import sys
import os

# 获取项目根目录路径
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# 如果项目根目录不在Python路径中，则添加
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.common.logger import get_logger
from src.common.constant import (
    RS_FUND_TYPE_INDEX,
    RS_FUND_TYPE_STOCK,
    RS_FUND_TYPE_MIXED,
    RS_SUB_FUND_TYPE_INDEX_EQUITY,
    describe_rs_fund_type,
    describe_rs_sub_fund_type,
)
import datetime
from typing import Optional, List, Dict, Tuple

from src.domain.user.User import User
from src.service.资产管理.get_fund_asset_detail import get_sub_account_asset_by_name
from src.API.组合管理.SubAccountMrg import getSubAccountNoByName
from src.service.交易管理.购买基金 import commit_order
from src.service.公共服务.trade_guard_service import has_buy_submission_on_dates
from src.service.基金信息.基金信息 import get_all_fund_info
from src.service.公共服务.nav_gate_service import nav5_gate
from src.service.公共服务.estimated_profit_service import calc_estimated_profit_rate
from src.service.公共服务.risk_control_service import check_hqb_risk_allowed
from src.service.公共服务.fund_theme_group_service import (
    get_primary_theme as _shared_get_primary_theme,
    get_theme_group_key_and_label,
)
from src.service.公共服务.index_heat_service import (
    get_latest_realtime_index_heat,
    get_index_main_net_inflow_filter_snapshot,
    get_latest_realtime_index_main_net_inflow,
)
from src.service.公共服务.theme_heat_service import (
    get_latest_realtime_theme_heat,
    get_latest_realtime_theme_flow,
    get_theme_flow_filter_snapshot,
)

logger = get_logger(__name__)

HQB_NEW_POSITION_THRESHOLD = 20.0
INDEX_HEAT_FILTER_MIN = 20.0
INDEX_HEAT_FILTER_MAX = 100.0
INDEX_MAIN_NET_INFLOW_MIN = 50_000_000.0
INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW = 10
INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS = 5
INDEX_MAIN_NET_INFLOW_SUM_WINDOW = 3
INDEX_MAIN_NET_INFLOW_SUM_MIN = 50_000_000.0

# 黄金多利资金面过滤当前只支持：
# 1. A 股权益指数基金（000001）
# 2. 主动权益基金（001/002）通过 BK 主题口径过滤
MARKET_HEAT_SUPPORTED_THEME_FUND_TYPES = frozenset({
    RS_FUND_TYPE_STOCK,
    RS_FUND_TYPE_MIXED,
})
MARKET_HEAT_SUPPORTED_INDEX_SUB_TYPES = frozenset({
    RS_SUB_FUND_TYPE_INDEX_EQUITY,
})


def _get_primary_theme(fund_info) -> Optional[tuple]:
    return _shared_get_primary_theme(fund_info)


def _get_fund_type_code(fund_info) -> str:
    return str(getattr(fund_info, "fund_type", "") or "").strip()


def _get_fund_sub_type_code(fund_info) -> str:
    return str(getattr(fund_info, "fund_sub_type", "") or "").strip()


def _get_fund_type_label(fund_type: str) -> str:
    return describe_rs_fund_type(fund_type)


def _get_fund_sub_type_label(fund_sub_type: str) -> str:
    return describe_rs_sub_fund_type(fund_sub_type)


def _format_fund_type_summary(fund_info) -> str:
    fund_type = _get_fund_type_code(fund_info)
    fund_sub_type = _get_fund_sub_type_code(fund_info)
    return (
        f"fund_type={fund_type or '-'}({_get_fund_type_label(fund_type)}), "
        f"fund_sub_type={fund_sub_type or '-'}({_get_fund_sub_type_label(fund_sub_type)})"
    )


def _resolve_market_signal_target(fund_info) -> tuple[Optional[Dict[str, str]], Optional[str]]:
    if not fund_info:
        return None, "基金信息为空"

    fund_type = _get_fund_type_code(fund_info)
    fund_sub_type = _get_fund_sub_type_code(fund_info)
    index_code = str(getattr(fund_info, "index_code", "") or "").strip()

    if fund_type == RS_FUND_TYPE_INDEX:
        if not index_code:
            return None, f"指数基金缺少 index_code，{_format_fund_type_summary(fund_info)}"
        if fund_sub_type not in MARKET_HEAT_SUPPORTED_INDEX_SUB_TYPES:
            return None, (
                "指数子类型暂不支持黄金多利资金面过滤，"
                f"{_format_fund_type_summary(fund_info)}，index_code={index_code}"
            )
        return {
            "target_type": "index",
            "target_code": index_code,
            "target_label": index_code,
        }, None

    if fund_type in MARKET_HEAT_SUPPORTED_THEME_FUND_TYPES:
        primary_theme = _get_primary_theme(fund_info)
        if primary_theme:
            theme_code = str(primary_theme[0] or "").strip()
            theme_name = str(primary_theme[1] or "").strip()
            if theme_code:
                return {
                    "target_type": "theme",
                    "target_code": theme_code,
                    "target_label": f"{theme_name or theme_code}({theme_code})" if theme_name else theme_code,
                }, None
        return None, f"主动权益基金缺少可用主题映射，{_format_fund_type_summary(fund_info)}"

    return None, f"基金类型暂不支持黄金多利资金面过滤，{_format_fund_type_summary(fund_info)}"


def _should_skip_market_heat_filter(reason: Optional[str]) -> bool:
    if not reason:
        return False
    return "暂不支持黄金多利资金面过滤" in reason

def increase_gold_funds(
    user: User,
    sub_account_name: str,
    amount: float = 2000.0,
    init_amount: Optional[float] = None,
    fund_list: Optional[List[Dict]] = None,
    limit: Optional[float] = None,
    total_limit: Optional[float] = None,
    hqb_ratio_limit_enabled: bool = True,
    index_heat_filter_enabled: bool = False,
) -> bool:
    """
    黄金多利组合加仓逻辑：
    只有收益率小于-1.0% 且 没有在途交易 就买入指定基金
    """
    logger.info(f"开始执行组合加仓检查，组合: {sub_account_name}", extra={"account": user.account, "sub_account_name": sub_account_name, "action": "gold_increase"})

    def _safe_float(value, default: float = 0.0) -> float:
        try:
            if value is None:
                return default
            return float(value)
        except Exception:
            return default

    def _normalize_limit(raw_limit, default_val: Optional[float] = None) -> Optional[float]:
        if raw_limit in (None, ""):
            return default_val
        try:
            return float(raw_limit)
        except Exception:
            return default_val

    def _normalize_optional_bool(raw_value) -> Optional[bool]:
        if raw_value in (None, ""):
            return None
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, (int, float)):
            return bool(raw_value)
        text = str(raw_value).strip().lower()
        if text in {"true", "1", "yes", "y", "on"}:
            return True
        if text in {"false", "0", "no", "n", "off"}:
            return False
        return None

    def _get_asset_limit_metric(asset) -> float:
        # 只使用资产值进行上限检查，忽略浮动盈亏
        asset_value = _safe_float(getattr(asset, "asset_value", 0.0), 0.0)
        return asset_value

    def _log_decision(
        *,
        fund_code: str,
        fund_name: str,
        conclusion: str,
        reason: str,
        estimated_profit_rate: Optional[float] = None,
    ) -> None:
        """输出单只基金的最终判定结论，统一前缀 [加仓判定]，便于日志检索。

        conclusion: 买入 / 跳过
        reason:     具体被哪一道门槛拦住，或放行依据
        """
        rate_part = f"预估收益率={estimated_profit_rate:.2f}% | " if estimated_profit_rate is not None else ""
        logger.info(
            f"[加仓判定] {fund_name}({fund_code}) {rate_part}结论={conclusion} | 原因={reason}",
            extra={"fund_code": fund_code, "action": "gold_increase_decision", "conclusion": conclusion},
        )

    fund_info_cache: Dict[str, Optional[object]] = {}

    def _get_cached_fund_info(fund_code: str):
        if not fund_code:
            return None
        if fund_code not in fund_info_cache:
            fund_info_cache[fund_code] = get_all_fund_info(user, fund_code)
        return fund_info_cache[fund_code]

    def _get_group_key_and_label(fund_info) -> tuple[Optional[str], Optional[str]]:
        group_key, group_label = get_theme_group_key_and_label(fund_info)
        return group_key, group_label

    def _resolve_buy_amount(
        *,
        fund_code: str,
        fund_name: str,
        fund_info,
        estimated_profit_rate: float,
        base_amt: float,
        buy_context: str,
    ) -> tuple[float, str]:
        # 新分段口径：
        # 0) 只要预估收益率低于 -1% 进入加仓候选，就必须先通过 nav5_gate（站上 5 日均线）
        # 1) (-1, -5]   -> 1 倍
        # 2) (-5, -10]  -> 2 倍
        # 3) < -10      -> 在已通过 nav5_gate 的前提下，仍需资金热度过滤开关开启且通过三层净流入过滤，方可 3 倍
        # 返回值第二项是判定原因，供调用方输出 [加仓判定] 结论日志。
        if estimated_profit_rate >= -1.0:
            return 0.0, "预估收益率未低于 -1.0%，不触发加仓"
        if not nav5_gate(fund_info, fund_name, fund_code, logger):
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) 预估收益率 {estimated_profit_rate:.2f}% 已触发加仓档位，"
                f"但未站上 5 日均线，继续等待"
            )
            return 0.0, "未站上 5 日均线（估值/净值 <= 5日均值），各档位加仓继续等待"
        if estimated_profit_rate >= -5.0:
            return float(base_amt), "1 倍加仓（回撤 -1% ~ -5%）"
        if estimated_profit_rate >= -10.0:
            return float(base_amt) * 2.0, "2 倍加仓（回撤 -5% ~ -10%）"

        if not _get_effective_index_heat_filter_enabled(fund_code):
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) 回撤 {estimated_profit_rate:.2f}% 低于 -10%，"
                f"但资金热度过滤器未开启，放弃 3 倍加仓"
            )
            return 0.0, "资金热度过滤器未开启（index_heat_filter_enabled=false），放弃 3 倍加仓"

        heat_ok, heat_reason = _passes_market_heat_filter(
            fund_code=fund_code,
            fund_name=fund_name,
            fund_info=fund_info,
            buy_context=buy_context,
        )
        if not heat_ok:
            return 0.0, f"资金面过滤拦截：{heat_reason}，3 倍加仓放弃"

        return float(base_amt) * 3.0, "3 倍加仓（资金面过滤已放行）"

    # 获取子账户编号
    sub_account_no = getSubAccountNoByName(user, sub_account_name)
    if not sub_account_no:
        logger.error(f"未找到组合 {sub_account_name} 的账号")
        return False

    portfolio_limit = _normalize_limit(limit)
    normalized_funds: List[Dict] = []
    if isinstance(fund_list, list) and fund_list:
        for item in fund_list:
            if not isinstance(item, dict):
                continue
            fund_code = item.get("fund_code") or item.get("fundcode") or item.get("FundCode") or item.get("code")
            if not fund_code:
                continue
            try:
                # 加仓金额（amount）计算规则：
                # - 优先使用基金级别 amount（fund_list 每个 item 内配置）
                # - 若基金级别未配置，则使用组合级别 amount（函数入参 amount）
                fund_amount = float(item.get("amount", amount))
            except Exception:
                fund_amount = amount

            # 初始化建仓金额（init_amount）计算规则（用于“未持有时的首次买入”）：
            # 1) 基金级别 init_amount 优先（兼容键 init_amount / initAmount）
            # 2) 若基金级别未配置，则使用组合级别 init_amount（函数入参 init_amount，来自 payload）
            # 3) 若两者都未配置，为保持兼容：init_amount 取“最终生效的 amount”
            #    - 即：基金级别 amount（如有）优先，否则组合级别 amount
            if "init_amount" in item:
                raw_init_amount = item.get("init_amount")
            elif "initAmount" in item:
                raw_init_amount = item.get("initAmount")
            else:
                raw_init_amount = None
            if raw_init_amount not in (None, ""):
                try:
                    fund_init_amount = float(raw_init_amount)
                except Exception:
                    fund_init_amount = fund_amount
            elif init_amount not in (None, ""):
                try:
                    fund_init_amount = float(init_amount)
                except Exception:
                    fund_init_amount = fund_amount
            else:
                fund_init_amount = fund_amount
            # 单基金持仓上限（limit）优先级规则：
            # 1) 基金级别 limit 优先（fund_list 每个 item 内配置）
            # 2) 若基金级别未配置或解析失败，则使用组合级别 limit（函数入参 limit）
            resolved_limit = portfolio_limit
            if "limit" in item:
                resolved_limit = _normalize_limit(item.get("limit"), portfolio_limit)
            fund_index_heat_filter_enabled = _normalize_optional_bool(
                item.get("index_heat_filter_enabled")
            )
            normalized_funds.append({
                "fund_code": str(fund_code),
                "amount": fund_amount,
                "init_amount": fund_init_amount,
                # 没有配置limit时返回None，表示不做限制
                "limit": resolved_limit,
                "index_heat_filter_enabled": fund_index_heat_filter_enabled,
            })

    # if not normalized_funds:
    #     normalized_funds = [{"fund_code": "021740", "amount": amount, "limit": None}]
    normalized_fund_map = {item["fund_code"]: item for item in normalized_funds}

    def _has_pending_trade(fund_code: str) -> bool:
        if fund_code in pending_trade_cache:
            return pending_trade_cache[fund_code]
        fi = _get_cached_fund_info(fund_code)
        nav_date_str = getattr(fi, "nav_date", None) if fi else None
        if nav_date_str:
            try:
                prev_trade_day = datetime.datetime.strptime(str(nav_date_str), "%Y-%m-%d").date()
            except Exception:
                prev_trade_day = None
        else:
            prev_trade_day = None
        
        # 步骤1: 检查上一个交易日是否有有效买入/定投
        prev_trade_record = has_buy_submission_on_dates(user, sub_account_no, fund_code, prev_trade_day)
        if prev_trade_record:
            state = getattr(prev_trade_record, "app_state_text", None) or getattr(prev_trade_record, "status", None)
            logger.info(f"[在途检查] 基金 {fund_code} 上一个交易日({nav_date_str})已有有效交易（状态={state}），跳过加仓")
            pending_trade_cache[fund_code] = True
            return True
        
        # 步骤2: 检查今天是否有有效买入/定投（当日不重复交易）
        today = datetime.date.today()
        today_trade_record = has_buy_submission_on_dates(user, sub_account_no, fund_code, today)
        if today_trade_record:
            state = getattr(today_trade_record, "app_state_text", None) or getattr(today_trade_record, "status", None)
            logger.info(f"[在途检查] 基金 {fund_code} 今日({today})已有有效交易（状态={state}），跳过加仓")
            pending_trade_cache[fund_code] = True
            return True
        
        logger.info(f"[在途检查] 基金 {fund_code} nav_date={nav_date_str}, prev_trade_day={prev_trade_day}, 查询结果: 无交易")
        pending_trade_cache[fund_code] = False
        return False
        
    def _get_fund_name(fund_code: str) -> str:
        fi = _get_cached_fund_info(fund_code)
        return getattr(fi, "fund_name", "") if fi else ""

    # 获取持仓并建立有效持仓索引
    user_assets = get_sub_account_asset_by_name(user, sub_account_name)
    asset_dict = {}
    if user_assets:
        for asset in user_assets:
            try:
                vol = float(getattr(asset, 'available_vol', 0) or 0)
                val = float(getattr(asset, 'asset_value', 0) or 0)
                if vol > 0.01 or val > 1.0: 
                    asset_dict[asset.fund_code] = asset
            except:
                pass

    buy_triggered = False
    
    # 建立 payload 中基金的 amount 映射，用于加仓时取金额
    payload_amt_dict = {f["fund_code"]: f["amount"] for f in normalized_funds}
    payload_limit_dict = {f["fund_code"]: f.get("limit") for f in normalized_funds}
    payload_index_heat_filter_dict = {
        f["fund_code"]: f.get("index_heat_filter_enabled") for f in normalized_funds
    }
    total_limit = _normalize_limit(total_limit)
    fund_metric_dict = {f_code: _get_asset_limit_metric(asset) for f_code, asset in asset_dict.items()}
    total_metric = sum(fund_metric_dict.values())
    pending_trade_cache: Dict[str, bool] = {}
    index_heat_cache: Dict[str, Optional[float]] = {}
    index_main_net_inflow_cache: Dict[str, Optional[float]] = {}
    index_main_net_inflow_snapshot_cache: Dict[str, Dict] = {}
    theme_heat_cache: Dict[str, Optional[float]] = {}
    theme_flow_cache: Dict[str, Optional[float]] = {}
    theme_flow_snapshot_cache: Dict[str, Dict] = {}
    theme_detail_snapshot_cache: Dict[str, Dict] = {}

    def _get_effective_fund_limit(fund_code: str) -> Optional[float]:
        if not fund_limit_enabled_by_hqb_ratio:
            return None
        fund_limit = payload_limit_dict.get(fund_code)
        if fund_limit is not None:
            return fund_limit
        return portfolio_limit

    def _get_effective_index_heat_filter_enabled(fund_code: str) -> bool:
        fund_level_switch = payload_index_heat_filter_dict.get(fund_code)
        if fund_level_switch is not None:
            return bool(fund_level_switch)
        return index_heat_filter_enabled

    def _get_latest_realtime_index_heat(index_code: str) -> Optional[float]:
        try:
            return get_latest_realtime_index_heat(user, index_code, cache=index_heat_cache)
        except Exception as exc:
            logger.warning(f"获取指数 {index_code} 实时资金热度失败: {exc}")
            index_heat_cache[index_code] = None
            return None

    def _get_latest_realtime_index_main_net_inflow(index_code: str) -> Optional[float]:
        try:
            return get_latest_realtime_index_main_net_inflow(
                user,
                index_code,
                cache=index_main_net_inflow_cache,
            )
        except Exception as exc:
            logger.warning(f"获取指数 {index_code} 实时主力净流入失败: {exc}")
            index_main_net_inflow_cache[index_code] = None
            return None

    def _get_index_main_net_inflow_filter_snapshot(index_code: str) -> Optional[Dict]:
        try:
            return get_index_main_net_inflow_filter_snapshot(
                user,
                index_code,
                cache=index_main_net_inflow_snapshot_cache,
                positive_days_window=INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW,
                min_positive_days=INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS,
                inflow_sum_window=INDEX_MAIN_NET_INFLOW_SUM_WINDOW,
            )
        except Exception as exc:
            logger.warning(f"获取指数 {index_code} 净流入趋势快照失败: {exc}")
            index_main_net_inflow_snapshot_cache[index_code] = None
            return None

    def _get_latest_realtime_theme_heat(theme_code: str) -> Optional[float]:
        try:
            return get_latest_realtime_theme_heat(
                user,
                theme_code,
                cache=theme_heat_cache,
                snapshot_cache=theme_detail_snapshot_cache,
            )
        except Exception as exc:
            logger.warning(f"获取主题 {theme_code} 实时资金热度失败: {exc}")
            theme_heat_cache[theme_code] = None
            return None

    def _get_latest_realtime_theme_flow(theme_code: str) -> Optional[float]:
        try:
            return get_latest_realtime_theme_flow(
                user,
                theme_code,
                cache=theme_flow_cache,
                snapshot_cache=theme_detail_snapshot_cache,
            )
        except Exception as exc:
            logger.warning(f"获取主题 {theme_code} 实时净流入失败: {exc}")
            theme_flow_cache[theme_code] = None
            return None

    def _get_theme_flow_filter_snapshot(theme_code: str) -> Optional[Dict]:
        try:
            return get_theme_flow_filter_snapshot(
                theme_code,
                user=user,
                cache=theme_flow_snapshot_cache,
                snapshot_cache=theme_detail_snapshot_cache,
                positive_days_window=INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW,
                min_positive_days=INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS,
                inflow_sum_window=INDEX_MAIN_NET_INFLOW_SUM_WINDOW,
            )
        except Exception as exc:
            logger.warning(f"获取主题 {theme_code} 净流入趋势快照失败: {exc}")
            theme_flow_snapshot_cache[theme_code] = None
            return None

    def _get_market_signal_target(fund_info) -> Optional[Dict[str, str]]:
        target, _ = _resolve_market_signal_target(fund_info)
        return target

    def _get_candidate_heat_score(fund_info) -> Optional[float]:
        target = _get_market_signal_target(fund_info)
        if not target:
            return None
        if target["target_type"] == "index":
            return _get_latest_realtime_index_heat(target["target_code"])
        return _get_latest_realtime_theme_heat(target["target_code"])

    def _build_init_candidate(fund_item: Dict, order_index: int) -> Dict:
        fund_code = fund_item["fund_code"]
        fund_info = _get_cached_fund_info(fund_code)
        fund_name = getattr(fund_info, "fund_name", "") or _get_fund_name(fund_code)
        group_key, group_label = _get_group_key_and_label(fund_info)
        heat_score = _get_candidate_heat_score(fund_info)
        return {
            "fund_code": fund_code,
            "fund_name": fund_name,
            "group_key": group_key,
            "group_label": group_label,
            "order_index": order_index,
            "heat_score": heat_score,
        }

    def _should_replace_init_theme_candidate(current: Dict, existing: Dict) -> bool:
        current_heat = current.get("heat_score")
        existing_heat = existing.get("heat_score")
        if current_heat is not None and existing_heat is not None and abs(current_heat - existing_heat) > 1e-9:
            return current_heat > existing_heat
        if current_heat is not None and existing_heat is None:
            return True
        if current_heat is None and existing_heat is not None:
            return False

        return int(current.get("order_index", 10**9)) < int(existing.get("order_index", 10**9))

    def _get_post_add_estimated_profit_rate(candidate: Dict) -> Optional[float]:
        candidate_asset_value = candidate.get("asset_value")
        candidate_estimated_profit_rate = candidate.get("estimated_profit_rate")
        candidate_buy_amount = candidate.get("buy_amount")
        if (
            candidate_asset_value is None
            or candidate_estimated_profit_rate is None
            or candidate_buy_amount is None
        ):
            return None

        estimated_profit_rate = float(candidate_estimated_profit_rate)
        asset_value = float(candidate_asset_value)
        buy_amount = float(candidate_buy_amount)
        nav_profit_ratio = 1.0 + (estimated_profit_rate / 100.0)
        if nav_profit_ratio <= 1e-9:
            return None

        cost_basis = asset_value / nav_profit_ratio
        profit_amount = asset_value - cost_basis
        post_add_cost_basis = cost_basis + buy_amount
        if post_add_cost_basis <= 1e-9:
            return None

        return (profit_amount / post_add_cost_basis) * 100.0

    def _should_replace_increase_theme_candidate(current: Dict, existing: Dict) -> bool:
        current_post_add_profit_rate = _get_post_add_estimated_profit_rate(current)
        existing_post_add_profit_rate = _get_post_add_estimated_profit_rate(existing)
        if (
            current_post_add_profit_rate is not None
            and existing_post_add_profit_rate is not None
            and abs(current_post_add_profit_rate - existing_post_add_profit_rate) > 1e-9
        ):
            return current_post_add_profit_rate > existing_post_add_profit_rate
        if current_post_add_profit_rate is not None and existing_post_add_profit_rate is None:
            return True
        if current_post_add_profit_rate is None and existing_post_add_profit_rate is not None:
            return False

        current_estimated_profit_rate = current.get("estimated_profit_rate")
        existing_estimated_profit_rate = existing.get("estimated_profit_rate")
        if (
            current_estimated_profit_rate is not None
            and existing_estimated_profit_rate is not None
            and abs(current_estimated_profit_rate - existing_estimated_profit_rate) > 1e-9
        ):
            return current_estimated_profit_rate > existing_estimated_profit_rate

        current_asset_value = current.get("asset_value")
        existing_asset_value = existing.get("asset_value")
        if (
            current_asset_value is not None
            and existing_asset_value is not None
            and abs(current_asset_value - existing_asset_value) > 1e-9
        ):
            return current_asset_value < existing_asset_value

        return int(current.get("order_index", 10**9)) < int(existing.get("order_index", 10**9))

    def _passes_market_heat_filter(
        *,
        fund_code: str,
        fund_name: str,
        fund_info,
        buy_context: str,
    ) -> Tuple[bool, str]:
        if not _get_effective_index_heat_filter_enabled(fund_code):
            return True, "资金面过滤未开启"

        if not fund_info:
            logger.info(f"持仓基金 {fund_name}({fund_code}) 未获取到基金信息，资金面过滤放行（无数据）")
            return True, "未获取到基金信息，放行"

        target, target_skip_reason = _resolve_market_signal_target(fund_info)
        if not target:
            if _should_skip_market_heat_filter(target_skip_reason):
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【放行】："
                    f"该基金不适用资金面判断，{target_skip_reason}"
                )
                return True, f"不适用资金面判断（{target_skip_reason}）"
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【拦截】："
                f"{target_skip_reason or '无有效指数/主题资金面目标'}"
            )
            return False, f"{target_skip_reason or '无有效指数/主题资金面目标'}"

        target_type = target["target_type"]
        target_code = target["target_code"]
        target_label = target["target_label"]

        if target_type == "index":
            latest_heat_score = _get_latest_realtime_index_heat(target_code)
            latest_flow = _get_latest_realtime_index_main_net_inflow(target_code)
            inflow_snapshot = _get_index_main_net_inflow_filter_snapshot(target_code)
            flow_label = "main_net_inflow"
            trend_label = "主力净流入"
        else:
            latest_heat_score = _get_latest_realtime_theme_heat(target_code)
            latest_flow = _get_latest_realtime_theme_flow(target_code)
            inflow_snapshot = _get_theme_flow_filter_snapshot(target_code)
            flow_label = "flow"
            trend_label = "净流入"

        if latest_flow is not None and latest_flow < INDEX_MAIN_NET_INFLOW_MIN:
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【拦截】："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"{flow_label}={latest_flow:.2f} < {INDEX_MAIN_NET_INFLOW_MIN:.2f}"
            )
            return False, (
                f"当日{trend_label}={latest_flow / 1e8:.2f}亿 < 阈值"
                f"{INDEX_MAIN_NET_INFLOW_MIN / 1e8:.2f}亿（{target_code}）"
            )

        if target_type == "theme" and latest_flow is None:
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【拦截】："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"{flow_label}=-，缺少当日净流入数据"
            )
            return False, f"缺少当日{trend_label}数据（{target_code}）"

        if (
            target_type == "theme"
            and latest_flow is not None
            and latest_flow >= INDEX_MAIN_NET_INFLOW_MIN
            and not inflow_snapshot
        ):
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) {buy_context} 未通过净流入趋势过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}，"
                f"缺少历史净流入快照"
            )
            return False, f"缺少历史{trend_label}快照（{target_code}）"

        if inflow_snapshot and latest_flow is not None and latest_flow >= INDEX_MAIN_NET_INFLOW_MIN:
            positive_days_available = bool(inflow_snapshot.get("positive_days_available"))
            positive_days_count = int(inflow_snapshot.get("positive_days_count") or 0)
            positive_days_window = int(
                inflow_snapshot.get("positive_days_window") or INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW
            )
            min_positive_days = int(
                inflow_snapshot.get("min_positive_days") or INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS
            )
            if target_type == "theme" and not positive_days_available:
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 未通过净流入趋势过滤："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                    f"最近{positive_days_window}个交易日{trend_label}数据不足"
                )
                return False, f"最近{positive_days_window}日{trend_label}数据不足（{target_code}）"
            if positive_days_available and positive_days_count < min_positive_days:
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 未通过净流入趋势过滤："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                    f"最近{positive_days_window}个交易日{trend_label}为正天数={positive_days_count} < {min_positive_days}"
                )
                return False, (
                    f"最近{positive_days_window}日{trend_label}为正天数={positive_days_count}"
                    f" < {min_positive_days}（{target_code}）"
                )

            inflow_sum_available = bool(inflow_snapshot.get("inflow_sum_available"))
            recent_inflow_sum = inflow_snapshot.get("recent_inflow_sum")
            inflow_sum_window = int(
                inflow_snapshot.get("inflow_sum_window") or INDEX_MAIN_NET_INFLOW_SUM_WINDOW
            )
            if target_type == "theme" and not inflow_sum_available:
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 未通过净流入趋势过滤："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                    f"最近{inflow_sum_window}个交易日{trend_label}数据不足"
                )
                return False, f"最近{inflow_sum_window}日{trend_label}数据不足（{target_code}）"
            if (
                inflow_sum_available
                and recent_inflow_sum is not None
                and float(recent_inflow_sum) < INDEX_MAIN_NET_INFLOW_SUM_MIN
            ):
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 未通过净流入趋势过滤："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                    f"最近{inflow_sum_window}个交易日{trend_label}合计="
                    f"{float(recent_inflow_sum):.2f} < {INDEX_MAIN_NET_INFLOW_SUM_MIN:.2f}"
                )
                return False, (
                    f"最近{inflow_sum_window}日{trend_label}合计={float(recent_inflow_sum) / 1e8:.2f}亿"
                    f" < {INDEX_MAIN_NET_INFLOW_SUM_MIN / 1e8:.2f}亿（{target_code}）"
                )

        if latest_heat_score is None:
            if latest_flow is not None and latest_flow >= INDEX_MAIN_NET_INFLOW_MIN:
                trend_parts = []
                if inflow_snapshot and inflow_snapshot.get("positive_days_available"):
                    trend_parts.append(
                        f"最近{inflow_snapshot['positive_days_window']}日正流入天数="
                        f"{inflow_snapshot['positive_days_count']}"
                    )
                if inflow_snapshot and inflow_snapshot.get("inflow_sum_available"):
                    trend_parts.append(
                        f"最近{inflow_snapshot['inflow_sum_window']}日净流入合计="
                        f"{float(inflow_snapshot['recent_inflow_sum']):.2f}"
                    )
                trend_suffix = f", {', '.join(trend_parts)}" if trend_parts else ""
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 通过净流入风控放行："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                    f"{flow_label}={latest_flow:.2f}, "
                    f"heat_score=-{trend_suffix}"
                )
                return True, f"热度缺失但当日{trend_label}达标，放行"

            logger.info(
                f"持仓基金 {fund_name}({fund_code}) 对应{target_type} {target_label} 当前无资金热度值，"
                f"且{trend_label}也为空，资金面过滤【放行】（无数据可判）"
            )
            return True, "热度与净流入均无数据，放行"

        if INDEX_HEAT_FILTER_MIN <= latest_heat_score <= INDEX_HEAT_FILTER_MAX:
            trend_parts = []
            if inflow_snapshot and inflow_snapshot.get("positive_days_available"):
                trend_parts.append(
                    f"最近{inflow_snapshot['positive_days_window']}日正流入天数="
                    f"{inflow_snapshot['positive_days_count']}"
                )
            if inflow_snapshot and inflow_snapshot.get("inflow_sum_available"):
                trend_parts.append(
                    f"最近{inflow_snapshot['inflow_sum_window']}日净流入合计="
                    f"{float(inflow_snapshot['recent_inflow_sum']):.2f}"
                )
            trend_suffix = f", {', '.join(trend_parts)}" if trend_parts else ""
            logger.info(
                f"持仓基金 {fund_name}({fund_code}) {buy_context} 通过资金热度过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"heat_score={latest_heat_score:.2f}, {flow_label}={latest_flow:.2f}"
                if latest_flow is not None
                else f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                     f"heat_score={latest_heat_score:.2f}, {flow_label}=-"
            )
            if trend_suffix:
                logger.info(
                    f"持仓基金 {fund_name}({fund_code}) {buy_context} 净流入趋势确认："
                    f"{target_type}_code={target_code}, {target_type}_label={target_label}{trend_suffix}"
                )
            return True, (
                f"热度={latest_heat_score:.2f} 在 "
                f"[{INDEX_HEAT_FILTER_MIN:.0f}, {INDEX_HEAT_FILTER_MAX:.0f}] 内，"
                f"当日{trend_label}达标"
            )

        logger.info(
            f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【拦截】："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
            f"heat_score={latest_heat_score:.2f}, {flow_label}={latest_flow:.2f}, "
            f"要求范围=[{INDEX_HEAT_FILTER_MIN:.0f}, {INDEX_HEAT_FILTER_MAX:.0f}]"
            if latest_flow is not None
            else
            f"持仓基金 {fund_name}({fund_code}) {buy_context} 资金面过滤【拦截】："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
            f"heat_score={latest_heat_score:.2f}, {flow_label}=-, "
            f"要求范围=[{INDEX_HEAT_FILTER_MIN:.0f}, {INDEX_HEAT_FILTER_MAX:.0f}]"
        )
        return False, (
            f"热度={latest_heat_score:.2f} 不在 "
            f"[{INDEX_HEAT_FILTER_MIN:.0f}, {INDEX_HEAT_FILTER_MAX:.0f}] 内（{target_code}）"
        )

    logger.info(
        f"组合 {sub_account_name} 当前资产限制口径值: {total_metric:.2f}, "
        f"limit={portfolio_limit if portfolio_limit is not None else '无限制'}, "
        f"total_limit={total_limit if total_limit is not None else '无限制'}"
    )

    # 开新仓逻辑保持原样，继续由 hqb_ratio_limit_enabled 控制：
    # 1) 开关开启：按活期宝占比校验是否允许开新仓
    # 2) 开关关闭：跳过活期宝占比校验，允许开新仓
    #
    # 本次仅优化单基金 limit 的生效条件：
    # - 当开关开启且活期宝占比不足 20% 时，启用单基金 limit 约束
    # - 当活期宝占比达到 20%，或开关关闭时，不限制单基金金额
    if hqb_ratio_limit_enabled:
        hqb_ratio_risk_passed = check_hqb_risk_allowed(user, threshold=HQB_NEW_POSITION_THRESHOLD)
        hqb_new_position_allowed = hqb_ratio_risk_passed
        fund_limit_enabled_by_hqb_ratio = not hqb_ratio_risk_passed
        logger.info(
            f"[黄金多利] 组合 {sub_account_name} 启用活期宝新仓限制，阈值={HQB_NEW_POSITION_THRESHOLD:.1f}% ，"
            f"校验结果={'通过' if hqb_new_position_allowed else '未通过'}，"
            f"单基金limit={'关闭' if hqb_ratio_risk_passed else '开启'}"
        )
    else:
        hqb_new_position_allowed = True
        fund_limit_enabled_by_hqb_ratio = False
        logger.info(
            f"[黄金多利] 组合 {sub_account_name} 已关闭活期宝新仓限制，"
            f"开新仓逻辑保持放开，单基金limit保持关闭"
        )

    # 优先验证组合总资产是否已超过限制，超过则直接输出原因并返回
    if total_limit is not None and total_metric >= total_limit:
        logger.info(f"组合 {sub_account_name} 当前资产 {total_metric:.2f} 已达到或超过组合上限 {total_limit:.2f}，停止加仓操作。")
        return True

    def _can_submit_buy(fund_code: str, fund_name: str, buy_amount: float) -> bool:
        nonlocal total_metric

        current_fund_metric = fund_metric_dict.get(fund_code, 0.0)
        # 只在有配置limit时进行检查，没有配置就不限制
        fund_limit = _get_effective_fund_limit(fund_code)
        projected_fund_metric = current_fund_metric + buy_amount
        projected_total_metric = total_metric + buy_amount

        if fund_limit is not None:
            if current_fund_metric >= fund_limit:
                logger.info(
                    f"基金 {fund_name}({fund_code}) 当前资产值 {current_fund_metric:.2f} 已达到单基金上限 {fund_limit:.2f}，跳过买入"
                )
                return False
            if projected_fund_metric > fund_limit:
                logger.info(
                    f"基金 {fund_name}({fund_code}) 本次买入后资产值预计为 {projected_fund_metric:.2f}，超过单基金上限 {fund_limit:.2f}，跳过买入"
                )
                return False

        if total_limit is not None:
            if total_metric >= total_limit:
                logger.info(
                    f"组合 {sub_account_name} 当前资产值 {total_metric:.2f} 已达到组合上限 {total_limit:.2f}，跳过买入 {fund_name}({fund_code})"
                )
                return False
            if projected_total_metric > total_limit:
                logger.info(
                    f"组合 {sub_account_name} 本次买入后资产值预计为 {projected_total_metric:.2f}，超过组合上限 {total_limit:.2f}，跳过买入 {fund_name}({fund_code})"
                )
                return False

        return True

    def _mark_buy_metric(fund_code: str, actual_amount: float) -> None:
        nonlocal total_metric
        total_metric += actual_amount
        fund_metric_dict[fund_code] = fund_metric_dict.get(fund_code, 0.0) + actual_amount

    occupied_group_keys = set()
    for f_code in asset_dict.keys():
        fund_info = _get_cached_fund_info(f_code)
        group_key, _ = _get_group_key_and_label(fund_info)
        if group_key:
            occupied_group_keys.add(group_key)
    blocked_group_by_pending_trade: Dict[str, Dict[str, str]] = {}
    for f_code, asset in asset_dict.items():
        if not _has_pending_trade(f_code):
            continue
        fund_info = _get_cached_fund_info(f_code)
        group_key, group_label = _get_group_key_and_label(fund_info)
        if not group_key:
            continue
        blocked_group_by_pending_trade[group_key] = {
            "fund_code": f_code,
            "fund_name": getattr(asset, "fund_name", "") or _get_fund_name(f_code),
            "group_label": group_label or "未知分组",
        }
    for blocked in blocked_group_by_pending_trade.values():
        logger.info(
            f"[主题守卫] {blocked['group_label']} 存在在途基金 "
            f"{blocked['fund_name']}({blocked['fund_code']})，本轮禁止买入同主题其他基金"
        )

    init_representative_candidates: Dict[str, Dict] = {}
    for idx, fund_item in enumerate(normalized_funds):
        f_code = fund_item["fund_code"]
        if f_code in asset_dict:
            continue
        f_amt = fund_item["init_amount"]
        fund_info = _get_cached_fund_info(f_code)
        f_name = getattr(fund_info, "fund_name", "") or _get_fund_name(f_code)
        group_key, group_label = _get_group_key_and_label(fund_info)

        current_fund_metric = fund_metric_dict.get(f_code, 0.0)
        fund_limit = _get_effective_fund_limit(f_code)
        if fund_limit is not None and current_fund_metric >= fund_limit:
            logger.info(f"基金 {f_name}({f_code}) 当前资产值 {current_fund_metric:.2f} 已达到单基金上限 {fund_limit:.2f}，跳过初始化建仓")
            continue

        if group_key and group_key in occupied_group_keys:
            logger.info(f"[同类跳过] 初始化建仓 {f_name}({f_code}) 属于 {group_label}，当前组合已存在同主题代表，跳过新仓")
            continue

        if not hqb_new_position_allowed:
            logger.info(
                f"[黄金多利] 活期宝占比不足 {HQB_NEW_POSITION_THRESHOLD:.1f}%，"
                f"跳过新仓初始化建仓: {f_name}({f_code})，init_amount={f_amt}"
            )
            continue

        if _has_pending_trade(f_code):
            logger.info(f"目标基金 {f_code} 存在在途交易，跳过初始化建仓")
            continue

        candidate = _build_init_candidate(fund_item, idx)
        if not group_key:
            init_representative_candidates[f"__nogroup__:{f_code}"] = candidate
            continue

        existing = init_representative_candidates.get(group_key)
        if existing is None or _should_replace_init_theme_candidate(candidate, existing):
            if existing is not None:
                logger.info(
                    f"[同主题初始化优先] {candidate['group_label']} 过滤完成后改为保留 "
                    f"{candidate['fund_name']}({candidate['fund_code']})，替换 "
                    f"{existing['fund_name']}({existing['fund_code']})，"
                    f"heat_score={candidate['heat_score'] if candidate['heat_score'] is not None else '-'}"
                )
            init_representative_candidates[group_key] = candidate
        else:
            logger.info(
                f"[同类跳过] 初始化建仓 {candidate['fund_name']}({candidate['fund_code']}) 属于 {candidate['group_label']}，"
                f"过滤完成后热度不高于 {existing['fund_name']}({existing['fund_code']})，跳过"
            )

    for candidate in init_representative_candidates.values():
        logger.info(
            f"[同主题初始化优先] {candidate['group_label'] or '无主题'} 当前仅保留 "
            f"{candidate['fund_name']}({candidate['fund_code']}) 作为新仓代表，"
            f"heat_score={candidate['heat_score'] if candidate['heat_score'] is not None else '-'}"
        )

    selected_init_candidates = sorted(
        init_representative_candidates.values(),
        key=lambda item: int(item.get("order_index", 10**9)),
    )
    for candidate in selected_init_candidates:
        f_code = candidate["fund_code"]
        fund_item = normalized_fund_map.get(f_code)
        if not fund_item:
            continue
        f_amt = fund_item["init_amount"]
        f_name = candidate["fund_name"]
        group_key = candidate["group_key"]

        if not _can_submit_buy(f_code, f_name, f_amt):
            continue

        if group_key:
            occupied_group_keys.add(group_key)
        logger.info(f"基金 {f_name}({f_code}) 未持有，执行初始化建仓，准备下单金额: {f_amt}")
        res = commit_order(user, sub_account_no, f_code, f_amt)
        if res:
            actual_amount = getattr(res, "amount", f_amt)
            logger.info(f"初始化建仓成功: {f_code} - 金额: {actual_amount} - 订单号: {res.busin_serial_no}")
            _mark_buy_metric(f_code, _safe_float(actual_amount, f_amt))
            buy_triggered = True
        else:
            logger.info(f"初始化建仓未提交或失败: {f_name}({f_code}) 金额: {f_amt}")

    increase_representative_candidates: Dict[str, Dict] = {}
    increase_direct_candidates: List[Dict] = []
    for order_index, (f_code, asset) in enumerate(asset_dict.items()):
        fund_info = _get_cached_fund_info(f_code)
        f_name = getattr(asset, "fund_name", "") or _get_fund_name(f_code)
        group_key, group_label = _get_group_key_and_label(fund_info)
        blocked_group = blocked_group_by_pending_trade.get(group_key) if group_key else None
        if blocked_group and blocked_group["fund_code"] != f_code:
            logger.info(
                f"[主题守卫] 持仓基金 {f_name}({f_code}) 属于 {group_label}，"
                f"同主题基金 {blocked_group['fund_name']}({blocked_group['fund_code']}) 仍在途，跳过本轮买入"
            )
            _log_decision(
                fund_code=f_code,
                fund_name=f_name,
                conclusion="跳过",
                reason=f"同主题基金 {blocked_group['fund_name']}({blocked_group['fund_code']}) 仍在途",
            )
            continue
        
        # 最先校验单个基金的资产是否已超过限制，超过则跳过该基金
        current_fund_metric = fund_metric_dict.get(f_code, 0.0)
        # 只在有配置limit时进行检查，没有配置就不限制
        fund_limit = _get_effective_fund_limit(f_code)
        if fund_limit is not None and current_fund_metric >= fund_limit:
            logger.info(f"持仓基金 {f_name}({f_code}) 当前资产值 {current_fund_metric:.2f} 已达到单基金上限 {fund_limit:.2f}，跳过加仓")
            _log_decision(
                fund_code=f_code,
                fund_name=f_name,
                conclusion="跳过",
                reason=f"当前资产值 {current_fund_metric:.2f} 已达单基金上限 {fund_limit:.2f}",
            )
            continue

        if _has_pending_trade(f_code):
            logger.info(f"持仓基金 {f_name}({f_code}) 存在在途交易，跳过加仓")
            _log_decision(
                fund_code=f_code,
                fund_name=f_name,
                conclusion="跳过",
                reason="存在在途交易",
            )
            continue
            
        # 计算预估收益率
        current_profit_rate = float(getattr(asset, "constant_profit_rate", 0.0) or 0.0)
        estimated_profit_rate, estimated_change, label_est = calc_estimated_profit_rate(current_profit_rate, fund_info)

        logger.info(f"持仓基金 {f_name}({f_code}) 当前收益率: {current_profit_rate}%, 估值变动: {estimated_change}%, 预估收益率: {estimated_profit_rate:.2f}%（{label_est}）")

        # 获取该基金的买入金额，遵循优先级规则：
        # 1. 基金级别的amount优先级最高（在fund_list中配置）
        # 2. 如果没有基金级别的amount，则使用组合级别的amount（函数参数amount）
        # payload_amt_dict是从normalized_funds构建的，已经遵循了这个优先级
        base_amt = payload_amt_dict.get(f_code, amount)
        should_increase = estimated_profit_rate < -1.0
        increase_reason = f"预估收益率({estimated_profit_rate:.2f}%) < -1.0%"
        
        if should_increase:
            logger.info(f"持仓基金 {f_name}({f_code}) {increase_reason}，触发加仓判定")

            buy_amount, buy_reason = _resolve_buy_amount(
                fund_code=f_code,
                fund_name=f_name,
                fund_info=fund_info,
                estimated_profit_rate=estimated_profit_rate,
                base_amt=base_amt,
                buy_context="深跌 3 倍加仓",
            )
            if buy_amount <= 0.0:
                _log_decision(
                    fund_code=f_code,
                    fund_name=f_name,
                    conclusion="跳过",
                    reason=buy_reason,
                    estimated_profit_rate=estimated_profit_rate,
                )
                continue

            buy_multiplier = buy_amount / float(base_amt) if float(base_amt) > 0.0 else 0.0
            if estimated_profit_rate >= -10.0:
                heat_ok, heat_reason = _passes_market_heat_filter(
                    fund_code=f_code,
                    fund_name=f_name,
                    fund_info=fund_info,
                    buy_context="常规加仓",
                )
                if not heat_ok:
                    _log_decision(
                        fund_code=f_code,
                        fund_name=f_name,
                        conclusion="跳过",
                        reason=f"资金面过滤拦截：{heat_reason}",
                        estimated_profit_rate=estimated_profit_rate,
                    )
                    continue

            candidate = {
                "fund_code": f_code,
                "fund_name": f_name,
                "group_key": group_key,
                "group_label": group_label,
                "order_index": order_index,
                "heat_score": _get_candidate_heat_score(fund_info),
                "estimated_profit_rate": estimated_profit_rate,
                "asset_value": _safe_float(getattr(asset, "asset_value", 0.0), 0.0),
                "buy_amount": buy_amount,
                "buy_multiplier": buy_multiplier,
                "buy_reason": buy_reason,
                "base_amt": base_amt,
            }
            if not group_key:
                increase_direct_candidates.append(candidate)
                continue

            existing = increase_representative_candidates.get(group_key)
            if existing is None or _should_replace_increase_theme_candidate(candidate, existing):
                if existing is not None:
                    candidate_post_add_profit_rate = _get_post_add_estimated_profit_rate(candidate)
                    existing_post_add_profit_rate = _get_post_add_estimated_profit_rate(existing)
                    logger.info(
                        f"[同类优先] {group_label} 过滤完成后改为保留 "
                        f"{candidate['fund_name']}({candidate['fund_code']})，替换 "
                        f"{existing['fund_name']}({existing['fund_code']})，"
                        f"post_add_estimated_profit_rate="
                        f"{candidate_post_add_profit_rate if candidate_post_add_profit_rate is not None else '-'}"
                    )
                increase_representative_candidates[group_key] = candidate
            else:
                existing_post_add_profit_rate = _get_post_add_estimated_profit_rate(existing)
                logger.info(
                    f"[同类跳过] {f_name}({f_code}) 属于 {group_label}，"
                    f"过滤完成后加仓后收益率不优于 {existing['fund_name']}({existing['fund_code']})，"
                    f"existing_post_add_estimated_profit_rate="
                    f"{existing_post_add_profit_rate if existing_post_add_profit_rate is not None else '-'}，跳过"
                )
                _log_decision(
                    fund_code=f_code,
                    fund_name=f_name,
                    conclusion="跳过",
                    reason=f"同主题 {group_label} 已保留 {existing['fund_name']}({existing['fund_code']})，本基金加仓后收益率不占优",
                    estimated_profit_rate=estimated_profit_rate,
                )
        else:
            logger.info(
                f"持仓基金 {f_name}({f_code}) 预估收益率 {estimated_profit_rate:.2f}% >= -1.0%，不满足加仓条件"
            )
            _log_decision(
                fund_code=f_code,
                fund_name=f_name,
                conclusion="跳过",
                reason="预估收益率未低于 -1.0%，未触发加仓",
                estimated_profit_rate=estimated_profit_rate,
            )

    for candidate in increase_representative_candidates.values():
        post_add_profit_rate = _get_post_add_estimated_profit_rate(candidate)
        logger.info(
            f"[同类优先] {candidate['group_label']} 当前仅保留 "
            f"{candidate['fund_name']}({candidate['fund_code']}) 作为加仓代表，"
            f"post_add_estimated_profit_rate={post_add_profit_rate if post_add_profit_rate is not None else '-'}, "
            f"estimated_profit_rate={candidate['estimated_profit_rate']:.2f}%, "
            f"buy_amount={candidate['buy_amount']:.2f}"
        )

    selected_increase_candidates = sorted(
        increase_direct_candidates + list(increase_representative_candidates.values()),
        key=lambda item: int(item.get("order_index", 10**9)),
    )
    for candidate in selected_increase_candidates:
        f_code = candidate["fund_code"]
        f_name = candidate["fund_name"]
        buy_amount = candidate["buy_amount"]
        if not _can_submit_buy(f_code, f_name, buy_amount):
            _log_decision(
                fund_code=f_code,
                fund_name=f_name,
                conclusion="跳过",
                reason="下单前校验未通过（单基金/组合上限，详见上一条日志）",
                estimated_profit_rate=candidate["estimated_profit_rate"],
            )
            continue

        logger.info(
            f"满足加仓条件，准备买入 {f_name}({f_code}) "
            f"金额: {buy_amount}（base_amt={candidate['base_amt']}，倍率={candidate['buy_multiplier']}，"
            f"预估收益率 {candidate['estimated_profit_rate']:.2f}%）"
        )
        _log_decision(
            fund_code=f_code,
            fund_name=f_name,
            conclusion="买入",
            reason=f"{candidate.get('buy_reason', '-')}，{candidate['buy_multiplier']:.0f} 倍，金额 {buy_amount}",
            estimated_profit_rate=candidate["estimated_profit_rate"],
        )
        res = commit_order(user, sub_account_no, f_code, buy_amount)
        if res:
            actual_amount = getattr(res, "amount", buy_amount)
            logger.info(f"加仓成功: {f_code} - 金额: {actual_amount} - 订单号: {res.busin_serial_no}")
            _mark_buy_metric(f_code, _safe_float(actual_amount, buy_amount))
            buy_triggered = True
        else:
            logger.info(f"加仓未提交或失败: {f_name}({f_code}) 金额: {buy_amount}")

    if not buy_triggered:
        logger.info("本次检查未触发加仓操作")

    return True

if __name__ == "__main__":
    from src.common.constant import DEFAULT_USER
    try:
        # 1. 构造测试用户（或者使用默认用户）
        test_user = DEFAULT_USER
        test_user.account = "13052919137"
        test_user.password = "sWX15706"
        index_heat_filter_enabled = True
        # 2. 设置测试参数
        test_sub_account = "大数定律"
        test_amount = 10000.0
        test_limit = 100000.0
        test_total_limit = 1000000.0
        test_fund_list = [ 
            { 
                "fund_code": "011707", 
                "amount": 2000.0 
            }, 
            { 
                "fund_code": "012769", 
                "amount": 2000.0,
                "limit": 50000.0 
            }, 
            { 
                "fund_code": "004753", 
                "amount": 2000.0, 
                "limit": 20000.0 
            } 
        ]

        print(f"--- 开始测试黄金多利加仓 ---")
        print(f"用户: {test_user.customer_name}")
        print(f"组合: {test_sub_account}")
        
        # 3. 调用加仓函数
        increase_gold_funds(
            user=test_user, 
            sub_account_name=test_sub_account, 
            amount=test_amount, 
            fund_list=test_fund_list,
            limit=test_limit,
            total_limit=test_total_limit,
            index_heat_filter_enabled=index_heat_filter_enabled,
            hqb_ratio_limit_enabled=True,
        )
        
        print(f"--- 测试结束 ---")

    except Exception as e:
        logger.error(f"测试执行失败: {e}")
