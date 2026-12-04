# -*- coding: utf-8 -*-
"""
市场指数数据服务
  - 负责从天天基金 API 获取指数数据并写入 MySQL
  - 静态属性 → market_index_static 表
  - 每日动态数据 → market_index_daily 表

使用方法:
  service = MarketIndexService()
  service.sync_all_indices(user)          # 拉取列表+手动注册重点指数
  service.sync_all_history_for_index(user, code)  # 拉取 PE/PB/价格/热度历史
  service.get_index_history(code, start, end)     # 查询历史数据供 AI 分析用
"""

import sys
import os
from bisect import bisect_right, insort
from datetime import datetime, timedelta

root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, List, Dict

from src.common.logger import get_logger
from src.domain.user.User import User
from src.db.database_connection import DatabaseConnection

logger = get_logger(__name__)

SYNC_TYPE_NAMES = ("宽基", "行业", "主题", "海外", "策略")

# 指数同步并发度：行情接口对高频并发较敏感，取保守值
INDEX_SYNC_MAX_WORKERS = 4


def _run_index_tasks(codes: List[str], worker) -> Dict[str, tuple]:
    """
    按指数并发执行外部接口任务，单个指数失败不影响其它指数。

    Returns:
        {index_code: (是否成功, 结果或异常对象)}
    """
    outcomes: Dict[str, tuple] = {}
    if not codes:
        return outcomes
    with ThreadPoolExecutor(max_workers=INDEX_SYNC_MAX_WORKERS) as executor:
        future_map = {executor.submit(worker, code): code for code in codes}
        for future in as_completed(future_map):
            code = future_map[future]
            try:
                outcomes[code] = (True, future.result())
            except Exception as exc:  # 单个指数失败不应中断整体同步
                outcomes[code] = (False, exc)
    return outcomes

# 重点关注的指数：即使不在市场指数列表 API 中也要手动注册
PRIORITY_INDICES: List[Dict] = [
    {
        "index_code": "399971", "index_name": "中证传媒",
        "full_index_name": "中证传媒指数",
        "type_name": "行业", "type_code": "001002",
        "sec_name": "传媒,通信", "sec_code": "BK000450",
        "maker_name": "中证指数", "index_type": "",
        "is_quot": "1", "is_use_pbp": "1", "rea_profile": "",
    },
    {
        "index_code": "970070", "index_name": "创业板人工智能",
        "full_index_name": "创业板人工智能指数",
        "type_name": "主题", "type_code": "001003",
        "sec_name": "人工智能", "sec_code": "BK000292",
        "maker_name": "深交所", "index_type": "",
        "is_quot": "1", "is_use_pbp": "1", "rea_profile": "",
    },
]


