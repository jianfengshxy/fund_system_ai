import logging
import yaml
from random import vonmisesvariate
import re
from typing import Dict, Optional
import threading
from concurrent.futures import ThreadPoolExecutor
import os
import sys
from pathlib import Path

if __package__ in {None, ""}:
    project_root = Path(__file__).resolve().parents[3]
    project_root_str = str(project_root)
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

from src.service.plan.query.plan_query import get_all_fund_plan_details
from src.domain.user.User import User
from src.domain.user.User import User  
from src.domain.fund_plan.fund_plan_detail import FundPlanDetail
from src.api.trade.sell import super_transfer
from src.service.fund.fund_info import get_all_fund_info
from src.api.trade.trade import get_trades_list, get_bank_shares
from src.api.trade.revoke import revoke_order
from src.service.trade.purchase import commit_order
from src.domain.trade.TradeResult import TradeResult
from src.common.constant import DEFAULT_USER, BANK_BALANCE_THRESHOLD, PROFIT_THRESHOLD_FOR_LOW_BALANCE, HQB_RATIO_THRESHOLD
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
from src.service.trade.redeem import sell_usable_non_zero_fee_shares
from src.api.bank.cash_bag import getCashBagAvailableShareV2
from src.service.bigdata.increase_wind_vane_service import get_fund_investment_indicators
from src.api.asset.asset_manager import GetMyAssetMainPartAsync
from src.service.common.nav_gate_service import nav5_gate
from src.service.common.estimated_profit_service import calc_estimated_change, calc_estimated_profit_rate

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

from src.domain.asset.asset_details import AssetDetails

def default_user_redeem_all_fund_plans():
    """默认用户批量止盈"""
    # 打印测试开始信息
    logger.info("开始执行默认用户批量止盈函数")  
    # 调用函数进行批量止盈
    redeem_all_fund_plans(DEFAULT_USER)
    logger.info(f"{DEFAULT_USER.customer_name}所有定投计划止盈操作已执行")

def redeem_all_fund_plans(user: User, stop_rate_overrides: Optional[Dict[str, float]] = None):
    fund_plan_details = get_all_fund_plan_details(user)
    
    # 资产预过滤：按组合账号批量获取资产
    # 提取所有涉及的组合账号
    sub_accounts = set(plan.rationPlan.subAccountNo for plan in fund_plan_details)
    logger.info(f"涉及组合账号: {sub_accounts}，开始批量预取资产...")
    
    # (sub_account_no, fund_code) -> AssetDetails
    assets_map = {}
    
    for sub_account in sub_accounts:
        try:
            # 获取该组合下的所有资产
            assets = get_asset_list_of_sub(user, sub_account)
            if assets:
                for asset in assets:
                    key = (sub_account, asset.fund_code)
                    assets_map[key] = asset
            # logger.info(f"组合 {sub_account} 预取资产成功，共 {len(assets)} 条记录")
        except Exception as e:
            logger.error(f"组合 {sub_account} 预取资产失败: {e}")

    # 过滤出有持仓的计划
    redeemable_plans = []
    for plan in fund_plan_details:
        sub_account = plan.rationPlan.subAccountNo
        fund_code = plan.rationPlan.fundCode
        
        asset = assets_map.get((sub_account, fund_code))
        # 只有持有资产且资产价值大于0的才需要执行止盈检查
        if asset and asset.asset_value > 0:
            redeemable_plans.append((plan, asset))
            
    logger.info(f"经过资产过滤后，剩余{len(redeemable_plans)}个计划需要执行止盈 (原{len(fund_plan_details)}个)")
    
    if not redeemable_plans:
        logger.info("无持仓计划需要止盈，结束。")
        return

    with ThreadPoolExecutor(max_workers=1) as executor:
        futures = [executor.submit(redeem, user, plan_detail, asset, stop_rate_overrides)
                  for plan_detail, asset in redeemable_plans]
        
    results = [future.result() for future in futures]
    logger.info(f"{user.customer_name}有{len(results)}个定投计划执行止盈操作.")
    

