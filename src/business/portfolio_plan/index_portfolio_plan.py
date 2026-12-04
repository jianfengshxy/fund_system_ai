"""
指数型组合定投管理（业务编排脚本）。

定位
- 该文件属于 `src/bussiness/组合定投`，用于把多个 service/API 能力串起来，完成“指数型组合”的定投计划分析与批量创建/解散。
- 这里的“指数型”指优先从“加仓风向标”中挑选指数基金（fund_type=000 等），并基于“跟踪指数是否重复”等规则做二次筛选。

重要提醒（真实交易风险）
- 本文件会调用天天基金相关接口，可能真实创建定投计划（createPlanV3），并在部分流程中尝试触发真实买入（commit_order）。
- 直接运行脚本前请确认你使用的是可接受的账号/组合/金额配置；默认的 `user_list` 是为了本地调试方便。

主要入口
- `setup_logger_plan_for_index_funds(user, sub_account_name, budget, investment_amount)`：
  面向“单个用户 + 单个组合”的完整分析与建议输出入口，按步骤打印过程信息。
- `create_plan_by_group_for_index_funds(user, sub_account_name, budget, investment_amount)`：
  在筛选出候选指数基金后，按规则创建定投计划；并尝试为新建计划补一笔买入（若能解析到子账户）。
- `dissolve_plan_by_group_for_index_funds(user, sub_account_name, budget)`：
  解散指定组合的相关定投计划（依赖智能定投/组合定投管理能力）。
- `batch_process_users()`：遍历 `user_list` 批处理。
- `main()`：本地 CLI 入口，支持 `--batch/--user/--account/--amount/--budget` 等参数。

核心流程（对应脚本运行时的“步骤1~步骤5”输出）
1) 查询组合现有定投计划
   - 调用 `get_portfolio_plan_details(user)` 拉取定投计划列表
   - 过滤出 `subAccountName == sub_account_name` 的计划，形成当前组合已跟踪的基金/指数集合
2) 获取组合资产信息（用于预算/持仓判断）
   - 调用 `get_sub_account_asset_by_name(user, sub_account_name)` 或相关资产接口
3) 获取“加仓风向标”数据（用于候选基金池）
   - 调用 `get_fund_investment_indicators(user)`，该逻辑依赖 MySQL 缓存/落库（因此需要可用的数据库配置）
4) 过滤并生成“候选指数基金列表”
   - 仅保留指数基金类型（脚本内会按 fund_type / 子类型做过滤）
   - 再按“跟踪指数是否重复”等规则去重
5) 创建定投计划并尝试补一笔买入
   - 创建：`createPlanV3(...)`
   - 买入：`commit_order(...)`（若 `sub_account_name` 无法映射到子账户号，会提示“未找到组合账号”并跳过）

运行方式
- 推荐在项目根目录执行：
  - `venv/bin/python -m src.business.portfolio_plan.index_portfolio_plan`
- 也支持直接运行脚本（已做路径兼容）：
  - `venv/bin/python src/bussiness/组合定投/指数型组合定投管理.py`

依赖与配置
- 数据库：会通过 `src.db.DatabaseConnection -> src.common.app_config.load_database_config()` 获取连接信息
  - 优先环境变量：`DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME`
  - 其次读取项目根目录 `s.yaml` 的 `vars.common.database` 配置
"""

import sys
from pathlib import Path
import logging
from time import sleep
from typing import List, Optional

# 兼容直接运行 `python xxx.py` 的场景，此时 Python 不会自动把项目根目录加入模块搜索路径。
if __package__ in {None, ""}:
    project_root = Path(__file__).resolve().parents[3]
    project_root_str = str(project_root)
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

from src.common.logger import get_logger

from src.common.constant import DEFAULT_USER
from src.domain.user.User import User
from src.service.plan.query.plan_query import get_portfolio_plan_details
from src.service.bigdata.increase_wind_vane_service import get_fund_investment_indicators
from src.api.plan.smart_plan import createPlanV3, getFundPlanList
from src.service.plan.smart.smart_plan import dissolve_period_smart_investment
from src.service.plan.portfolio.portfolio_plan import create_period_investment_by_group
from src.service.fund.fund_info import get_all_fund_info
from src.api.sub_account.sub_account import getSubAccountNoByName
from src.service.trade.purchase import commit_order
from src.common.errors import TradePasswordError
from src.api.sub_account.sub_account import getSubAssetMultList
from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name

