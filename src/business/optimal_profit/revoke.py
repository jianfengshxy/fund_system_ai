import logging
import os
import sys
import re
from pathlib import Path

if __package__ in {None, ""}:
    project_root = Path(__file__).resolve().parents[3]
    project_root_str = str(project_root)
    if project_root_str not in sys.path:
        sys.path.insert(0, project_root_str)

from src.domain.user.User import User
from src.common.constant import DEFAULT_USER
from src.service.user.user_info import get_user_all_info
from src.service.trade.trade_query import get_withdrawable_trades
from src.api.trade.revoke import revoke_order
from src.api.sub_account.sub_account import getSubAccountNoByName

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 用户列表，与参考文件相同
user_list = [
    ("13918797997","Zj951103","Zj951103","仇晓钰","最优止盈",1000000.0),
    ("13820198186", "tang8186","tang8186","唐祖华","最优止盈",450000.0),
    ("17782571152", "s00127479","s00127479","邵科","最优止盈",150000.0),
    ("13851562586", "muyi0628","muyi0628","铁宏安","最优止盈",30000.0),
    ("13910680799", "fuliang223147","fuliang223147","梁红兵","最优止盈",40000.0),
    ("13974549306", "huigengsi937367","huigengsi937367","朱沅罗尘","最优止盈",50000.0),
    ("13977796363", "tang6363","tang6363","唐显扬","最优止盈",400000.0),
    ("15373193078", "sy811123","sy811123","张莹莹","最优止盈",50000.0),
    ("15936530625", "wch601249697","wch601249697","王长海","最优止盈",50000.0),
    ("18648900788", "ldw88888","ldw88888","李代文","最优止盈",50000.0),
    ("13426206037", "fuyj223147","fuyj223147","付一军","最优止盈",50000.0),
    ("13500819290", "guojing1985","guojing1985","郭婧","最优止盈",200000.0),
    ("13562500306", "lilin926","lilin926","刘文杰","最优止盈",60000.0),
    ("13571973393", "wj121109","wj121109","安城","最优止盈",500000.0),
    ("13584903800", "hu123321","hu123321","胡春红","最优止盈",300000.0),
    ("13817533699", "demone40","demone40","东岳亮","最优止盈",150000.0)
]

def revoke_all_users():
    # 遍历用户列表  
    for user_info in user_list:
        account = user_info[0]
        password = user_info[1]
        pay_password = user_info[2]
        name = user_info[3]
        sub_account_name = user_info[4]
        budget = user_info[5]
        
        try:
            user = get_user_all_info(account, password)
            if not user:
                logger.error(f"获取用户 {name} 信息失败")
                continue
            logger.info(f"开始撤回用户：{user.customer_name} 的交易")
            # 执行撤回操作
            revoke(user, sub_account_name)
            logger.info(f"用户：{user.customer_name} 撤回完成")
        except Exception as e:
            logger.error(f"处理用户 {name} 失败，错误信息：{str(e)}")
            continue

def revoke(user: User, sub_account_name: str = "最优止盈") -> bool:
    """撤回算法实现：
    1. 获取组合账号
    2. 查询可撤回交易
    3. 遍历每个可撤回交易并执行撤回
    Args:
        user: 用户对象
        sub_account_name: 组合名称
    Returns:
        bool: 是否成功
    """
    customer_name = user.customer_name
    # 根据组合名称获取组合账号
    sub_account_no = getSubAccountNoByName(user, sub_account_name)
    if not sub_account_no:
        logger.error(f"未找到组合 {sub_account_name} 的账号")
        return False
    
    # 查询可撤回交易
    trades = get_withdrawable_trades(user, sub_account_no=sub_account_no)
    if not trades:
        logger.info(f"{customer_name} 在组合 {sub_account_name} 中没有可撤回交易")
        return True
    
    logger.info(f"{customer_name} 在组合 {sub_account_name} 中找到 {len(trades)} 个可撤回交易")
    
    success = True
    # 撤回全部可撤回交易：为每条交易计算正确的业务代码
    for trade in trades:
        try:
            # 优先使用业务代码作为撤回 BusinType
            bus_code = getattr(trade, 'business_code', None) or getattr(trade, 'display_business_code', None)
            if bus_code is None:
                text = getattr(trade, 'business_type', '') or ''
                m = re.search(r"(\d{2,3})", str(text))
                bus_code = m.group(1) if m else '22'
            result = revoke_order(
                user,
                trade.busin_serial_no,
                str(bus_code),
                trade.fund_code,
                trade.amount,
                sub_account_no=sub_account_no
            )
            if result['Success']:
                logger.info(f"成功撤回交易: {trade.busin_serial_no} (基金: {trade.fund_code})", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_revoke", "busin_serial_no": trade.busin_serial_no, "fund_code": trade.fund_code})
            else:
                logger.error(f"撤回交易 {trade.busin_serial_no} 失败: {result['Message']}", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_revoke", "busin_serial_no": trade.busin_serial_no, "fund_code": trade.fund_code})
                success = False
        except Exception as e:
            logger.error(f"撤回交易 {trade.busin_serial_no} 时异常: {str(e)}", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "optimal_revoke", "busin_serial_no": trade.busin_serial_no, "fund_code": trade.fund_code})
            success = False
    
    return success

if __name__ == "__main__":
    # 直接运行测试
    try:
        revoke(DEFAULT_USER, "马丁格尔plus")
        logging.info(f"用户 {DEFAULT_USER.customer_name} 撤回操作完成")
    except Exception as e:
        logging.error(f"测试用户撤回失败：{str(e)}")
