"""
自选组合历史镜像服务。

用途
----
天天基金自选组合（大数定律 / 智投平台 / 快速止盈 ...）是每天被任务直接增删基金，
组合内容随时间变化，事后难以回测"某一天组合里到底有哪些基金"。

本服务在每个交易日把配置好的自选组合**整体镜像**进一张历史表
`favorite_group_history`，以 (交易日 nav_date, 组合短代码, 基金代码) 作为联合主键，
便于后续做历史回溯 / 回测。

设计要点
--------
1. 交易日(nav_date)口径为「净值驱动」：按组合内基金**最近已公布净值的交易日**归属，
   与运行当天的日历日期解耦：
   - 盘中（11:20 / 14:30）当日净值尚未公布，归属上一交易日；
   - 晚间（21:30）当日净值已公布，归属当日；
   - 非交易日（周末/节假日）运行同样归属最近一个已公布净值的交易日。
   取值来源为组合内各基金 PDATE（净值日期）的最大值，避免个别 QDII 基金滞后
   把归属日拉低；取不到时兜底用交易日历（market_index_daily）的最近交易日。
2. 组合配置：只需在下方 MIRROR_GROUPS 维护「中文分组名 -> 组合短代码」，
   分组名与天天基金 App 中完全一致（分组名唯一），程序自动解析出 groupId 并写表。
   新增组合只需追加一行配置，分组改名时改 key、短代码保持不变以保证历史连续。
3. 每个 (交易日, 组合) 只写一次、写后不覆盖（先删当日再整体写入，但仅在该日尚无镜像时执行）：
   某交易日的镜像一旦写入即视为定稿，之后重复触发（同一天多次跑，或次日盘中再次
   归到同一交易日）直接跳过，**绝不 DELETE 其它交易日/已定稿交易日的记录**，
   从而避免"晚间 21:30 把上一交易日镜像删掉"的问题。
   组合内被移出/新增的基金在定稿当日的整体快照中体现，不会残留。
   明细拉取失败时跳过该组合、保留已有镜像。
4. 主主题取基金详情页（get_fund_detail_page）的关联主题，用共用方法 get_primary_theme
   提取，口径与「黄金多利组合算法」完全一致；同时落库 related_topic（BK代码）与
   related_topic_name（中文名称）两列，避免只存 BK 代码看不懂。
   不使用自选分组明细里覆盖不全的 relatedTopic 字段。
"""

import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# 允许直接 python 本文件运行
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from src.common.constant import DEFAULT_USER
from src.common.logger import get_logger
from src.db.database_connection import DatabaseConnection
from src.API.自选基金.FavorFund import get_favor_groups, get_favor_group
from src.API.大数据.今日走势 import getBatchFundDetails
from src.API.基金信息.基金详情页 import get_fund_detail_page
from src.service.公共服务.fund_theme_group_service import get_primary_theme

logger = get_logger(__name__)

# ============================================================================
# 需要镜像的自选组合配置
# ----------------------------------------------------------------------------
# 只需配置「天天基金自选分组的中文名称」-> 「组合短代码」：
#   - 中文名称：必须与天天基金 App 里的自选分组名称完全一致（分组名唯一，可定位 groupId）；
#   - 组合短代码：写入历史表的稳定标识，用于回测筛选，分组改名时保持不变。
# 新增/删除组合只需增删这里的条目，无需改动其它逻辑。
# ============================================================================
MIRROR_GROUPS: Dict[str, str] = {
    "大数定律": "LLN",
    "智投平台": "ZTPL",
    "快速止盈": "KSZY",
}

TABLE_NAME = "favorite_group_history"

_CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    nav_date        DATE         NOT NULL COMMENT '交易日（组合内基金最近已公布净值的交易日），主键之一',
    group_code      VARCHAR(32)  NOT NULL COMMENT '自选组合短代码（配置项，稳定标识），主键之一',
    fund_code       VARCHAR(20)  NOT NULL COMMENT '基金代码，主键之一',
    group_id        BIGINT       NULL COMMENT '天天基金自选分组ID',
    group_name      VARCHAR(64)  NULL COMMENT '自选组合名称（中文）',
    fund_name       VARCHAR(255) NULL COMMENT '基金名称',
    rs_fund_type    VARCHAR(16)  NULL COMMENT '基金类型(rsFundType)',
    rsb_type        VARCHAR(16)  NULL COMMENT '基金子类型(rsbType)',
    related_topic   VARCHAR(64)  NULL COMMENT '主主题(BK代码，取自基金详情页关联主题，口径同黄金多利组合算法)',
    related_topic_name VARCHAR(64) NULL COMMENT '主主题名称（中文，便于阅读，与 related_topic 对应）',
    add_time        VARCHAR(32)  NULL COMMENT '加入自选时间(eitime)',
    set_top         TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '是否置顶',
    order_num       BIGINT       NULL COMMENT '组内排序值',
    snapshot_time   DATETIME     NULL COMMENT '镜像采集时间',
    update_time     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '记录更新时间',
    PRIMARY KEY (nav_date, group_code, fund_code),
    KEY idx_group_date (group_code, nav_date),
    KEY idx_fund_date (fund_code, nav_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='自选组合历史回溯表（每个交易日镜像配置组合的基金）';
"""

_INSERT_SQL = f"""
INSERT INTO {TABLE_NAME} (
    nav_date, group_code, fund_code, group_id, group_name, fund_name,
    rs_fund_type, rsb_type, related_topic, related_topic_name, add_time, set_top, order_num, snapshot_time
) VALUES (
    %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s, %s, %s, %s, %s
) ON DUPLICATE KEY UPDATE
    group_id      = VALUES(group_id),
    group_name    = VALUES(group_name),
    fund_name     = VALUES(fund_name),
    rs_fund_type  = VALUES(rs_fund_type),
    rsb_type      = VALUES(rsb_type),
    related_topic = VALUES(related_topic),
    related_topic_name = VALUES(related_topic_name),
    add_time      = VALUES(add_time),
    set_top       = VALUES(set_top),
    order_num     = VALUES(order_num),
    snapshot_time = VALUES(snapshot_time);
"""

# 老表升级：补列（幂等），仅在列不存在时执行
_ENSURE_COLUMNS = [
    ("related_topic_name",
     "ALTER TABLE {table} ADD COLUMN related_topic_name VARCHAR(64) NULL "
     "COMMENT '主主题名称（中文，便于阅读，与 related_topic 对应）' AFTER related_topic"),
]


def create_table_if_not_exists() -> None:
    """确保历史回溯表存在，并补齐新增列（幂等）。"""
    db = DatabaseConnection()
    conn = db.get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute(_CREATE_TABLE_SQL)

        # 老表升级：列不存在时补列
        for column, alter_sql in _ENSURE_COLUMNS:
            cursor.execute(f"SHOW COLUMNS FROM {TABLE_NAME} LIKE %s", (column,))
            if cursor.fetchone() is None:
                cursor.execute(alter_sql.format(table=TABLE_NAME))
                logger.info(f"表 {TABLE_NAME} 新增列 {column}")

        conn.commit()
        logger.info(f"表 {TABLE_NAME} 检查/创建完成")
    finally:
        if cursor is not None:
            cursor.close()
        db.disconnect(conn)


def _normalize_date(date_text: Any) -> Optional[str]:
    """把 `YYYY-MM-DD` 或带时间戳的日期字符串规整为 `YYYY-MM-DD`，非法值返回 None。"""
    if not date_text:
        return None
    try:
        return datetime.strptime(str(date_text).strip()[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _resolve_nav_date_from_funds(user, fund_codes: List[str]) -> Optional[str]:
    """
    以「组合内基金最近已公布净值的交易日」作为镜像归属日（净值驱动）。

      - 盘中（11:20 / 14:30）当日净值未公布：各基金 PDATE 仍是上一交易日 -> 归上一交易日；
      - 晚间（21:30）当日净值已公布：PDATE 变为当日 -> 归当日；
      - 非交易日：PDATE 保持最近交易日 -> 归最近交易日。

    取组合内各基金 PDATE 的最大值，避免个别 QDII 基金滞后行情把归属日拉低；
    取不到任何有效日期时返回 None（由调用方兜底）。
    """
    codes = [str(c) for c in fund_codes if c]
    if not codes:
        return None
    try:
        details = getBatchFundDetails(user, codes)
    except Exception as exc:
        logger.warning(f"批量获取基金净值日期异常: {exc}")
        return None

    dates = [
        d for d in (_normalize_date(getattr(info, "nav_date", None)) for info in (details or {}).values())
        if d
    ]
    if not dates:
        return None
    return max(dates)


def _fallback_trade_date() -> str:
    """净值日期不可用时的兜底：取交易日历（market_index_daily）中最近一个交易日。"""
    try:
        rows = DatabaseConnection().execute_query(
            "SELECT MAX(trade_date) AS d FROM market_index_daily"
        )
        if rows and rows[0]["d"]:
            return str(rows[0]["d"])
    except Exception as exc:
        logger.warning(f"查询交易日历失败: {exc}")
    return datetime.now().strftime("%Y-%m-%d")


def _mirror_exists(cursor, nav_date: str, group_code: str) -> bool:
    """该 (交易日, 组合) 是否已存在镜像（存在即视为定稿，不再覆盖）。"""
    cursor.execute(
        f"SELECT 1 FROM {TABLE_NAME} WHERE nav_date=%s AND group_code=%s LIMIT 1",
        (nav_date, group_code),
    )
    return cursor.fetchone() is not None


def _build_group_name_id_map(data: Any) -> Dict[str, int]:
    """把 get_favor_groups 的返回解析为 {分组名: groupId}。"""
    groups: List[Dict[str, Any]] = []
    if isinstance(data, list):
        groups = [g for g in data if isinstance(g, dict)]
    elif isinstance(data, dict):
        for key in ["Groups", "groups", "GroupList", "groupList", "Data", "data"]:
            val = data.get(key)
            if isinstance(val, list):
                groups = [g for g in val if isinstance(g, dict)]
                break
        if not groups:
            for val in data.values():
                if isinstance(val, list) and any(isinstance(i, dict) for i in val):
                    groups = [g for g in val if isinstance(g, dict)]
                    break

    name_to_id: Dict[str, int] = {}
    for grp in groups:
        name = grp.get("groupName") or grp.get("GroupName") or grp.get("Name") or grp.get("name")
        gid = grp.get("groupId") or grp.get("GroupId") or grp.get("Id") or grp.get("id")
        if name and gid:
            name_to_id[str(name).strip()] = gid
    return name_to_id


def _collect_fund_items(obj: Any) -> List[Dict[str, Any]]:
    """递归收集分组明细中的基金条目。"""
    items: List[Dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if any(k in node for k in ("fcode", "FundCode", "fund_code", "FCODE")):
                items.append(node)
            else:
                for value in node.values():
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return items


def _fetch_group_funds(user, group_id: int) -> Optional[List[Dict[str, Any]]]:
    """获取组合内基金明细；请求失败返回 None（用于区分"空组合"与"拉取失败"）。"""
    try:
        resp = get_favor_group(group_ids=str(group_id), user=user)
    except Exception as exc:
        logger.error(f"获取组合 {group_id} 明细异常: {exc}")
        return None
    if not resp.Success or resp.Data is None:
        logger.error(f"获取组合 {group_id} 明细失败: {resp.FirstError} (Code: {resp.ErrorCode})")
        return None
    return _collect_fund_items(resp.Data)


def _resolve_primary_theme(user, fund_code: str,
                           cache: Dict[str, Tuple[Optional[str], Optional[str]]]
                           ) -> Tuple[Optional[str], Optional[str]]:
    """
    获取基金主主题（BK代码 + 中文名称）。

    口径与「黄金多利组合算法」完全一致：调用 `get_fund_detail_page` 取基金详情页的
    关联主题，再用共用方法 `get_primary_theme` 提取主主题（优先 isshow 主题，
    否则取 corr_1y 最高的关联主题）。不使用自选分组明细里覆盖不全的 relatedTopic。

    Returns:
        (theme_code, theme_name)，取不到时对应位置为 None。
    单只基金结果缓存到 `cache`，同一轮镜像里重复出现的基金只请求一次。
    """
    if fund_code in cache:
        return cache[fund_code]

    theme_code: Optional[str] = None
    theme_name: Optional[str] = None
    try:
        detail = get_fund_detail_page(user, fund_code)
        theme = get_primary_theme(detail)
        if theme:
            theme_code = str(theme[0]).strip() or None
            theme_name = str(theme[1]).strip() or None
    except Exception as exc:
        logger.warning(f"获取基金 {fund_code} 详情页主题失败: {exc}")

    cache[fund_code] = (theme_code, theme_name)
    return theme_code, theme_name


def _build_row(nav_date: str, group_code: str, group_id: int, group_name: str,
               item: Dict[str, Any], snapshot_time: str,
               user, theme_cache: Dict[str, Tuple[Optional[str], Optional[str]]]) -> Optional[Tuple]:
    """把单只基金条目转换为写入表的行；缺少基金代码时返回 None。"""
    fund_code = item.get("fcode") or item.get("FundCode") or item.get("fund_code") or item.get("FCODE")
    if not fund_code:
        return None
    fund_name = item.get("shortname") or item.get("fname") or item.get("FundName") or item.get("fund_name") or item.get("name")

    related_topic, related_topic_name = _resolve_primary_theme(user, str(fund_code), theme_cache)

    return (
        nav_date,
        group_code,
        str(fund_code),
        group_id,
        group_name,
        str(fund_name) if fund_name else None,
        item.get("rsFundType"),
        item.get("rsbType"),
        related_topic,
        related_topic_name,
        item.get("eitime"),
        1 if item.get("setTop") else 0,
        item.get("ordernum") or item.get("orderNum"),
        snapshot_time,
    )


def mirror_favorite_groups(user=None, groups: Optional[Dict[str, str]] = None) -> Dict[str, int]:
    """
    把配置的自选组合镜像进历史回溯表。

    Args:
        user: 用户对象，默认 DEFAULT_USER
        groups: 组合配置 {中文分组名: 组合短代码}，默认 MIRROR_GROUPS

    Returns:
        Dict: {'nav_dates', 'groups_total', 'groups_mirrored', 'groups_skipped', 'groups_failed', 'funds_written'}
    """
    user = user or DEFAULT_USER
    group_config = groups if groups is not None else MIRROR_GROUPS

    create_table_if_not_exists()

    stats = {
        "nav_dates": {},          # {组合中文名: 归属交易日}
        "groups_total": len(group_config),
        "groups_mirrored": 0,
        "groups_skipped": 0,
        "groups_failed": 0,
        "funds_written": 0,
    }
    logger.info(f"开始镜像自选组合历史（净值驱动），待处理组合={list(group_config.keys())}")

    if not group_config:
        logger.warning("未配置任何自选组合，跳过镜像。")
        return stats

    resp = get_favor_groups(user=user)
    if not resp.Success or resp.Data is None:
        logger.error(f"获取自选分组列表失败，跳过本次镜像: {resp.FirstError}")
        stats["groups_failed"] = len(group_config)
        return stats
    name_to_id = _build_group_name_id_map(resp.Data)

    snapshot_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    theme_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    db = DatabaseConnection()
    conn = db.get_connection()
    cursor = None
    try:
        cursor = conn.cursor()
        for group_name, group_code in group_config.items():
            group_id = name_to_id.get(group_name)
            if not group_id:
                logger.error(f"未找到自选组合 '{group_name}'（短代码={group_code}），跳过。")
                stats["groups_failed"] += 1
                continue

            funds = _fetch_group_funds(user, group_id)
            if funds is None:
                logger.error(f"组合 '{group_name}'({group_id}) 明细拉取失败，跳过（保留已有镜像）。")
                stats["groups_failed"] += 1
                continue

            # 净值驱动：按组合内基金最近已公布净值的交易日归属
            fund_codes = [
                item.get("fcode") or item.get("FundCode") or item.get("fund_code") or item.get("FCODE")
                for item in funds
            ]
            nav_date = _resolve_nav_date_from_funds(user, fund_codes)
            if not nav_date:
                nav_date = _fallback_trade_date()
                logger.warning(
                    f"组合 '{group_name}'({group_id}) 未取到基金净值日期，兜底归属交易日 {nav_date}"
                )
            stats["nav_dates"][group_name] = nav_date

            # 该交易日已定稿则跳过，绝不删除/覆盖（避免盘中与晚间反复触发互相清空）
            if _mirror_exists(cursor, nav_date, group_code):
                logger.info(
                    f"组合 '{group_name}'({group_code}) 在交易日 {nav_date} 已有镜像，跳过（不覆盖）。"
                )
                stats["groups_skipped"] += 1
                continue

            # 首次写入该交易日镜像：先清空（安全网）再整体写入，保证与真实组合严格一致
            cursor.execute(
                f"DELETE FROM {TABLE_NAME} WHERE nav_date=%s AND group_code=%s",
                (nav_date, group_code),
            )

            rows = []
            for item in funds:
                row = _build_row(nav_date, group_code, group_id, group_name, item, snapshot_time,
                                 user, theme_cache)
                if row is not None:
                    rows.append(row)

            if rows:
                cursor.executemany(_INSERT_SQL, rows)

            stats["groups_mirrored"] += 1
            stats["funds_written"] += len(rows)
            logger.info(
                f"组合 '{group_name}'({group_id}/{group_code}) 镜像完成: 交易日={nav_date}, "
                f"写入 {len(rows)} 只基金（明细 {len(funds)} 条）"
            )

        conn.commit()
    except Exception:
        conn.rollback()
        logger.error("镜像写库失败，已回滚。")
        raise
    finally:
        if cursor is not None:
            cursor.close()
        db.disconnect(conn)

    logger.info(
        f"自选组合历史镜像结束: 归属交易日={stats['nav_dates']}, "
        f"成功组合={stats['groups_mirrored']}/{stats['groups_total']}, "
        f"已定稿跳过={stats['groups_skipped']}, 失败={stats['groups_failed']}, "
        f"写入基金行数={stats['funds_written']}"
    )
    return stats


if __name__ == "__main__":
    from src.API.登录接口.login import ensure_user_fresh

    mirror_favorite_groups(user=ensure_user_fresh(DEFAULT_USER))
