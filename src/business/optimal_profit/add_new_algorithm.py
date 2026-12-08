# 顶部导入片段
import logging
import sys
import os
from typing import Dict, List, Optional, Set

# 获取项目根目录路径
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# 如果项目根目录不在Python路径中，则添加
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.common.logger import get_logger
from src.domain.user.User import User
from src.service.asset.get_fund_asset_detail import get_sub_account_asset_by_name
from src.api.sub_account.sub_account import getSubAccountNoByName
from src.service.fund.fund_info import get_all_fund_info
from src.domain.asset.asset_details import AssetDetails
from src.service.plan.portfolio.portfolio_plan import create_period_investment_by_group
from src.service.bigdata.increase_wind_vane_service import get_fund_investment_indicators
from src.service.trade.purchase import commit_order
from src.common.constant import DEFAULT_USER  # 添加导入，如果需要
from src.api.fund.fund_rank import get_fund_growth_rate
from src.common.errors import TradePasswordError  # 新增：捕获密码错误异常
from src.service.common.nav_gate_service import nav5_gate
from src.api.trade.fee import getFee
from src.service.common.redeem_fee_filter_service import is_high_frequency_index_fee_ok
from src.service.common.risk_control_service import check_hqb_risk_allowed
from src.service.common.fund_theme_group_service import (
    get_primary_theme,
)
from src.service.common.index_heat_service import get_latest_realtime_index_heat
from src.service.bigdata.主题组去重 import (
    build_theme_codes_by_family,
    build_theme_family_map,
    format_theme_family_entries,
    get_all_bk_theme_name_map_from_db,
)

# 配置日志
logger = get_logger(__name__)


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except Exception:
        return default


def _get_dedup_theme_codes_from_fund_info(fund_info) -> List[str]:
    if not fund_info:
        return []

    fund_type = str(getattr(fund_info, "fund_type", "") or "").strip()
    if fund_type == "000":
        relate_themes = sorted(
            getattr(fund_info, "relate_themes", None) or [],
            key=lambda item: _safe_float(getattr(item, "corr_1y", None), 0.0),
            reverse=True,
        )
        for theme in relate_themes:
            sec_code = str(getattr(theme, "sec_code", "") or "").strip()
            if sec_code.upper().startswith("BK"):
                return [sec_code]

    theme_codes: List[str] = []
    for theme in getattr(fund_info, "theme_infos", None) or []:
        sec_code = str(getattr(theme, "sec_code", "") or "").strip()
        if sec_code.upper().startswith("BK") and sec_code not in theme_codes:
            theme_codes.append(sec_code)

    for theme in getattr(fund_info, "relate_themes", None) or []:
        sec_code = str(getattr(theme, "sec_code", "") or "").strip()
        if sec_code.upper().startswith("BK") and sec_code not in theme_codes:
            theme_codes.append(sec_code)

    if not theme_codes:
        primary_theme = get_primary_theme(fund_info)
        if primary_theme:
            sec_code = str(primary_theme[0] or "").strip()
            if sec_code.upper().startswith("BK"):
                theme_codes.append(sec_code)

    return theme_codes


def _get_theme_family_entries_from_fund_info(fund_info, theme_name_map: Dict[str, str], theme_family_map: Dict[str, str]) -> List[Dict[str, object]]:
    theme_codes = _get_dedup_theme_codes_from_fund_info(fund_info)
    family_to_theme_codes = build_theme_codes_by_family(theme_codes, theme_name_map, theme_family_map)
    result: List[Dict[str, object]] = []
    for family_name, family_theme_codes in family_to_theme_codes.items():
        result.append({
            "theme_family": family_name,
            "theme_codes": list(family_theme_codes),
            "theme_names": [theme_name_map.get(code, code) for code in family_theme_codes],
        })

    if result:
        return result

    index_code = str(getattr(fund_info, "index_code", "") or "").strip()
    if index_code:
        return [{
            "theme_family": f"index:{index_code}",
            "theme_codes": [],
            "theme_names": [],
        }]
    return []


