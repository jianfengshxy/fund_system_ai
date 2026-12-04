import pytest
import os
import sys
import logging

# 获取项目根目录路径
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# 如果项目根目录不在Python路径中，则添加
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

# 修改导入路径，使用正确的导入路径
from src.common.constant import DEFAULT_USER, DEFAULT_FUND_PLAN_DETAIL
from src.business.optimal_profit.redeem import redeem
from index import redeem as redeem_handler
import json
from src.domain.fund_plan.fund_plan_detail import FundPlanDetail
from src.domain.user.User import User
from src.api.plan.smart_plan import getFundRations, getPlanDetailPro

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)8s] %(message)s (%(filename)s:%(lineno)d)')
logger = logging.getLogger(__name__)


def test_redeem_success():
    """测试最优止盈组合的止盈功能
    使用 DEFAULT_USER 和默认的 '最优止盈' 组合名称进行测试
    """
    # 调用 redeem 函数进行止盈操作
    result = redeem(DEFAULT_USER, "最优止盈")
    
    # 验证函数执行成功
    assert result == True


def test_redeem_all_users_success():
    """测试 redeem_all_users 函数的成功用例
    """
    # 调用 redeem_all_users 函数
    # 从redeem模块导入redeem_all_users函数
    from src.business.optimal_profit.redeem import redeem_all_users
    result = redeem_all_users()
 

def test_redeem_event_success():
    """测试 index.redeem 函数 (Event Handler)"""
    # 使用提供的 payload 制造 event
    payload = {
        "account": "13052919137",
        "password": "sWX15706",
        "sub_account_name": "飞龙在天",
        "total_budget": 1000000.0
    }
    event = {'payload': json.dumps(payload)}
    context = None  # 可以根据需要模拟 context，如果不需要则设为 None
    
    # 直接调用 redeem 函数
    redeem_handler(event, context)

def test_redeem_missing_params():
    """测试 index.redeem 函数缺少参数的情况"""
    # 测试缺少参数的情况
    payload = {
        "account": "13052919137",
        "password": "sWX15706",
        # 缺少 sub_account_name 和 total_budget
    }
    event = {'payload': json.dumps(payload)}
    context = None
    
    # 直接调用 redeem 函数
    redeem_handler(event, context)

if __name__ == "__main__":
    # 直接运行测试
    logger.info("直接运行止盈测试")
    # test_redeem_success()
    test_redeem_all_users_success()
    # test_redeem_event_success()