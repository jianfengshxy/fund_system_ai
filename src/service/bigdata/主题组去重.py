from __future__ import annotations

from collections import OrderedDict
from typing import Dict, Iterable, List, Optional

from src.db.database_connection import DatabaseConnection


def get_all_bk_theme_name_map_from_db(db: Optional[DatabaseConnection] = None) -> Dict[str, str]:
    database = db or DatabaseConnection()
    rows = database.execute_query(
        """
        SELECT theme_code, theme_name
        FROM market_theme_static
        WHERE theme_code LIKE 'BK%'
          AND theme_name IS NOT NULL
          AND theme_name != ''
        """
    )
    return {
        str(row.get("theme_code") or "").strip(): str(row.get("theme_name") or "").strip()
        for row in (rows or [])
        if str(row.get("theme_code") or "").strip() and str(row.get("theme_name") or "").strip()
    }


def build_theme_family_map(theme_name_map: Dict[str, str]) -> Dict[str, str]:
    """
    基于全量 BK 主题名称自动归并主题族。

    规则：
      1. 若某主题名称以前缀形式包含更短的已存在主题名，则归到该更短主题名所在主题族；
      2. 取最短的可匹配前缀作为主题族，避免“房地产开发”落到“房地产服务”这类同级主题；
      3. 若找不到可复用前缀，则该主题自身就是主题族。
    """
    normalized_theme_names = sorted(
        {
            str(theme_name or "").strip()
            for theme_name in theme_name_map.values()
            if str(theme_name or "").strip()
        },
        key=lambda item: (len(item), item),
    )
    family_name_by_code: Dict[str, str] = {}
    for theme_code, raw_theme_name in theme_name_map.items():
        theme_name = str(raw_theme_name or "").strip()
        family_name = theme_name or str(theme_code or "").strip()
        for candidate in normalized_theme_names:
            if candidate == theme_name:
                continue
            if len(candidate) >= len(theme_name):
                break
            if len(candidate) < 2:
                continue
            if theme_name.startswith(candidate):
                family_name = candidate
                break
        family_name_by_code[str(theme_code or "").strip()] = family_name
    return family_name_by_code


def extract_bk_theme_codes(sec_code_value: object) -> List[str]:
    return [
        code.strip()
        for code in str(sec_code_value or "").split(",")
        if code.strip() and code.strip().upper().startswith("BK")
    ]


def build_theme_codes_by_family(
    theme_codes: Iterable[str],
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
) -> "OrderedDict[str, List[str]]":
    family_to_theme_codes: "OrderedDict[str, List[str]]" = OrderedDict()
    for raw_code in theme_codes:
        theme_code = str(raw_code or "").strip()
        if not theme_code:
            continue
        family_name = theme_family_map.get(theme_code, theme_name_map.get(theme_code, theme_code))
        family_to_theme_codes.setdefault(family_name, [])
        if theme_code not in family_to_theme_codes[family_name]:
            family_to_theme_codes[family_name].append(theme_code)
    return family_to_theme_codes


def build_family_entries_for_index(
    index_row: Dict,
    theme_name_map: Dict[str, str],
    theme_family_map: Dict[str, str],
) -> List[Dict[str, object]]:
    family_to_theme_codes = build_theme_codes_by_family(
        extract_bk_theme_codes(index_row.get("sec_code")),
        theme_name_map,
        theme_family_map,
    )
    if not family_to_theme_codes:
        index_code = str(index_row.get("index_code") or "").strip() or str(index_row.get("fund_code") or "").strip() or "-"
        return [{
            "theme_family": f"index:{index_code}",
            "theme_codes": [],
            "theme_names": [],
        }]

    result: List[Dict[str, object]] = []
    for family_name, theme_codes in family_to_theme_codes.items():
        result.append({
            "theme_family": family_name,
            "theme_codes": list(theme_codes),
            "theme_names": [theme_name_map.get(code, code) for code in theme_codes],
        })
    return result


def format_theme_family_entries(entries: List[Dict[str, object]]) -> str:
    parts: List[str] = []
    for entry in entries:
        family_name = str(entry.get("theme_family") or "").strip()
        theme_codes = entry.get("theme_codes") or []
        theme_names = entry.get("theme_names") or []
        if theme_codes:
            pair_parts = []
            for idx, theme_code in enumerate(theme_codes):
                theme_name = theme_names[idx] if idx < len(theme_names) else ""
                pair_parts.append(f"{theme_code} {theme_name}".strip())
            parts.append(f"{family_name}[{', '.join(pair_parts)}]")
        else:
            parts.append(family_name)
    return "; ".join(parts) or "-"
