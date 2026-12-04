import requests
import json
import logging

if __name__ == "__main__":
    import os
    import sys

    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)
from src.common.logger import get_logger
import hashlib
from src.common.requests_session import session


from src.domain.trade.TradeResult import TradeResult
from src.domain.user.User import User
from typing import List, Optional, Dict, Any
from src.common.constant import DEFAULT_GTOKEN, IOS_CLIENT_INFO, IOS_USER_AGENT, MOBILE_KEY, PHONE_TYPE, SERVER_VERSION

def revoke_order(user: User, busin_serial_no: str, business_type: str, fund_code: str, 
                 amount: str, sub_account_no: str = "", bank_account_no: str = "") -> Dict[str, Any]:
    """
    撤回交易订单
    Args:
        user: User对象，包含用户认证信息
        busin_serial_no: 业务流水号
        business_type: 业务类型
        fund_code: 基金代码
        amount: 申请金额/份额
        sub_account_no: 子账户编号，默认为空
        bank_account_no: 银行账户号，默认为空
    Returns:
        Dict[str, Any]: 撤单结果，包含成功状态和消息
    """
    url = f"https://tradeapilvs{user.index}.1234567.com.cn/Trade/FundTrade/RevokeOrder"
    if not user.index:
        url = "https://tradeapilvs1.1234567.com.cn/Trade/FundTrade/RevokeOrder"
    
    headers = {
        "Connection": "keep-alive",
        "Host": f"tradeapilvs{user.index}.1234567.com.cn",
        "Accept": "*/*",
        "GTOKEN": DEFAULT_GTOKEN,
        "User-Agent": IOS_USER_AGENT,
        "Accept-Language": "zh-Hans-CN;q=1",
        "Referer": "https://mpservice.com/47e7241f3f0a46af8629dfe78fe62c55/release/pages/BuyTrade",
        "clientInfo": IOS_CLIENT_INFO,
        "Content-Type": "application/x-www-form-urlencoded"
    }
    
    # 对密码进行MD5加密
    password_hash = hashlib.md5(user.password.encode()).hexdigest()

    data = {
        "BankAccountNo": bank_account_no,
        "CouponsId": "",
        "CouponsType": "",
        "FollowingSubAccountNo": "",
        "FundAppsJson": f'[{{"fundCode": "{fund_code}", "amount": "{amount}"}}]',
        "IsPayPlus": "false",
        "IsRemittance": "",
        "MobileKey": MOBILE_KEY,
        "Password": password_hash,
        "RatioRefundType": "",
        "SubAccountNo": sub_account_no,
        "TotalAmounts": amount,
        "TraceID": f"{busin_serial_no}_zrA2NQcw4sld",
        "TradeType": "AsyJCJY022",
        "appType": "ttjj",
        "cToken": user.c_token,
        "phoneType": PHONE_TYPE,
        "serverVersion": SERVER_VERSION,
        "uToken": user.u_token,
        "userId": user.customer_no,
        "version": SERVER_VERSION,
        "BusinId": busin_serial_no,
        "BusinType": business_type
    }

    logger = get_logger("RevokeMrg")
    extra = {"account": getattr(user, 'mobile_phone', None) or getattr(user, 'account', None),
             "action": "revoke_order",
             "fund_code": fund_code,
             "sub_account_no": sub_account_no,
             "busin_serial_no": busin_serial_no}
    try:
        response = session.post(url, headers=headers, data=data, verify=False, timeout=30)
        response.raise_for_status()
        response_data = response.json()
        # logger.info(f"响应数据: {response_data}")
        
        success = response_data.get("Success", False)
        result = {
            "Success": success,
            "Message": response_data.get("FirstError", "未知错误") if not success else "撤回交易成功"
        }
        
        if success:
            logger.info(f"{user.customer_name}的基金{fund_code}撤回交易成功. 业务流水号: {busin_serial_no}", extra=extra)
        else:
            logger.error(f"撤回交易失败: {result['Message']}", extra=extra)
        
        return result
    except requests.exceptions.RequestException as e:
        logger.error(f"请求失败: {str(e)}", extra=extra)
        return {"Success": False, "Message": f"请求失败: {str(e)}"}
    except Exception as e:
        logger.error(f"撤回交易失败: {str(e)}", extra=extra)
        return {"Success": False, "Message": f"撤回交易失败: {str(e)}"}


if __name__ == "__main__":
    # 导入必要的模块
    import sys
    
    # 导入常量
    from src.common.constant import DEFAULT_USER
    from src.service.trade.trade_query import get_withdrawable_trades
    
    # 配置日志
    logger = get_logger("RevokeMrg")
    
    # 获取可撤单交易列表
    logger.info("开始获取可撤单交易列表")
    trades = get_withdrawable_trades(DEFAULT_USER)
    
    if not trades:
        logger.info("没有可撤单的交易")
        sys.exit(0)
    
    # 选择第一笔交易进行撤单测试
    trade = trades[0]
    logger.info(f"准备撤单: ID={trade.busin_serial_no}, 业务类型={trade.business_type}, 基金代码={trade.fund_code}, 金额/份额={trade.amount}")
    
    # 调用撤单接口
    result = revoke_order(
        DEFAULT_USER,
        trade.busin_serial_no,
        trade.business_type,
        trade.fund_code,
        trade.amount
    )
    
    # 打印结果
    if result["Success"]:
        logger.info("撤单成功")
    else:
        logger.error(f"撤单失败: {result['Message']}")
