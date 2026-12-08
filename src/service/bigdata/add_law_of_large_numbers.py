import os
import sys
from typing import List, Dict, Optional, Set, Tuple

# Add root dir to sys.path
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.common.constant import DEFAULT_USER
from src.api.favor.favor_fund import get_favor_groups, add_to_favorites, get_favor_group
from src.common.logger import get_logger
from src.db.database_connection import DatabaseConnection
from src.service.common.redeem_fee_filter_service import filter_indices_by_tracking_fund_fee
from src.service.common.fund_sale_status_filter_service import filter_indices_by_tracking_fund_status
from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name
from src.service.bigdata.主题组去重 import (
    build_family_entries_for_index,
    build_theme_family_map,
    format_theme_family_entries,
    get_all_bk_theme_name_map_from_db,
)

logger = get_logger(__name__)

# 目标指数类型
TARGET_TYPES = ["宽基", "行业", "主题", "海外"]
def _dedup_indices_by_theme_family(
    indices: List[Dict],
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
    existing_funds: Optional[Set[str]] = None,
) -> List[Dict]:
    """
    基于 BK 主题组做指数去重。

    选取规则：
      1. 若组内存在当前组合已持有的跟踪基金，优先保留已持有基金；
      2. 若组内没有已持有基金，再保留 3M 收益率最高的一个。
    """
    if not indices:
        return []

    existing_funds = existing_funds or set()
    sorted_indices = sorted(
        indices,
        key=lambda row: (
            str(row.get("track_fund_code") or "") in existing_funds,
            float(row.get("avg_return_q") or 0.0),
            str(row.get("index_code") or ""),
        ),
        reverse=True,
    )

    occupied_family_keys: Dict[str, Dict] = {}
    result = []
    for idx in sorted_indices:
        family_entries = build_family_entries_for_index(idx, theme_name_map, theme_family_map)
        family_keys = [f"theme_family:{entry['theme_family']}" for entry in family_entries]
        conflicted_keys = [family_key for family_key in family_keys if family_key in occupied_family_keys]
        if conflicted_keys:
            conflict_desc = "; ".join(
                f"{occupied_family_keys[group_key]['index_code']} {occupied_family_keys[group_key]['index_name']}"
                f" -> {occupied_family_keys[group_key].get('track_fund_code')} {occupied_family_keys[group_key].get('track_fund_name', 'Unknown')}"
                for group_key in conflicted_keys
            )
            logger.info(
                f"[主题组去重] 跳过 {idx['index_code']} {idx['index_name']} "
                f"-> {idx.get('track_fund_code')} {idx.get('track_fund_name', 'Unknown')} "
                f"(3M={float(idx.get('avg_return_q') or 0.0):.2f}%, "
                f"groups={format_theme_family_entries(family_entries)})，"
                f"与已保留候选主题组重叠: {conflict_desc}"
            )
            continue
        for family_key in family_keys:
            occupied_family_keys[family_key] = idx
        result.append({
            **idx,
            "theme_families": family_entries,
        })

    result.sort(
        key=lambda row: (
            float(row.get("avg_return_q") or 0.0),
            str(row.get("index_code") or ""),
        ),
        reverse=True,
    )
    return result


def get_qualified_indices() -> List[Dict]:
    """
    查询满足"大数定律"条件的指数及其跟踪基金。

    条件：
      - 未来持有3个月平均收益率 > 10%
      - 未来6个月平均收益率 - 3个月平均收益率 > 10%
      - 未来一年正收益概率 = 100%

    从 market_index_daily 取每个指数最新交易日数据，
    关联 market_index_static 获取跟踪基金代码。

    Returns:
        [{index_code, index_name, track_fund_code, track_fund_name,
          avg_return_q, avg_return_hy, profit_rate_y}, ...]
    """
    db = DatabaseConnection()
    sql = """
        SELECT
            s.index_code, s.index_name, s.track_fund_code, s.track_fund_name,
            s.sec_code, s.sec_name,
            d.avg_return_q, d.avg_return_hy, d.profit_rate_y
        FROM market_index_static s
        INNER JOIN (
            SELECT d1.index_code, d1.avg_return_q, d1.avg_return_hy, d1.profit_rate_y
            FROM market_index_daily d1
            INNER JOIN (
                SELECT index_code, MAX(trade_date) AS max_date
                FROM market_index_daily
                GROUP BY index_code
            ) d2 ON d1.index_code = d2.index_code AND d1.trade_date = d2.max_date
        ) d ON s.index_code = d.index_code
        WHERE s.type_name IN ({placeholders})
          AND s.track_fund_code IS NOT NULL AND s.track_fund_code != ''
          AND d.avg_return_q IS NOT NULL
          AND d.avg_return_q > 10
          AND d.avg_return_hy IS NOT NULL
          AND (d.avg_return_hy - d.avg_return_q) > 10
          AND d.profit_rate_y IS NOT NULL
          AND d.profit_rate_y = 100
        ORDER BY d.avg_return_q DESC
    """.format(placeholders=",".join(["%s"] * len(TARGET_TYPES)))

    rows = db.execute_query(sql, TARGET_TYPES)
    logger.info(f"大数定律条件查询: 满足条件的指数共 {len(rows)} 个")
    return rows


