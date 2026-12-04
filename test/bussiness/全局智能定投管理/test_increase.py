import sys
import os
import logging

# 添加项目根目录到 sys.path
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../'))
sys.path.insert(0, project_root)

from src.common.constant import DEFAULT_USER
from src.business.global_plans.increase import increase
from src.api.plan.smart_plan import getPlanDetailPro

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def test_increase():
    logger.info("开始测试 increase 函数")
    
    plan_id = 'ea7b67f5c10446fb8725c6303c512ec2'
    
    # 调用函数进行加仓测试
    detail_response = getPlanDetailPro(plan_id, DEFAULT_USER)
    if detail_response.Success and detail_response.Data:
        plan_detail = detail_response.Data
        result = increase(DEFAULT_USER, plan_detail)
        
        # 验证返回结果是布尔值
        if not isinstance(result, bool):
            logger.error("返回结果不是布尔值")
            return
        
        # 打印测试结果
        logger.info(f"加仓测试结果: {'成功' if result else '失败'}")
    else:
        logger.error("获取计划详情失败")

if __name__ == "__main__":
    test_increase()