# 止盈算法实现
def redeem(
    user: User,
    plan_detail: FundPlanDetail,
    pre_fetched_asset_detail: Optional[AssetDetails] = None,
    stop_rate_overrides: Optional[Dict[str, float]] = None,
) -> bool:
    """
    止盈算法实现

    Args:
        user: 用户对象
        plan_detail: 定投计划详情对象
    Returns:
        bool: 止盈操作是否成功
    """
    customer_name=user.customer_name
    logger.info(f"开始执行止盈算法，用户：{customer_name}")
    
    # 获取基金信息
    fund_code = plan_detail.rationPlan.fundCode
    fund_info = get_all_fund_info(user, fund_code)
    fund_name = fund_info.fund_name
    logger.info(f"基金信息：{fund_name}({fund_code})，可申购：{fund_info.can_purchase}，可赎回：{fund_info.can_redeem}")
    
    if not fund_info.can_redeem:
        logger.info(f"{fund_name}不可赎回")
        return True
    sub_account_no = plan_detail.rationPlan.subAccountNo
    sub_account_name = plan_detail.rationPlan.subAccountName
    
    shares = None
    
    def get_shares_lazy():
        nonlocal shares
        if shares is None:
             try:
                 shares = get_bank_shares(user, sub_account_no, fund_code)
             except Exception as e:
                 logger.warning(f"获取银行份额信息失败: {e}")
                 shares = []
        return shares
    
    period_type = plan_detail.rationPlan.periodType
    period_value = plan_detail.rationPlan.periodValue
    
    fund_amount = plan_detail.rationPlan.amount 
    stop_rate = 1.0
    payload_stop_rate = None
    if stop_rate_overrides:
        payload_stop_rate = stop_rate_overrides.get(str(fund_code).strip())
    
    try:
        if pre_fetched_asset_detail is not None:
             asset_detail = pre_fetched_asset_detail
        else:
             asset_detail = get_fund_asset_detail(user, sub_account_no, fund_code)
        
        if asset_detail is not None:
            plan_assets = asset_detail.asset_value
            fund_type = fund_info.fund_type
            constant_profit_rate = asset_detail.constant_profit_rate  # 移除 * 100
            logger.info(f"{fund_name}资产详情获取成功 - 资产价值: {asset_detail.asset_value}, 收益率: {constant_profit_rate}%, 估值增长率: {fund_info.estimated_change}%, 在途交易数: {asset_detail.on_way_transaction_count}")
        else:
            logger.info(f"组合{sub_account_no}的{fund_name}{fund_code}资产为空。Skip ..........")
            return True
    except Exception as e:
        logger.error(f"获取资产详情失败: {e}")
        return False
        
    on_way_transaction_count = asset_detail.on_way_transaction_count
    times = plan_assets // fund_amount
    volatility = fund_info.volatility 
    
    # 获取当前收益率和估值增长率
    current_profit_rate = constant_profit_rate if constant_profit_rate is not None else 0.0
    estimated_profit_rate, estimated_change, label_est = calc_estimated_profit_rate(current_profit_rate, fund_info)
    rank_100 = fund_info.rank_100day
    
    logger.info(f"{fund_name}收益率计算：当前收益率{current_profit_rate}%，估值变化{estimated_change}%，预估收益率{estimated_profit_rate}%（{label_est}）")
    logger.info(f"{fund_name}其他指标：波动率{volatility}%，100日排名{rank_100}，投资次数{times}")
    is_qdii_fund = (str(getattr(asset_detail, "fund_type", "") or "") == 'a') or ("QDII" in str(fund_name or "").upper())
   
    if asset_detail.available_vol <= 0.01:
        # logger.info("份额为空，返回False")
        return False
        
    if estimated_profit_rate < 1.0:
        logger.info(f"组合{sub_account_no}的{fund_name}{fund_code}的收益率{estimated_profit_rate}小于1.0.")
        return True
 
    logger.info("开始检查止盈条件...")
        
    # 趋势门槛：只有净值低于5日均值时才允许止盈
    est_nav = getattr(fund_info, 'estimated_value', None)
    prev_nav = getattr(fund_info, 'nav', None)
    nav5 = getattr(fund_info, 'nav_5day_avg', None)
    try:
        est_val = float(est_nav) if est_nav is not None else (float(prev_nav) if prev_nav is not None else None)
        nav5_val = float(nav5) if nav5 is not None else None
    except Exception:
        est_val = None
        nav5_val = None

    if est_val is None or nav5_val is None:
        logger.info(f"止盈趋势门槛检查：缺少用于对比的净值（estimated_value={est_nav}, prev_nav={prev_nav}, nav_5day_avg={nav5}），跳过止盈")
        return True

    # 基金级 payload 覆盖优先；未配置时回退到现有代码里的波动率动态止盈
    if payload_stop_rate is not None:
        stop_rate = float(payload_stop_rate)
        logger.info(
            f"组合{sub_account_no}的{fund_name}{fund_code}命中payload止盈率配置，设置止盈点={stop_rate:.2f}"
        )
    else:
        stop_rate = min(max(float(volatility), 3.0), 10.0)
        logger.info(
            f"组合{sub_account_no}的{fund_name}{fund_code}未命中payload止盈率配置，"
            f"波动率={volatility:.2f}，设置止盈点={stop_rate:.2f}（不低于3.0）"
        )

    if is_qdii_fund and estimated_profit_rate > 3.0:
        logger.info(f"{customer_name}的止盈操作开始：QDII基金{fund_name}{fund_code}预估收益{estimated_profit_rate},赎回0费率份额,实际止盈点:3.0")
        sell_0_fee_shares(user,sub_account_no,fund_code,get_shares_lazy())

    if estimated_profit_rate > stop_rate:
        logger.info(f"{customer_name}的止盈操作开始：基金{fund_name}{fund_code}预估收益{estimated_profit_rate},实际止盈点:{stop_rate}")
        sell_low_fee_shares(user,sub_account_no,fund_code,get_shares_lazy())
        return True
    else:
        logger.info(f"基本止盈条件检查：预估收益{estimated_profit_rate} <= 止盈点{stop_rate}，不满足条件")
        
    # 获取活期宝银行卡列表
    logger.info("开始检查银行卡余额相关条件...")
    hqb_ratio_percent = 0.0
    
    try:
        asset_response = GetMyAssetMainPartAsync(user)
        if asset_response.Success and asset_response.Data:
            CurrentRealBalance = asset_response.Data.get('HqbValue', 0.0)
            TotalAssetValue = asset_response.Data.get('TotalValue', 0.0)
            
            if TotalAssetValue > 0:
                hqb_ratio_percent = (CurrentRealBalance / TotalAssetValue) * 100.0
            
            logger.info(f"从资产API获取: HqbValue={CurrentRealBalance}, TotalValue={TotalAssetValue}, HqbRatio={hqb_ratio_percent:.2f}%")
        else:
            raise Exception("资产API调用失败")
    except Exception as e:
        logger.warning(f"获取资产信息失败，回退到原银行卡信息(无法计算占比，默认0%): {str(e)}")
        bank_card_info = user.max_hqb_bank    
        CurrentRealBalance = bank_card_info.CurrentRealBalance
        hqb_ratio_percent = 0.0
        logger.info(f"银行卡余额：{CurrentRealBalance}, 强制活期宝占比: 0.0%")
    
    # 新增逻辑：指数型基金000，且不含QDII，且100日排名>90（极高位置），卖出0费率份额
    # if fund_type == '000' and "QDII" not in fund_name and rank_100 is not None and rank_100 > 90:
    #     logger.info(f"{customer_name}的{fund_name}{fund_code}止盈操作开始：指数基金(000)且非QDII，100日排名{rank_100}>90(极高位置)，赎回0费率份额")
    #     sell_0_fee_shares(user, sub_account_no, fund_code, get_shares_lazy())
    #     return True

    # 添加风控状态日志
    if hqb_ratio_percent < HQB_RATIO_THRESHOLD:
        forced_stop_rate = 3.0 if is_qdii_fund else PROFIT_THRESHOLD_FOR_LOW_BALANCE
        logger.info(
            f"【风控状态】活期宝占比{hqb_ratio_percent:.2f}% < {HQB_RATIO_THRESHOLD}%阈值，"
            f"强制启用止盈模式（{'QDII' if is_qdii_fund else '非QDII'}止盈点={forced_stop_rate:.1f}%）。"
        )
        if estimated_profit_rate > forced_stop_rate:
            if is_qdii_fund:
                logger.info(
                    f"{customer_name}的止盈操作开始：QDII基金{fund_name}{fund_code}触发活期宝低水位强制止盈，"
                    f"活期宝占比:{hqb_ratio_percent:.2f}%, 阈值:{HQB_RATIO_THRESHOLD}%, "
                    f"预估收益{estimated_profit_rate}, 实际止盈点:{forced_stop_rate}"
                )
                sell_0_fee_shares(user, sub_account_no, fund_code, get_shares_lazy())
            else:
                logger.info(
                    f"{customer_name}的止盈操作开始：基金{fund_name}{fund_code}触发活期宝低水位强制止盈，"
                    f"活期宝占比:{hqb_ratio_percent:.2f}%, 阈值:{HQB_RATIO_THRESHOLD}%, "
                    f"预估收益{estimated_profit_rate}, 实际止盈点:{forced_stop_rate}"
                )
                sell_low_fee_shares(user, sub_account_no, fund_code, get_shares_lazy())
            return True

        logger.info(
            f"{fund_name}{fund_code}活期宝低水位强制止盈未触发："
            f"预估收益{estimated_profit_rate} <= 止盈点{forced_stop_rate}"
        )
        return True
    else:
        logger.info(f"【风控状态】活期宝占比{hqb_ratio_percent:.2f}% >= {HQB_RATIO_THRESHOLD}%阈值，启用波动率止盈模式。")
    logger.info("所有止盈条件都不满足，返回True")
    return True


if __name__ == "__main__":
    # 直接运行测试
    redeem_all_fund_plans(DEFAULT_USER)
    
