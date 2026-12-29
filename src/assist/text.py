"""Очистка текста от HTML (порт clean_html_text из data_transformer.py)."""
from __future__ import annotations

import html
import re
from typing import Optional


def clean_html_text(raw_text: Optional[str]) -> str:
    """Снимает HTML-теги, превращает разрывы в переносы, декодирует сущности."""
    if not raw_text or not isinstance(raw_text, str):
        return ""
    # GLPI иногда отдаёт экранированный HTML («&lt;p&gt;…»): сначала разворачиваем сущности
    if "&lt;" in raw_text or "&#60;" in raw_text:
        raw_text = html.unescape(raw_text)
    text = re.sub(r"<(?:br|p|div|li)[^>]*>", "\n", raw_text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ").replace("&nbsp;", " ")
    lines = [line.strip() for line in text.splitlines()]
    clean_lines = [line for line in lines if line]
    return "\n".join(clean_lines).strip()


def truncate_words(text: Optional[str], limit: int) -> str:
    """Обрезает текст до limit символов по границе слова, добавляя «…» (limit<=0 — без лимита)."""
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    # граница слова: последний пробельный символ, если он не слишком близко к началу
    m = max(cut.rfind(" "), cut.rfind("\n"))
    if m >= int(limit * 0.5):
        cut = cut[:m]
    return cut.rstrip(" ,;:.\n") + "…"
