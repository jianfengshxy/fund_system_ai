import os
import sys
from typing import Dict, List, Optional, Set, Tuple

root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.common.constant import (
    DEFAULT_USER,
    RS_FUND_TYPE_INDEX,
    RS_SUB_FUND_TYPE_INDEX_EQUITY,
)
from src.api.favor.favor_fund import get_favor_groups, add_to_favorites, get_favor_group
from src.api.market_index.market_theme import get_all_market_themes
from src.api.market_index.tracking_fund import get_tracking_funds
from src.common.logger import get_logger
from src.service.fund.fund_info import get_all_fund_info
from src.service.common.fund_theme_group_service import get_index_add_primary_theme
from src.service.market_index.market_index_service import MarketIndexService
from src.service.bigdata.主题组去重 import build_theme_family_map as _shared_build_theme_family_map

logger = get_logger(__name__)

TARGET_INDEX_TYPE_CODES = ["001001", "001002", "001003"]
INDEX_HEAT_MIN_SCORE = 20.0
INDEX_MAIN_NET_INFLOW_MIN = 50_000_000.0
INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW = 10
INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS = 5
INDEX_MAIN_NET_INFLOW_SUM_WINDOW = 3
INDEX_MAIN_NET_INFLOW_SUM_MIN = 50_000_000.0
TRACKING_FUND_MAX_REDEEM_FEE_AFTER_7 = 0.2
THEME_DEDUP_MATCH_SCORE_MIN = 70.0



def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except Exception:
        return default


def _safe_optional_float(value) -> Optional[float]:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except Exception:
        return None


def _build_theme_family_map(theme_name_map: Dict[str, str]) -> Dict[str, str]:
    return _shared_build_theme_family_map(theme_name_map)


def _is_class_c(value) -> bool:
    try:
        return float(value) == 1.0
    except Exception:
        return str(value).strip() == "1"


def _get_cached_fund_info(user, fund_code: str, cache: Dict[str, object]):
    if not fund_code:
        return None
    if fund_code not in cache:
        cache[fund_code] = get_all_fund_info(user, fund_code)
    return cache[fund_code]


def _upsert_theme(
    theme_list: List[Dict[str, object]],
    seen_codes: Dict[str, int],
    theme_code: str,
    theme_name: str,
    match_score: Optional[float] = None,
) -> None:
    theme_code = str(theme_code or "").strip()
    theme_name = str(theme_name or "").strip()
    if not theme_code.upper().startswith("BK"):
        return
    existing_idx = seen_codes.get(theme_code)
    if existing_idx is not None:
        existing = theme_list[existing_idx]
        if theme_name and not existing.get("theme_name"):
            existing["theme_name"] = theme_name
        existing_score = _safe_optional_float(existing.get("match_score"))
        if match_score is not None and (existing_score is None or match_score > existing_score):
            existing["match_score"] = match_score
        return

    seen_codes[theme_code] = len(theme_list)
    theme_list.append({
        "theme_code": theme_code,
        "theme_name": theme_name,
        "match_score": match_score,
    })


