import os
import sys  # 添加此行，如果未导入
from pathlib import Path

if __package__ in {None, ""}:
    project_root = Path(__file__).resolve().parents[3]
    project_root_str = str(project_root)
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

import logging
from typing import Optional
from src.common.logger import get_logger

from src.domain.fund import fund_info
from src.service.plan.query.plan_query import get_all_fund_plan_details
from src.domain.user.User import User
from src.domain.user.User import User  
from src.domain.fund_plan.fund_plan_detail import FundPlanDetail
from src.api.trade.sell import super_transfer
from src.service.fund.fund_info import get_all_fund_info
from src.api.trade.trade import get_trades_list
from src.api.trade.revoke import revoke_order
from src.service.trade.purchase import commit_order
from src.domain.trade.TradeResult import TradeResult
from src.common.constant import DEFAULT_USER
from src.api.asset.asset_list_of_sub import get_asset_list_of_sub
from src.service.asset.get_fund_asset_detail import get_fund_asset_detail
import datetime
from datetime import datetime
import math
from src.domain.fund_plan.fund_plan import FundPlan
from src.domain.fund_plan.fund_plan_detail import FundPlanDetail
from src.api.fund.fund_rank import get_fund_growth_rate
from src.service.trade.redeem import sell_0_fee_shares
from src.service.trade.redeem import sell_low_fee_shares
from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name
from src.common.constant import DEFAULT_USER
from src.domain.asset.asset_details import AssetDetails
from src.api.trade.sell import super_transfer
from src.api.trade.revoke import revoke_order
from src.api.trade.trade import get_trades_list
from src.domain.trade.TradeResult import TradeResult
from src.api.sub_account.sub_account import getSubAccountNoByName
from src.api.trade.trade import get_bank_shares
import requests

from src.api.auth.login import inference_passport_for_bind,login
from src.domain.user import User
from src.common.constant import DEFAULT_USER
from src.service.plan.portfolio.portfolio_plan import dissolve_period_investment_by_group
from src.service.user.user_info import get_user_all_info

logger = get_logger(__name__)

#第一列：手机号 account
# 第二列：密码 password
# 第三列：支付密码
# 第四列：姓名
# 第五列：sub_account_name组合名称
# 第六列：预算
user_list = [
    ("13918797997","Zj951103","Zj951103","仇晓钰","最优止盈",300000.0),
    # ("13052919137", "sWX15706","sWX15706","最优止盈","飞龙在天",1000000.0),
    ("13820198186", "tang8186","tang8186","唐祖华","最优止盈",450000.0),
    ("17782571152", "s00127479","s00127479","邵科","最优止盈",150000.0),
    # ("13830702104", "chb201106?","chb201106?","程斌","最优止盈",100000.0),
    ("13851562586", "muyi0628","muyi0628","铁宏安","最优止盈",30000.0),
    ("13910680799", "fuliang223147","fuliang223147","梁红兵","最优止盈",40000.0),
    ("13974549306", "huigengsi937367","huigengsi937367","朱沅罗尘","最优止盈",50000.0),
    ("13977796363", "tang6363","tang6363","唐显扬","最优止盈",400000.0),
      # ("15184175351", "duxingchen123","duxingchen123","都星辰","最优止盈",20000.0),
    ("15373193078", "sy811123","sy811123","张莹莹","最优止盈",50000.0),
    ("15936530625", "wch601249697","wch601249697","王长海","最优止盈",50000.0),
    ("18648900788", "ldw88888","ldw88888","李代文","最优止盈",50000.0),
    ("13426206037", "fuyj223147","fuyj223147","付一军","最优止盈",50000.0),
    ("13500819290", "guojing1985","guojing1985","郭婧","最优止盈",200000.0),
    ("13562500306", "lilin926","lilin926","刘文杰","最优止盈",60000.0),
    ("13571973393", "wj121109","wj121109","安城","最优止盈",500000.0),
    ("13584903800", "hu123321","hu123321","胡春红","最优止盈",300000.0),
    #("13611617975", "65253056lml","65253056lml","胡琳元","最优止盈",100000000.0),
    # ("13636306263", "cy863391X","cy863391X","陈扬","最优止盈",200000.0),
    ("13817533699", "demone40","demone40","东岳亮","最优止盈",150000.0)
]


def redeem(user: User, sub_account_name: str, total_budget: Optional[float] = None) -> bool:
    """
    业务薄封装：止盈
    - 统一参数处理（含 total_budget 的缺省处理）
    - 委托 service 层算法实现（完整版：风向标跳过 + 多触发条件 + 余额兜底）
    """
    logger.info(f"业务层止盈调用：用户={getattr(user, 'customer_name', 'unknown')}, 组合={sub_account_name}", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_redeem"})
    logger.info("将使用服务层风向标止盈策略（完整版）", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_redeem"})
    try:
        from src.business.optimal_profit.redeem_algorithm import redeem_funds as service_redeem_funds
        return service_redeem_funds(user, sub_account_name, total_budget)
    except Exception as e:
        logger.error(f"业务层止盈委托失败: {e}", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_redeem"})
        return False

if __name__ == "__main__":
    # 测试 amount 不传的情况
    try:
        success = redeem(DEFAULT_USER, "飞龙在天",1000000)  
        if success:
            logging.info("测试成功（amount 未传）")
        else:
            logging.info("测试失败（amount 未传）")
    except Exception as e:
        logging.error(f"测试用户处理失败：{str(e)}")
