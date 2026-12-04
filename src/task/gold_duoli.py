from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from src.business.gold_duoli.increase import increase as gold_increase_biz
from src.business.gold_duoli.redeem import redeem as gold_redeem_biz
from src.service.user.user_info import get_user_all_info
from src.task.runtime import logger, parse_strategy_event


def _safe_float(value: Any, default: float) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except Exception:
        return default


def _parse_hqb_ratio_limit_enabled(value: Any, *, extra: Optional[Dict[str, Any]] = None) -> bool:
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off"}:
        return False

    logger.warning(
        f"[多利组合] 参数 hqb_ratio_limit_enabled 取值无效: {value!r}，已按 True 处理（保持活期宝风控开启）",
        extra=extra,
    )
    return True


def _parse_index_heat_filter_enabled(value: Any, *, extra: Optional[Dict[str, Any]] = None) -> bool:
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off"}:
        return False

    logger.warning(
        f"[多利组合] 参数 index_heat_filter_enabled 取值无效: {value!r}，已按 False 处理（保持资金热度过滤关闭）",
        extra=extra,
    )
    return False


def _parse_optional_bool(value: Any) -> Optional[bool]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off"}:
        return False
    return None


def _extract_fund_code(item: Dict[str, Any]) -> Optional[str]:
    code = (
        item.get("fund_code")
        or item.get("fundcode")
        or item.get("FundCode")
        or item.get("fcode")
        or item.get("FCODE")
        or item.get("code")
    )
    if code is None:
        return None
    val = str(code).strip()
    return val or None


def _extract_fund_name(item: Dict[str, Any]) -> Optional[str]:
    name_val = (
        item.get("fund_name")
        or item.get("FundName")
        or item.get("shortname")
        or item.get("fname")
        or item.get("name")
    )
    if name_val is None:
        return None
    val = str(name_val).strip()
    return val or None


def _normalize_payload_fund_list(raw: Any) -> Tuple[List[Dict[str, Any]], Set[str]]:
    if not isinstance(raw, list) or not raw:
        return [], set()
    result: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = _extract_fund_code(item)
        if not code:
            continue
        if code in seen:
            continue
        normalized: Dict[str, Any] = {"fund_code": code}
        name_val = _extract_fund_name(item)
        if name_val:
            normalized["fund_name"] = name_val
        if "amount" in item:
            normalized["amount"] = _safe_float(item.get("amount"), 0.0)
        raw_init = item.get("init_amount") if "init_amount" in item else item.get("initAmount")
        if "init_amount" in item or "initAmount" in item:
            normalized["init_amount"] = _safe_float(raw_init, 0.0)
        if "limit" in item:
            normalized["limit"] = _safe_float(item.get("limit"), 0.0)
        raw_index_heat_filter_enabled = (
            item.get("index_heat_filter_enabled")
            if "index_heat_filter_enabled" in item
            else item.get("indexHeatFilterEnabled")
        )
        parsed_index_heat_filter_enabled = _parse_optional_bool(raw_index_heat_filter_enabled)
        if parsed_index_heat_filter_enabled is not None:
            normalized["index_heat_filter_enabled"] = parsed_index_heat_filter_enabled
        if "stop_rate" in item:
            normalized["stop_rate"] = item.get("stop_rate")
        result.append(normalized)
        seen.add(code)
    return result, seen


def _merge_favorites_funds(
    *,
    user,
    group_name: str,
    base_funds: List[Dict[str, Any]],
    seen_codes: Set[str],
    default_amount: float,
    default_limit: Optional[float],
    extra: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], int, int]:
    from src.service.favor.favor_group_service import resolve_group_by_name

    group_name_key = str(group_name).strip()
    group_result = resolve_group_by_name(group_name_key, user)
    if not group_result.get("success"):
        logger.warning(
            f"[多利组合] 查询自选组合失败: {group_name_key}, "
            f"error_code={group_result.get('error_code')}, "
            f"message={group_result.get('first_error')}",
            extra=extra,
        )
        return base_funds, 0, 0

    if not group_result.get("group_found"):
        logger.warning(f"[多利组合] 未找到同名自选组合: {group_name_key}", extra=extra)
        return base_funds, 0, 0

    funds = group_result.get("funds") or []
    if not funds:
        logger.warning(f"[多利组合] 同名自选组合 {group_name_key} 下无基金", extra=extra)
        return base_funds, 0, 0

    added = 0
    skipped = 0
    for item in funds:
        if not isinstance(item, dict):
            continue
        code = _extract_fund_code(item)
        if not code:
            continue
        if code in seen_codes:
            skipped += 1
            continue
        name_val = _extract_fund_name(item)
        if "amount" in item:
            fund_amount = _safe_float(item.get("amount"), 0.0)
        else:
            fund_amount = default_amount
        fund_item: Dict[str, Any] = {"fund_code": code, "fund_name": name_val, "amount": fund_amount}
        raw_limit = item.get("limit") if "limit" in item else None
        if raw_limit not in (None, ""):
            fund_item["limit"] = _safe_float(raw_limit, default_limit if default_limit is not None else 0.0)
        elif default_limit is not None:
            fund_item["limit"] = default_limit
        base_funds.append(fund_item)
        seen_codes.add(code)
        added += 1

    return base_funds, added, skipped