def _resolve_candidate_themes(snapshot: Dict, fund_info) -> List[Dict[str, object]]:
    theme_list: List[Dict[str, object]] = []
    seen_codes: Dict[str, int] = {}

    relate_themes = getattr(fund_info, "relate_themes", None) or []
    relate_themes = sorted(
        relate_themes,
        key=lambda item: _safe_float(getattr(item, "corr_1y", 0.0), 0.0),
        reverse=True,
    )
    relate_theme_scores = {
        str(getattr(theme, "sec_code", "") or "").strip(): _safe_optional_float(getattr(theme, "corr_1y", None))
        for theme in relate_themes
    }

    theme_infos = getattr(fund_info, "theme_infos", None) or []
    show_themes = [theme for theme in theme_infos if getattr(theme, "isshow", False)]
    other_themes = [theme for theme in theme_infos if not getattr(theme, "isshow", False)]
    for theme in show_themes + other_themes:
        theme_code = str(getattr(theme, "sec_code", "") or "").strip()
        _upsert_theme(
            theme_list,
            seen_codes,
            theme_code,
            getattr(theme, "sec_name", ""),
            match_score=relate_theme_scores.get(theme_code),
        )

    for theme in relate_themes:
        _upsert_theme(
            theme_list,
            seen_codes,
            getattr(theme, "sec_code", ""),
            getattr(theme, "sec_name", ""),
            match_score=_safe_optional_float(getattr(theme, "corr_1y", None)),
        )

    sec_codes = [code.strip() for code in str(snapshot.get("sec_code") or "").split(",") if code.strip()]
    sec_names = [name.strip() for name in str(snapshot.get("sec_name") or "").split(",") if name.strip()]
    for idx, sec_code in enumerate(sec_codes):
        sec_name = sec_names[idx] if idx < len(sec_names) else ""
        # 快照直连主题只作为展示补充，不默认参与去重；去重仅依赖 relate_themes.corr_1y。
        _upsert_theme(theme_list, seen_codes, sec_code, sec_name, match_score=None)

    return theme_list


def _build_candidate_group_keys(candidate: Dict) -> List[str]:
    themes = candidate.get("themes") or []
    qualified_themes = [
        theme
        for theme in themes
        if str(theme.get("theme_code") or "").strip()
        and _safe_float(theme.get("match_score"), 0.0) > THEME_DEDUP_MATCH_SCORE_MIN
    ]
    if qualified_themes:
        best_theme = max(
            qualified_themes,
            key=lambda theme: (
                _safe_float(theme.get("match_score"), 0.0),
                str(theme.get("theme_code") or "").strip(),
            ),
        )
        return [f"theme:{str(best_theme.get('theme_code') or '').strip()}"]
    return [f"index:{candidate['index_code']}"]


def _format_theme_desc(themes: List[Dict[str, object]]) -> str:
    parts: List[str] = []
    for theme in themes:
        theme_code = str(theme.get("theme_code") or "").strip()
        if not theme_code:
            continue
        theme_name = str(theme.get("theme_name") or "-").strip() or "-"
        match_score = _safe_optional_float(theme.get("match_score"))
        if match_score is None:
            parts.append(f"{theme_code}:{theme_name}")
        else:
            parts.append(f"{theme_code}:{theme_name}@{match_score:.1f}")
    return ", ".join(parts) or "-"


def _get_tracking_fund_theme_family_key(
    candidate: Dict,
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
) -> str:
    fund_info = candidate.get("fund_info")
    primary_theme = get_index_add_primary_theme(fund_info) if fund_info else None
    if primary_theme:
        theme_code = str(primary_theme[0] or "").strip()
        theme_name = str(primary_theme[1] or "").strip()
        if theme_code.upper().startswith("BK"):
            family_name = theme_family_map.get(theme_code, theme_name_map.get(theme_code, theme_name or theme_code))
            return f"theme_family:{family_name}"
        if theme_name:
            return f"theme_family:{theme_name}"

    theme_family = str(candidate.get("theme_family") or "").strip()
    if theme_family:
        return f"theme_family:{theme_family}"

    return f"index:{candidate['index_code']}"


def _dedup_candidates_by_tracking_fund_theme_family(
    candidates: List[Dict],
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
) -> List[Dict]:
    occupied_family_keys: Dict[str, Dict] = {}
    result: List[Dict] = []

    for candidate in candidates:
        family_key = _get_tracking_fund_theme_family_key(candidate, theme_name_map, theme_family_map)
        existing = occupied_family_keys.get(family_key)
        if existing is not None:
            logger.info(
                f"[BK主题驱动二次去重] 跳过 {candidate['fund_code']} {candidate['fund_name']} "
                f"(family_key={family_key}, index={candidate['index_code']} {candidate['index_name']}, "
                f"themes={_format_candidate_theme_summary(candidate)})，"
                f"已保留 {existing['fund_code']} {existing['fund_name']} "
                f"(index={existing['index_code']} {existing['index_name']}, "
                f"themes={_format_candidate_theme_summary(existing)})"
            )
            continue

        occupied_family_keys[family_key] = candidate
        result.append(candidate)

    return result


