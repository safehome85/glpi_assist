"""Докачка переписки заявки (ITILFollowup) для контекста (порт category_followups.py)."""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

from assist.text import clean_html_text

logger = logging.getLogger("assist.categories.followups")

FOLLOWUP_MAX_CHARS = 1500

_QUOTE_CUT_RE = re.compile(
    r"(?m)^(?:\s*>|-----+\s*Original Message|On\s+.+?wrote:|От:\s+.+?\nКому:|From:\s+.+?\nTo:|_{5,}).*$",
    re.S,
)
_AUTO_NOISE_RE = re.compile(
    r"^(?:"
    r"(?:уважаемый\s+пользователь[,!]?\s*)?(?:ваша\s+)?заявка\s*(?:№?\s*\d+\s*)?зарегистрирована.*|"
    r"назначен\s+ответственный.*|"
    r"статус\s+(?:заявки\s+)?измен[её]н.*|"
    r"(?:принято|взято)\s+в\s+работу[.!]?|"
    r"(?:работа\s+)?(?:выполнено|выполнена|сделано|принято|ок|ok|хорошо)[.!]?"
    r")$",
    re.IGNORECASE,
)
_BARE_ROUTING_RE = re.compile(
    r"^(?:передано|перенаправлено|маршрутизировано)\s+(?:в|на)\s+[^:\n]{2,60}[.!]?$",
    re.IGNORECASE,
)


def clean_followup_content(text: str) -> str:
    """Обрезает почтовые цитаты и отфильтровывает автоотбивки/пустую маршрутизацию."""
    s = (text or "").strip()
    if not s:
        return ""
    s = _QUOTE_CUT_RE.sub("", s).strip()
    if not s:
        return ""
    if _AUTO_NOISE_RE.match(s):
        return ""
    if _BARE_ROUTING_RE.match(s):
        return ""
    return s


def _default_workers() -> int:
    try:
        return max(1, int(os.getenv("ASSIST_FOLLOWUPS_WORKERS", "8")))
    except (TypeError, ValueError):
        return 8


def fetch_followups(client, ticket_id: int) -> List[Dict[str, Any]]:
    if not hasattr(client, "base_url") or not hasattr(client, "request_with_retry"):
        return []
    url = f"{client.base_url}/apirest.php/Ticket/{int(ticket_id)}/ITILFollowup"
    try:
        res = client.request_with_retry("GET", url, headers=client._get_headers(), timeout=30)
    except Exception as e:
        logger.warning("Заявка #%s: не удалось получить followup: %s", ticket_id, e)
        return []
    if res.status_code != 200:
        logger.warning("Заявка #%s: HTTP %s при получении followup.", ticket_id, res.status_code)
        return []
    data = res.json()
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    for f in data:
        if not isinstance(f, dict):
            continue
        content = clean_html_text(f.get("content"))
        if not content:
            continue
        out.append({
            "date": str(f.get("date_creation") or f.get("date") or "").strip(),
            "users_id": f.get("users_id"),
            "is_private": bool(f.get("is_private")),
            "content": content,
        })
    return out


def _role_tag(f: Dict[str, Any], requester_id: Optional[Any]) -> str:
    if f.get("is_private"):
        return "[Специалист (заметка)]"
    if requester_id is None or str(requester_id).strip() in ("", "0", "None"):
        return ""
    uid = f.get("users_id")
    if uid is not None and str(uid).strip() == str(requester_id).strip():
        return "[Клиент]"
    return "[Специалист]"


def followups_to_text(
    followups: List[Dict[str, Any]],
    max_chars: int = FOLLOWUP_MAX_CHARS,
    *,
    requester_id: Optional[Any] = None,
    filter_noise: bool = True,
) -> str:
    if not followups:
        return ""
    blocks: List[str] = []
    for f in followups:
        raw_content = f.get("content", "").strip()
        line = clean_followup_content(raw_content) if filter_noise else raw_content
        if not line:
            continue
        tag = _role_tag(f, requester_id)
        prefix_parts = [p for p in (f"[{f.get('date')}]" if f.get("date") else "", tag) if p]
        if prefix_parts:
            line = f"{' '.join(prefix_parts)} {line}"
        blocks.append(line)
    total = sum(len(b) for b in blocks)
    if total <= max_chars:
        return "\n".join(blocks)
    out: List[str] = []
    used = 0
    for b in reversed(blocks):
        if used + len(b) > max_chars:
            break
        out.append(b)
        used += len(b)
    return "\n".join(reversed(out))


def fetch_followups_text(
    client,
    ticket_id: int,
    max_chars: int = FOLLOWUP_MAX_CHARS,
    *,
    requester_id: Optional[Any] = None,
    filter_noise: bool = True,
) -> str:
    return followups_to_text(
        fetch_followups(client, ticket_id),
        max_chars=max_chars,
        requester_id=requester_id,
        filter_noise=filter_noise,
    )


def fetch_followups_batch(
    client,
    ticket_ids: List[int],
    max_chars: int = FOLLOWUP_MAX_CHARS,
    workers: Optional[int] = None,
    requester_ids: Optional[Dict[int, Any]] = None,
) -> Dict[int, str]:
    result: Dict[int, str] = {}
    if not ticket_ids:
        return result
    req_map = requester_ids or {}
    with ThreadPoolExecutor(max_workers=workers or _default_workers()) as pool:
        futures = {
            pool.submit(
                fetch_followups_text,
                client,
                tid,
                max_chars,
                requester_id=req_map.get(tid),
            ): tid
            for tid in ticket_ids
        }
        for fut in as_completed(futures):
            tid = futures[fut]
            try:
                text = fut.result()
            except Exception as e:
                logger.warning("Заявка #%s: ошибка параллельного запроса followup: %s", tid, e)
                continue
            if text:
                result[tid] = text
    return result
