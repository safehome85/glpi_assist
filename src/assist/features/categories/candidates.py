"""Отбор кандидатов: свежие заявки без категории (порт category_candidates.py).

Поиск через search API по окну создания, свежие заявки первыми (DESC), с серверными
фильтрами «без категории» и «не закрыта». Клиентский filter_candidates остаётся страховкой.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("assist.categories.candidates")

# id, тема, описание, категория, статус, дата открытия, локация, группа, заявитель
CANDIDATE_FIELDS = [2, 1, 21, 7, 12, 15, 83, 8, 4]


def has_category(raw: Dict[str, Any]) -> bool:
    val = raw.get("7")
    if val is None:
        return False
    s = str(val).strip()
    return bool(s) and s != "0"


def _as_int(val: Any) -> Optional[int]:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def filter_candidates(records: List[Dict[str, Any]], processed_ids: Set[int]) -> List[Dict[str, Any]]:
    out = []
    for rec in records:
        if has_category(rec):
            continue
        tid = _as_int(rec.get("2"))
        if tid is not None and tid in processed_ids:
            continue
        out.append(rec)
    return out


def search_tickets_without_category(
    client,
    since: str,
    start: int = 0,
    end: Optional[int] = None,
    group_filter: str = "",
    entity_filter: str = "",
    forcedisplay: Optional[List[int]] = None,
    order: str = "DESC",
    only_uncategorized: bool = True,
    only_open: bool = True,
) -> List[Dict[str, Any]]:
    url = f"{client.base_url}/apirest.php/search/Ticket"
    params: Dict[str, Any] = {
        "criteria[0][field]": 15,
        "criteria[0][searchtype]": "morethan",
        "criteria[0][value]": since,
        "range": f"{start}-{end or start + 499}",
        "sort": 15,
        "order": "DESC" if str(order).upper() != "ASC" else "ASC",
    }
    idx = 1
    if only_uncategorized:
        params[f"criteria[{idx}][link]"] = "AND"
        params[f"criteria[{idx}][field]"] = 7
        params[f"criteria[{idx}][searchtype]"] = "equals"
        params[f"criteria[{idx}][value]"] = 0
        idx += 1
    if only_open:
        params[f"criteria[{idx}][link]"] = "AND"
        params[f"criteria[{idx}][field]"] = 12
        params[f"criteria[{idx}][searchtype]"] = "equals"
        params[f"criteria[{idx}][value]"] = "notold"
        idx += 1
    if group_filter:
        params[f"criteria[{idx}][link]"] = "AND"
        params[f"criteria[{idx}][field]"] = 8
        params[f"criteria[{idx}][searchtype]"] = "contains"
        params[f"criteria[{idx}][value]"] = group_filter
        idx += 1
    if entity_filter:
        params[f"criteria[{idx}][link]"] = "AND"
        params[f"criteria[{idx}][field]"] = 80
        params[f"criteria[{idx}][searchtype]"] = "contains"
        params[f"criteria[{idx}][value]"] = entity_filter
        idx += 1

    for n, fid in enumerate(forcedisplay or CANDIDATE_FIELDS):
        params[f"forcedisplay[{n}]"] = fid

    res = client.request_with_retry("GET", url, headers=client._get_headers(), params=params, timeout=180)
    if res.status_code not in (200, 206):
        raise RuntimeError(f"Search tickets failed: HTTP {res.status_code} - {res.text[:200]}")
    return res.json().get("data", [])