def _dedup_candidates_by_theme(mapped_candidates: List[Dict]) -> List[Dict]:
    occupied_group_keys: Dict[str, Dict] = {}
    result: List[Dict] = []
    for candidate in mapped_candidates:
        group_keys = _build_candidate_group_keys(candidate)
        conflicted_keys = [group_key for group_key in group_keys if group_key in occupied_group_keys]
        if conflicted_keys:
            conflicted_candidates = []
            seen_funds: Set[str] = set()
            for group_key in conflicted_keys:
                existing = occupied_group_keys[group_key]
                fund_code = str(existing.get("fund_code") or "")
                if fund_code and fund_code not in seen_funds:
                    conflicted_candidates.append(existing)
                    seen_funds.add(fund_code)
            conflict_desc = "; ".join(
                f"{existing['fund_code']} {existing['fund_name']}({','.join(_build_candidate_group_keys(existing))})"
                for existing in conflicted_candidates
            )
            logger.info(
                f"[BK去重] 跳过 {candidate['fund_code']} {candidate['fund_name']} "
                f"(index={candidate['index_code']}, heat={_safe_float(candidate.get('latest_heat_score')):.2f}, "
                f"main_net_inflow={_safe_float(candidate.get('latest_main_net_inflow')):.2f}, "
                f"dedup_themes={_format_theme_desc(candidate.get('themes') or [])})，"
                f"与已保留候选主题重叠: {conflict_desc}"
            )
            continue

        for group_key in group_keys:
            occupied_group_keys[group_key] = candidate
        result.append(candidate)
    return result


def _passes_signal_filters(snapshot: Dict) -> bool:
    heat_score = _safe_optional_float(snapshot.get("latest_heat_score"))
    if heat_score is None or heat_score < INDEX_HEAT_MIN_SCORE:
        return False

    latest_main_net_inflow = _safe_optional_float(snapshot.get("latest_main_net_inflow"))
    if latest_main_net_inflow is None or latest_main_net_inflow < INDEX_MAIN_NET_INFLOW_MIN:
        return False

    inflow_snapshot = snapshot.get("inflow_snapshot") or {}
    if not inflow_snapshot.get("positive_days_available"):
        return False

    positive_days_count = int(inflow_snapshot.get("positive_days_count") or 0)
    if positive_days_count < INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS:
        return False

    if not inflow_snapshot.get("inflow_sum_available"):
        return False

    recent_inflow_sum = _safe_optional_float(inflow_snapshot.get("recent_inflow_sum"))
    if recent_inflow_sum is None or recent_inflow_sum < INDEX_MAIN_NET_INFLOW_SUM_MIN:
        return False

    return True


