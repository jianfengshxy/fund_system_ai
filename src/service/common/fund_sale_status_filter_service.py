from typing import Any, Dict, List, Tuple

from src.api.fund.fund_info import getFundInfo
from src.common.logger import get_logger

logger = get_logger(__name__)


def is_fund_purchasable(fund_info) -> Tuple[bool, str]:
    """
    判断基金当前是否可申购（即是否仍在正常销售）。

    ISBUY 口径：
      - 1: 可申购
      - 4: 暂停申购但可赎回
      - 其他: 停止销售/封闭，不可申购

    Returns:
        (是否可申购, 原因)
    """
    if fund_info is None:
        return False, "fund_info_missing"
    can_purchase = getattr(fund_info, "can_purchase", None)
    if can_purchase is None:
        return False, "can_purchase_missing"
    if can_purchase:
        return True, "ok"
    return False, "暂停申购/停止销售(ISBUY!=1)"


def filter_indices_by_tracking_fund_status(
    user,
    indices: List[Dict[str, Any]],
    scene_name: str,
) -> List[Dict[str, Any]]:
    """
    过滤跟踪基金已停止销售/暂停申购的指数。

    仅保留跟踪基金当前可申购（ISBUY==1）的指数；
    状态查询失败时按保守策略放弃该指数，与费率过滤器保持一致。
    """
    if not indices:
        return []

    status_cache: Dict[str, Tuple[bool, str]] = {}
    filtered: List[Dict[str, Any]] = []

    for idx in indices:
        index_code = str(idx.get("index_code") or "")
        index_name = str(idx.get("index_name") or "Unknown")
        fund_code = str(idx.get("track_fund_code") or "").strip()
        fund_name = str(idx.get("track_fund_name") or "Unknown")

        if not fund_code:
            logger.info(f"[{scene_name}] 跳过 {index_code} {index_name}: 无跟踪基金代码")
            continue

        try:
            if fund_code not in status_cache:
                status_cache[fund_code] = is_fund_purchasable(getFundInfo(user, fund_code))
            ok, reason = status_cache[fund_code]
        except Exception as e:
            logger.warning(
                f"[{scene_name}] 放弃 {index_code} {index_name}: "
                f"跟踪基金 {fund_code} {fund_name} 状态查询失败 ({e})"
            )
            continue

        if not ok:
            logger.info(
                f"[{scene_name}] 放弃 {index_code} {index_name}: "
                f"跟踪基金 {fund_code} {fund_name} 已停止销售/暂停申购 ({reason})"
            )
            continue

        filtered.append(idx)

    return filtered
