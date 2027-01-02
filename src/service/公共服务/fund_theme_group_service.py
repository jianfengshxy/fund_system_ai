from typing import Callable, Dict, List, Optional, Sequence, Tuple


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def get_primary_theme(fund_info) -> Optional[Tuple[str, str]]:
    """
    提取基金主主题：
    1. 优先 theme_infos 中 isshow=True 的首个主题
    2. 否则退回 relate_themes 中 corr_1y 最高的主题
    """
    if not fund_info:
        return None

    theme_infos = getattr(fund_info, "theme_infos", None) or []
    show_themes = [theme for theme in theme_infos if getattr(theme, "isshow", False)]
    if show_themes:
        theme = show_themes[0]
        sec_code = str(getattr(theme, "sec_code", "") or "").strip()
        sec_name = str(getattr(theme, "sec_name", "") or "").strip()
        if sec_code or sec_name:
            return sec_code, sec_name

    relate_themes = getattr(fund_info, "relate_themes", None) or []
    if relate_themes:
        theme = max(relate_themes, key=lambda item: _safe_float(getattr(item, "corr_1y", 0.0), 0.0))
        sec_code = str(getattr(theme, "sec_code", "") or "").strip()
        sec_name = str(getattr(theme, "sec_name", "") or "").strip()
        if sec_code or sec_name:
            return sec_code, sec_name

    return None


def get_index_add_primary_theme(fund_info) -> Optional[Tuple[str, str]]:
    """
    指数基金“新增去重”专用主主题口径：
    - 指数基金优先取 relate_themes 中 corr_1y 最高的主题
    - 其他基金仍沿用默认主主题口径
    """
    if not fund_info:
        return None

    fund_type = str(getattr(fund_info, "fund_type", "") or "").strip()
    if fund_type != "000":
        return get_primary_theme(fund_info)

    relate_themes = getattr(fund_info, "relate_themes", None) or []
    if relate_themes:
        theme = max(relate_themes, key=lambda item: _safe_float(getattr(item, "corr_1y", 0.0), 0.0))
        sec_code = str(getattr(theme, "sec_code", "") or "").strip()
        sec_name = str(getattr(theme, "sec_name", "") or "").strip()
        if sec_code or sec_name:
            return sec_code, sec_name

    return get_primary_theme(fund_info)


def format_theme_label(fund_info) -> str:
    theme = get_primary_theme(fund_info)
    if not theme:
        return "未知主题"

    sec_code, sec_name = theme
    if sec_name and sec_code:
        return f"{sec_name}({sec_code})"
    return sec_name or sec_code or "未知主题"


def get_theme_group_keys(
    fund_info,
    *,
    prefer_related_theme_for_index: bool = False,
) -> List[Tuple[str, str]]:
    """
    返回基金所属的全部“去重分组键”（可能同时命中多个），每项为 (去重键, 展示标签)：
    - 只要能提取到主题，就加入“同主题”键（主题键始终生效）
    - 指数基金（fund_type='000'）若带 index_code，额外加入“同指数”键，
      用于兜住“同指数但主题不同/缺失”的场景，保证同指数只保留一只
    - 非指数基金且无主题时，退回 index_code 作为唯一分组键
    - 以上都没有则返回空列表（不参与分组去重）
    """
    if not fund_info:
        return []

    keys: List[Tuple[str, str]] = []

    theme = (
        get_index_add_primary_theme(fund_info)
        if prefer_related_theme_for_index
        else get_primary_theme(fund_info)
    )
    if theme:
        sec_code, sec_name = theme
        if sec_code:
            keys.append((f"theme_code:{sec_code}", f"同主题({sec_name or sec_code})"))
        elif sec_name:
            keys.append((f"theme_name:{sec_name}", f"同主题({sec_name})"))

    fund_type = str(getattr(fund_info, "fund_type", "") or "").strip()
    index_code = str(getattr(fund_info, "index_code", "") or "").strip()
    if index_code and (fund_type == "000" or not keys):
        keys.append((f"index:{index_code}", f"同指数({index_code})"))

    return keys


def get_theme_group_key_and_label(
    fund_info,
    *,
    prefer_related_theme_for_index: bool = False,
) -> Tuple[Optional[str], str]:
    """
    兼容旧调用方的单键口径：取该基金的首个（主）分组键与标签。

    多键场景请使用 get_theme_group_keys()，以避免漏掉“同指数”分组。
    """
    keys = get_theme_group_keys(
        fund_info,
        prefer_related_theme_for_index=prefer_related_theme_for_index,
    )
    if not keys:
        return None, "未知分组"
    return keys[0]


def register_group_candidate(
    candidates_by_key: Dict[str, Dict],
    group_keys: Sequence[str],
    candidate: Dict,
    is_better: Callable[[Dict, Dict], bool],
) -> Tuple[bool, Optional[Dict]]:
    """
    按“多键分组”登记代表候选，保证同一分组连通分量内只保留唯一最优代表。

    语义：
      - 基金可同时命中多个分组键（如指数基金同时是“同主题”和“同指数”），
        任一键重叠即视为同一分组，需要合并；
      - 若当前候选不优于已有代表，则不登记，返回 (False, 更优的已有代表)；
      - 若当前候选更优（或该分组暂无代表），则把该分组所有键（含被替换代表占用过的键）
        统一指向当前候选，返回 (True, 被替换的旧代表或 None)。
    """
    existing_reps: List[Dict] = []
    for key in group_keys:
        rep = candidates_by_key.get(key)
        if rep is not None and not any(rep is item for item in existing_reps):
            existing_reps.append(rep)

    best_existing: Optional[Dict] = None
    for rep in existing_reps:
        if best_existing is None or is_better(rep, best_existing):
            best_existing = rep

    if best_existing is not None and not is_better(candidate, best_existing):
        return False, best_existing

    # 合并：所有当前指向“被合并代表”或“当前候选”的键，连同当前候选的分组键，统一指向当前候选
    absorbed = list(existing_reps)
    absorbed.append(candidate)
    for key, value in list(candidates_by_key.items()):
        if any(value is item for item in absorbed):
            candidates_by_key[key] = candidate
    for key in group_keys:
        candidates_by_key[key] = candidate

    return True, best_existing


def is_group_key_occupied(occupied_keys, group_keys: Sequence[str]) -> bool:
    """判断该基金的任一去重键是否已被占用。"""
    return any(key in occupied_keys for key in group_keys)