class MarketIndexService:
    """市场指数数据服务"""

    def __init__(self):
        self._db = DatabaseConnection()

    @staticmethod
    def _guess_index_secid(index_code: str) -> str:
        """
        仅按“指数”语义推断 secid。

        说明：
          - 000001 在通用证券语义下可能被识别成个股，但在指数同步场景里应映射为上证指数。
          - BK 主题代码不使用东财日线成交额接口。
        """
        code = (index_code or "").strip().upper()
        if not code:
            return ""

        # 特殊指数需要显式映射，避免被通用前缀规则误判。
        if code == "899050":
            return "0.899050"
        if code == "950125":
            return "2.950125"

        if code.startswith("BK"):
            return ""

        if code.startswith(("H", "930", "931")):
            return f"2.{code}"

        if code.startswith("399"):
            return f"0.{code}"

        if code.startswith("000"):
            return f"1.{code}"

        if code.startswith(("97", "98")):
            return f"0.{code}"

        return code

    @staticmethod
    def _estimate_trade_days_by_period(period: str) -> int:
        """
        将项目里的 period 参数映射成大致需要回补的交易日数量。
        """
        period_map = {
            "w": 7,
            "y": 35,
            "n": 260,
            "3n": 780,
            "10n": 1200,
        }
        return period_map.get(period, 260)

    def _fetch_index_trade_amount_by_date(
        self,
        user: User,
        index_code: str,
        period: str,
    ) -> Dict[str, Optional[float]]:
        """
        拉取指数历史成交额，返回 {trade_date: amount}。

        东财日线 K 线单次最多返回 120 条，因此这里按 end 日期向前翻页。
        """
        from src.api.market_index.security_daily_kline import get_security_day_kline

        secid = self._guess_index_secid(index_code)
        if not secid:
            logger.warning(f"[{index_code}] 无法映射成交额 secid，跳过成交额同步")
            return {}

        target_trade_days = self._estimate_trade_days_by_period(period)
        amount_by_date: Dict[str, Optional[float]] = {}
        end: Optional[str] = None
        request_count = 0

        while len(amount_by_date) < target_trade_days and request_count < 20:
            remaining = max(target_trade_days - len(amount_by_date), 1)
            resp = get_security_day_kline(
                user,
                secid=secid,
                end=end,
                lmt=min(120, remaining),
                klt=101,
                fqt=0,
            )
            if not resp.success or not resp.data or not resp.data.items:
                logger.warning(
                    f"[{index_code}] 成交额日线获取失败: secid={secid}, end={end or ''}, "
                    f"error={resp.first_error if resp else 'unknown'}"
                )
                break

            items = resp.data.items
            new_rows = 0
            for item in items:
                if not item.PDATE or item.PDATE in amount_by_date:
                    continue
                amount_by_date[item.PDATE] = item.AMOUNT
                new_rows += 1

            earliest_date = items[0].PDATE if items else None
            if new_rows == 0 or not earliest_date:
                break

            earliest_dt = datetime.strptime(earliest_date, "%Y-%m-%d").date()
            end = (earliest_dt - timedelta(days=1)).strftime("%Y%m%d")
            request_count += 1

            if len(items) < 120:
                break
            time.sleep(0.1)

        logger.info(
            f"[{index_code}] 成交额历史获取完成: {len(amount_by_date)} 条, "
            f"period={period}, 请求 {request_count} 次"
        )
        return amount_by_date

    def _fetch_index_main_net_inflow_by_date(
        self,
        user: User,
        index_code: str,
        period: str,
    ) -> Dict[str, Optional[float]]:
        """
        拉取指数历史主力净流入，返回 {trade_date: main_net_inflow}。
        """
        from src.api.market_index.security_daily_kline import get_security_day_flow_kline

        secid = self._guess_index_secid(index_code)
        if not secid:
            logger.warning(f"[{index_code}] 无法映射主力净流入 secid，跳过主力净流入同步")
            return {}

        target_trade_days = self._estimate_trade_days_by_period(period)
        inflow_by_date: Dict[str, Optional[float]] = {}
        end: Optional[str] = None
        request_count = 0

        while len(inflow_by_date) < target_trade_days and request_count < 20:
            remaining = max(target_trade_days - len(inflow_by_date), 1)
            resp = get_security_day_flow_kline(
                user,
                secid=secid,
                end=end,
                lmt=min(120, remaining),
                klt=101,
            )
            if not resp.success or not resp.data or not resp.data.items:
                logger.warning(
                    f"[{index_code}] 主力净流入日线获取失败: secid={secid}, end={end or ''}, "
                    f"error={resp.first_error if resp else 'unknown'}"
                )
                break

            items = resp.data.items
            new_rows = 0
            for item in items:
                if not item.PDATE or item.PDATE in inflow_by_date:
                    continue
                inflow_by_date[item.PDATE] = item.MAIN_NET_INFLOW
                new_rows += 1

            earliest_date = items[0].PDATE if items else None
            if new_rows == 0 or not earliest_date:
                break

            earliest_dt = datetime.strptime(earliest_date, "%Y-%m-%d").date()
            end = (earliest_dt - timedelta(days=1)).strftime("%Y%m%d")
            request_count += 1

            if len(items) < 120:
                break
            time.sleep(0.1)

        logger.info(
            f"[{index_code}] 主力净流入历史获取完成: {len(inflow_by_date)} 条, "
            f"period={period}, 请求 {request_count} 次"
        )
        return inflow_by_date

    # ===================== 静态属性 =====================

    def sync_all_indices(self, user: User) -> int:
        """
        同步所有市场指数的静态属性到 market_index_static 表。
        1) 翻页拉取全部指数列表（每页 30 条，循环直到返回为空）
        2) 合并手动注册的重点指数
        使用 REPLACE INTO 批量写入。
        """
        from src.api.market_index.market_index import get_market_index

        all_items = []
        page = 1
        while True:
            resp = get_market_index(user, type_code="0", page_index=page, page_size=30)
            if not resp.success or not resp.items:
                break
            for it in resp.items:
                all_items.append({
                    "index_code": it.INDEXCODE or "",
                    "index_name": it.INDEXNAME or "",
                    "full_index_name": it.FULLINDEXNAME or "",
                    "type_name": it.TYPE_NAME or "",
                    "type_code": it.TYPE_CODE or "",
                    "sec_name": it.SEC_NAME or "",
                    "sec_code": it.SEC_CODE or "",
                    "maker_name": it.MAKERNAME or "",
                    "index_type": it.INDEXTYPE or "",
                    "is_quot": str(it.ISQUOT or 0),
                    "is_use_pbp": str(it.ISUSEPBP or 0),
                    "rea_profile": it.REAPROFILE or "",
                })
            logger.info(f"静态属性翻页: page={page}, 本页 {len(resp.items)} 条, 累计 {len(all_items)} 条")
            if len(resp.items) < 30:
                break
            page += 1
            time.sleep(0.3)

        # 合并手动注册的重点指数
        existing_codes = {it["index_code"] for it in all_items}
        for pi in PRIORITY_INDICES:
            if pi["index_code"] not in existing_codes:
                all_items.append(pi)

        if not all_items:
            return 0

        sql = (
            "REPLACE INTO market_index_static ("
            "index_code, index_name, full_index_name, type_name, type_code, "
            "sec_name, sec_code, maker_name, index_type, "
            "is_quot, is_use_pbp, rea_profile"
            ") VALUES ("
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s"
            ")"
        )
        params = [(
            it["index_code"], it["index_name"], it["full_index_name"],
            it["type_name"], it["type_code"],
            it["sec_name"], it["sec_code"],
            it["maker_name"], it["index_type"],
            it["is_quot"], it["is_use_pbp"], it["rea_profile"],
        ) for it in all_items]

        self._db.insert_many(sql, params)
        logger.info(f"静态属性同步完成: {len(all_items)} 条")
        return len(all_items)

    # ===================== 每日动态数据（批量写入） =====================

    def sync_all_indices_latest_daily_price_flow(
        self,
        user: User,
        *,
        range_type: str = "y",
        limit: Optional[int] = None,
    ) -> dict:
        static_indices = self._db.execute_query(
            "SELECT index_code, index_name FROM market_index_static "
            "WHERE type_name IN (%s,%s,%s,%s,%s) ORDER BY index_code",
            SYNC_TYPE_NAMES,
        )
        result = {"total": len(static_indices), "synced": 0, "no_data": 0, "failed": 0}

        targets = static_indices[:limit] if limit else static_indices
        result["total"] = len(targets)

        names = {idx["index_code"]: idx["index_name"] for idx in targets}
        outcomes = _run_index_tasks(
            [idx["index_code"] for idx in targets],
            lambda code: self.sync_daily_price_flow_batch(user, code, range_type),
        )
        for code, (ok, payload) in outcomes.items():
            if ok and payload:
                result["synced"] += 1
            elif ok:
                # 上游接口本次没有返回任何数据（停牌/已退市/代码不支持），不算程序失败
                result["no_data"] += 1
                logger.warning(f"[{code}] {names[code]} 最新日数据上游无可用数据")
            else:
                result["failed"] += 1
                logger.error(f"[{code}] {names[code]} 最新日数据同步失败: {payload}")

        logger.info(
            f"最新日数据同步完成: 成功 {result['synced']}/{result['total']}, "
            f"无数据 {result['no_data']}, 失败 {result['failed']}"
        )
        return result

    def sync_daily_valuation_batch(self, user: User, index_code: str,
                                   period: str = "10n") -> int:
        """
        批量拉取 PE-TTM / PB 历史估值并写入 market_index_daily。
        """
        from src.api.market_index.index_valuation_trend import get_index_valuation_trend

        # 合并 PETTM + PB 到日期字典
        merged: Dict[str, dict] = {}
        for _, resp in [
            ("PETTM", get_index_valuation_trend(user, index_code, "PETTM", period)),
        ]:
            if resp.success and resp.items:
                for it in resp.items:
                    if it.PDATE:
                        merged.setdefault(it.PDATE, {})["pe_ttm"] = it.PETTM
        time.sleep(0.2)

        for _, resp in [
            ("PB", get_index_valuation_trend(user, index_code, "PB", period)),
        ]:
            if resp.success and resp.items:
                for it in resp.items:
                    if it.PDATE:
                        merged.setdefault(it.PDATE, {})["pb"] = it.PB

        if not merged:
            return 0

        sql = (
            "INSERT INTO market_index_daily (index_code, trade_date, pe_ttm, pb) "
            "VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "pe_ttm = VALUES(pe_ttm), pb = VALUES(pb)"
        )
        params = [
            (index_code, date, vals.get("pe_ttm"), vals.get("pb"))
            for date, vals in sorted(merged.items())
        ]
        count = self._db.insert_many(sql, params)
        logger.info(f"[{index_code}] PE/PB 估值入库: {count} 条")
        return count

    def sync_daily_price_flow_batch(self, user: User, index_code: str,
                                    period: str = "3n") -> int:
        """
        批量拉取价格+资金热度+成交额+主力净流入历史数据。

        FundIndexPrice 接口返回的字段:
          PDATE, PERCENTPRICE, CHGRT, XLFLOW_SCORE

        字段口径说明：
          - trade_amount: 成交额，反映当日交易活跃度，不代表资金净流入。
          - main_net_inflow: 主力净流入金额，正数=净流入，负数=净流出。
          - heat_score: 资金热度评分，是强弱分，不是金额。
        """
        from src.api.market_index.index_heat_price_trend import get_index_price_flow

        resp = get_index_price_flow(user, index_code, period)
        amount_by_date = self._fetch_index_trade_amount_by_date(user, index_code, period)
        inflow_by_date = self._fetch_index_main_net_inflow_by_date(user, index_code, period)
        if (not resp.success or not resp.items) and not amount_by_date and not inflow_by_date:
            return 0

        sql = (
            "INSERT INTO market_index_daily ("
            "index_code, trade_date, price, trade_amount, main_net_inflow, change_pct, heat_score"
            ") VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "price = COALESCE(VALUES(price), price), "
            "trade_amount = COALESCE(VALUES(trade_amount), trade_amount), "
            "main_net_inflow = COALESCE(VALUES(main_net_inflow), main_net_inflow), "
            "change_pct = COALESCE(VALUES(change_pct), change_pct), "
            # 上游偶发返回 '--' 时，XLFLOW_SCORE 会被解析为 None。
            # 这里不允许用空值覆盖库里已有的热度，避免把已同步成功的数据冲掉。
            "heat_score = COALESCE(VALUES(heat_score), heat_score)"
        )
        merged_by_date: Dict[str, Dict[str, Optional[float]]] = {}

        if resp.success and resp.items:
            for it in resp.items:
                if not it.PDATE:
                    continue
                merged_by_date[it.PDATE] = {
                    "price": it.PERCENTPRICE,
                    "trade_amount": amount_by_date.get(it.PDATE),
                    "main_net_inflow": inflow_by_date.get(it.PDATE),
                    "change_pct": it.CHGRT,
                    "heat_score": it.XLFLOW_SCORE,
                }

        for trade_date, trade_amount in amount_by_date.items():
            merged_by_date.setdefault(trade_date, {})
            merged_by_date[trade_date]["trade_amount"] = trade_amount

        for trade_date, main_net_inflow in inflow_by_date.items():
            merged_by_date.setdefault(trade_date, {})
            merged_by_date[trade_date]["main_net_inflow"] = main_net_inflow

        params = []
        for trade_date, vals in sorted(merged_by_date.items()):
            params.append((
                index_code,
                trade_date,
                vals.get("price"),
                vals.get("trade_amount"),
                vals.get("main_net_inflow"),
                vals.get("change_pct"),
                vals.get("heat_score"),
            ))
        affected = self._db.insert_many(sql, params) if params else 0
        logger.info(
            f"[{index_code}] 价格+热度+成交额+主力净流入入库: 序列 {len(params)} 条, "
            f"实际变更 {affected} 条 "
            f"(热度序列 {len(resp.items) if resp.success and resp.items else 0} 条, "
            f"成交额序列 {len(amount_by_date)} 条, "
            f"主力净流入序列 {len(inflow_by_date)} 条)"
        )
        # 返回“拿到的数据点数”而非 MySQL 变更行数：
        # 数据与库中一致时 rowcount 为 0，但那属于正常重复同步而非失败。
        return len(params)

    def backfill_heat_score_history_batch(
        self,
        user: User,
        index_code: str,
        range_type: str = "n",
    ) -> Dict[str, int]:
        """
        使用 get_index_money_flow 的历史序列回填资金热度。

        设计目标：
          1. 使用 range_type="n" 获取近 1 年价格/涨跌幅/资金热度序列
          2. 将返回中“有值的 heat_score”写回 market_index_daily 对应日期
          3. 若该日期此前尚无日频记录，则一并补入 price/change_pct，便于回测
          4. 保持 COALESCE 保护，避免上游返回空值时冲掉库里已有热度
        """
        from src.api.market_index.index_fund_flow import get_index_money_flow

        flows = get_index_money_flow(user, index_code=index_code, range_type=range_type)
        if not flows:
            return {"rows": 0, "total_points": 0, "heat_points": 0}

        sql = (
            "INSERT INTO market_index_daily ("
            "index_code, trade_date, price, change_pct, heat_score"
            ") VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "price = VALUES(price), change_pct = VALUES(change_pct), "
            "heat_score = COALESCE(VALUES(heat_score), heat_score)"
        )

        params = []
        heat_points = 0
        for it in flows:
            trade_date = it.get("PDATE")
            if not trade_date:
                continue

            heat_score = it.get("XLFLOW_SCORE")
            if heat_score is not None:
                heat_points += 1

            params.append((
                index_code,
                trade_date,
                it.get("PERCENTPRICE"),
                it.get("CHGRT"),
                heat_score,
            ))

        row_count = self._db.insert_many(sql, params) if params else 0
        logger.info(
            f"[{index_code}] 资金热度历史回填完成: "
            f"序列 {len(params)} 条, 热度有值 {heat_points} 条, 入库影响 {row_count} 条"
        )
        return {
            "rows": row_count,
            "total_points": len(params),
            "heat_points": heat_points,
        }

    def backfill_all_indices_heat_score_history(
        self,
        user: User,
        *,
        range_type: str = "n",
        limit: Optional[int] = None,
    ) -> dict:
        """
        为所有同步口径内指数回填近 1 年资金热度历史。

        该方法专门服务回测：
          - 通过 get_index_money_flow(range_type="n") 获取近 1 年序列
          - 将数据库里对应指数/日期的 heat_score 回填到位
          - 若 price/change_pct 缺失，也一并补齐
        """
        static_indices = self._db.execute_query(
            "SELECT index_code, index_name FROM market_index_static "
            "WHERE type_name IN (%s,%s,%s,%s,%s) ORDER BY index_code",
            SYNC_TYPE_NAMES,
        )
        result = {
            "total": len(static_indices),
            "synced": 0,
            "no_data": 0,
            "failed": 0,
            "rows": 0,
            "heat_points": 0,
        }

        targets = static_indices[:limit] if limit else static_indices
        result["total"] = len(targets)

        names = {idx["index_code"]: idx["index_name"] for idx in targets}
        outcomes = _run_index_tasks(
            [idx["index_code"] for idx in targets],
            lambda code: self.backfill_heat_score_history_batch(
                user,
                code,
                range_type=range_type,
            ),
        )
        for code, (ok, payload) in outcomes.items():
            if not ok:
                result["failed"] += 1
                logger.error(f"[{code}] {names[code]} 资金热度历史回填失败: {payload}")
                continue
            result["rows"] += payload["rows"]
            result["heat_points"] += payload["heat_points"]
            if payload["total_points"] > 0:
                result["synced"] += 1
            else:
                # 上游没有返回任何热度序列（海外/标普类指数常见），不算程序失败
                result["no_data"] += 1
                logger.warning(f"[{code}] {names[code]} 资金热度上游无可用序列")

        logger.info(
            f"资金热度历史回填完成: 成功 {result['synced']}/{result['total']}, "
            f"无数据 {result['no_data']}, 失败 {result['failed']}, "
            f"热度有值 {result['heat_points']} 条, 入库影响 {result['rows']} 条"
        )
        return result

    @staticmethod
    def _build_expanding_percentile_by_date(rows: List[Dict], value_key: str) -> Dict:
        """
        基于历史可见值构建“截至当日”的扩展分位。

        这里显式避免未来函数：
          - 仅使用当前日期及之前的估值序列
          - 当日值越高，分位越接近 100
        """
        history_values: List[float] = []
        percentile_by_date: Dict = {}

        for row in rows:
            raw_value = row.get(value_key)
            if raw_value is None:
                continue
            try:
                current_value = float(raw_value)
            except (TypeError, ValueError):
                continue

            insort(history_values, current_value)
            percentile_by_date[row["trade_date"]] = round(
                bisect_right(history_values, current_value) / len(history_values) * 100,
                4,
            )

        return percentile_by_date

    # 估值分位写入的分批大小，避免一次性 executemany 数据量过大导致网络写超时
    _VALUATION_PCT_CHUNK_SIZE = 2000
    _VALUATION_PCT_INSERT_SQL = (
        "INSERT INTO market_index_daily ("
        "index_code, trade_date, pe_pct, pb_pct"
        ") VALUES (%s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE "
        "pe_pct = COALESCE(VALUES(pe_pct), pe_pct), "
        "pb_pct = COALESCE(VALUES(pb_pct), pb_pct)"
    )

    @staticmethod
    def _is_same_pct(new_value, old_value) -> bool:
        """判断分位是否需要写入；新值缺失时交给 SQL 的 COALESCE 保留旧值。"""
        if new_value is None:
            return True
        if old_value is None:
            return False
        try:
            return abs(float(new_value) - float(old_value)) < 1e-6
        except (TypeError, ValueError):
            return False

    def _build_valuation_percentile_updates(self, index_code: str):
        """
        计算单个指数需要写入的分位行。

        返回 (params, pe_points, pb_points)：params 仅包含分位发生变化的行，
        避免每日把整段历史重复 UPDATE 一遍。
        """
        rows = self._db.execute_query(
            "SELECT trade_date, pe_ttm, pb, pe_pct, pb_pct "
            "FROM market_index_daily "
            "WHERE index_code = %s "
            "ORDER BY trade_date ASC, id ASC",
            (index_code,),
        )
        if not rows:
            return [], 0, 0

        pe_pct_by_date = self._build_expanding_percentile_by_date(rows, "pe_ttm")
        pb_pct_by_date = self._build_expanding_percentile_by_date(rows, "pb")

        params = []
        pe_points = 0
        pb_points = 0
        for row in rows:
            trade_date = row["trade_date"]
            pe_pct = pe_pct_by_date.get(trade_date)
            pb_pct = pb_pct_by_date.get(trade_date)
            if pe_pct is None and pb_pct is None:
                continue
            if pe_pct is not None:
                pe_points += 1
            if pb_pct is not None:
                pb_points += 1
            if self._is_same_pct(pe_pct, row.get("pe_pct")) and self._is_same_pct(pb_pct, row.get("pb_pct")):
                continue
            params.append((index_code, trade_date, pe_pct, pb_pct))
        return params, pe_points, pb_points

    def backfill_daily_valuation_percentiles(self, index_code: str) -> Dict[str, int]:
        """
        回填单个指数的历史估值分位（pe_pct/pb_pct），用于回测。

        数据来源不是外部快照接口，而是库中已有的 pe_ttm/pb 历史序列。
        分位计算口径为“截至当日的历史扩展分位”，避免引入未来信息。
        """
        params, pe_points, pb_points = self._build_valuation_percentile_updates(index_code)
        row_count = self._db.insert_many(self._VALUATION_PCT_INSERT_SQL, params) if params else 0
        logger.info(
            f"[{index_code}] 历史估值分位回填完成: "
            f"PE {pe_points} 条, PB {pb_points} 条, 入库影响 {row_count} 条"
        )
        return {
            "rows": row_count,
            "total_points": len(params),
            "pe_points": pe_points,
            "pb_points": pb_points,
        }

    def _find_indices_missing_valuation_percentiles(self, index_codes: List[str]) -> Dict[str, int]:
        """一次性找出估值分位缺失的指数，避免每日全量重算所有指数历史。"""
        if not index_codes:
            return {}
        placeholders = ",".join(["%s"] * len(index_codes))
        rows = self._db.execute_query(
            "SELECT index_code, "
            "SUM(pe_ttm IS NOT NULL AND pe_pct IS NULL) AS pe_missing, "
            "SUM(pb IS NOT NULL AND pb_pct IS NULL) AS pb_missing "
            f"FROM market_index_daily WHERE index_code IN ({placeholders}) "
            "GROUP BY index_code",
            tuple(index_codes),
        )
        missing: Dict[str, int] = {}
        for row in rows:
            pe_missing = int(row.get("pe_missing") or 0)
            pb_missing = int(row.get("pb_missing") or 0)
            if pe_missing or pb_missing:
                missing[row["index_code"]] = pe_missing + pb_missing
        return missing

    def backfill_all_indices_daily_valuation_percentiles(
        self,
        *,
        limit: Optional[int] = None,
    ) -> dict:
        """
        为所有同步口径内指数回填历史估值分位，供回测直接使用。

        优化：
          - 先只筛选分位缺失的指数，避免每日重复全量重算
          - 逐指数只写入分位发生变化的行，并按批提交
        """
        static_indices = self._db.execute_query(
            "SELECT index_code, index_name FROM market_index_static "
            "WHERE type_name IN (%s,%s,%s,%s,%s) ORDER BY index_code",
            SYNC_TYPE_NAMES,
        )
        result = {
            "total": len(static_indices),
            "synced": 0,
            "skipped": 0,
            "failed": 0,
            "rows": 0,
            "pe_points": 0,
            "pb_points": 0,
        }
        if not static_indices:
            return result

        names = {row["index_code"]: row["index_name"] for row in static_indices}
        missing = self._find_indices_missing_valuation_percentiles(list(names))
        pending_codes = [code for code in names if code in missing]
        if limit:
            pending_codes = pending_codes[:limit]

        # 分位已完整的指数直接跳过，不计为失败
        result["skipped"] = result["total"] - len(missing)
        if not pending_codes:
            logger.info(f"历史估值分位无缺失，跳过 {result['skipped']} 个指数")
            return result

        for code in pending_codes:
            name = names[code]
            try:
                params, pe_points, pb_points = self._build_valuation_percentile_updates(code)
            except Exception as e:
                result["failed"] += 1
                logger.error(f"[{code}] {name} 历史估值分位回填失败: {e}")
                continue

            if pe_points == 0 and pb_points == 0:
                result["failed"] += 1
                logger.warning(f"[{code}] {name} 历史估值分位回填无有效数据")
                continue

            result["synced"] += 1
            result["pe_points"] += pe_points
            result["pb_points"] += pb_points
            for start in range(0, len(params), self._VALUATION_PCT_CHUNK_SIZE):
                chunk = params[start:start + self._VALUATION_PCT_CHUNK_SIZE]
                result["rows"] += self._db.insert_many(self._VALUATION_PCT_INSERT_SQL, chunk)

        logger.info(
            f"历史估值分位回填完成: 成功 {result['synced']}/{result['total']}, "
            f"跳过 {result['skipped']}, 失败 {result['failed']}, "
            f"PE {result['pe_points']} 条, PB {result['pb_points']} 条, "
            f"入库影响 {result['rows']} 条"
        )
        return result

    def repair_recent_heat_score_gaps(
        self,
        user: User,
        *,
        range_type: str = "y",
        lookback_days: int = 7,
        limit: Optional[int] = None,
    ) -> dict:
        """
        回补近期 heat_score 缺口。

        设计目标：
          1. 只处理近期已有 price/change_pct，但 heat_score 为空的指数
          2. 复用价格/热度同步接口回补最新窗口数据
          3. 依赖 sync_daily_price_flow_batch 的 COALESCE 保护，避免空值反向覆盖

        注意：
          - 该方法只能修复“当前接口已经恢复提供热度”的近期缺口
          - 对于上游接口历史上本来就返回 '--' 的日期，不会伪造热度值
        """
        latest_trade_rows = self._db.execute_query(
            "SELECT MAX(trade_date) AS latest_trade_date FROM market_index_daily"
        )
        latest_trade_date = latest_trade_rows[0]["latest_trade_date"] if latest_trade_rows else None
        if latest_trade_date is None:
            return {"total": 0, "synced": 0, "failed": 0}

        start_date = latest_trade_date - timedelta(days=lookback_days)
        candidate_rows = self._db.execute_query(
            "SELECT DISTINCT d.index_code, s.index_name "
            "FROM market_index_daily d "
            "JOIN market_index_static s ON s.index_code = d.index_code "
            "WHERE s.type_name IN (%s,%s,%s,%s,%s) "
            "  AND d.trade_date >= %s "
            "  AND d.price IS NOT NULL "
            "  AND d.heat_score IS NULL "
            "ORDER BY d.index_code",
            (*SYNC_TYPE_NAMES, start_date),
        )

        result = {"total": len(candidate_rows), "synced": 0, "failed": 0}
        for idx in candidate_rows:
            if limit and result["synced"] + result["failed"] >= limit:
                break
            code = idx["index_code"]
            name = idx["index_name"]
            try:
                changed = self.sync_daily_price_flow_batch(user, code, range_type)
                if changed:
                    result["synced"] += 1
                else:
                    result["failed"] += 1
                    logger.warning(f"[{code}] {name} 近期热度缺口回补无返回")
            except Exception as e:
                result["failed"] += 1
                logger.error(f"[{code}] {name} 近期热度缺口回补失败: {e}")
            time.sleep(0.1)

        logger.info(
            f"近期热度缺口回补完成: 成功 {result['synced']}/{result['total']}, "
            f"失败 {result['failed']}, 回补窗口起始日 {start_date}"
        )
        return result

    def fill_period_changes(self, index_code: Optional[str] = None) -> int:
        """
        基于已有 price 数据计算周期涨跌幅 (W/M/Q/HY/Y)，填入 change_w/m/q/hy/y。

        使用 MySQL LAG 窗口函数，以最近交易日收盘价为基准：
          - W:  向前 5 个交易日
          - M:  向前 22 个交易日（约一个月）
          - Q:  向前 66 个交易日（约一个季度）
          - HY: 向前 132 个交易日（约半年）
          - Y:  向前 252 个交易日（约一年）

        Args:
            index_code: 指定指数代码，为 None 时处理全部指数

        Returns:
            更新的行数
        """
        where_clause = "WHERE index_code = %s" if index_code else ""
        params = (index_code,) if index_code else ()
        sql = f"""
            UPDATE market_index_daily d
            JOIN (
                SELECT id,
                    ROUND((price - LAG(price,   5) OVER w) / NULLIF(LAG(price,   5) OVER w, 0) * 100, 4) AS w_chg,
                    ROUND((price - LAG(price,  22) OVER w) / NULLIF(LAG(price,  22) OVER w, 0) * 100, 4) AS m_chg,
                    ROUND((price - LAG(price,  66) OVER w) / NULLIF(LAG(price,  66) OVER w, 0) * 100, 4) AS q_chg,
                    ROUND((price - LAG(price, 132) OVER w) / NULLIF(LAG(price, 132) OVER w, 0) * 100, 4) AS hy_chg,
                    ROUND((price - LAG(price, 252) OVER w) / NULLIF(LAG(price, 252) OVER w, 0) * 100, 4) AS y_chg
                FROM market_index_daily
                {where_clause}
                WINDOW w AS (PARTITION BY index_code ORDER BY trade_date)
            ) c ON d.id = c.id
            SET d.change_w = c.w_chg,
                d.change_m = c.m_chg,
                d.change_q = c.q_chg,
                d.change_hy = c.hy_chg,
                d.change_y = c.y_chg
        """
        rows = self._db.update(sql, params)
        label = index_code or "全量"
        logger.info(f"[{label}] 周期涨跌幅填入: {rows} 行")
        return rows

    # ===================== 阶段指标（正收益概率/平均收益率/PE百分位/PB百分位） =====================

    def sync_stage_performance(self, user: User, index_code: str,
                               record_id: Optional[int] = None) -> bool:
        """
        获取并写入指数的阶段涨跌幅指标到最新交易日记录。

        API 返回字段 → DB 字段映射:
          PROFIT_RATE_Q/HY/Y/TRY  → profit_rate_q/hy/y/try   (正收益概率 %)
          AVGSYL_Q/HY/Y/TRY       → avg_return_q/hy/y/try    (平均收益率 %)
          PEP100_Y/TRY/FY/TY      → pe_percentile_y/try/fy/ty (PE 阶段百分位)
          PBP100_Y/TRY/FY/TY      → pb_percentile_y/try/fy/ty (PB 阶段百分位)

        Args:
            user: 认证用户
            index_code: 指数代码
            record_id: 最新日频记录 id；由调用方批量查询传入，避免逐指数查库

        Returns:
            是否成功拿到并写入阶段指标
        """
        from src.api.market_index.index_stage_indicator import get_fund_index_stage_performance

        data = get_fund_index_stage_performance(user, index_code)
        if not data:
            logger.warning(f"[{index_code}] 阶段指标无返回数据")
            return False

        if record_id is None:
            # 找到该指数最新的一条日频记录
            latest = self._db.execute_query(
                "SELECT id FROM market_index_daily WHERE index_code = %s "
                "ORDER BY trade_date DESC LIMIT 1",
                (index_code,),
            )
            if not latest:
                logger.warning(f"[{index_code}] market_index_daily 中无历史数据，先同步日数据")
                return False
            record_id = latest[0]["id"]

        def _val(key):
            """将 API 返回值转为可存 DECIMAL 的类型（'--' / '' → None）"""
            v = data.get(key)
            if v is None:
                return None
            s = str(v).strip()
            return float(s) if s and s != "--" else None

        rows = self._db.update(
            "UPDATE market_index_daily SET "
            "profit_rate_q = %s, profit_rate_hy = %s, profit_rate_y = %s, profit_rate_try = %s, "
            "avg_return_q = %s, avg_return_hy = %s, avg_return_y = %s, avg_return_try = %s, "
            "pe_percentile_y = %s, pe_percentile_try = %s, pe_percentile_fy = %s, pe_percentile_ty = %s, "
            "pb_percentile_y = %s, pb_percentile_try = %s, pb_percentile_fy = %s, pb_percentile_ty = %s "
            "WHERE id = %s",
            (
                _val("PROFIT_RATE_Q"), _val("PROFIT_RATE_HY"),
                _val("PROFIT_RATE_Y"), _val("PROFIT_RATE_TRY"),
                _val("AVGSYL_Q"), _val("AVGSYL_HY"),
                _val("AVGSYL_Y"), _val("AVGSYL_TRY"),
                _val("PEP100_Y"), _val("PEP100_TRY"),
                _val("PEP100_FY"), _val("PEP100_TY"),
                _val("PBP100_Y"), _val("PBP100_TRY"),
                _val("PBP100_FY"), _val("PBP100_TY"),
                record_id,
            ),
        )
        logger.info(f"[{index_code}] 阶段指标入库: {rows} 行")
        # MySQL 的 rowcount 表示“实际变更行数”，同值重复写入会是 0，
        # 因此这里只要更新语句执行成功就视为同步成功，不再用行数判断。
        return True

    def sync_all_indices_stage_performance(self, user: User, limit: Optional[int] = None) -> dict:
        """
        为 static 表中所有指数同步阶段指标。

        优化：
          - 一次查询同时取到每个指数的最新日记录及其阶段字段，避免逐指数查库
          - 无日数据的指数、以及最新记录已填过阶段指标的指数直接跳过，不再请求外部接口

        Returns:
            {"total": int, "synced": int, "skipped": int, "failed": int, "no_daily_data": int}
        """
        static_indices = self._db.execute_query(
            "SELECT s.index_code, s.index_name, d.id AS record_id, "
            "d.profit_rate_y, d.pe_percentile_y "
            "FROM market_index_static s "
            "LEFT JOIN market_index_daily d ON d.index_code = s.index_code "
            "  AND d.trade_date = ("
            "    SELECT MAX(trade_date) FROM market_index_daily WHERE index_code = s.index_code"
            "  ) "
            "WHERE s.type_name IN (%s,%s,%s,%s,%s) ORDER BY s.index_code",
            SYNC_TYPE_NAMES,
        )
        targets = static_indices[:limit] if limit else static_indices
        result = {"total": len(targets), "synced": 0, "skipped": 0,
                  "failed": 0, "no_daily_data": 0}

        names = {}
        record_ids = {}
        pending = []
        for idx in targets:
            code = idx["index_code"]
            names[code] = idx["index_name"]
            if idx.get("record_id") is None:
                result["no_daily_data"] += 1
                continue
            if idx.get("profit_rate_y") is not None or idx.get("pe_percentile_y") is not None:
                # 最新交易日的阶段指标已写入（部分指数只有 PE/PB 分位），无需重复请求接口
                result["skipped"] += 1
                continue
            record_ids[code] = idx["record_id"]
            pending.append(code)

        outcomes = _run_index_tasks(
            pending,
            lambda code: self.sync_stage_performance(
                user, code, record_id=record_ids[code]
            ),
        )
        for code, (ok, payload) in outcomes.items():
            if not ok:
                result["failed"] += 1
                logger.error(f"[{code}] {names[code]} 阶段指标同步失败: {payload}")
            elif payload:
                result["synced"] += 1
            else:
                result["failed"] += 1
                logger.warning(f"[{code}] {names[code]} 阶段指标无返回数据")

        logger.info(
            f"阶段指标同步完成: 成功 {result['synced']}, 跳过 {result['skipped']}, "
            f"无日数据 {result['no_daily_data']}, 失败 {result['failed']}"
        )
        return result

    def sync_all_history_for_index(self, user: User, index_code: str) -> dict:
        """
        对单个指数执行全部历史数据同步（估值 → 价格/热度 → 阶段指标）。
        """
        logger.info(f"=== 开始同步 [{index_code}] 全部历史数据 ===")
        r = {}
        r["valuation"] = self.sync_daily_valuation_batch(user, index_code, "10n")
        time.sleep(0.3)
        r["price_flow"] = self.sync_daily_price_flow_batch(user, index_code, "3n")
        time.sleep(0.2)
        r["heat_backfill"] = self.backfill_heat_score_history_batch(user, index_code, "n")
        r["valuation_percentiles"] = self.backfill_daily_valuation_percentiles(index_code)
        r["period_changes"] = self.fill_period_changes(index_code)
        logger.info(f"=== [{index_code}] 同步完成: {r} ===")
        return r

    def sync_all_indices_daily(self, user: User, limit: Optional[int] = None) -> dict:
        """
        同步 static 表中所有指数的每日历史数据。

        Args:
            user:  认证用户
            limit: 最多同步 N 个指数（None = 全部）

        Returns:
            dict: {total, synced, failed, details: [{code, name, valuation, price_flow}]}
        """
        static_indices = self._db.execute_query(
            "SELECT index_code, index_name FROM market_index_static ORDER BY index_code"
        )
        result = {"total": len(static_indices), "synced": 0, "failed": 0, "details": []}

        for idx in static_indices:
            if limit and result["synced"] + result["failed"] >= limit:
                break
            code = idx["index_code"]
            name = idx["index_name"]
            try:
                r = self.sync_all_history_for_index(user, code)
                result["synced"] += 1
                result["details"].append({"code": code, "name": name, **r})
                logger.info(f"[{code}] {name} 同步完成 ({result['synced']}/{result['total']})")
            except Exception as e:
                result["failed"] += 1
                logger.error(f"[{code}] {name} 同步失败: {e}")

        logger.info(f"全量日数据同步完成: 成功 {result['synced']}, 失败 {result['failed']}")
        return result

    # ===================== 查询接口 =====================

    def get_all_indices(self) -> List[Dict]:
        """获取所有指数静态属性"""
        return self._db.execute_query(
            "SELECT index_code, index_name, type_name, sec_name "
            "FROM market_index_static ORDER BY type_name, index_name"
        )

    def get_index_history(self, index_code: str,
                          start_date: Optional[str] = None,
                          end_date: Optional[str] = None) -> List[Dict]:
        """
        查询指数的历史日频数据，供 AI 分析用。
        """
        sql = "SELECT * FROM market_index_daily WHERE index_code = %s"
        params = [index_code]
        if start_date:
            sql += " AND trade_date >= %s"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= %s"
            params.append(end_date)
        sql += " ORDER BY trade_date"
        return self._db.execute_query(sql, tuple(params))

    def get_latest_snapshot(self, index_code: str) -> Optional[Dict]:
        """获取指数最新快照"""
        rows = self._db.execute_query(
            "SELECT * FROM market_index_daily WHERE index_code = %s "
            "ORDER BY trade_date DESC LIMIT 1",
            (index_code,),
        )
        return rows[0] if rows else None

    def get_index_count(self) -> int:
        """已入库指数数量"""
        r = self._db.execute_query("SELECT COUNT(*) as cnt FROM market_index_static")
        return r[0]["cnt"] if r else 0

    def get_daily_count(self, index_code: str) -> int:
        """某指数历史数据条数"""
        r = self._db.execute_query(
            "SELECT COUNT(*) as cnt FROM market_index_daily WHERE index_code = %s",
            (index_code,),
        )
        return r[0]["cnt"] if r else 0

    def fetch_all_indices_realtime_market_snapshots(
        self,
        user: User,
        *,
        type_codes: Optional[List[str]] = None,
        positive_days_window: int = 10,
        min_positive_days: int = 5,
        inflow_sum_window: int = 3,
    ) -> List[Dict]:
        """
        通过市场指数实际接口拉取全量指数实时资金面快照。

        返回字段说明：
          - latest_heat_score: 指数当前资金热度分
          - latest_main_net_inflow: 指数当前主力净流入金额
          - inflow_snapshot: 最近 N 日净流入趋势快照（复用黄金多利口径的公共服务）
        """
        from src.api.market_index.market_index import get_market_index
        from src.service.common.index_heat_service import (
            get_index_main_net_inflow_filter_snapshot,
            get_latest_realtime_index_heat,
            get_latest_realtime_index_main_net_inflow,
        )

        def _to_float(value) -> Optional[float]:
            try:
                if value in (None, ""):
                    return None
                return float(value)
            except Exception:
                return None

        query_type_codes = type_codes or ["0"]
        latest_heat_cache: Dict[str, Optional[float]] = {}
        latest_flow_cache: Dict[str, Optional[float]] = {}
        inflow_snapshot_cache: Dict[str, Dict] = {}
        item_by_code: Dict[str, object] = {}

        for type_code in query_type_codes:
            page = 1
            while True:
                resp = get_market_index(
                    user,
                    type_code=type_code,
                    page_index=page,
                    page_size=30,
                    sort_name="NEWCHG",
                )
                if not resp.success or not resp.items:
                    break

                for item in resp.items:
                    index_code = str(getattr(item, "INDEXCODE", "") or "").strip()
                    if index_code and index_code not in item_by_code:
                        item_by_code[index_code] = item

                logger.info(
                    f"实时指数快照翻页: type_code={type_code}, page={page}, "
                    f"本页 {len(resp.items)} 条, 累计 {len(item_by_code)} 条"
                )

                if len(resp.items) < 30:
                    break

                page += 1
                time.sleep(0.2)

        snapshots: List[Dict] = []
        for index_code, item in item_by_code.items():
            latest_heat_score = get_latest_realtime_index_heat(
                user,
                index_code,
                cache=latest_heat_cache,
            )
            inflow_snapshot = get_index_main_net_inflow_filter_snapshot(
                user,
                index_code,
                cache=inflow_snapshot_cache,
                positive_days_window=positive_days_window,
                min_positive_days=min_positive_days,
                inflow_sum_window=inflow_sum_window,
            )
            latest_main_net_inflow = None
            latest_main_net_inflow_source = None
            latest_trade_date = None
            if inflow_snapshot:
                latest_main_net_inflow = inflow_snapshot.get("latest_main_net_inflow")
                latest_main_net_inflow_source = inflow_snapshot.get("latest_main_net_inflow_source")
                latest_trade_date = inflow_snapshot.get("latest_date")

            if latest_main_net_inflow is None:
                latest_main_net_inflow = get_latest_realtime_index_main_net_inflow(
                    user,
                    index_code,
                    cache=latest_flow_cache,
                )

            snapshots.append({
                "index_code": index_code,
                "index_name": str(getattr(item, "INDEXNAME", "") or "").strip(),
                "full_index_name": str(getattr(item, "FULLINDEXNAME", "") or "").strip(),
                "type_name": str(getattr(item, "TYPE_NAME", "") or "").strip(),
                "type_code": str(getattr(item, "TYPE_CODE", "") or "").strip(),
                "sec_name": str(getattr(item, "SEC_NAME", "") or "").strip(),
                "sec_code": str(getattr(item, "SEC_CODE", "") or "").strip(),
                "latest_heat_score": _to_float(latest_heat_score),
                "latest_main_net_inflow": _to_float(latest_main_net_inflow),
                "latest_main_net_inflow_source": latest_main_net_inflow_source,
                "latest_trade_date": latest_trade_date,
                "inflow_snapshot": inflow_snapshot,
            })

        snapshots.sort(key=lambda row: (row["type_code"], row["index_code"]))
        logger.info(f"实时指数资金面快照获取完成: {len(snapshots)} 个指数")
        return snapshots

    # ===================== 跟踪基金同步 =====================

    def get_best_tracking_c_fund(self, user: User, index_code: str) -> Optional[Dict]:
        """
        获取指数的最佳 C 类跟踪基金。

        调用 getTrackingFundV3 接口，从返回的基金列表中筛选：
          - 场外基金 (ISEXCHG="0")
          - 被动指数型 (DTZT="1")
          - 可申购 (ISBUY="1")
          - C 类份额 (ISCLASSC==1.0)
        
        选择优先级：
          1. 在满足上述条件的 C 类中，优先选择 7 天后赎回费为 0 的份额（SHRATE7 == 0）
          2. 在候选池内按基金规模 (ENDNAV) 取最大
          3. 若无 SHRATE7==0 的候选，则回退到“全部 C 类候选”里按 ENDNAV 取最大

        Args:
            user:       User 对象
            index_code: 指数代码

        Returns:
            {"fund_code": str, "fund_name": str} 或 None（无匹配基金时）
        """
        from src.api.market_index.tracking_fund import get_tracking_funds

        resp = get_tracking_funds(user, [index_code], page_size=50)
        if not resp.success:
            logger.warning(f"[{index_code}] 获取跟踪基金失败: {resp.first_error}")
            return None

        fund_list = resp.items.get(index_code, [])
        if not fund_list:
            logger.info(f"[{index_code}] 无跟踪基金数据")
            return None

        def _as_float(v, default: float = 0.0) -> float:
            try:
                if v is None or v == "":
                    return default
                return float(v)
            except Exception:
                return default

        def _is_class_c(v) -> bool:
            try:
                return float(v) == 1.0
            except Exception:
                return str(v) == "1"

        def _is_zero_fee_after_7(v) -> bool:
            try:
                return float(v) == 0.0
            except Exception:
                return False

        candidates = [
            f
            for f in fund_list
            if f.ISEXCHG == "0"
            and f.DTZT == "1"
            and f.ISBUY == "1"
            and _is_class_c(getattr(f, "ISCLASSC", None))
        ]
        if not candidates:
            logger.info(f"[{index_code}] 无符合条件的 C 类跟踪基金")
            return None

        zero_fee_candidates = [
            f for f in candidates if _is_zero_fee_after_7(getattr(f, "SHRATE7", None))
        ]
        best_pool = zero_fee_candidates if zero_fee_candidates else candidates
        best = max(best_pool, key=lambda f: _as_float(getattr(f, "ENDNAV", None), 0.0))
        best_endnav = _as_float(getattr(best, "ENDNAV", None), 0.0)
        logger.info(
            f"[{index_code}] 最佳 C 类跟踪基金: "
            f"{best.FCODE} {best.SHORTNAME} (规模={best_endnav:.1f}万)"
        )
        return {"fund_code": best.FCODE, "fund_name": best.SHORTNAME}

    def update_index_tracking_fund(self, index_code: str,
                                   fund_code: str, fund_name: str) -> bool:
        """
        更新 market_index_static 表中指数的关联跟踪基金信息。

        Args:
            index_code: 指数代码
            fund_code:  基金代码
            fund_name:  基金简称

        Returns:
            是否更新成功
        """
        rows = self._db.update(
            "UPDATE market_index_static "
            "SET track_fund_code = %s, track_fund_name = %s "
            "WHERE index_code = %s",
            (fund_code, fund_name, index_code),
        )
        if rows:
            logger.info(f"[{index_code}] 跟踪基金已更新: {fund_code} {fund_name}")
        else:
            logger.warning(f"[{index_code}] 未找到对应记录，更新失败")
        return rows > 0

    def sync_all_tracking_funds(self, user: User) -> dict:
        """
        为 static 表中所有指数同步最佳 C 类跟踪基金。

        逐指数调用 get_best_tracking_c_fund + update_index_tracking_fund，
        将结果写入 market_index_static.track_fund_code / track_fund_name。

        已有关联基金的指数会跳过（track_fund_code 非空）。
        
        为了避免历史落库的跟踪基金不满足“7天后0费率”条件导致后续运算不准确，
        这里会重新计算 best 并对比当前 track_fund_code：
          - 一致则计入 skipped
          - 不一致则执行 update（支持纠偏更新）

        Returns:
            {"total": int, "updated": int, "skipped": int, "no_match": int, "failed": int}
        """
        indices = self._db.execute_query(
            "SELECT index_code, index_name, track_fund_code "
            "FROM market_index_static "
            "ORDER BY index_code"
        )
        result = {"total": len(indices), "updated": 0, "skipped": 0,
                  "no_match": 0, "failed": 0}

        for idx in indices:
            code = idx["index_code"]
            name = idx["index_name"]

            try:
                best = self.get_best_tracking_c_fund(user, code)
                if best:
                    if idx.get("track_fund_code") == best["fund_code"]:
                        result["skipped"] += 1
                    else:
                        self.update_index_tracking_fund(
                            code, best["fund_code"], best["fund_name"]
                        )
                        result["updated"] += 1
                else:
                    result["no_match"] += 1
                time.sleep(0.3)
            except Exception as e:
                result["failed"] += 1
                logger.error(f"[{code}] {name} 同步失败: {e}")

        logger.info(
            f"跟踪基金同步完成: 总计 {result['total']}, "
            f"更新 {result['updated']}, 跳过 {result['skipped']}, "
            f"无匹配 {result['no_match']}, 失败 {result['failed']}"
        )
        return result
