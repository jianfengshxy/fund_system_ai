#!/usr/bin/env python3
"""项目目录结构迁移脚本。

将 src 下中英文混杂、大小写不规范的目录统一为英文小写分层：
  api / service / business / domain / db / common / task / web_api

支持 dry-run 与分阶段执行，使用 git mv 保留历史。

用法:
  python3 _migrate_structure.py --dry-run          # 只打印操作
  python3 _migrate_structure.py --phase 1          # 执行 Phase 1 (API 层)
  python3 _migrate_structure.py --phase 2          # 执行 Phase 2 (Service 层)
  python3 _migrate_structure.py --phase 3          # 执行 Phase 3 (Business 层 + 算法归位)
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 顶层目录重命名（先执行，保证子目录映射基于新路径）
# ---------------------------------------------------------------------------
TOP_DIR_MAP = {
    "src/API": "src/api",
    "src/bussiness": "src/business",
}

# ---------------------------------------------------------------------------
# 子目录重命名（保留在各自层级内）
# 注意：父目录必须排在子目录之前（dict 保序）。
# ---------------------------------------------------------------------------
SUB_DIR_MAP = {
    # ---- API 层子目录 ----
    "src/api/基金信息": "src/api/fund",
    "src/api/市场指数": "src/api/market_index",
    "src/api/交易管理": "src/api/trade",
    "src/api/定投计划管理": "src/api/plan",
    "src/api/自选基金": "src/api/favor",
    "src/api/资产管理": "src/api/asset",
    "src/api/组合管理": "src/api/sub_account",
    "src/api/银行卡信息": "src/api/bank",
    "src/api/大数据": "src/api/bigdata",
    "src/api/登录接口": "src/api/auth",
    "src/api/工具": "src/api/utils",
    # ---- Service 层子目录（保留在 service）----
    "src/service/公共服务": "src/service/common",
    "src/service/交易管理": "src/service/trade",
    "src/service/资产管理": "src/service/asset",
    "src/service/基金信息": "src/service/fund",
    "src/service/市场指数": "src/service/market_index",
    "src/service/市场主题": "src/service/market_theme",
    "src/service/定投管理": "src/service/plan",
    "src/service/数据同步": "src/service/sync",
    "src/service/用户管理": "src/service/user",
    "src/service/自选基金": "src/service/favor",
    "src/service/银行卡账户": "src/service/bank",
    "src/service/大数据": "src/service/bigdata",
    "src/service/AI预测": "src/service/ai_prediction",
    # Service 定投管理嵌套子目录
    "src/service/plan/定投查询": "src/service/plan/query",
    "src/service/plan/定投状态": "src/service/plan/status",
    "src/service/plan/智能定投": "src/service/plan/smart",
    "src/service/plan/组合定投": "src/service/plan/portfolio",
    # ---- Business 层子目录 ----
    "src/business/最优止盈组合": "src/business/optimal_profit",
    "src/business/见龙在田": "src/business/jianlong",
    "src/business/黄金多利组合": "src/business/gold_duoli",
    "src/business/黄金异次元": "src/business/gold_dimension",
    "src/business/自定义组合": "src/business/custom_portfolio",
    "src/business/全局智能定投处理": "src/business/global_plans",
    "src/business/组合定投": "src/business/portfolio_plan",
    "src/business/特殊止盈": "src/business/fixed_ratio_redeem",
    "src/business/主题数据": "src/business/theme_data",
    "src/business/指数数据": "src/business/index_data",
}

# ---------------------------------------------------------------------------
# 文件重命名（同目录内，旧文件名 -> 新文件名），键为「重命名后目录」。
# 仅列出文件名会改变的文件；文件名不变的文件无需列出。
# ---------------------------------------------------------------------------
FILE_RENAME_MAP = {
    # ---- API: fund ----
    "src/api/fund/FundInfo.py": "src/api/fund/fund_info.py",
    "src/api/fund/FundRank.py": "src/api/fund/fund_rank.py",
    "src/api/fund/FundRankDiagram.py": "src/api/fund/fund_rank_diagram.py",
    "src/api/fund/基金估值信息.py": "src/api/fund/fund_valuation.py",
    "src/api/fund/主动基金主题资金画像.py": "src/api/fund/active_fund_theme_profile.py",
    "src/api/fund/基金详情页.py": "src/api/fund/fund_detail_page.py",
    # ---- API: market_index ----
    "src/api/market_index/证券日线K线行情数据.py": "src/api/market_index/security_daily_kline.py",
    "src/api/market_index/指数资金流向.py": "src/api/market_index/index_fund_flow.py",
    "src/api/market_index/获取追踪指数的基金.py": "src/api/market_index/tracking_fund.py",
    "src/api/market_index/基金主题详情.py": "src/api/market_index/fund_theme_detail.py",
    "src/api/market_index/指数估值走势.py": "src/api/market_index/index_valuation_trend.py",
    "src/api/market_index/获取市场指数.py": "src/api/market_index/market_index.py",
    "src/api/market_index/获取所有主题.py": "src/api/market_index/market_theme.py",
    "src/api/market_index/指数资金热度与价格走势.py": "src/api/market_index/index_heat_price_trend.py",
    "src/api/market_index/指数阶段指标.py": "src/api/market_index/index_stage_indicator.py",
    "src/api/market_index/获取指数季度走势.py": "src/api/market_index/index_quarterly_trend.py",
    "src/api/market_index/指数详情.py": "src/api/market_index/index_detail.py",
    # ---- API: trade ----
    "src/api/trade/buyMrg.py": "src/api/trade/buy.py",
    "src/api/trade/sellMrg.py": "src/api/trade/sell.py",
    "src/api/trade/revokMrg.py": "src/api/trade/revoke.py",
    "src/api/trade/feeMrg.py": "src/api/trade/fee.py",
    # ---- API: plan ----
    "src/api/plan/SmartPlan.py": "src/api/plan/smart_plan.py",
    # ---- API: favor ----
    "src/api/favor/FavorFund.py": "src/api/favor/favor_fund.py",
    # ---- API: asset ----
    "src/api/asset/AssetManager.py": "src/api/asset/asset_manager.py",
    "src/api/asset/getAccountAnalystNew.py": "src/api/asset/account_analyst.py",
    "src/api/asset/getAssetListOfSub.py": "src/api/asset/asset_list_of_sub.py",
    "src/api/asset/getFundAssetListOfBaseV3.py": "src/api/asset/fund_asset_list.py",
    "src/api/asset/getFundAssetDetailsOfBaseSubHdt.py": "src/api/asset/fund_asset_details.py",
    # ---- API: sub_account ----
    "src/api/sub_account/SubAccountMrg.py": "src/api/sub_account/sub_account.py",
    # ---- API: bank ----
    "src/api/bank/CashBag.py": "src/api/bank/cash_bag.py",
    # ---- API: bigdata ----
    "src/api/bigdata/今日走势.py": "src/api/bigdata/today_trend.py",
    "src/api/bigdata/加仓风向标.py": "src/api/bigdata/increase_wind_vane.py",
    "src/api/bigdata/减仓风向标.py": "src/api/bigdata/decrease_wind_vane.py",
    "src/api/bigdata/主题列表返回.py": "src/api/bigdata/theme_list.py",
    "src/api/bigdata/主题选择基金.py": "src/api/bigdata/theme_select_fund.py",

    # ---- Service: trade ----
    "src/service/trade/购买基金.py": "src/service/trade/purchase.py",
    "src/service/trade/赎回基金.py": "src/service/trade/redeem.py",
    "src/service/trade/交易查询.py": "src/service/trade/trade_query.py",
    "src/service/trade/费率查询.py": "src/service/trade/fee_query.py",
    # ---- Service: fund ----
    "src/service/fund/基金信息.py": "src/service/fund/fund_info.py",
    # ---- Service: plan ----
    "src/service/plan/query/定投查询.py": "src/service/plan/query/plan_query.py",
    "src/service/plan/status/改变定投状态.py": "src/service/plan/status/change_status.py",
    "src/service/plan/smart/智能定投管理.py": "src/service/plan/smart/smart_plan.py",
    "src/service/plan/smart/创建周定投.py": "src/service/plan/smart/create_weekly.py",
    "src/service/plan/smart/创建日定投.py": "src/service/plan/smart/create_daily.py",
    "src/service/plan/smart/批量月定投创建.py": "src/service/plan/smart/create_monthly_batch.py",
    "src/service/plan/smart/批量月定投解散.py": "src/service/plan/smart/dissolve_monthly_batch.py",
    "src/service/plan/smart/更新指定基金定投信息.py": "src/service/plan/smart/update_fund_plan.py",
    "src/service/plan/smart/解散周定投.py": "src/service/plan/smart/dissolve_weekly.py",
    "src/service/plan/portfolio/组合定投管理.py": "src/service/plan/portfolio/portfolio_plan.py",
    # ---- Service: bigdata ----
    "src/service/bigdata/加仓风向标服务.py": "src/service/bigdata/increase_wind_vane_service.py",
    "src/service/bigdata/低位加仓风向标筛选.py": "src/service/bigdata/low_position_wind_vane_filter.py",
    "src/service/bigdata/获取热度指数的基金.py": "src/service/bigdata/get_hot_index_funds.py",
    "src/service/bigdata/增加智投平台基金到自选组合.py": "src/service/bigdata/add_smart_platform_funds.py",
    "src/service/bigdata/高频加仓基金查询.py": "src/service/bigdata/high_freq_increase_query.py",
    "src/service/bigdata/删除大数定律基金到自选组合.py": "src/service/bigdata/remove_law_of_large_numbers.py",
    "src/service/bigdata/增加大数定律基金到自选组合.py": "src/service/bigdata/add_law_of_large_numbers.py",
    "src/service/bigdata/获取指数净流入金额.py": "src/service/bigdata/get_index_net_inflow.py",
    "src/service/bigdata/清空自选组合.py": "src/service/bigdata/clear_favor_group.py",
    "src/service/bigdata/增加高频加仓基金到自选组合.py": "src/service/bigdata/add_high_freq_increase.py",
    "src/service/bigdata/删除智投平台基金到自选组合.py": "src/service/bigdata/remove_smart_platform.py",
    "src/service/bigdata/获取指数资金热度.py": "src/service/bigdata/get_index_heat.py",
    "src/service/bigdata/删除高频加仓基金到自选组合.py": "src/service/bigdata/remove_high_freq_increase.py",
    # ---- Service: user ----
    "src/service/user/用户信息.py": "src/service/user/user_info.py",
    # ---- Service: favor ----
    "src/service/favor/自选组合服务.py": "src/service/favor/favor_group_service.py",
    # ---- Service: bank ----
    "src/service/bank/bankAccoutService.py": "src/service/bank/bank_account_service.py",
    # ---- Business: portfolio_plan ----
    "src/business/portfolio_plan/主动型组合定投管理.py": "src/business/portfolio_plan/active_portfolio_plan.py",
    "src/business/portfolio_plan/指数型组合定投管理.py": "src/business/portfolio_plan/index_portfolio_plan.py",
    # ---- Business: fixed_ratio_redeem ----
    "src/business/fixed_ratio_redeem/定投固定比率止盈.py": "src/business/fixed_ratio_redeem/fixed_ratio_redeem.py",
}

# ---------------------------------------------------------------------------
# 算法文件归位：从 src/service/xxx算法 移到 src/business/xxx（同时重命名）。
# 旧路径为「原始路径」，目标路径为「最终路径」。
# 顺序：必须放在目录重命名之后执行。
# ---------------------------------------------------------------------------
ALGO_MOVE_MAP = {
    # 最优止盈组合（算法原目录：加仓风向标组合算法）
    "src/service/加仓风向标组合算法/加仓风向标新增.py": "src/business/optimal_profit/add_new_algorithm.py",
    "src/service/加仓风向标组合算法/加仓风向标加仓.py": "src/business/optimal_profit/increase_algorithm.py",
    "src/service/加仓风向标组合算法/加仓风向标止盈.py": "src/business/optimal_profit/redeem_algorithm.py",
    "src/service/加仓风向标组合算法/加仓风向标撤回.py": "src/business/optimal_profit/revoke_algorithm.py",
    # 见龙在田
    "src/service/见龙在田算法/见龙在田新增.py": "src/business/jianlong/add_new_algorithm.py",
    "src/service/见龙在田算法/见龙在田加仓.py": "src/business/jianlong/increase_algorithm.py",
    "src/service/见龙在田算法/见龙在田止盈.py": "src/business/jianlong/redeem_algorithm.py",
    # 黄金多利
    "src/service/黄金多利组合算法/黄金多利加仓.py": "src/business/gold_duoli/increase_algorithm.py",
    "src/service/黄金多利组合算法/黄金多利止盈.py": "src/business/gold_duoli/redeem_algorithm.py",
    # 黄金异次元
    "src/service/黄金异次元算法/黄金异次元加仓.py": "src/business/gold_dimension/increase_algorithm.py",
    "src/service/黄金异次元算法/黄金异次元止盈.py": "src/business/gold_dimension/redeem_algorithm.py",
    # 自定义组合
    "src/service/自定义组合算法/自定义组合新增.py": "src/business/custom_portfolio/add_new_algorithm.py",
    "src/service/自定义组合算法/自定义组合加仓.py": "src/business/custom_portfolio/increase_algorithm.py",
    "src/service/自定义组合算法/自定义组合止盈.py": "src/business/custom_portfolio/redeem_algorithm.py",
}

# 算法目录（移动后需要移除的空目录，git 不追踪空目录，这里仅用于 dry-run 展示）
ALGO_SRC_DIRS = [
    "src/service/加仓风向标组合算法",
    "src/service/见龙在田算法",
    "src/service/黄金多利组合算法",
    "src/service/黄金异次元算法",
    "src/service/自定义组合算法",
]

# Phase 划分
PHASE_DIR_MAPS = {
    1: {"top": {"src/API": "src/api"},
        "sub": {k: v for k, v in SUB_DIR_MAP.items() if k.startswith("src/api/")},
        "file": {k: v for k, v in FILE_RENAME_MAP.items() if k.startswith("src/api/")},
        "algo": {}},
    2: {"top": {},
        "sub": {k: v for k, v in SUB_DIR_MAP.items() if k.startswith("src/service/")},
        "file": {k: v for k, v in FILE_RENAME_MAP.items() if k.startswith("src/service/")},
        "algo": {}},
    3: {"top": {"src/bussiness": "src/business"},
        "sub": {k: v for k, v in SUB_DIR_MAP.items() if k.startswith("src/business/")},
        "file": {k: v for k, v in FILE_RENAME_MAP.items() if k.startswith("src/business/")},
        "algo": ALGO_MOVE_MAP},
}


def _phase_order(phase: int) -> list[tuple[str, dict]]:
    m = PHASE_DIR_MAPS[phase]
    return [("top", m["top"]), ("sub", m["sub"]), ("file", m["file"]), ("algo", m["algo"])]


def run_git_mv(old: Path, new: Path, dry: bool) -> None:
    if dry:
        print(f"  [git mv] {old} -> {new}")
        return
    new.parent.mkdir(parents=True, exist_ok=True)
    # 仅大小写变更（如 src/API -> src/api）在大小写不敏感文件系统上直接 rename 会失败，
    # 用临时名中转两步完成，保证 git 索引路径也正确更新。
    if old != new and str(old).lower() == str(new).lower():
        tmp = new.with_name(f"__case_tmp_{new.name}")
        subprocess.run(["git", "mv", str(old), str(tmp)], cwd=ROOT, check=True)
        subprocess.run(["git", "mv", str(tmp), str(new)], cwd=ROOT, check=True)
        return
    subprocess.run(["git", "mv", str(old), str(new)], cwd=ROOT, check=True)


def collect_moves(phase: int) -> list[tuple[str, str]]:
    """返回 (old_rel, new_rel) 的移动列表，用于生成 import 替换表。"""
    moves: list[tuple[str, str]] = []
    for _kind, mapping in _phase_order(phase):
        for old, new in mapping.items():
            moves.append((old, new))
    return moves


def build_replace_map(phase: int) -> dict[str, str]:
    """构造 import 字符串替换表：点分模块路径 -> 新点分模块路径。

    目录级：src/api/基金信息 -> src.api.fund（用于 `from X import`）
    文件级：src/api/fund/FundInfo.py -> src.api.fund.fund_info（用于 `from X.Y import`）
    """
    replace: dict[str, str] = {}
    for old, new in collect_moves(phase):
        old_mod = old.replace("/", ".").removesuffix(".py")
        new_mod = new.replace("/", ".").removesuffix(".py")
        replace[old_mod] = new_mod
    # 额外加入顶层目录本身的点分映射，兜底 `from src.API import ...`
    return replace


def build_algo_pkg_imports(phase: int) -> list[tuple[str, str, str, str]]:
    """算法归位的「包级导入」改写：from src.service.X算法 import Y -> from src.business.Z import new_y。

    算法文件从 src/service/X算法/Y.py 整体移动到 src/business/Z/new_y.py 后，
    代码里 `from src.service.X算法 import Y`（包级、空格分隔）无法被点分文件级
    映射覆盖，需单独处理。返回 [(old_dir, old_stem, new_dir, new_stem), ...]。
    """
    result: list[tuple[str, str, str, str]] = []
    for old_rel, new_rel in PHASE_DIR_MAPS[phase]["algo"].items():
        old_dir = ".".join(Path(old_rel).parent.parts)
        new_dir = ".".join(Path(new_rel).parent.parts)
        old_stem = Path(old_rel).stem
        new_stem = Path(new_rel).stem
        result.append((old_dir, old_stem, new_dir, new_stem))
    return result


def build_file_stem_map(phase: int) -> dict[str, str]:
    """文件级改名映射：旧文件名(stem) -> 新文件名(stem)。

    用于相对导入 `from .OldName import ...` 的场景（绝对路径替换覆盖不到）。
    """
    stems: dict[str, str] = {}
    for old, new in collect_moves(phase):
        if old.endswith(".py") and new.endswith(".py"):
            old_stem = Path(old).stem
            new_stem = Path(new).stem
            if old_stem != new_stem:
                stems[old_stem] = new_stem
    return stems


def apply_import_replacements(phase: int, dry: bool) -> int:
    replace = build_replace_map(phase)
    # 按 key 长度升序：必须「顶层目录 -> 子目录 -> 文件名」逐级替换。
    # 因为子目录 key 形如 `src.api.基金信息` 只在 `src.API -> src.api` 之后才出现，
    # 文件名 key 形如 `src.api.fund.FundInfo` 只在子目录替换之后才出现（级联依赖）。
    # 本映射中不存在「一个 key 是另一个 key 前缀」的情况，升序安全。
    ordered = sorted(replace.items(), key=lambda kv: len(kv[0]))

    stem_map = build_file_stem_map(phase)

    _exclude_dirs = {
        ".git", ".venv", "venv", "node_modules", "__pycache__",
        "dist", "frontend", "static", "assets", ".trae",
    }
    targets = [
        p for p in ROOT.rglob("*.py")
        if not any(part in _exclude_dirs for part in p.parts)
    ]
    changed = 0
    for py in targets:
        if py.name == "_migrate_structure.py":
            continue
        try:
            text = py.read_text(encoding="utf-8")
        except Exception:
            continue
        orig = text
        for old_mod, new_mod in ordered:
            text = text.replace(old_mod, new_mod)
        # 相对导入 `from .OldName import ...` 也需跟随文件名改名。
        # 必须锚定 `from .` 前缀，避免误伤字符串字面量（如
        # `importlib.import_module("src.service.加仓风向标组合算法...")` 里的 `.加仓风向标`）。
        for old_stem, new_stem in stem_map.items():
            text = re.sub(
                rf"(from\s+\.+){re.escape(old_stem)}(?=\s)",
                rf"\1{new_stem}",
                text,
            )
        # 算法归位的包级导入：from src.service.X算法 import Y -> from src.business.Z import new_y
        for old_dir, old_stem, new_dir, new_stem in build_algo_pkg_imports(phase):
            text = re.sub(
                rf"(from\s+){re.escape(old_dir)}(\s+import\s+){re.escape(old_stem)}(?=\s|$|,|\))",
                rf"\1{new_dir}\2{new_stem}",
                text,
            )
        if text != orig:
            changed += 1
            if not dry:
                py.write_text(text, encoding="utf-8")
            else:
                print(f"  [import] 更新 {py.relative_to(ROOT)}")
    return changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印操作，不实际执行")
    ap.add_argument("--phase", type=int, default=1, choices=[1, 2, 3], help="执行阶段")
    args = ap.parse_args()

    print(f"{'[DRY-RUN] ' if args.dry_run else ''}Phase {args.phase} 迁移开始")
    moves = collect_moves(args.phase)
    for kind, mapping in _phase_order(args.phase):
        print(f"--- {kind} ({len(mapping)}) ---")
        for old, new in mapping.items():
            run_git_mv(Path(old), Path(new), args.dry_run)

    print(f"--- import 替换 ({len(build_replace_map(args.phase))} 条映射) ---")
    n = apply_import_replacements(args.phase, args.dry_run)
    print(f"受影响文件数: {n}")
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