def increase(event, context):
    try:
        _evt, payload, invoke_source = parse_strategy_event(event, "gold_increase")
        account = payload.get("account")
        password = payload.get("password")
        sub_account_name = payload.get("sub_account_name")
        if "amount" in payload and payload.get("amount") in (None, ""):
            amount = 0.0
        else:
            amount = _safe_float(payload.get("amount", 2000.0), 2000.0)
        raw_init_amount = payload.get("init_amount")
        if "init_amount" in payload and raw_init_amount in (None, ""):
            init_amount = 0.0
        else:
            init_amount = raw_init_amount
        limit = payload.get("limit")
        total_limit = payload.get("total_limit")
        extra = {
            "account": account,
            "sub_account_name": sub_account_name,
            "action": "gold_increase",
            "invoke_source": invoke_source,
        }
        hqb_ratio_limit_enabled = _parse_hqb_ratio_limit_enabled(
            payload.get("hqb_ratio_limit_enabled"),
            extra=extra,
        )
        index_heat_filter_enabled = _parse_index_heat_filter_enabled(
            payload.get("index_heat_filter_enabled"),
            extra=extra,
        )
        raw_fund_list = payload.get("fund_list") or payload.get("funds")
        fund_list, seen_codes = _normalize_payload_fund_list(raw_fund_list)
        if not all([account, password, sub_account_name]):
            logger.error("Payload缺少必填参数")
            return
        user = get_user_all_info(account, password)
        if not user:
            logger.error(f"获取用户 {account} 信息失败")
            return
        fund_list, added, skipped = _merge_favorites_funds(
            user=user,
            group_name=sub_account_name,
            base_funds=fund_list,
            seen_codes=seen_codes,
            default_amount=amount,
            default_limit=limit,
            extra=extra,
        )
        logger.info(
            f"[多利组合] 候选基金构建完成: payload={len(seen_codes) - added} 从自选组合新增={added} 去重跳过={skipped} "
            f"总计={len(fund_list)} 活期宝新仓限制={'开启' if hqb_ratio_limit_enabled else '关闭'} "
            f"资金热度过滤={'开启' if index_heat_filter_enabled else '关闭'}",
            extra=extra,
        )
        logger.info("[多利组合] 开始执行加仓检查...", extra=extra)
        success = gold_increase_biz(
            user,
            sub_account_name,
            amount,
            init_amount=init_amount,
            fund_list=fund_list,
            limit=limit,
            total_limit=total_limit,
            hqb_ratio_limit_enabled=hqb_ratio_limit_enabled,
            index_heat_filter_enabled=index_heat_filter_enabled,
        )
        if success:
            logger.info("[多利组合] 加仓检查/执行成功", extra=extra)
        else:
            logger.info("[多利组合] 未触发加仓或执行失败", extra=extra)
    except Exception as exc:
        logger.error(f"increase_gold_portfolio 异常: {exc}", extra={"action": "gold_increase"})


def redeem(event, context):
    try:
        _evt, payload, invoke_source = parse_strategy_event(event, "gold_redeem")
        account = payload.get("account")
        password = payload.get("password")
        sub_account_name = payload.get("sub_account_name")
        stop_rate = payload.get("stop_rate")
        raw_fund_list = payload.get("fund_list") or payload.get("funds")
        fund_list, seen_codes = _normalize_payload_fund_list(raw_fund_list)
        extra = {
            "account": account,
            "sub_account_name": sub_account_name,
            "action": "gold_redeem",
            "invoke_source": invoke_source,
        }
        if not all([account, password, sub_account_name]):
            logger.error("Payload缺少必填参数")
            return
        user = get_user_all_info(account, password)
        if not user:
            logger.error(f"获取用户 {account} 信息失败")
            return
        fund_list, added, skipped = _merge_favorites_funds(
            user=user,
            group_name=sub_account_name,
            base_funds=fund_list,
            seen_codes=seen_codes,
            default_amount=0.0,
            default_limit=None,
            extra=extra,
        )
        logger.info(
            f"[黄金多利组合] 入参检查: stop_rate={stop_rate}, payload_fund_count={len(seen_codes) - added}, favorites_added={added}, dedup_skipped={skipped}, fund_list_count={len(fund_list)}",
            extra=extra,
        )
        logger.info("[黄金多利组合] 开始执行止盈检查...", extra=extra)
        success = gold_redeem_biz(user, sub_account_name, fund_list, stop_rate=stop_rate)
        if success:
            logger.info("[黄金多利组合] 止盈检查/执行成功", extra=extra)
        else:
            logger.info("[黄金多利组合] 未触发止盈或执行失败", extra=extra)
    except Exception as exc:
        logger.error(f"redeem_gold_portfolio 异常: {exc}", extra={"action": "gold_redeem"})
