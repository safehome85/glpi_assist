"""Отбор заявок для триажа: все открытые заявки группы 1-й линии (по id группы), с категорией или без."""
from __future__ import annotations

from typing import Any, Dict, List

# id, тема, описание, статус, дата открытия, локация, группа, заявитель, приоритет, срочность, влияние, юрлицо,
# назначенный специалист (для утренней сводки висяков)
TRIAGE_FIELDS = [2, 1, 21, 12, 15, 83, 8, 4, 3, 10, 11, 80, 5]


def search_triage_tickets(client, since: str, group_id: int, limit: int = 500) -> List[Dict[str, Any]]:
    """Свежие открытые заявки группы `group_id` (поле 8, точное совпадение id), новые первыми.

    Фильтр по категории не ставим — триаж нужен и заявкам, где категорию уже выбрали.
    """
    url = f"{client.base_url}/apirest.php/search/Ticket"
    params: Dict[str, Any] = {
        "criteria[0][field]": 15,
        "criteria[0][searchtype]": "morethan",
        "criteria[0][value]": since,
        "criteria[1][link]": "AND",
        "criteria[1][field]": 12,
        "criteria[1][searchtype]": "equals",
        "criteria[1][value]": "notold",
        "criteria[2][link]": "AND",
        "criteria[2][field]": 8,
        "criteria[2][searchtype]": "equals",
        "criteria[2][value]": int(group_id),
        "range": f"0-{max(1, int(limit)) - 1}",
        "sort": 15,
        "order": "DESC",
    }
    for n, fid in enumerate(TRIAGE_FIELDS):
        params[f"forcedisplay[{n}]"] = fid
    res = client.request_with_retry("GET", url, headers=client._get_headers(), params=params, timeout=180)
    if res.status_code not in (200, 206):
        raise RuntimeError(f"Search triage tickets failed: HTTP {res.status_code} - {res.text[:200]}")
    data = res.json().get("data", [])
    return data if isinstance(data, list) else []