def _collect_items(obj) -> List[Dict]:
    """Helper to recursively collect fund items from API response"""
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
    """
    Find the group ID and return its current fund codes.
    Returns: (group_id, set_of_existing_fund_codes)
    """
    response = get_favor_groups(user=user)
    if not response.Success:
        logger.error(f"Failed to get favor groups: {response.FirstError}")
        return -1, set()

    target_group_id = -1
    existing_funds = set()

    if not response.Data:
        return -1, set()

    # Handle response.Data being a dict or list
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

        # If still not found, try to look for any list value
        if not groups_list:
            for v in response.Data.values():
                if isinstance(v, list):
                    groups_list = v
                    break

    for group in groups_list:
        if not isinstance(group, dict):
            continue

        name = group.get('groupName') or group.get('group_name') or group.get('GroupName') or group.get('gname') or group.get('Name')

        if name == group_name:
            target_group_id = group.get('groupId') or group.get('group_id') or group.get('GroupId') or group.get('Id')
            break

    # If found group, get details to find existing funds
    if target_group_id != -1:
        detail_resp = get_favor_group(group_ids=str(target_group_id), user=user)
        if detail_resp.Success and detail_resp.Data:
            funds = _collect_items(detail_resp.Data)
            for f in funds:
                code = f.get("fcode") or f.get("FundCode") or f.get("FCODE") or f.get("fund_code") or f.get("code")
                if code:
                    existing_funds.add(str(code))

    return target_group_id, existing_funds


def get_group_held_fund_codes(user, group_name: str) -> Set[str]:
    """
    获取组合当前真实持仓的基金代码集合。
    """
    try:
        assets = get_sub_account_asset_by_name(user, group_name)
    except Exception as exc:
        logger.warning(f"获取组合 {group_name} 当前持仓失败，退化为不考虑持仓优先: {exc}")
        return set()

    held_codes: Set[str] = set()
    for asset in assets or []:
        try:
            code = str(getattr(asset, "fund_code", "") or "").strip()
            asset_value = float(getattr(asset, "asset_value", 0.0) or 0.0)
            available_vol = float(getattr(asset, "available_vol", 0.0) or 0.0)
            if code and (asset_value > 1.0 or available_vol > 0.01):
                held_codes.add(code)
        except Exception:
            continue

    logger.info(f"组合 {group_name} 当前真实持仓基金数: {len(held_codes)}")
    return held_codes