def _select_best_tracking_a_share_c_fund(
    user,
    index_code: str,
    fund_info_cache: Dict[str, object],
) -> Optional[Dict]:
    resp = get_tracking_funds(user, [index_code], page_size=50)
    if not resp.success:
        logger.warning(f"[{index_code}] 获取跟踪基金失败: {resp.first_error}")
        return None

    fund_list = resp.items.get(index_code, [])
    if not fund_list:
        logger.info(f"[{index_code}] 无跟踪基金数据")
        return None

    candidates: List[Dict] = []
    for fund in fund_list:
        if getattr(fund, "ISEXCHG", "") != "0":
            continue
        if getattr(fund, "DTZT", "") != "1":
            continue
        if getattr(fund, "ISBUY", "") != "1":
            continue
        if not _is_class_c(getattr(fund, "ISCLASSC", None)):
            continue

        shrate7 = _safe_optional_float(getattr(fund, "SHRATE7", None))
        if shrate7 is None or shrate7 > TRACKING_FUND_MAX_REDEEM_FEE_AFTER_7:
            continue

        fund_code = str(getattr(fund, "FCODE", "") or "").strip()
        fund_info = _get_cached_fund_info(user, fund_code, fund_info_cache)
        if not fund_info:
            continue
        if getattr(fund_info, "can_purchase", True) is False:
            logger.info(
                f"[{index_code}] 跳过基金 {fund_code} "
                f"{str(getattr(fund, 'SHORTNAME', '') or '').strip()}: 已停止销售/暂停申购"
            )
            continue

        fund_type = str(getattr(fund_info, "fund_type", "") or "").strip()
        fund_sub_type = str(getattr(fund_info, "fund_sub_type", "") or "").strip()
        if fund_type != RS_FUND_TYPE_INDEX or fund_sub_type != RS_SUB_FUND_TYPE_INDEX_EQUITY:
            continue

        candidates.append({
            "fund_code": fund_code,
            "fund_name": str(getattr(fund, "SHORTNAME", "") or "").strip(),
            "fund_endnav": _safe_float(getattr(fund, "ENDNAV", None), 0.0),
            "shrate7": shrate7,
            "fund_info": fund_info,
        })

    if not candidates:
        logger.info(f"[{index_code}] 无符合条件的 A 股 C 类低赎回费跟踪基金")
        return None

    best = max(candidates, key=lambda row: (row["fund_endnav"], row["fund_code"]))
    logger.info(
        f"[{index_code}] 关联基金: {best['fund_code']} {best['fund_name']} "
        f"(规模={best['fund_endnav']:.1f}万, SHRATE7={best['shrate7']:.2f}%)"
    )
    return best


def _collect_items(obj) -> List[Dict]:
    items = []
    if isinstance(obj, dict):
        if any(k in obj for k in ["fcode", "FundCode", "fund_code", "FCODE", "code"]):
            items.append(obj)
        else:
            for v in obj.values():
                items.extend(_collect_items(v))
    elif isinstance(obj, list):
        for i in obj:
            items.extend(_collect_items(i))
    return items


def get_group_info(user, group_name: str) -> Tuple[int, Set[str]]:
    response = get_favor_groups(user=user)
    if not response.Success:
        logger.error(f"Failed to get favor groups: {response.FirstError}")
        return -1, set()

    target_group_id = -1
    existing_funds = set()

    if not response.Data:
        return -1, set()

    groups_list = []
    if isinstance(response.Data, list):
        groups_list = response.Data
    elif isinstance(response.Data, dict):
        for key in ["list_group", "ListGroup", "datas", "data", "groups", "Groups", "GroupList"]:
            if key in response.Data:
                val = response.Data[key]
                if isinstance(val, list):
                    groups_list = val
                    break
        if not groups_list:
            for v in response.Data.values():
                if isinstance(v, list):
                    groups_list = v
                    break

    for group in groups_list:
        if not isinstance(group, dict):
            continue
        name = group.get("groupName") or group.get("group_name") or group.get("GroupName") or group.get("gname") or group.get("Name")
        if name == group_name:
            target_group_id = group.get("groupId") or group.get("group_id") or group.get("GroupId") or group.get("Id")
            break

    if target_group_id != -1:
        detail_resp = get_favor_group(group_ids=str(target_group_id), user=user)
        if detail_resp.Success and detail_resp.Data:
            funds = _collect_items(detail_resp.Data)
            for f in funds:
                code = f.get("fcode") or f.get("FundCode") or f.get("FCODE") or f.get("fund_code") or f.get("code")
                if code:
                    existing_funds.add(str(code))

    return target_group_id, existing_funds