logger = get_logger(__name__)

# 用户配置列表
# 第一列：手机号 account
# 第二列：密码 password
# 第三列：支付密码
# 第四列：姓名
# 第五列：sub_account_name 组合名称
# 第六列：budget 预算
user_list = [
    # ("13918797997","Zj951103","Zj951103","仇晓钰","最优止盈",1000000.0),
    ("13052919137", "sWX15706", "sWX15706", "施小雨", "飞龙在天", 500000.0)
]


def setup_logger_plan_for_index_funds(user: User, sub_account_name: str, budget: float = 1000000.0, investment_amount: float = 2000.0):
    """
    指数型组合定投管理函数
    
    Args:
        user: 用户对象
        sub_account_name: 组合名称
        investment_amount: 定投金额，默认2000元
    """
    print(f"开始处理用户 {user.customer_name or user.account} 的指数型组合 '{sub_account_name}' 定投管理")
    print(f"预算金额: {budget:,.2f} 元")  # 添加预算打印以匹配主动型
    print(f"定投金额: {investment_amount:,.2f} 元")
    
    try:
        sub_account_no = getSubAccountNoByName(user, sub_account_name)
        if not sub_account_no:
            raise ValueError(f"未找到组合 '{sub_account_name}' 的账号（组合不存在或名称不匹配）")

        # 1. 找到指定组合定投计划
        print("步骤1: 查询组合定投计划...")
        
        try:
            portfolio_details = get_portfolio_plan_details(user)        
            # 过滤指定组合名称的定投计划
            target_plans = []
            for detail in portfolio_details:
                if detail.rationPlan and hasattr(detail.rationPlan, 'subAccountName'):
                    if detail.rationPlan.subAccountName == sub_account_name:
                        target_plans.append(detail)
                        print(f"找到匹配的定投计划: 计划ID={detail.rationPlan.planId}, 组合名称={detail.rationPlan.subAccountName},基金名称={detail.rationPlan.fundName},基金代码={detail.rationPlan.fundCode}")
            
            if not target_plans:
                print(f"未找到组合 '{sub_account_name}' 的现有定投计划")
            else:
                print(f"找到 {len(target_plans)} 个相关定投计划")
        except Exception as e:
            print(f"查询定投计划时出错: {e}")
            return  # 或根据需要处理
        
        # 2. 获取组合的资产信息
        print("步骤2: 获取组合资产信息...")
        
        current_asset_value = 0.0
        asset_details = []
        
        try:
            # 获取子账户资产列表
            sub_asset_response = getSubAssetMultList(user)
            if sub_asset_response.Success:
                # 查找目标组合的资产信息
                target_group = None
                if sub_asset_response.Data and sub_asset_response.Data.list_group:
                    for group in sub_asset_response.Data.list_group:
                        if group.group_name == sub_account_name:
                            target_group = group
                            break
                
                if target_group:
                    current_asset_value = float(target_group.total_amount or 0)
                    print(f"组合 '{sub_account_name}' 当前资产价值: {current_asset_value:,.2f} 元")
                    
                    try:
                        total_profit = float(target_group.total_profit or 0)
                        print(f"组合总收益: {total_profit:,.2f} 元")
                    except (ValueError, TypeError):
                        print(f"组合总收益: {target_group.total_profit or 0} 元")
                else:
                    print(f"未找到组合 '{sub_account_name}' 的资产信息")
                
                # 获取详细的资产信息
                asset_details = get_sub_account_asset_by_name(user, sub_account_name)
                if not asset_details:
                    asset_details = []
                if asset_details:
                    print(f"组合包含 {len(asset_details)} 只基金")
                    for i, asset in enumerate(asset_details[:5]):  # 只显示前5只基金
                        try:
                            asset_value = float(asset.asset_value or 0)
                            # 获取盈亏比例信息
                            profit_info = ""
                            if asset.constant_profit_rate is not None:
                                profit_rate = asset.constant_profit_rate * 100  # 转换为百分比
                                profit_info = f" (收益率: {profit_rate:+.2f}%)"
                            elif asset.hold_profit_rate is not None:
                                profit_rate = asset.hold_profit_rate * 100  # 转换为百分比
                                profit_info = f" (收益率: {profit_rate:+.2f}%)"
                            
                            print(f"  基金{i+1}: {asset.fund_name} ({asset.fund_code}) - 持有金额: {asset.asset_value} 元")
                        except (ValueError, TypeError):
                            print(f"  基金{i+1}: {asset.fund_name} ({asset.fund_code}) - 持有金额: {asset.asset_value} 元")
                    if len(asset_details) > 5:
                        print(f"  ... 还有 {len(asset_details) - 5} 只基金")
                
                # 新增判断：如果持有的基金个数大于20，则跳过新增定投计划和买入
                if len(asset_details) > 20:
                    print(f"组合 '{sub_account_name}' 持有的基金数量已超过20个 ({len(asset_details)} 个)，跳过新增定投计划和买入操作")
                    return
            else:
                print(f"获取子账户资产列表失败: {sub_asset_response.Message}")
                
        except Exception as e:
            print(f"获取资产信息时出错: {e}")
        
        # 3. 创建计划的建议
        print("步骤3: 指数基金定投计划建议...")
        
        # 调用加仓风向标函数，获取推荐基金
        print("获取加仓风向标数据...")
        indicators_response = get_fund_investment_indicators(user=user)
        if not indicators_response:
            print("❌ 获取加仓风向标数据失败")
            return
        
        # 检查返回的数据类型
        if hasattr(indicators_response, 'Data'):
            indicators_data = indicators_response.Data
        else:
            # 如果直接返回列表
            indicators_data = indicators_response
        
        print(f"获取到 {len(indicators_data)} 个加仓风向标基金")
        
        # 从组合定投计划中提取指数基金的跟踪指数（用于避免重复）
        try:
            all_existing_index_codes = set()
            for detail in target_plans:  # 修改：使用target_plans代替portfolio_details，只限于本组合
                if (hasattr(detail, 'rationPlan') and 
                    hasattr(detail.rationPlan, 'fundCode') and 
                    detail.rationPlan.fundCode):
                    try:
                        fund_info = get_all_fund_info(user, detail.rationPlan.fundCode)
                        if fund_info and hasattr(fund_info, 'fund_type') and fund_info.fund_type == "000":
                            if hasattr(fund_info, 'index_code') and fund_info.index_code:
                                all_existing_index_codes.add(fund_info.index_code)
                                print(f"  现有指数基金定投: {detail.rationPlan.fundName}({detail.rationPlan.fundCode}) 跟踪指数: {fund_info.index_code}")
                    except Exception as e:
                        print(f"获取基金 {detail.rationPlan.fundCode} 详细信息失败: {e}")
            
            print(f"现有组合定投计划中跟踪的指数: {sorted(list(all_existing_index_codes))}")
        except Exception as e:
            print(f"获取组合定投计划失败: {e}")
        
        # 过滤出指数基金且fund_sub_type为'000001'的基金
        index_funds = []
        for indicator in indicators_data:
            fund_code = indicator.fund_code
            fund_name = indicator.fund_name
            fund_type = getattr(indicator, 'fund_type', None)
            fund_sub_type = getattr(indicator, 'fund_sub_type', None)
            
            # 只处理指数基金且子类型为000001的基金
            if fund_type == '000' and fund_sub_type in ('000001','000003'):
                index_funds.append(indicator)
                print(f"  候选指数基金: {fund_name}({fund_code}) - 类型: {fund_type}, 子类型: {fund_sub_type}")
            else:
                print(f"  跳过基金: {fund_name}({fund_code}) - 类型: {fund_type or '未知'}, 子类型: {fund_sub_type or '未知'}")
        
        if not index_funds:
            print("❌ 没有找到符合条件的指数基金（fund_sub_type: 000001）")
            return
        
        print(f"筛选出 {len(index_funds)} 个符合条件的指数基金")
        
        # 检查这些基金的跟踪指数是否已有定投计划
        print("检查指数基金跟踪指数是否重复...")
        recommended_funds = []
        
        for indicator in index_funds:
            fund_code = indicator.fund_code
            fund_name = indicator.fund_name
            
            # 获取基金详细信息，检查跟踪指数
            try:
                fund_info = get_all_fund_info(user, fund_code)
                index_code = fund_info.index_code if fund_info and hasattr(fund_info, 'index_code') else "未知"
                
                if index_code in all_existing_index_codes:
                    # 找出所有跟踪该指数的基金（现在基于 portfolio_details）
                    exist_funds = []
                    for detail in portfolio_details:
                        try:
                            plan_fund_info = get_all_fund_info(user, detail.rationPlan.fundCode)
                            if plan_fund_info and hasattr(plan_fund_info, 'index_code') and plan_fund_info.index_code == index_code:
                                exist_funds.append((detail.rationPlan.fundName, detail.rationPlan.fundCode))
                        except Exception:
                            pass
                    if exist_funds:
                        exist_funds_str = ', '.join([f'{name}({code})' for name, code in exist_funds])
                        print(f'  跳过基金 {fund_name}({fund_code}): 已有跟踪相同指数({index_code})的定投计划: {exist_funds_str}')
                    else:
                        print(f'  跳过基金 {fund_name}({fund_code}): 已有跟踪相同指数({index_code})的定投计划')
                    continue
                else:
                    print(f'  推荐基金: {fund_name}({fund_code}) - 跟踪指数: {fund_info.index_code}，无重复')
                    recommended_funds.append(indicator)
                    # 添加到已存在集合中，避免本次处理中的重复
                    all_existing_index_codes.add(fund_info.index_code)
            except Exception as e:
                logger.warning(f"检查基金 {fund_code} 跟踪指数时出错: {str(e)}，跳过该基金")
        
        if not recommended_funds:
            print("✅ 所有符合条件的指数基金都已有跟踪相同指数的定投计划，无需创建新计划")
        else:
            print(f"\n💡 建议为以下 {len(recommended_funds)} 个指数基金创建定投计划:")
            
            for i, indicator in enumerate(recommended_funds, 1):
                fund_code = indicator.fund_code
                fund_name = indicator.fund_name
                print(f"  {i}. {fund_name}({fund_code}) - 建议定投: {investment_amount:,.0f} 元")
                
                # 自动创建定投计划
                try:
                    print(f"  🚀 正在为 {fund_name}({fund_code}) 创建定投计划，金额: {investment_amount:,.0f} 元")
                    
                    # 调用创建定投计划API
                    period_type = 4  # 日定投
                    response = create_period_investment_by_group(
                        user=user,
                        fund_code=fund_code,
                        amount=int(investment_amount),  
                        period_type=period_type,
                        period_value=1,
                        sub_account_name=sub_account_name
                    )
                    
                    # 检查返回值：None表示已存在定投计划，这是正常情况
                    if response is None:
                        print(f"  ℹ️  基金 {fund_name}({fund_code}) 在组合 '{sub_account_name}' 中已存在定投计划，跳过创建")
                    elif response and hasattr(response, 'Success') and response.Success:
                        if response.Data:
                            plan = response.Data
                            print(f"  ✅ 成功创建定投计划 - 计划ID: {plan.planId}")
                            # 第五步: 在组合下买入一笔该基金，金额等于定投金额
                            print("步骤5: 为新创建的定投基金买入一笔...")
                            try:
                                # 获取组合账号
                                sub_account_no = getSubAccountNoByName(user, sub_account_name)
                                if not sub_account_no:
                                    print(f"  ❌ 未找到组合 '{sub_account_name}' 的账号")
                                    continue
                                # 执行买入
                                buy_amount = int(investment_amount)
                                trade_result = commit_order(user, sub_account_no, fund_code, buy_amount)
                                if trade_result and hasattr(trade_result, 'busin_serial_no') and trade_result.busin_serial_no:
                                    print(f"  ✅ 成功买入 {fund_name}({fund_code}) - 金额: {buy_amount} 元 - 订单号: {trade_result.busin_serial_no}")
                                else:
                                    error_msg = getattr(trade_result, 'FirstError', '未知错误') if trade_result else '未知错误'
                                    print(f"  ❌ 买入失败: {error_msg}")
                            except TradePasswordError as e:
                                print(f"  ❌ 交易密码错误，终止本次流程: {str(e)}")
                                return
                            except Exception as buy_e:
                                print(f"  ❌ 买入时发生异常: {str(buy_e)}")
                        else:
                            print(f"  ❌ 创建定投计划失败: 响应数据为空")
                    else:
                        error_msg = "未知错误"
                        if response and hasattr(response, 'FirstError') and response.FirstError:
                            error_msg = response.FirstError
                        elif response and hasattr(response, 'DebugError') and response.DebugError:
                            error_msg = response.DebugError
                        print(f"  ❌ 创建定投计划失败: {error_msg}")
                        
                except Exception as e:
                    print(f"  ❌ 创建定投计划时发生异常: {str(e)}")
                    # 打印更详细的错误信息用于调试
                    import traceback
                    print(f"     详细错误信息: {traceback.format_exc()}")
        
        print(f"\n✅ 指数型组合 '{sub_account_name}' 定投管理分析完成")
        
    except ValueError as e:
        print(f"❌ {str(e)}")
        return
    except Exception as e:
        print(f"❌ 处理指数型组合定投管理时发生错误: {str(e)}")
        import traceback
        print(f"错误详情: {traceback.format_exc()}")