def _get_theme_family_keys_and_label(fund_info, theme_name_map: Dict[str, str], theme_family_map: Dict[str, str]):
    entries = _get_theme_family_entries_from_fund_info(fund_info, theme_name_map, theme_family_map)
    keys = [f"theme_family:{entry['theme_family']}" for entry in entries]
    label = format_theme_family_entries(entries)
    return keys, label, entries

def _check_wind_vane_hqb_risk(user: User, total_budget: float, threshold: float = 20.0) -> bool:
    """
    加仓风向标策略专用风控：
    判断 活期宝余额 是否小于 预算 * threshold%
    如果小于，返回 False (表示风险过高，不通过)
    否则返回 True (通过)
    """
    try:
        ratio_risk_passed = check_hqb_risk_allowed(user, threshold=threshold)
        if not ratio_risk_passed:
            logger.info(f"[加仓风向标] 风控拦截：活期宝占比低于阈值{threshold}%")
            return False

        if getattr(user, "max_hqb_bank", None) is None:
            try:
                from src.service.bank.bank_account_service import getMaxhqbBank
                getMaxhqbBank(user)
            except Exception:
                pass

        current_hqb = None
        bank = getattr(user, "max_hqb_bank", None)
        if bank is not None:
            try:
                current_hqb = float(getattr(bank, "CurrentRealBalance", 0.0) or 0.0)
            except Exception:
                current_hqb = 0.0
            if current_hqb <= 0:
                try:
                    current_hqb = float(getattr(bank, "BankAvaVol", 0.0) or 0.0)
                except Exception:
                    current_hqb = 0.0

        if current_hqb is None:
            current_hqb = float(getattr(user, 'hqb_value', 0) or 0)
        min_req = total_budget * (threshold / 100.0)
        logger.info(f"[加仓风向标] 资金检查：活期宝余额={current_hqb:.2f}，预算阈值={min_req:.2f} (total_budget={total_budget}, threshold={threshold}%)")

        if current_hqb < min_req:
            logger.info(
                f"[加仓风向标] 风控拦截：活期宝余额({current_hqb:.2f}) "
                f"小于总预算({total_budget})的{threshold}%({min_req:.2f})"
            )
            return False
        return True
    except Exception as e:
        logger.warning(f"[加仓风向标] 活期宝检查异常: {e}，默认通过")
        return True

def _get_max_funds_threshold() -> int:
    """
    读取最大基金数量阈值：
    - 优先读取环境变量 MAX_FUNDS_THRESHOLD
    - 非法或未设置时回退为 30
    """
    env_val = os.environ.get('MAX_FUNDS_THRESHOLD')
    if env_val is None or env_val == "":
        return 20
    try:
        return int(env_val)
    except ValueError:
        logger.warning(f"环境变量 MAX_FUNDS_THRESHOLD 非法值: {env_val}，回退为默认 30")
        return 20