def get_qualified_fund_candidates(user) -> List[Dict]:
    market_index_service = MarketIndexService()
    snapshots = market_index_service.fetch_all_indices_realtime_market_snapshots(
        user,
        type_codes=TARGET_INDEX_TYPE_CODES,
        positive_days_window=INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW,
        min_positive_days=INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS,
        inflow_sum_window=INDEX_MAIN_NET_INFLOW_SUM_WINDOW,
    )
    if not snapshots:
        logger.info("市场指数接口未返回可用指数数据。")
        return []

    latest_trade_date = max(
        [str(row.get("latest_trade_date") or "") for row in snapshots if row.get("latest_trade_date")],
        default="",
    )
    logger.info(
        f"市场指数实时接口数据共 {len(snapshots)} 个，"
        f"最新净流入交易日: {latest_trade_date or '-'}"
    )

    signal_qualified = [row for row in snapshots if _passes_signal_filters(row)]
    logger.info(
        f"热度/净流入筛选后剩余 {len(signal_qualified)} 个指数 "
        f"(热度>={INDEX_HEAT_MIN_SCORE:.0f}, 当日净流入>={INDEX_MAIN_NET_INFLOW_MIN:.0f}, "
        f"近{INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW}日正流入天数>={INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS}, "
        f"近{INDEX_MAIN_NET_INFLOW_SUM_WINDOW}日净流入合计>={INDEX_MAIN_NET_INFLOW_SUM_MIN:.0f})"
    )
    if not signal_qualified:
        return []

    fund_info_cache: Dict[str, object] = {}
    mapped_candidates: List[Dict] = []
    for snapshot in signal_qualified:
        best_fund = _select_best_tracking_a_share_c_fund(user, snapshot["index_code"], fund_info_cache)
        if not best_fund:
            continue

        themes = _resolve_candidate_themes(snapshot, best_fund["fund_info"])
        primary_theme_code = str(themes[0].get("theme_code") or "") if themes else ""
        primary_theme_name = str(themes[0].get("theme_name") or "") if themes else ""
        mapped_candidates.append({
            **snapshot,
            **best_fund,
            "theme_code": primary_theme_code,
            "theme_name": primary_theme_name,
            "themes": themes,
        })

    logger.info(f"完成指数基金关联后，剩余 {len(mapped_candidates)} 只基金候选")
    if not mapped_candidates:
        return []

    # 候选优先级改为热度优先，避免不同指数规模差异导致净流入绝对值不可直接横向比较。
    # 同热度下，再用净流入与基金规模做次级排序。
    mapped_candidates.sort(
        key=lambda row: (
            _safe_float(row.get("latest_heat_score"), 0.0),
            _safe_float(row.get("latest_main_net_inflow"), 0.0),
            _safe_float(row.get("fund_endnav"), 0.0),
        ),
        reverse=True,
    )

    result = _dedup_candidates_by_theme(mapped_candidates)

    logger.info(f"BK 主题去重后最终保留 {len(result)} 只基金")
    for row in result:
        theme_desc = _format_theme_desc(row.get("themes") or [])
        logger.info(
            f"[候选] {row['fund_code']} {row['fund_name']} <- "
            f"{row['index_code']} {row['index_name']} "
            f"(themes={theme_desc}, "
            f"heat={_safe_float(row.get('latest_heat_score')):.2f}, "
            f"main_net_inflow={_safe_float(row.get('latest_main_net_inflow')):.2f}, "
            f"3日合计={_safe_float((row.get('inflow_snapshot') or {}).get('recent_inflow_sum')):.2f})"
        )
    return result


def _get_all_bk_themes(user) -> Dict[str, str]:
    resp = get_all_market_themes(user, page_size=500)
    if not resp.success:
        logger.warning(f"获取 BK 主题列表失败: {resp.first_error}")
        return {}

    theme_name_map: Dict[str, str] = {}
    for item in resp.items:
        theme_code = str(getattr(item, "INDEXCODE", "") or "").strip()
        if not theme_code.upper().startswith("BK"):
            continue
        theme_name_map[theme_code] = str(getattr(item, "INDEXNAME", "") or theme_code).strip()
    return theme_name_map