def create_plan_by_group_for_index_funds(user: User, sub_account_name: str, budget: float, investment_amount: float):
    """
    为指定组合创建指数基金定投计划
    
    Args:
        user: 用户对象
        sub_account_name: 组合名称
        investment_amount: 定投金额
    """
    print(f"🚀 开始为指数型组合 '{sub_account_name}' 创建定投计划，预算: {budget:,.2f} 元，定投金额: {investment_amount:,.2f} 元")
    setup_logger_plan_for_index_funds(user, sub_account_name, budget, investment_amount)


def dissolve_plan_by_group_for_index_funds(user: User, sub_account_name: str, budget: float):
    """
    解散指定组合的符合条件的指数基金定投计划
    
    Args:
        user: 用户对象
        sub_account_name: 组合名称
        budget: 预算金额
    """
    print(f"🔄 开始解散指数型组合 '{sub_account_name}' 的定投计划，预算: {budget:,.2f} 元")
    
    try:
        # 1. 找到指定组合定投计划
        print("步骤1: 查询组合定投计划...")
        
        try:
            portfolio_details = get_portfolio_plan_details(user)
            
            # 过滤指定组合名称的定投计划
            target_plans = []
            for detail in portfolio_details:
                if detail.rationPlan and hasattr(detail.rationPlan, 'subAccountName'):
                    if detail.rationPlan.subAccountName == sub_account_name:
                        target_plans.append(detail)
                        print(f"找到定投计划: 计划ID={detail.rationPlan.planId}, 基金={detail.rationPlan.fundName}({detail.rationPlan.fundCode})")
            
            if not target_plans:
                print(f"未找到组合 '{sub_account_name}' 的定投计划")
                return
            else:
                print(f"找到 {len(target_plans)} 个定投计划")
                
        except Exception as e:
            print(f"查询定投计划时出错: {e}")
            return
        
        # 2. 获取组合的资产信息
        print("步骤2: 获取组合资产信息...")
        
        current_asset_value = 0.0
        asset_details = []
        
        try:
            from src.api.sub_account.sub_account import getSubAssetMultList
            from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name
            
            # 获取子账户资产列表
            sub_asset_response = getSubAssetMultList(user)
            if sub_asset_response.Success:
                # 查找目标组合的资产信息
                target_group = None
                if sub_asset_response.Data and sub_asset_response.Data.list_group:
                    for group in sub_asset_response.Data.list_group:
                        if group.group_name == sub_account_name:
                            target_group = group
                            break
                
                if target_group:
                    current_asset_value = float(target_group.total_amount or 0)
                    print(f"组合 '{sub_account_name}' 当前资产价值: {current_asset_value:,.2f} 元")
                    
                    # 获取详细的资产信息
                    asset_details = get_sub_account_asset_by_name(user, sub_account_name)
                    if asset_details:
                        print(f"组合包含 {len(asset_details)} 只基金")
                else:
                    print(f"未找到组合 '{sub_account_name}' 的资产信息")
                    
        except Exception as e:
            print(f"获取资产信息时出错: {e}")
        
        # 3. 检查资产配置条件(组合的总资产大于70%)
        print("步骤3: 检查资产配置条件...")
        budget_threshold = budget * 0.1  # 100%预算阈值
        print(f"预算阈值 (100%): {budget_threshold:,.2f} 元")
        
        if current_asset_value <= budget_threshold:
            print(f"✅ 当前资产价值 {current_asset_value:,.2f} 元未超过{budget_threshold:,.2f}，不需要解散定投计划")
            return
        else:
            print(f"⚠️  当前资产价值 {current_asset_value:,.2f} 元已超过({budget_threshold:,.2f} 元)")
            print("⚠️  根据风控规则，需要考虑解散部分定投计划")
        
        # 4. 找出加仓风向标里面的指数代码集合
        print("步骤4: 获取加仓风向标指数...")
        
        recommended_index_codes = set()
        try:
            indicators_response = get_fund_investment_indicators(user=user)
            if indicators_response:
                # 检查返回的数据类型
                if hasattr(indicators_response, 'Data'):
                    indicators_data = indicators_response.Data
                else:
                    indicators_data = indicators_response
                
                # 过滤出指数基金且fund_sub_type为'000001'的基金，并获取追踪指数
                for indicator in indicators_data:
                    fund_type = getattr(indicator, 'fund_type', None)
                    fund_sub_type = getattr(indicator, 'fund_sub_type', None)
                    if fund_type == '000' and fund_sub_type == '000001':
                        fund_info = get_all_fund_info(user, indicator.fund_code)
                        if fund_info and hasattr(fund_info, 'index_code') and fund_info.index_code:
                            recommended_index_codes.add(fund_info.index_code)
                            print(f"  加仓风向标指数: {fund_info.index_code} from {indicator.fund_name}({indicator.fund_code})")
                
                print(f"获取到 {len(recommended_index_codes)} 个加仓风向标指数")
            else:
                print("❌ 获取加仓风向标数据失败")
                
        except Exception as e:
            print(f"获取加仓风向标时出错: {e}")
        
        # 5. 检查定投计划的基金，如果资产<=0或有效份额==0，且追踪指数不在加仓风向标中，则解散这个组合
        print("步骤5: 检查并解散符合条件的定投计划...")
        
        plans_to_dissolve = []
        
        for plan_detail in target_plans:
            plan = plan_detail.rationPlan
            fund_code = plan.fundCode
            fund_name = plan.fundName
            plan_id = plan.planId
            
            # 检查该基金的资产情况
            fund_asset_value = 0.0
            fund_available_vol = 0.0
            for asset in asset_details:
                if asset.fund_code == fund_code:
                    try:
                        fund_asset_value = float(asset.asset_value or 0)
                        fund_available_vol = float(asset.available_vol or 0)
                    except (ValueError, TypeError):
                        fund_asset_value = 0.0
                        fund_available_vol = 0.0
                    break
            
            # 判断是否需要解散
            should_dissolve = False
            reason = ""
            
            # 首先检查是否为指数基金
            try:
                fund_info = get_all_fund_info(user, fund_code)
                if fund_info and hasattr(fund_info, 'fund_type') and fund_info.fund_type == "000":
                    index_code = getattr(fund_info, 'index_code', None)
                    if fund_asset_value == 0 :
                        if index_code and index_code in recommended_index_codes:
                            reason = f"指数基金资产==0，但追踪指数 {index_code} 在加仓风向标中，保留"
                        else:
                            should_dissolve = True
                            reason = f"指数基金资产==0，且追踪指数 {index_code} 不在加仓风向标中"
                    else:
                        reason = f"指数基金有资产({fund_asset_value:,.2f}元)和份额({fund_available_vol:,.2f})，保留"
                else:
                    reason = f"非指数基金，跳过解散判断"
            except Exception as e:
                reason = f"获取基金信息失败: {e}，跳过解散判断"
            
            print(f"  基金 {fund_name}({fund_code}): {reason}")
            
            if should_dissolve:
                plans_to_dissolve.append({
                    'plan_id': plan_id,
                    'fund_code': fund_code,
                    'fund_name': fund_name,
                    'reason': reason
                })
        
        # 执行解散操作
        if not plans_to_dissolve:
            print("✅ 没有找到需要解散的指数基金定投计划")
        else:
            print(f"\n💡 准备解散以下 {len(plans_to_dissolve)} 个指数基金定投计划:")
                
            for plan_info in plans_to_dissolve:
                print(f"  🗑️  解散计划: {plan_info['fund_name']}({plan_info['fund_code']}) - {plan_info['reason']}")
                    
                try:
                    # 调用真实的解散定投计划API
                    plan_id = plan_info['plan_id']
                    fund_code = plan_info['fund_code']
                    fund_name = plan_info['fund_name']
                    
                    print(f"    📋 正在解散计划ID: {plan_id}")
                    result = dissolve_period_smart_investment(user, plan_id)
                    
                    if result and hasattr(result, 'Success') and result.Success:
                        print(f"    ✅ 成功解散定投计划: {fund_name}({fund_code})")
                    else:
                        print(f"    ❌ 解散定投计划失败: {fund_name}({fund_code})")
                        if result and hasattr(result, 'message'):
                            print(f"       错误信息: {result.message}")
                    
                except Exception as e:
                    print(f"    ❌ 解散定投计划时发生异常: {str(e)}")
                    import traceback
                    print(f"       详细错误信息: {traceback.format_exc()}")
            
            print(f"\n✅ 指数型组合 '{sub_account_name}' 定投计划解散分析完成")
        
    except Exception as e:
        print(f"❌ 处理指数型组合定投计划解散时发生错误: {str(e)}")
        import traceback
        print(f"错误详情: {traceback.format_exc()}")


