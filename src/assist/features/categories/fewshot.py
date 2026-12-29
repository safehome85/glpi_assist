"""Пул размеченных заявок для few-shot (порт category_fewshot_pool.py).

Выгрузка заявок с известной категорией за окно N дней (GLPI search API, GET),
кэш в parquet.
"""
from __future__ import annotations

import logging
import os
import re
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Set

from assist.text import clean_html_text

logger = logging.getLogger("assist.categories.fewshot")

POOL_FIELDS = [2, 1, 21, 83, 8, 4, 7, 15, 14]


def pool_file(base_dir: str, pool_days: int) -> str:
    return os.path.join(base_dir, f"category_pool_{pool_days}d.parquet")


def _as_int(val: Any) -> Optional[int]:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def labeled_category(raw: Dict[str, Any]) -> str:
    val = raw.get("7")
    if val is None:
        return ""
    text = clean_html_text(val).strip()
    return text if text and text != "0" else ""


def _structured(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": _as_int(rec.get("2")) or 0,
        "title": clean_html_text(rec.get("1")),
        "description": clean_html_text(rec.get("21")),
        "location": clean_html_text(rec.get("83")),
        "group": clean_html_text(rec.get("8")),
        "requester": clean_html_text(rec.get("4")),
        "category": labeled_category(rec),
        "ticket_type": clean_html_text(rec.get("14")),
        "date_open": str(rec.get("15") or "").strip(),
    }


def _norm(text: Any) -> str:
    return " ".join(str(text or "").casefold().split())


def dedupe_labeled(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Дедуп по (тема, описание, категория): остаётся самая свежая (наибольший id). Порядок сохраняется."""
    best: Dict[tuple, int] = {}
    for i, r in enumerate(records):
        key = (_norm(r.get("title")), _norm(r.get("description")), _norm(r.get("category")))
        j = best.get(key)
        if j is None or int(r.get("id") or 0) > int(records[j].get("id") or 0):
            best[key] = i
    return [records[i] for i in sorted(best.values())]


def filter_labeled(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for rec in records:
        s = _structured(rec)
        if s["category"] and s["id"]:
            out.append(s)
    return dedupe_labeled(out)


def search_labeled_tickets(client, since: str, start: int = 0, end: Optional[int] = None, page_size: int = 500) -> List[Dict[str, Any]]:
    url = f"{client.base_url}/apirest.php/search/Ticket"
    range_end = end if end is not None else start + page_size - 1
    params: Dict[str, Any] = {
        "criteria[0][field]": 15,
        "criteria[0][searchtype]": "morethan",
        "criteria[0][value]": since,
        "range": f"{start}-{range_end}",
        "sort": 15,
        "order": "ASC",
    }
    for n, fid in enumerate(POOL_FIELDS):
        params[f"forcedisplay[{n}]"] = fid
    res = client.request_with_retry("GET", url, headers=client._get_headers(), params=params, timeout=180)
    if res.status_code not in (200, 206):
        raise RuntimeError(f"Search labeled tickets failed: HTTP {res.status_code} - {res.text[:200]}")
    return res.json().get("data", [])


def fetch_pool(client, since: str, page_size: int = 500, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    start = 0
    while True:
        raw = search_labeled_tickets(client, since, start=start, end=start + page_size - 1)
        if not raw:
            break
        out.extend(filter_labeled(raw))
        if limit and len(out) >= limit:
            break
        if len(raw) < page_size:
            break
        start += page_size
    logger.info("Пул размеченных заявок: %s.", len(out))
    return out


def save_pool(records: List[Dict[str, Any]], path: str) -> str:
    """Запись пула через tmp+os.replace: атомарна относительно параллельного
    чтения другим процессом/контуром (без этого при краше посередине записи
    читатель получает битый/усечённый parquet)."""
    import pandas as pd

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    df = pd.DataFrame(records)
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    logger.info("Пул записан: %s (%s записей).", path, len(records))
    return path


def load_pool(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    import pandas as pd

    df = pd.read_parquet(path)
    records: List[Dict[str, Any]] = [
        {k: ("" if pd.isna(v) else v) for k, v in rec.items()}
        for rec in df.to_dict("records")
    ]
    return records


def exclude_ids(pool: List[Dict[str, Any]], ids: Set[int]) -> List[Dict[str, Any]]:
    if not ids:
        return pool
    return [r for r in pool if r.get("id") not in ids]


def norm_key(rec: Dict[str, Any]) -> str:
    """Нормализованный «заголовок + первые 200 символов описания» (регистр, ё→е, цифры→0, без пунктуации)."""
    t = f"{rec.get('title') or ''} {str(rec.get('description') or '')[:200]}".casefold().replace("ё", "е")
    t = re.sub(r"\d", "0", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(t.split())


def resolve_contradictions(pool: List[Dict[str, Any]], min_share: float = 0.6):
    """Убирает противоречия: одинаковый текст — разные категории.

    Группа (по norm_key) ≥2 записей с ≥2 категориями: если доля самой частой категории ≥ min_share —
    остаются только её записи, иначе (раскол) группа удаляется целиком. Коррекции — на общих основаниях.
    Возвращает (новый_пул, stats). Порядок записей сохраняется.
    """
    groups: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(pool):
        groups[norm_key(r)].append(i)
    drop: set = set()
    pairs: Counter = Counter()
    n_groups = 0
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        cats = Counter(str(pool[i].get("category") or "").strip() for i in idxs)
        if len(cats) < 2:
            continue
        n_groups += 1
        top_cat, top_n = cats.most_common(1)[0]
        keep_cat = top_cat if top_n / len(idxs) >= min_share else None
        for i in idxs:
            c = str(pool[i].get("category") or "").strip()
            if keep_cat is None or c != keep_cat:
                drop.add(i)
                pairs[(c, keep_cat or "<раскол>")] += 1
    out = [r for i, r in enumerate(pool) if i not in drop]
    stats = {"groups": n_groups, "removed": len(drop), "before": len(pool), "after": len(out),
             "top_pairs": [{"removed_cat": a, "kept_cat": b, "n": n} for (a, b), n in pairs.most_common(10)]}
    return out, stats