def get_qualified_fund_candidates_by_bk_theme(user) -> List[Dict]:
    """
    BK 主题驱动版：以 BK 主题为主键反向挑选指数基金候选。

    口径说明：
      1. 先遍历所有 BK 主题；
      2. 再从指数实时快照里反查 SEC_CODE 包含该 BK 的指数；
      3. 指数热度/净流入/近 10 日正流入/近 3 日累计净流入规则与现有逻辑保持一致；
      4. 跟踪基金仍按 A 股指数 C 类、7 天后低赎回费、规模最大来选代表；
      5. 主题族基于全量 BK 主题名称自动归组（如房地产/房地产开发/房地产服务）；
      6. 同一主题族只保留 1 只代表基金。

    这会保留“一个主题族对应一个代表基金”的结果，避免同一行业族内多只基金同时入组。
    """
    theme_name_map = _get_all_bk_themes(user)
    if not theme_name_map:
        logger.info("BK 主题列表为空，无法执行 BK 主题驱动筛选。")
        return []
    theme_family_map = _build_theme_family_map(theme_name_map)

    market_index_service = MarketIndexService()
    snapshots = market_index_service.fetch_all_indices_realtime_market_snapshots(
        user,
        type_codes=TARGET_INDEX_TYPE_CODES,
        positive_days_window=INDEX_MAIN_NET_INFLOW_POSITIVE_DAYS_WINDOW,
        min_positive_days=INDEX_MAIN_NET_INFLOW_MIN_POSITIVE_DAYS,
        inflow_sum_window=INDEX_MAIN_NET_INFLOW_SUM_WINDOW,
    )
    if not snapshots:
        logger.info("市场指数接口未返回可用指数数据，无法执行 BK 主题驱动筛选。")
        return []

    theme_to_any_indices: Dict[str, Set[str]] = {}
    for snapshot in snapshots:
        sec_codes = [code.strip() for code in str(snapshot.get("sec_code") or "").split(",") if code.strip()]
        for sec_code in sec_codes:
            if not sec_code.upper().startswith("BK"):
                continue
            if sec_code not in theme_name_map:
                continue
            theme_to_any_indices.setdefault(sec_code, set()).add(str(snapshot.get("index_code") or ""))

    signal_qualified = [row for row in snapshots if _passes_signal_filters(row)]
    logger.info(
        f"[BK主题驱动] BK 主题总数={len(theme_name_map)}，"
        f"能映射到现有指数的主题数={sum(1 for code in theme_name_map if theme_to_any_indices.get(code))}，"
        f"通过指数资金面过滤的指数数={len(signal_qualified)}"
    )

    fund_info_cache: Dict[str, object] = {}
    family_to_signal_indices: Dict[str, Set[str]] = {}
    family_candidates: Dict[str, List[Dict]] = {}

    for snapshot in signal_qualified:
        sec_codes = [code.strip() for code in str(snapshot.get("sec_code") or "").split(",") if code.strip()]
        matched_theme_codes = [
            sec_code
            for sec_code in sec_codes
            if sec_code.upper().startswith("BK") and sec_code in theme_name_map
        ]
        if not matched_theme_codes:
            continue

        best_fund = _select_best_tracking_a_share_c_fund(user, snapshot["index_code"], fund_info_cache)
        if not best_fund:
            continue

        index_code = str(snapshot.get("index_code") or "")
        theme_codes_by_family: Dict[str, List[str]] = {}
        for theme_code in matched_theme_codes:
            family_name = theme_family_map.get(theme_code, theme_name_map.get(theme_code, theme_code))
            theme_codes_by_family.setdefault(family_name, []).append(theme_code)

        for family, theme_codes in theme_codes_by_family.items():
            family_to_signal_indices.setdefault(family, set()).add(index_code)
            primary_theme_code = theme_codes[0]
            family_candidates.setdefault(family, []).append({
                **snapshot,
                **best_fund,
                "theme_family": family,
                "theme_code": primary_theme_code,
                "theme_name": theme_name_map.get(primary_theme_code, primary_theme_code),
                "theme_codes": list(theme_codes),
                "theme_names": [theme_name_map.get(code, code) for code in theme_codes],
            })

    result: List[Dict] = []
    for family, candidates in family_candidates.items():
        candidates.sort(
            key=lambda row: (
                _safe_float(row.get("latest_heat_score"), 0.0),
                _safe_float(row.get("latest_main_net_inflow"), 0.0),
                _safe_float(row.get("fund_endnav"), 0.0),
            ),
            reverse=True,
        )
        best = candidates[0]
        result.append({
            **best,
            "candidate_index_count": len({str(row.get("index_code") or "") for row in candidates}),
        })

    result.sort(
        key=lambda row: (
            _safe_float(row.get("latest_heat_score"), 0.0),
            _safe_float(row.get("latest_main_net_inflow"), 0.0),
            _safe_float(row.get("fund_endnav"), 0.0),
        ),
        reverse=True,
    )
    result = _dedup_candidates_by_tracking_fund_theme_family(result, theme_name_map, theme_family_map)

    logger.info(
        f"[BK主题驱动] 自动归组后主题族数={len(set(theme_family_map.values()))}，"
        f"通过资金面过滤的主题族数="
        f"{sum(1 for family in family_to_signal_indices if family_to_signal_indices.get(family))}，"
        f"最终能落到场外指数 C 类基金的基金数={len(result)}，"
        f"去重后基金数={len({str(row.get('fund_code') or '') for row in result if row.get('fund_code')})}"
    )
    for row in result:
        logger.info(
            f"[BK主题驱动候选] 主题族={row.get('theme_family', '-')} "
            f"{_format_candidate_theme_summary(row)} <- "
            f"{row['index_code']} {row['index_name']} <- "
            f"{row['fund_code']} {row['fund_name']} "
            f"(heat={_safe_float(row.get('latest_heat_score')):.2f}, "
            f"main_net_inflow={_safe_float(row.get('latest_main_net_inflow')):.2f}, "
            f"3日合计={_safe_float((row.get('inflow_snapshot') or {}).get('recent_inflow_sum')):.2f}, "
            f"规模={_safe_float(row.get('fund_endnav')):.1f}万, "
            f"candidate_indices={int(row.get('candidate_index_count') or 0)})"
        )
    return result


