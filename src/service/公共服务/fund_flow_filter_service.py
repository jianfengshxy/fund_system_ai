# -*- coding: utf-8 -*-
"""
基金资金面过滤公共服务（黄金多利组合 / 加仓风向标组合 共用）。

统一口径（实盘与回测同源）：
  1. 当日主力净流入 > 5000 万
  2. 近 3 个交易日主力净流入合计 > 5000 万
  3. 近 10 个交易日中，至少 5 个交易日主力净流入 > 5000 万
  4. 资金热度 ∈ [20, 100]

数据源：
  - 指数基金     → 东财口径（index_heat_service：MAIN_NET_INFLOW / XLFLOW_SCORE）
  - 主动权益基金 → 天天基金 BK 主题口径（theme_heat_service：FLOW / CHANCE_ZJRD）

设计说明：
  - 阈值常量集中在本模块，是资金面口径的唯一来源，调用方不再各自维护一份。
  - 单次任务内通过 FundFlowFilterCache 复用接口/DB 结果，减少重复请求。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.common.constant import (
    RS_FUND_TYPE_INDEX,
    RS_FUND_TYPE_STOCK,
    RS_FUND_TYPE_MIXED,
    RS_SUB_FUND_TYPE_INDEX_EQUITY,
    describe_rs_fund_type,
    describe_rs_sub_fund_type,
)
from src.common.logger import get_logger
from src.service.公共服务.fund_theme_group_service import get_primary_theme
from src.service.公共服务.index_heat_service import (
    get_index_main_net_inflow_filter_snapshot,
    get_latest_realtime_index_heat,
    get_latest_realtime_index_main_net_inflow,
)
from src.service.公共服务.theme_heat_service import (
    get_latest_realtime_theme_flow,
    get_latest_realtime_theme_heat,
    get_theme_flow_filter_snapshot,
)


logger = get_logger(__name__)

# ---- 资金面阈值（唯一口径来源）----
FUND_FLOW_MIN_AMOUNT = 50_000_000.0                 # 当日主力净流入下限：5000 万
FUND_FLOW_SUM_WINDOW = 3                             # 近 N 日合计窗口
FUND_FLOW_SUM_MIN_AMOUNT = 50_000_000.0              # 近 N 日合计下限：5000 万
FUND_FLOW_POSITIVE_DAYS_WINDOW = 10                  # 正流入天数观察窗口
FUND_FLOW_MIN_POSITIVE_DAYS = 5                      # 窗口内最少正流入天数
FUND_FLOW_POSITIVE_DAY_MIN_AMOUNT = 50_000_000.0     # 单日记为正流入的最小金额：5000 万
FUND_HEAT_MIN = 20.0                                 # 资金热度下限
FUND_HEAT_MAX = 100.0                                # 资金热度上限

# 资金面过滤支持的基金范围
SUPPORTED_THEME_FUND_TYPES = frozenset({RS_FUND_TYPE_STOCK, RS_FUND_TYPE_MIXED})
SUPPORTED_INDEX_SUB_TYPES = frozenset({RS_SUB_FUND_TYPE_INDEX_EQUITY})

# 命中该关键字代表“基金类型/子类型本身不适用”，直接放行；其余解析失败一律拦截
_UNSUPPORTED_REASON_KEYWORD = "暂不支持资金面过滤"


class FundFlowFilterCache:
    """单次任务内复用资金面过滤的接口/DB 结果，减少重复请求。"""

    def __init__(self) -> None:
        self.index_heat: Dict[str, Optional[float]] = {}
        self.index_flow: Dict[str, Optional[float]] = {}
        self.index_snapshot: Dict[str, Optional[Dict[str, Any]]] = {}
        self.theme_detail: Dict[str, Optional[Dict[str, Any]]] = {}
        self.theme_heat: Dict[str, Optional[float]] = {}
        self.theme_flow: Dict[str, Optional[float]] = {}
        self.theme_snapshot: Dict[str, Optional[Dict[str, Any]]] = {}


def _get_fund_type_code(fund_info) -> str:
    return str(getattr(fund_info, "fund_type", "") or "").strip()


def _get_fund_sub_type_code(fund_info) -> str:
    return str(getattr(fund_info, "fund_sub_type", "") or "").strip()


def _format_fund_type_summary(fund_info) -> str:
    fund_type = _get_fund_type_code(fund_info)
    fund_sub_type = _get_fund_sub_type_code(fund_info)
    return (
        f"fund_type={fund_type or '-'}({describe_rs_fund_type(fund_type)}), "
        f"fund_sub_type={fund_sub_type or '-'}({describe_rs_sub_fund_type(fund_sub_type)})"
    )


def resolve_market_signal_target(fund_info) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """
    把基金解析为资金面目标：
      - 指数基金     → target_type="index"，target_code=index_code
      - 主动权益基金 → target_type="theme"，target_code=主主题 BK 代码
    解析失败时返回 (None, 原因)。
    """
    if not fund_info:
        return None, "基金信息为空"

    fund_type = _get_fund_type_code(fund_info)
    fund_sub_type = _get_fund_sub_type_code(fund_info)
    index_code = str(getattr(fund_info, "index_code", "") or "").strip()

    if fund_type == RS_FUND_TYPE_INDEX:
        if not index_code:
            return None, f"指数基金缺少 index_code，{_format_fund_type_summary(fund_info)}"
        if fund_sub_type not in SUPPORTED_INDEX_SUB_TYPES:
            return None, (
                "指数子类型暂不支持资金面过滤，"
                f"{_format_fund_type_summary(fund_info)}，index_code={index_code}"
            )
        return {
            "target_type": "index",
            "target_code": index_code,
            "target_label": index_code,
        }, None

    if fund_type in SUPPORTED_THEME_FUND_TYPES:
        primary_theme = get_primary_theme(fund_info)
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

    return None, f"基金类型暂不支持资金面过滤，{_format_fund_type_summary(fund_info)}"


def should_skip_flow_filter(reason: Optional[str]) -> bool:
    """不支持的基金类型/子类型直接放行，其余解析失败需拦截。"""
    if not reason:
        return False
    return _UNSUPPORTED_REASON_KEYWORD in reason


def _load(cache_dict: Dict[str, Any], key: str, loader):
    """带缓存的取数；异常时写入 None，避免同一任务内反复失败重试。"""
    if key in cache_dict:
        return cache_dict[key]
    try:
        return loader()
    except Exception as exc:
        logger.warning(f"资金面过滤取数失败（{key}）: {exc}")
        cache_dict[key] = None
        return None


def _trend_parts(inflow_snapshot: Optional[Dict[str, Any]]) -> str:
    parts = []
    if inflow_snapshot and inflow_snapshot.get("positive_days_available"):
        parts.append(
            f"最近{inflow_snapshot['positive_days_window']}日净流入>5000万天数="
            f"{inflow_snapshot['positive_days_count']}"
        )
    if inflow_snapshot and inflow_snapshot.get("inflow_sum_available"):
        parts.append(
            f"最近{inflow_snapshot['inflow_sum_window']}日净流入合计="
            f"{float(inflow_snapshot['recent_inflow_sum']):.2f}"
        )
    return f", {', '.join(parts)}" if parts else ""


def check_fund_flow_filter(
    user,
    fund_info,
    *,
    cache: FundFlowFilterCache,
    context: str = "",
    fund_code: str = "",
    fund_name: str = "",
) -> Tuple[bool, str]:
    """
    判断单只基金是否通过资金面过滤。

    返回 (是否通过, 原因)：
      - 基金类型/子类型本身不适用（如非 A 股权益指数）→ 放行
      - 无法解析出资金面目标、或数据缺失 → 拦截
    """
    if fund_info is None:
        logger.info(f"{fund_name}({fund_code}) 未获取到基金信息，资金面过滤放行（无数据）")
        return True, "未获取到基金信息，放行"

    target, target_skip_reason = resolve_market_signal_target(fund_info)
    if not target:
        if should_skip_flow_filter(target_skip_reason):
            logger.info(
                f"{fund_name}({fund_code}) {context} 资金面过滤【放行】："
                f"该基金不适用资金面判断，{target_skip_reason}"
            )
            return True, f"不适用资金面判断（{target_skip_reason}）"
        logger.info(
            f"{fund_name}({fund_code}) {context} 资金面过滤【拦截】："
            f"{target_skip_reason or '无有效指数/主题资金面目标'}"
        )
        return False, f"{target_skip_reason or '无有效指数/主题资金面目标'}"

    target_type = target["target_type"]
    target_code = target["target_code"]
    target_label = target["target_label"]

    if target_type == "index":
        latest_heat_score = _load(
            cache.index_heat,
            target_code,
            lambda: get_latest_realtime_index_heat(user, target_code, cache=cache.index_heat),
        )
        latest_flow = _load(
            cache.index_flow,
            target_code,
            lambda: get_latest_realtime_index_main_net_inflow(user, target_code, cache=cache.index_flow),
        )
        inflow_snapshot = _load(
            cache.index_snapshot,
            target_code,
            lambda: get_index_main_net_inflow_filter_snapshot(
                user,
                target_code,
                cache=cache.index_snapshot,
                positive_days_window=FUND_FLOW_POSITIVE_DAYS_WINDOW,
                min_positive_days=FUND_FLOW_MIN_POSITIVE_DAYS,
                inflow_sum_window=FUND_FLOW_SUM_WINDOW,
                positive_day_min_amount=FUND_FLOW_POSITIVE_DAY_MIN_AMOUNT,
            ),
        )
        flow_label = "main_net_inflow"
        trend_label = "主力净流入"
    else:
        latest_heat_score = _load(
            cache.theme_heat,
            target_code,
            lambda: get_latest_realtime_theme_heat(
                user,
                target_code,
                cache=cache.theme_heat,
                snapshot_cache=cache.theme_detail,
            ),
        )
        latest_flow = _load(
            cache.theme_flow,
            target_code,
            lambda: get_latest_realtime_theme_flow(
                user,
                target_code,
                cache=cache.theme_flow,
                snapshot_cache=cache.theme_detail,
            ),
        )
        inflow_snapshot = _load(
            cache.theme_snapshot,
            target_code,
            lambda: get_theme_flow_filter_snapshot(
                target_code,
                user=user,
                cache=cache.theme_snapshot,
                snapshot_cache=cache.theme_detail,
                positive_days_window=FUND_FLOW_POSITIVE_DAYS_WINDOW,
                min_positive_days=FUND_FLOW_MIN_POSITIVE_DAYS,
                inflow_sum_window=FUND_FLOW_SUM_WINDOW,
                positive_day_min_amount=FUND_FLOW_POSITIVE_DAY_MIN_AMOUNT,
            ),
        )
        flow_label = "flow"
        trend_label = "净流入"

    # ① 当日主力净流入
    if latest_flow is not None and latest_flow < FUND_FLOW_MIN_AMOUNT:
        logger.info(
            f"{fund_name}({fund_code}) {context} 资金面过滤【拦截】："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
            f"{flow_label}={latest_flow:.2f} < {FUND_FLOW_MIN_AMOUNT:.2f}"
        )
        return False, (
            f"当日{trend_label}={latest_flow / 1e8:.2f}亿 < 阈值"
            f"{FUND_FLOW_MIN_AMOUNT / 1e8:.2f}亿（{target_code}）"
        )

    if target_type == "theme" and latest_flow is None:
        logger.info(
            f"{fund_name}({fund_code}) {context} 资金面过滤【拦截】："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
            f"{flow_label}=-，缺少当日净流入数据"
        )
        return False, f"缺少当日{trend_label}数据（{target_code}）"

    # ②③ 近 10 日正流入天数 + 近 3 日合计
    if (
        target_type == "theme"
        and latest_flow is not None
        and latest_flow >= FUND_FLOW_MIN_AMOUNT
        and not inflow_snapshot
    ):
        logger.info(
            f"{fund_name}({fund_code}) {context} 未通过净流入趋势过滤："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}，缺少历史净流入快照"
        )
        return False, f"缺少历史{trend_label}快照（{target_code}）"

    if inflow_snapshot and latest_flow is not None and latest_flow >= FUND_FLOW_MIN_AMOUNT:
        positive_days_available = bool(inflow_snapshot.get("positive_days_available"))
        positive_days_count = int(inflow_snapshot.get("positive_days_count") or 0)
        positive_days_window = int(
            inflow_snapshot.get("positive_days_window") or FUND_FLOW_POSITIVE_DAYS_WINDOW
        )
        min_positive_days = int(
            inflow_snapshot.get("min_positive_days") or FUND_FLOW_MIN_POSITIVE_DAYS
        )
        if target_type == "theme" and not positive_days_available:
            logger.info(
                f"{fund_name}({fund_code}) {context} 未通过净流入趋势过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"最近{positive_days_window}个交易日{trend_label}数据不足"
            )
            return False, f"最近{positive_days_window}日{trend_label}数据不足（{target_code}）"
        if positive_days_available and positive_days_count < min_positive_days:
            logger.info(
                f"{fund_name}({fund_code}) {context} 未通过净流入趋势过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"最近{positive_days_window}个交易日{trend_label}>5000万天数={positive_days_count} < {min_positive_days}"
            )
            return False, (
                f"最近{positive_days_window}日{trend_label}>5000万天数={positive_days_count}"
                f" < {min_positive_days}（{target_code}）"
            )

        inflow_sum_available = bool(inflow_snapshot.get("inflow_sum_available"))
        recent_inflow_sum = inflow_snapshot.get("recent_inflow_sum")
        inflow_sum_window = int(
            inflow_snapshot.get("inflow_sum_window") or FUND_FLOW_SUM_WINDOW
        )
        if target_type == "theme" and not inflow_sum_available:
            logger.info(
                f"{fund_name}({fund_code}) {context} 未通过净流入趋势过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"最近{inflow_sum_window}个交易日{trend_label}数据不足"
            )
            return False, f"最近{inflow_sum_window}日{trend_label}数据不足（{target_code}）"
        if (
            inflow_sum_available
            and recent_inflow_sum is not None
            and float(recent_inflow_sum) < FUND_FLOW_SUM_MIN_AMOUNT
        ):
            logger.info(
                f"{fund_name}({fund_code}) {context} 未通过净流入趋势过滤："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"最近{inflow_sum_window}个交易日{trend_label}合计="
                f"{float(recent_inflow_sum):.2f} < {FUND_FLOW_SUM_MIN_AMOUNT:.2f}"
            )
            return False, (
                f"最近{inflow_sum_window}日{trend_label}合计={float(recent_inflow_sum) / 1e8:.2f}亿"
                f" < {FUND_FLOW_SUM_MIN_AMOUNT / 1e8:.2f}亿（{target_code}）"
            )

    # ④ 资金热度
    if latest_heat_score is None:
        if latest_flow is not None and latest_flow >= FUND_FLOW_MIN_AMOUNT:
            logger.info(
                f"{fund_name}({fund_code}) {context} 通过净流入风控放行："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
                f"{flow_label}={latest_flow:.2f}, heat_score=-{_trend_parts(inflow_snapshot)}"
            )
            return True, f"热度缺失但当日{trend_label}达标，放行"

        logger.info(
            f"{fund_name}({fund_code}) 对应{target_type} {target_label} 当前无资金热度值，"
            f"且{trend_label}也为空，资金面过滤【放行】（无数据可判）"
        )
        return True, "热度与净流入均无数据，放行"

    if FUND_HEAT_MIN <= latest_heat_score <= FUND_HEAT_MAX:
        flow_part = f"{flow_label}={latest_flow:.2f}" if latest_flow is not None else f"{flow_label}=-"
        logger.info(
            f"{fund_name}({fund_code}) {context} 通过资金热度过滤："
            f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
            f"heat_score={latest_heat_score:.2f}, {flow_part}"
        )
        trend_suffix = _trend_parts(inflow_snapshot)
        if trend_suffix:
            logger.info(
                f"{fund_name}({fund_code}) {context} 净流入趋势确认："
                f"{target_type}_code={target_code}, {target_type}_label={target_label}{trend_suffix}"
            )
        return True, (
            f"热度={latest_heat_score:.2f} 在 "
            f"[{FUND_HEAT_MIN:.0f}, {FUND_HEAT_MAX:.0f}] 内，当日{trend_label}达标"
        )

    flow_part = f"{flow_label}={latest_flow:.2f}" if latest_flow is not None else f"{flow_label}=-"
    logger.info(
        f"{fund_name}({fund_code}) {context} 资金面过滤【拦截】："
        f"{target_type}_code={target_code}, {target_type}_label={target_label}, "
        f"heat_score={latest_heat_score:.2f}, {flow_part}, "
        f"要求范围=[{FUND_HEAT_MIN:.0f}, {FUND_HEAT_MAX:.0f}]"
    )
    return False, (
        f"热度={latest_heat_score:.2f} 不在 "
        f"[{FUND_HEAT_MIN:.0f}, {FUND_HEAT_MAX:.0f}] 内（{target_code}）"
    )
