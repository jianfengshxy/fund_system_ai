import sys
import os
import logging





# 添加项目根目录到 sys.path
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../'))
sys.path.insert(0, project_root)

from src.common.constant import DEFAULT_USER
from src.business.global_plans.redeem import redeem_all_fund_plans
from src.service.user.user_info import get_user_all_info
from src.service.user.user_info import get_user_all_info

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def test_redeem_all_fund_plans():
    logger.info("开始测试 redeem_all_fund_plans 函数")
    # user = get_user_all_info("13500819290","guojing1985")
    # 调用函数进行批量止盈测试
    redeem_all_fund_plans(DEFAULT_USER)
    # redeem_all_fund_plans(user)
    # redeem_all_fund_plans(user)
    
    # 验证是否正确执行
    logger.info("所有定投计划止盈操作已执行")
    logger.info("测试完成")

if __name__ == "__main__":
    test_redeem_all_fund_plans()