def _dedup_candidates_by_fund_code(candidates: List[Dict]) -> List[Dict]:
    """
    将“一个主题一个结果”的主题驱动结果，压缩成“一个基金一个结果”的入组口径。

    保留首次出现的候选作为主记录，并把同一基金命中的其他 BK 主题合并到附加字段中，
    方便后续日志展示和自选组合增删保持唯一基金粒度。
    """
    deduped: List[Dict] = []
    seen_by_fund: Dict[str, Dict] = {}

    for candidate in candidates:
        fund_code = str(candidate.get("fund_code") or "").strip()
        if not fund_code:
            deduped.append(candidate)
            continue

        theme_code = str(candidate.get("theme_code") or "").strip()
        theme_name = str(candidate.get("theme_name") or "").strip()
        candidate_theme_codes = [
            str(code).strip() for code in (candidate.get("theme_codes") or ([theme_code] if theme_code else [])) if str(code).strip()
        ]
        candidate_theme_names = [
            str(name).strip() for name in (candidate.get("theme_names") or ([theme_name] if theme_name else [])) if str(name).strip()
        ]

        existing = seen_by_fund.get(fund_code)
        if existing is None:
            merged = {
                **candidate,
                "theme_codes": candidate_theme_codes,
                "theme_names": candidate_theme_names,
            }
            seen_by_fund[fund_code] = merged
            deduped.append(merged)
            continue

        for code in candidate_theme_codes:
            if code not in existing["theme_codes"]:
                existing["theme_codes"].append(code)
        for name in candidate_theme_names:
            if name not in existing["theme_names"]:
                existing["theme_names"].append(name)

    return deduped


def _format_candidate_theme_summary(candidate: Dict) -> str:
    theme_codes = candidate.get("theme_codes") or []
    theme_names = candidate.get("theme_names") or []
    if theme_codes:
        parts = []
        for idx, theme_code in enumerate(theme_codes):
            theme_name = theme_names[idx] if idx < len(theme_names) else ""
            parts.append(f"{theme_code} {theme_name}".strip())
        return ", ".join(parts)

    theme_code = str(candidate.get("theme_code") or "").strip()
    theme_name = str(candidate.get("theme_name") or "").strip()
    return f"{theme_code} {theme_name}".strip() or "-"