def add_new_funds(
    user: User,
    sub_account_name: str,
    total_budget: float,
    amount: Optional[float] = None,
    fund_type: str = 'all',
    fund_num: int = 3,
    spread_days: int = 5
) -> bool:
    """
    新增基金策略（最小集成落地）：
    - fund_num: 本次最多买入的基金只数（默认5）
    - spread_days: 预算摊薄天数（默认5）；仅当未传入amount时生效
    - fund_type: 'all' | 'index' | 'non_index'
    流程：
      1) 获取组合资产与持仓
      2) 若“基金数>=阈值”且“资产总和>总预算的80%”，停止新增（联合条件）
      3) 获取风向标并按 fund_type 过滤，去除已持有及重复指数
      4) 按排名排序并截取前 fund_num 只
      5) 根据余额可用性下调买入只数
      6) 下单
    """
    import time
    import random

    if not sub_account_name:
        raise ValueError("sub_account_name 是必填参数，不能为空")
    if total_budget is None:
        raise ValueError("total_budget 是必填参数，不能为空")

    logger.info(
        f"开始为用户 {user.customer_name} 执行新增基金操作，总预算：{total_budget}元，基金类型：{fund_type}，"
        f"fund_num={fund_num}，spread_days={spread_days}",
        extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "wind_add_new"}
    )
    # 读取最大基金数阈值（本地/云端统一）
    MAX_FUNDS_THRESHOLD = _get_max_funds_threshold()

    # 计算预算分配
    if amount is None:
        base_per_fund = round(total_budget / max(MAX_FUNDS_THRESHOLD, 1) / max(spread_days, 1), 2)
    else:
        base_per_fund = float(amount)
    logger.info(f"单只基金基础买入金额: {base_per_fund}元", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "wind_add_new"})



    logger.info("========== 开始执行新增基金算法（最小落地版） ===========", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "wind_add_new"})
    logger.info(f"用户: {user.customer_name}，组合名称: {sub_account_name}", extra={"account": getattr(user,'mobile_phone',None) or getattr(user,'account',None), "sub_account_name": sub_account_name, "action": "wind_add_new"})

    # 0) 策略特定风控：活期宝余额 vs 总预算（要求 >= 预算的10%）
    if not _check_wind_vane_hqb_risk(user, total_budget, threshold=10.0):
        logger.info(f"[加仓风向标] 活期宝储备不足{threshold}，退出新增流程")
        return True

    try:
        fee_cache: Dict[str, Dict] = {}
        fund_info_cache: Dict[str, Optional[object]] = {}
        index_heat_cache: Dict[str, Optional[float]] = {}
        theme_name_map = get_all_bk_theme_name_map_from_db()
        theme_family_map = build_theme_family_map(theme_name_map)

        def _get_cached_fund_info(fund_code: str):
            if not fund_code:
                return None
            if fund_code not in fund_info_cache:
                fund_info_cache[fund_code] = get_all_fund_info(user, fund_code)
            return fund_info_cache[fund_code]

        def _get_init_heat_score(fund_info) -> Optional[float]:
            if getattr(fund_info, 'fund_type', None) != '000':
                return None
            index_code = getattr(fund_info, 'index_code', None)
            if not index_code:
                return None
            return get_latest_realtime_index_heat(user, index_code, cache=index_heat_cache)

        # 1) 获取组合资产与持仓
        user_assets = get_sub_account_asset_by_name(user, sub_account_name)
        if user_assets is None:
            logger.error(f"获取用户组合 {sub_account_name} 资产失败")
            return False

        user_fund_codes: Set[str] = set()
        user_group_keys: Set[str] = set()
        for asset in user_assets:
            # 记录已持有基金代码
            if getattr(asset, 'fund_code', None):
                user_fund_codes.add(asset.fund_code)
            try:
                fund_info = _get_cached_fund_info(getattr(asset, "fund_code", None))
                group_keys, _, _ = _get_theme_family_keys_and_label(fund_info, theme_name_map, theme_family_map)
                for group_key in group_keys:
                    user_group_keys.add(group_key)
            except Exception as e:
                logger.warning(f"获取基金 {getattr(asset, 'fund_code', 'N/A')} 信息失败: {e}")

        # 仅当“基金数量过多”且“资产总和超过70%”两个条件同时满足时，才退出
        total_asset_value = sum(
            (asset.asset_value or 0.0) for asset in user_assets
            if hasattr(asset, 'asset_value')
        )
        if (len(user_assets) >= MAX_FUNDS_THRESHOLD and total_asset_value > total_budget * 0.8):
            logger.info(
                f"用户 {user.customer_name} 的基金数量已达到{MAX_FUNDS_THRESHOLD}个，且资产总和({total_asset_value}元)"
                f"已超过总预算({total_budget}元)的80%({total_budget * 0.8}元)，停止新增基金"
            )
            return True
        else:
            count = len(user_assets)
            ratio = (total_asset_value / total_budget) if total_budget else None
            ratio_pct_str = f"{ratio*100:.2f}%" if ratio is not None else "N/A"

            reasons = []
            if count < MAX_FUNDS_THRESHOLD:
                reasons.append(f"基金数量未达到{MAX_FUNDS_THRESHOLD}个(当前{count}个)")
            if total_budget and total_asset_value <= total_budget * 0.8:
                reasons.append(f"资产占比未超过80%(当前{total_asset_value}元/{total_budget}元={ratio_pct_str})")
            if not total_budget:
                reasons.append("总预算为0或未设置，无法计算资产占比")

            reason_text = "；".join(reasons) if reasons else "条件计算异常"
            logger.info(f"用户 {user.customer_name} 未满足停止新增条件：{reason_text}，继续执行新增流程")

        # 2) 获取加仓风向标数据并按 fund_type 过滤
        wind_vane_funds = get_fund_investment_indicators(user=user)
        if not wind_vane_funds:
            logger.error("获取加仓风向标数据失败")
            return False

        if fund_type == 'index':
            wind_vane_funds = [f for f in wind_vane_funds if getattr(f, 'fund_type', None) == '000']
        elif fund_type == 'non_index':
            wind_vane_funds = [f for f in wind_vane_funds if getattr(f, 'fund_type', None) != '000']
        # 'all' 不过滤

        # 去除已持有的基金；指数基金避免重复跟踪同一指数；新增：在候选阶段应用净值门槛
        candidates = []
        grouped_candidates: Dict[str, Dict[str, object]] = {}
        for f in wind_vane_funds:
            code = getattr(f, 'fund_code', None)
            if not code or code in user_fund_codes:
                continue

            name = getattr(f, 'fund_name', code or 'N/A')
            ftype = getattr(f, 'fund_type', None)

            # 获取基金信息（用于指数去重与净值门槛）
            try:
                info = _get_cached_fund_info(code)
            except Exception as e:
                logger.warning(f"获取基金 {code} 信息失败，跳过该基金：{e}")
                continue

            group_keys, group_label, group_entries = _get_theme_family_keys_and_label(info, theme_name_map, theme_family_map)
            conflicted_keys = [group_key for group_key in group_keys if group_key in user_group_keys]
            if conflicted_keys:
                logger.info(
                    f"主题重复，跳过新增：{name}({code})，"
                    f"{group_label} 已在当前持仓中存在"
                )
                continue

            if ftype == '000':
                try:
                    key = str(code)
                    if key not in fee_cache:
                        fee_cache[key] = getFee(user, key)
                    ok, reason = is_high_frequency_index_fee_ok(fee_cache.get(key))
                    if not ok:
                        logger.info(f"指数基金费率结构不满足高频要求，跳过新增：{name}({code}) ({reason})")
                        continue
                except Exception as e:
                    logger.warning(f"获取指数基金 {code} 费率失败，跳过该基金：{e}")
                    continue

            # 新增：候选阶段净值门槛
            if not nav5_gate(info, name, code, logger):
                # 日志由公共方法输出
                continue
            
            # 记录成功通过风向标+净值门槛的候选基金条件
            rank_100 = getattr(f, 'rank_100day', '未知')
            product_rank = getattr(f, 'product_rank', '未知')
            logger.info(
                f"成功通过净值门槛加入最终候选: {name}({code}) "
                f"[fund_type={ftype}, rank_100day={rank_100}, product_rank={product_rank}, groups={group_label}]"
            )

            if group_keys:
                existing = None
                for group_key in group_keys:
                    if group_key in grouped_candidates:
                        existing = grouped_candidates[group_key]
                        break
                current_heat = _get_init_heat_score(info)
                current_rank = getattr(f, 'product_rank', float('inf'))
                existing_rank = getattr(existing['fund'], 'product_rank', float('inf')) if existing else float('inf')
                should_replace = False
                if existing is None:
                    should_replace = True
                else:
                    existing_info = existing['fund_info']
                    existing_heat = existing['heat_score']
                    if getattr(info, 'fund_type', None) == '000' and getattr(existing_info, 'fund_type', None) == '000':
                        if current_heat is not None and existing_heat is not None and abs(current_heat - existing_heat) > 1e-9:
                            should_replace = current_heat > existing_heat
                        elif current_heat is not None and existing_heat is None:
                            should_replace = True
                        elif current_heat is None and existing_heat is not None:
                            should_replace = False
                        else:
                            should_replace = current_rank < existing_rank
                    else:
                        should_replace = current_rank < existing_rank
                if should_replace:
                    if existing is not None:
                        logger.info(
                            f"主题去重保留更优候选：{name}({code}) 替换 "
                            f"{getattr(existing['fund'], 'fund_name', 'N/A')}({getattr(existing['fund'], 'fund_code', 'N/A')})，"
                            f"{group_label}，heat_score={current_heat if current_heat is not None else '-'}，"
                            f"product_rank={current_rank}"
                        )
                        stale_keys = [key for key, value in grouped_candidates.items() if value is existing]
                        for stale_key in stale_keys:
                            grouped_candidates.pop(stale_key, None)
                    candidate_payload = {
                        'fund': f,
                        'fund_info': info,
                        'heat_score': current_heat,
                        'group_label': group_label,
                        'theme_family_entries': group_entries,
                    }
                    for group_key in group_keys:
                        grouped_candidates[group_key] = candidate_payload
                else:
                    logger.info(
                        f"主题去重跳过候选：{name}({code})，"
                        f"{group_label} 已保留更优基金 {getattr(existing['fund'], 'fund_name', 'N/A')}({getattr(existing['fund'], 'fund_code', 'N/A')})"
                    )
            else:
                setattr(f, "theme_family_entries", group_entries)
                candidates.append(f)

        seen_candidate_codes: Set[str] = set()
        for candidate in grouped_candidates.values():
            candidate_fund = candidate['fund']
            candidate_code = getattr(candidate_fund, 'fund_code', None)
            if not candidate_code or candidate_code in seen_candidate_codes:
                continue
            setattr(candidate_fund, "theme_family_entries", candidate.get("theme_family_entries") or [])
            seen_candidate_codes.add(candidate_code)
            candidates.append(candidate_fund)

        if not candidates:
            logger.info("候选基金为空：风向标基金均已持有或主题重复，退出新增流程")
            return True

        # 按产品排名升序（越小越优），无排名置于末尾
        try:
            candidates.sort(key=lambda f: getattr(f, 'product_rank', float('inf')))
        except Exception as e:
            logger.warning(f"按排名排序候选基金失败，将按原顺序处理：{e}")

        # 限制本次最多买入 fund_num 只
        selected_funds = candidates[:max(fund_num, 1)]
        logger.info(f"候选基金数: {len(candidates)}，计划买入: {len(selected_funds)} 只")

        if base_per_fund <= 0:
            logger.info(f"单只基金买入金额无效({base_per_fund})，退出新增流程")
            return True

        # 4) 获取子账户编号
        sub_account_no = getSubAccountNoByName(user, sub_account_name)
        if not sub_account_no:
            logger.error(f"获取子账户编号失败: {sub_account_name}")
            return False

        # 5) 下单
        success_count = 0
        # 新增：估算净值（无估值则用上一交易日净值）> 5 日均值门槛
        for f in selected_funds:
            code = getattr(f, 'fund_code', None)
            name = getattr(f, 'fund_name', code or 'N/A')
            buy_amount = base_per_fund
            
            # 记录过滤条件检查结果
            filter_checks = []
        
            # 判断是否可申购（若可获取）
            info = None
            try:
                info = _get_cached_fund_info(code)
                if info and hasattr(info, 'can_purchase') and not info.can_purchase:
                    logger.warning(f"基金 {name}({code}) 当前不可申购，跳过")
                    # 打印过滤条件汇总（即使失败）
                    filter_checks.append("✗ 申购状态检查失败（当前不可申购）")
                    logger.info(f"[过滤条件汇总] 基金 {name}({code}) 检查结果:")
                    for check in filter_checks:
                        logger.info(f"  {check}")
                    continue
                else:
                    filter_checks.append("✓ 申购状态检查通过（可申购）")
            except Exception as e:
                logger.warning(f"获取基金 {code} 申购状态失败，跳过该基金：{e}")
                filter_checks.append("✗ 申购状态检查失败（获取信息异常）")
                logger.info(f"[过滤条件汇总] 基金 {name}({code}) 检查结果:")
                for check in filter_checks:
                    logger.info(f"  {check}")
                continue

            if not info:
                logger.info(f"无法获取基金信息，跳过新增：{name}({code})")
                filter_checks.append("✗ 基金信息检查失败（无法获取信息）")
                logger.info(f"[过滤条件汇总] 基金 {name}({code}) 检查结果:")
                for check in filter_checks:
                    logger.info(f"  {check}")
                continue
            else:
                filter_checks.append("✓ 基金信息检查通过（成功获取信息）")
        
            # 新增：估算净值（或上一交易日净值）> 5 日均值判定，不满足则跳过（公共方法）
            if not nav5_gate(info, name, code, logger):
                logger.info(f"净值未达条件（未处于上升趋势），跳过新增：{name}({code})")
                filter_checks.append("✗ 净值门槛检查失败（未处于上升趋势）")
                logger.info(f"[过滤条件汇总] 基金 {name}({code}) 检查结果:")
                for check in filter_checks:
                    logger.info(f"  {check}")
                continue
            else:
                filter_checks.append("✓ 净值门槛检查通过（处于上升趋势）")

            # 打印过滤条件汇总信息
            logger.info(f"[过滤条件汇总] 基金 {name}({code}) 满足所有条件:")
            for check in filter_checks:
                logger.info(f"  {check}")
            
            # 补充日志：打印所有最终过滤条件，便于人工辅助定位为何没买
            rank_100_final = getattr(info, 'rank_100day', '未知')
            rank_30_final = getattr(info, 'rank_30day', '未知')
            year_val = getattr(info, 'year_return', '未知')
            half_year_val = getattr(info, 'six_month_return', '未知')
            logger.info(f"所有条件验证通过，准备购买：{name}({code}) [year_return={year_val}, half_year_return={half_year_val}, rank_100day={rank_100_final}, rank_30day={rank_30_final}]，金额={buy_amount}元")
        
            try:
                result = commit_order(user, sub_account_no, code, buy_amount)
                if result:
                    order_no = getattr(result, 'busin_serial_no', 'N/A')
                    actual_amount = getattr(result, 'amount', buy_amount)
                    logger.info(f"买入成功: {name}({code}) - 金额: {actual_amount}元 - 订单号: {order_no}")
                    success_count += 1
                else:
                    logger.error(f"买入失败: {name}({code})")
            except Exception as e:
                logger.error(f"买入基金 {name}({code}) 时发生异常: {e}")

            # 控制频率，防止过快请求
            time.sleep(random.uniform(0.3, 0.8))

        logger.info(f"本次新增完成，成功买入 {success_count}/{len(selected_funds)} 只基金")
        return success_count > 0

    except Exception as e:
        logger.error(f"新增基金算法执行失败: {e}")
        import traceback
        logger.error(f"异常堆栈: {traceback.format_exc()}")
        return False
        
if __name__ == "__main__":
    try:
        from src.service.user.user_info import get_user_all_info

        test_user = get_user_all_info(getattr(DEFAULT_USER, "account", ""), getattr(DEFAULT_USER, "password", ""))
        if not test_user:
            logger.error("用户信息刷新失败，无法继续测试")
            sys.exit(1)

        bank = getattr(test_user, "max_hqb_bank", None)
        hqb = getattr(bank, "CurrentRealBalance", None) if bank is not None else None
        logger.info(f"测试用户: {test_user.customer_name}, 活期宝: {hqb if hqb is not None else getattr(test_user, 'hqb_value', 'N/A')}")
        add_new_funds(test_user, "飞龙在天", 1000000.0, fund_type="non_index")
        logger.info(f"用户 {test_user.customer_name} 新增操作完成")
    except Exception as e:
        logger.error(f"测试用户处理失败：{str(e)}")