def add_qualified_funds_to_lln_group(user, group_name: str = "大数定律") -> Dict[str, int]:
    """
    将满足大数定律条件的指数跟踪基金加入自选组合。

    筛选条件（从 market_index_daily 最新数据）：
      - 持有3个月平均收益率(avg_return_q) > 10%
      - 持有6个月平均收益率 - 3个月平均收益率 > 10%
      - 持有1年正收益概率(profit_rate_y) = 100%

    Args:
        user: User object with account info
        group_name: Target group name (默认 "大数定律")

    Returns:
        Dict with stats: {'total_qualified': int, 'added': int, 'skipped': int, 'no_track_fund': int}
    """
    latest_trade_date = DatabaseConnection().execute_query(
        "SELECT MAX(trade_date) AS d FROM market_index_daily"
    )[0]["d"]
    logger.info(f"market_index_daily 最新交易日: {latest_trade_date}")
    logger.info(f"开始筛选满足大数定律条件的基金，目标组合: '{group_name}'...")

    # 0. 先获取目标组合信息与真实持仓，用于同类指数去重时优先保留已持有基金
    group_id, existing_funds = get_group_info(user, group_name)
    if group_id == -1:
        logger.error(f"目标组合 '{group_name}' 未找到，请先在天天基金中创建该自选组合。")
        return {'total_qualified': 0, 'added': 0, 'skipped': 0, 'no_track_fund': 0}
    held_funds = get_group_held_fund_codes(user, group_name)

    # 1. 查询满足条件的指数及其跟踪基金
    qualified_indices = get_qualified_indices()

    if not qualified_indices:
        logger.info("没有满足大数定律条件的指数。")
        return {'total_qualified': 0, 'added': 0, 'skipped': 0, 'no_track_fund': 0}

    before_fee_filter = len(qualified_indices)
    qualified_indices = filter_indices_by_tracking_fund_fee(
        user=user,
        indices=qualified_indices,
        scene_name=group_name,
    )
    fee_filtered = before_fee_filter - len(qualified_indices)
    if fee_filtered > 0:
        logger.info(f"费率过滤: 排除 {fee_filtered} 个指数，剩余 {len(qualified_indices)} 个")
    if not qualified_indices:
        logger.info("费率过滤后没有满足大数定律条件的指数。")
        return {'total_qualified': 0, 'added': 0, 'skipped': 0, 'no_track_fund': 0}

    # 1b. 基金状态过滤（剔除已停止销售/暂停申购的跟踪基金）
    before_status_filter = len(qualified_indices)
    qualified_indices = filter_indices_by_tracking_fund_status(
        user=user,
        indices=qualified_indices,
        scene_name=group_name,
    )
    status_filtered = before_status_filter - len(qualified_indices)
    if status_filtered > 0:
        logger.info(f"基金状态过滤: 排除 {status_filtered} 个已停止销售/暂停申购的基金，剩余 {len(qualified_indices)} 个")
    if not qualified_indices:
        logger.info("基金状态过滤后没有满足大数定律条件的指数。")
        return {'total_qualified': 0, 'added': 0, 'skipped': 0, 'no_track_fund': 0}

    # 1c. 基于 BK 主题组去重，同一主题组只保留 1 只代表基金
    theme_name_map = get_all_bk_theme_name_map_from_db(DatabaseConnection())
    theme_family_map = build_theme_family_map(theme_name_map)
    before_dedup = len(qualified_indices)
    qualified_indices = _dedup_indices_by_theme_family(
        qualified_indices,
        theme_name_map,
        theme_family_map,
        existing_funds=held_funds,
    )
    dedup_removed = before_dedup - len(qualified_indices)
    if dedup_removed > 0:
        logger.info(f"主题组去重: 减少 {dedup_removed} 个，保留 {len(qualified_indices)} 个")

    logger.info(f"目标组合: {group_name} (ID: {group_id})")
    logger.info(f"组合当前基金数: {len(existing_funds)}")
    logger.info(f"满足条件的指数: {len(qualified_indices)} 个")

    # 3. 逐个添加
    stats = {
        'total_qualified': len(qualified_indices),
        'added': 0,
        'skipped': 0,
        'no_track_fund': 0,
    }

    for idx in qualified_indices:
        index_code = idx['index_code']
        index_name = idx['index_name']
        fund_code = str(idx['track_fund_code'])
        fund_name = idx.get('track_fund_name', 'Unknown')

        logger.info(
            f"[{index_code} {index_name}] 跟踪基金: {fund_code} {fund_name} "
            f"(3M收益={idx['avg_return_q']:.2f}%, 6M收益={idx['avg_return_hy']:.2f}%, "
            f"1Y正收益概率={idx['profit_rate_y']}%, "
            f"groups={format_theme_family_entries(idx.get('theme_families') or [])})"
        )

        if fund_code in existing_funds:
            logger.info(f"  -> 跳过: 已在组合中")
            stats['skipped'] += 1
            continue

        try:
            resp = add_to_favorites(fund_code=fund_code, group_id=int(group_id), user=user)
            if resp.Success:
                logger.info(f"  -> 添加成功")
                stats['added'] += 1
            else:
                if resp.ErrorCode == 63117 or "已存在" in str(resp.FirstError):
                    logger.info(f"  -> 已存在 (API 返回重复提示)")
                    stats['skipped'] += 1
                else:
                    logger.error(f"  -> 添加失败: {resp.FirstError} (Code: {resp.ErrorCode})")
        except Exception as e:
            logger.error(f"  -> 异常: {e}")

    logger.info("-" * 40)
    logger.info(f"大数定律组合更新完成. 统计: {stats}")
    return stats


if __name__ == "__main__":
    from src.api.auth.login import ensure_user_fresh

    user = ensure_user_fresh(DEFAULT_USER)
    add_qualified_funds_to_lln_group(user=user, group_name="大数定律")