def get_qualified_fund_codes(user) -> Set[str]:
    return {
        str(row["fund_code"])
        for row in _dedup_candidates_by_fund_code(get_qualified_fund_candidates_by_bk_theme(user))
        if row.get("fund_code")
    }


def add_qualified_funds_to_group(user, group_name: str = "智投平台", dry_run: bool = False) -> Dict[str, int]:
    logger.info(f"开始筛选满足条件的基金，目标组合: '{group_name}'...")

    qualified_candidates = _dedup_candidates_by_fund_code(get_qualified_fund_candidates_by_bk_theme(user))
    if not qualified_candidates:
        logger.info("没有满足条件的 BK 主题指数基金。")
        return {"total_qualified": 0, "added": 0, "skipped": 0, "no_track_fund": 0}

    group_id, existing_funds = get_group_info(user, group_name)
    if group_id == -1:
        logger.error(f"目标组合 '{group_name}' 未找到，请先在天天基金中创建该自选组合。")
        return {"total_qualified": len(qualified_candidates), "added": 0, "skipped": 0, "no_track_fund": 0}

    logger.info(f"目标组合: {group_name} (ID: {group_id})")
    logger.info(f"组合当前基金数: {len(existing_funds)}")
    logger.info(f"满足条件的基金: {len(qualified_candidates)} 个")

    stats = {
        "total_qualified": len(qualified_candidates),
        "added": 0,
        "skipped": 0,
        "no_track_fund": 0,
    }

    for candidate in qualified_candidates:
        index_code = candidate["index_code"]
        index_name = candidate["index_name"]
        fund_code = str(candidate["fund_code"]) if candidate.get("fund_code") else ""
        fund_name = candidate.get("fund_name", "Unknown")

        if not fund_code:
            stats["no_track_fund"] += 1
            continue

        logger.info(
            f"[{index_code} {index_name}] 跟踪基金: {fund_code} {fund_name} "
            f"(themes={_format_candidate_theme_summary(candidate)}, "
            f"heat={_safe_float(candidate.get('latest_heat_score')):.2f}, "
            f"main_net_inflow={_safe_float(candidate.get('latest_main_net_inflow')):.2f}, "
            f"近10日正流入天数={int((candidate.get('inflow_snapshot') or {}).get('positive_days_count') or 0)}, "
            f"近3日净流入合计={_safe_float((candidate.get('inflow_snapshot') or {}).get('recent_inflow_sum')):.2f}, "
            f"规模={_safe_float(candidate.get('fund_endnav')):.1f}万, "
            f"SHRATE7={_safe_float(candidate.get('shrate7')):.2f}%)"
        )

        if fund_code in existing_funds:
            logger.info("  -> 跳过: 已在组合中")
            stats["skipped"] += 1
            continue

        if dry_run:
            logger.info("  -> dry_run: 不执行添加")
            stats["skipped"] += 1
            continue

        try:
            resp = add_to_favorites(fund_code=fund_code, group_id=int(group_id), user=user)
            if resp.Success:
                logger.info("  -> 添加成功")
                stats["added"] += 1
            else:
                if resp.ErrorCode == 63117 or "已存在" in str(resp.FirstError):
                    logger.info("  -> 已存在 (API 返回重复提示)")
                    stats["skipped"] += 1
                else:
                    logger.error(f"  -> 添加失败: {resp.FirstError} (Code: {resp.ErrorCode})")
        except Exception as e:
            logger.error(f"  -> 异常: {e}")

    logger.info("-" * 40)
    logger.info(f"智投平台组合更新完成. 统计: {stats}")
    return stats


if __name__ == "__main__":
    from src.api.auth.login import ensure_user_fresh

    user = ensure_user_fresh(DEFAULT_USER)
    add_qualified_funds_to_group(user=user, group_name="智投平台")
