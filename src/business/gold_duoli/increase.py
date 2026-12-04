from typing import Optional, List, Dict

from src.domain.user.User import User
from src.business.gold_duoli.increase_algorithm import increase_gold_funds
from src.common.logger import get_logger

logger = get_logger(__name__)

def increase(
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
    黄金多利组合加仓业务入口
    """
    logger.info(f"调用黄金多利组合加仓业务，用户: {user.customer_name}, 组合: {sub_account_name}")
    return increase_gold_funds(
        user,
        sub_account_name,
        amount,
        init_amount=init_amount,
        fund_list=fund_list,
        limit=limit,
        total_limit=total_limit,
        hqb_ratio_limit_enabled=hqb_ratio_limit_enabled,
        index_heat_filter_enabled=index_heat_filter_enabled,
    )