def batch_process_users():
    """
    批量处理用户列表中的指数型组合定投管理
    """
    print("🔄 开始批量处理用户指数型组合定投管理")
    
    for user_info in user_list:
        try:
            account, password, paypassword, name, sub_account_name, budget = user_info
            
            # 创建用户对象
            user = User(account, password, paypassword)
            user.customer_name = name
            
            print(f"\n{'='*60}")
            print(f"处理用户: {name} ({account})")
            print(f"{'='*60}")
            
            # 执行指数型组合定投管理
            investment_amount = 2000.0  # 默认定投金额
            create_plan_by_group_for_index_funds(user, sub_account_name, budget, investment_amount)
            
        except Exception as e:
            print(f"❌ 处理用户 {user_info} 时发生错误: {str(e)}")
            continue
    
    print("\n✅ 批量处理完成")


def main():
    """
    主程序入口
    """
    print("🎯 指数型组合定投管理系统启动")
    
    # 可以选择单个用户测试或批量处理
    import argparse
    
    parser = argparse.ArgumentParser(description='指数型组合定投管理')
    parser.add_argument('--batch', action='store_true', help='批量处理所有用户')
    parser.add_argument('--user', type=str, help='指定用户手机号')
    parser.add_argument('--account', type=str, help='指定组合名称')
    parser.add_argument('--amount', type=float, default=2000.0, help='定投金额')
    parser.add_argument('--budget', type=float, help='覆盖预算金额')
    
    args = parser.parse_args()
    
    if args.batch:
        # 批量处理
        batch_process_users()
    elif args.user and args.account:
        # 单个用户处理
        user_info = None
        for info in user_list:
            if info[0] == args.user:
                user_info = info
                break
        
        if user_info:
            account, password, paypassword, name, _, budget = user_info
            user = User(account, password, paypassword)
            user.customer_name = name
            create_plan_by_group_for_index_funds(user, args.account, args.budget or budget, args.amount)
        else:
            print(f"❌ 未找到用户 {args.user}")
    else:
        # 默认处理第一个用户
        if user_list:
            account, password, paypassword, name, sub_account_name, budget = user_list[0]
            user = User(account, password, paypassword)
            user.customer_name = name
            
            print("🧪 使用默认用户进行测试")
            create_plan_by_group_for_index_funds(user, sub_account_name, args.budget or budget, args.amount)
        else:
            print("❌ 用户列表为空")
    
    print("\n🏁 程序执行完成")


if __name__ == '__main__':
    # 测试创建指数基金定投计划
    create_plan_by_group_for_index_funds(DEFAULT_USER, "指数基金组合",1000000.0,10000.0)
    
    # 测试解散指数基金定投计划
    # dissolve_plan_by_group_for_index_funds(DEFAULT_USER, "指数基金组合", 1000000.0)
