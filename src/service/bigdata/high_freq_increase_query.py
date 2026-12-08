import os
import sys
from typing import List, Dict, Optional, Set, Tuple

root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.db.database_connection import DatabaseConnection
from src.common.logger import get_logger
from src.service.fund.fund_info import get_all_fund_info
from src.common.constant import DEFAULT_USER
from src.service.bigdata.主题组去重 import (
    build_family_entries_for_index,
    build_theme_family_map,
    format_theme_family_entries,
    get_all_bk_theme_name_map_from_db,
)
logger = get_logger(__name__)

TARGET_TYPES = ["宽基", "行业", "主题", "海外"]


def _dedup_funds_by_theme_family(
    funds: List[Dict],
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
) -> List[Dict]:
    if not funds:
        return []

    sorted_funds = sorted(
        funds,
        key=lambda row: (
            int(row.get("cnt") or 0),
            str(row.get("fund_code") or ""),
        ),
        reverse=True,
    )
    occupied_family_keys: Dict[str, Dict] = {}
    result: List[Dict] = []
    for fund in sorted_funds:
        family_entries = build_family_entries_for_index(fund, theme_name_map, theme_family_map)
        family_keys = [f"theme_family:{entry['theme_family']}" for entry in family_entries]
        conflicted_keys = [family_key for family_key in family_keys if family_key in occupied_family_keys]
        if conflicted_keys:
            removed = "; ".join(
                f"{occupied_family_keys[group_key].get('fund_code')} {occupied_family_keys[group_key].get('fund_name')}"
                f"(index={occupied_family_keys[group_key].get('index_code')} {occupied_family_keys[group_key].get('index_name')}, cnt={occupied_family_keys[group_key].get('cnt')})"
                for group_key in conflicted_keys
            )
            logger.info(
                f"[主题组去重] 跳过 {fund.get('fund_code')} {fund.get('fund_name')} "
                f"(index={fund.get('index_code')} {fund.get('index_name')}, cnt={fund.get('cnt')}, "
                f"groups={format_theme_family_entries(family_entries)})，"
                f"与已保留候选主题组重叠: {removed}"
            )
            continue
        for family_key in family_keys:
            occupied_family_keys[family_key] = fund
        result.append({
            **fund,
            "theme_families": family_entries,
        })

    result.sort(key=lambda x: int(x.get("cnt") or 0), reverse=True)
    return result


def query_frequent_index_funds(
    user,
    days: int = 180,
    min_appear: int = 10,
    fund_type: Optional[str] = "000",
    fund_sub_type: Optional[str] = "000001"
) -> List[Dict]:
    try:
        db = DatabaseConnection()
    except Exception as e:
        logger.error(f"Failed to connect to database: {e}")
        return []

    recent_dates_sql = """
        SELECT DISTINCT update_date
        FROM fund_investment_indicators
        ORDER BY update_date DESC
        LIMIT %s
    """
    recent_dates = db.execute_query(recent_dates_sql, (days,))

    if not recent_dates:
        logger.warning("No update dates found in database.")
        return []

    dates = [row['update_date'] for row in recent_dates]
    min_date = min(dates)
    max_date = max(dates)

    logger.info(f"Analyzing time window: {min_date} to {max_date} ({len(dates)} trading days)")

    sql = """
        SELECT fund_code, MAX(fund_name) as fund_name, COUNT(DISTINCT update_date) as cnt
        FROM fund_investment_indicators
        WHERE update_date BETWEEN %s AND %s
    """
    params = [min_date, max_date]
    if fund_type:
        sql += " AND fund_type = %s"
        params.append(fund_type)
    if fund_sub_type:
        sql += " AND fund_sub_type = %s"
        params.append(fund_sub_type)
    sql += """
        GROUP BY fund_code
        HAVING cnt > %s
        ORDER BY cnt DESC
    """
    params.append(min_appear)

    results = db.execute_query(sql, tuple(params))
    logger.info(f"Found {len(results)} index funds appearing > {min_appear} times.")

    filtered_results: List[Dict] = []
    for row in (results or []):
        fund_code = str(row.get("fund_code") or "")
        fund_name = str(row.get("fund_name") or "")
        if not fund_code:
            continue
        try:
            fund_info = get_all_fund_info(user, fund_code)
            if fund_info is not None and getattr(fund_info, "can_purchase", True) is False:
                logger.info(f"Skip {fund_name}({fund_code}): 已停止销售/暂停申购")
                continue
            actual_sub_type = getattr(fund_info, "fund_sub_type", None) if fund_info else None
            if fund_sub_type and fund_sub_type != actual_sub_type:
                logger.info(f"Skip {fund_name}({fund_code}): fund_sub_type={actual_sub_type} mismatch")
                continue
            rank_100 = getattr(fund_info, "rank_100day", None) if fund_info else None
            rank_100 = float(rank_100) if isinstance(rank_100, (int, float)) else None
            if rank_100 is None or rank_100 < 20 or rank_100 > 80:
                logger.info(f"Skip {fund_name}({fund_code}): rank_100day={rank_100} not in [20, 80]")
                continue
            enriched = dict(row)
            enriched["rank_100day"] = rank_100
            enriched["fund_sub_type"] = actual_sub_type
            enriched["index_code"] = getattr(fund_info, "index_code", None) if fund_info else None
            filtered_results.append(enriched)
        except Exception as e:
            logger.warning(f"Skip {fund_name}({fund_code}): failed to get rank_100day ({e})")
            continue

    logger.info(f"After rank_100day filter [20,80], remaining funds: {len(filtered_results)}")

    index_codes = [str(r.get("index_code")) for r in filtered_results if r.get("index_code")]
    index_name_map: Dict[str, Dict[str, str]] = {}
    if index_codes:
        placeholders = ",".join(["%s"] * len(index_codes))
        rows = db.execute_query(
            f"SELECT index_code, index_name, sec_code, sec_name FROM market_index_static WHERE index_code IN ({placeholders})",
            tuple(index_codes),
        )
        for r in rows or []:
            index_code = str(r.get("index_code") or "")
            if index_code:
                index_name_map[index_code] = {
                    "index_name": str(r.get("index_name") or ""),
                    "sec_code": str(r.get("sec_code") or ""),
                    "sec_name": str(r.get("sec_name") or ""),
                }
    for r in filtered_results:
        idx_code = r.get("index_code")
        if idx_code:
            meta = index_name_map.get(str(idx_code), {})
            r["index_name"] = meta.get("index_name", "")
            r["sec_code"] = meta.get("sec_code", "")
            r["sec_name"] = meta.get("sec_name", "")

    theme_name_map = get_all_bk_theme_name_map_from_db(db)
    theme_family_map = build_theme_family_map(theme_name_map)
    deduped = _dedup_funds_by_theme_family(filtered_results, theme_name_map, theme_family_map)
    logger.info(f"After theme-family dedup, remaining funds: {len(deduped)}")
    return deduped

if __name__ == "__main__":
    selected = query_frequent_index_funds(user=DEFAULT_USER)
    if not selected:
        logger.info("No funds selected.")
        raise SystemExit(0)
    lines: List[str] = []
    for i, row in enumerate(selected, start=1):
        fund_code = row.get("fund_code")
        fund_name = row.get("fund_name")
        cnt = row.get("cnt")
        rank_100day = row.get("rank_100day")
        sub_type = row.get("fund_sub_type")
        lines.append(f"{i:02d}. {fund_name}({fund_code}) cnt={cnt} rank_100day={rank_100day} fund_sub_type={sub_type}")
    logger.info("Selected funds:\n" + "\n".join(lines))
