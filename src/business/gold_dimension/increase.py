from src.domain.user.User import User
from src.business.gold_dimension.increase_algorithm import increase_gold_dimension_funds
import logging
from src.common.logger import get_logger

logger = get_logger(__name__)

def increase(user: User, sub_account_name: str, amount: float = 50000.0) -> bool:
    """
    黄金异次元组合加仓业务入口
    """
    logger.info(f"调用黄金异次元组合加仓业务，用户: {user.customer_name}, 组合: {sub_account_name}")
    return increase_gold_dimension_funds(user, sub_account_name, amount)
