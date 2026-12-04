from src.common.logger import get_logger
import random
from typing import Optional
from src.domain.user.User import User
from src.domain.trade.TradeResult import TradeResult
from src.service.common.trade_time_service import is_trading_time
from src.api.utils.utils import is_long_holiday
from src.api.trade.buy import commit_order as api_commit_order
from src.api.fund.fund_info import getFundInfo
from src.service.fund.fund_info import get_all_fund_info
from src.common.errors import RetriableError, ValidationError, TradePasswordError
from src.service.bank.bank_account_service import getMaxhqbBank

def commit_order(user: User, sub_account_no: str, fund_code: str, amount: float) -> Optional[TradeResult]:
    """
    购买基金服务层封装：
    - 负责业务保护逻辑（交易时间判断、金额保护、余额校验、购买限额检查）
    - 调用 API 层进行实际下单请求
    """
    logger = get_logger("BuyFundService")
    extra = {"account": getattr(user, 'mobile_phone', None) or getattr(user, 'account', None), "sub_account_name": "", "action": "buy_commit", "fund_code": fund_code, "sub_account_no": sub_account_no}

    # 1) 交易时间判断
    if not is_trading_time(user):
        fund_name = None
        try:
            fi = get_all_fund_info(user, fund_code)
            fund_name = getattr(fi, "fund_name", None) if fi else None
        except Exception:
            fund_name = None
        extra2 = dict(extra)
        extra2["amount"] = float(amount) if amount is not None else amount
        extra2["fund_name"] = fund_name
        logger.info(f"{user.customer_name} 当前非交易时间，跳过提交订单: {fund_name or ''}({fund_code}) 金额: {amount}", extra=extra2)
        return None

    # 1.1) 长假期判断：如果是长假期前（距离下一个交易日超过3天），暂停买入，避免持仓时间过长不可控
    if is_long_holiday(user):
        fund_name = None
        try:
            fi = get_all_fund_info(user, fund_code)
            fund_name = getattr(fi, "fund_name", None) if fi else None
        except Exception:
            fund_name = None
        extra2 = dict(extra)
        extra2["amount"] = float(amount) if amount is not None else amount
        extra2["fund_name"] = fund_name
        logger.info(f"{user.customer_name} 当前处于长假期前夕（距下一交易日>3天），暂停买入: {fund_name or ''}({fund_code}) 金额: {amount}", extra=extra2)
        return None

    # 2) 获取银行卡信息（下单所需 + 余额保护）
    try:
        bank_card_info = user.max_hqb_bank
    except AttributeError:
        bank_card_info = None

    original_request_amount = float(amount)

    # 2.1) 基金状态与购买限额检查
    try:
        # 交易字段（如 max_purchase / can_purchase）不能盲信缓存，
        # 下单前强制拉一次基础信息，避免沿用历史限额。
        fund_info = getFundInfo(user, fund_code)
        if not fund_info:
            fund_info = get_all_fund_info(user, fund_code)
        if not fund_info:
            logger.warning(f"无法获取基金{fund_code}的信息", extra=extra)
            return None

        can_purchase = getattr(fund_info, 'can_purchase', None)
        if can_purchase is not None and not bool(can_purchase):
            logger.info(f"基金{fund_code}当前不可申购，跳过", extra=extra)
            return None

        if not hasattr(fund_info, 'max_purchase') or not fund_info.max_purchase:
            logger.warning(f"基金{fund_code}缺少限额信息", extra=extra)
            return None

        max_amount = float(fund_info.max_purchase)
        request_amount = original_request_amount
        logger.info(f"基金{fund_code}限额检查: 请求金额{request_amount}, 限额{max_amount}", extra=extra)

        exceeded_limit = False
        if request_amount > max_amount:
            logger.warning(f"购买金额{request_amount}超过基金限额{max_amount}，自动调整为限额金额", extra=extra)
            amount = max_amount
            exceeded_limit = True
    except Exception as e:
        logger.error(f"限额检查失败: {str(e)}", extra=extra)
        return None

    # 3) 金额保护（保底 10 元 + 轻微扰动）
    # 若已因限额被调整，为避免再次扰动导致接近或高于限额，这里跳过随机扰动与保底规则
    if not 'exceeded_limit' in locals() or not exceeded_limit:
        if float(amount) < 10:
            amount = 10 + round(random.uniform(0.01, 1), 2)
        else:
            amount = float(amount) - round(random.uniform(0.01, 1), 2)

    # 4) 余额校验（示例阈值：100）
    # 先读一次余额；若为0，尝试强制刷新 max_hqb_bank（避免缓存数据过期）
    # 兼容不同字段语义：有些账户 CurrentRealBalance 可能为 0，但 BankAvaVol 有可用活期宝余额
    try:
        current_real_balance = float(getattr(bank_card_info, "CurrentRealBalance", 0) if bank_card_info is not None else 0)
    except Exception:
        current_real_balance = 0.0
    try:
        bank_ava_vol = float(getattr(bank_card_info, "BankAvaVol", 0) if bank_card_info is not None else 0)
    except Exception:
        bank_ava_vol = 0.0
    if bank_card_info is None or (current_real_balance <= 0 and bank_ava_vol <= 0):
        try:
            refreshed_user = getMaxhqbBank(user)
            if refreshed_user is not None:
                user = refreshed_user
            bank_card_info = getattr(user, "max_hqb_bank", None)
            current_real_balance = float(getattr(bank_card_info, "CurrentRealBalance", 0) if bank_card_info is not None else 0)
            bank_ava_vol = float(getattr(bank_card_info, "BankAvaVol", 0) if bank_card_info is not None else 0)
            logger.info(
                f"下单前余额刷新完成: CurrentRealBalance={current_real_balance}, BankAvaVol={bank_ava_vol}",
                extra=extra,
            )
        except Exception as refresh_err:
            logger.warning(f"下单前刷新活期宝余额失败: {refresh_err}", extra=extra)
    balance = max(current_real_balance, bank_ava_vol)
    amount_to_submit = float(amount)
    logger.info(
        f"下单金额摘要: 原始请求={original_request_amount}, 实时限额={max_amount}, 实际提交={amount_to_submit}",
        extra=extra,
    )
    required_balance = max(100.0, amount_to_submit)
    if balance < required_balance:
        logger.error(
            f"银行卡余额不足: {balance} < 所需余额{required_balance}（提交金额{amount_to_submit}，最低阈值100）。"
            f"余额明细(CurrentRealBalance={current_real_balance}, BankAvaVol={bank_ava_vol})。"
            f"上下文: user_id={user.customer_no}, sub_account_no={sub_account_no}, fund_code={fund_code}",
            extra=extra,
        )
        return None

    # 5) 调用 API 层发起真实下单请求
    try:
        trade_result = api_commit_order(user, sub_account_no, fund_code, amount_to_submit)
        if trade_result is not None:
            try:
                trade_result.amount = str(amount_to_submit)
            except Exception:
                pass
        return trade_result
    except TradePasswordError:
        raise
    except RetriableError as e:
        logger.warning(f"购买API异常可重试: {e}", extra=extra)
        return None
    except ValidationError as e:
        logger.error(f"购买API解析/数据错误: {e}", extra=extra)
        return None
