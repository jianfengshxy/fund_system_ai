import logging
import os
import sys
from pathlib import Path

if __package__ in {None, ""}:
    project_root = Path(__file__).resolve().parents[3]
    project_root_str = str(project_root)
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

from src.domain.user.User import User
from src.service.bigdata.increase_wind_vane_service import get_fund_investment_indicators
from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name
from src.service.fund.fund_info import get_all_fund_info
from src.service.trade.purchase import commit_order
from src.api.sub_account.sub_account import getSubAccountNoByName
from src.common.constant import DEFAULT_USER
from src.service.trade.trade_query import count_success_trades_on_prev_nav_day
from src.service.common.estimated_profit_service import calc_estimated_change, calc_estimated_profit_rate
logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

def increase(user: User, sub_account_name: str = "飞龙在天", amount: int = 10000.0) -> bool:
    """组合定投加仓实现"""
    # 第一步：获取加仓风向标
    indicators = get_fund_investment_indicators(days=10, threshold=3, user=user)
    logger.info(f"获取加仓风向标: {indicators}")

    # 获取组合账号
    sub_account_no = getSubAccountNoByName(user, sub_account_name)

    # 第二步：找到对应组合的资产并遍历
    asset_details_list = get_sub_account_asset_by_name(user, sub_account_name)
    if asset_details_list is None:
        logger.info(f"{user.customer_name} 在组合 {sub_account_name} 中没有基金资产.")
        return True

    for asset_detail in asset_details_list:
        if asset_detail.fund_code is None:
            continue
        fund_code = asset_detail.fund_code
        fund_name = asset_detail.fund_name

        # 获取基金信息
        fund_info = get_all_fund_info(user, fund_code)

        # 计算预估收益率
        estimated_profit_rate, estimated_change, label_est = calc_estimated_profit_rate(asset_detail.constant_profit_rate, fund_info)
        logger.info(f"基金 {fund_name} ({fund_code}) 预估收益率: {estimated_profit_rate}（{label_est}）")

        # 如果预估收益率 > -1.0% 跳过
        if estimated_profit_rate > -1.0:
            logger.info(f"预估收益率 {estimated_profit_rate} > -1.0%，跳过 {fund_name}")
            continue

        # 如果有在途交易跳过 -> 改为按昨日净值日成功交易判断
        prev_day_success_count = count_success_trades_on_prev_nav_day(user, fund_code, sub_account_no)
        if prev_day_success_count > 0:
            logger.info(f"{fund_name} 昨日成交成功 {prev_day_success_count} 笔（按昨日净值日统计，替代在途交易判断），跳过")
            continue

        # 如果不在加仓风向标跳过（增强逻辑：对于指数基金，检查追踪指数）
        in_indicators = fund_code in [ind.fund_code for ind in indicators]
        if not in_indicators:
            fund_info = get_all_fund_info(user, fund_code)
            if fund_info and fund_info.fund_type == "000" and fund_info.index_code:
                if any(ind.index_code == fund_info.index_code for ind in indicators if hasattr(ind, 'index_code')):
                    in_indicators = True

        if not in_indicators:
            logger.info(f"{fund_name} 不在加仓风向标中，跳过")
            continue

        # 如果都成立则买入基金
        try:
            commit_order(user, sub_account_no, fund_code, amount)
            logger.info(f"{user.customer_name} 在组合 {sub_account_name} 中购买基金 {fund_name} ({fund_code})，金额: {amount} 成功")
        except Exception as e:
            logger.error(f"购买失败: {str(e)}")
            return False

    return True

if __name__ == "__main__":
    # 直接运行测试
    increase(DEFAULT_USER)
