"""Ежедневный дайджест аналитики подсказок и путаниц в Telegram."""
from __future__ import annotations

import logging
import os
from contextlib import closing
from datetime import datetime
from typing import Optional

import requests

from assist import storage

logger = logging.getLogger("assist.categories.digest")


def build_choice_block(db_path: str, days: int = 7, limit: int = 10) -> str:
    """Блок «Спорные пары за неделю» по событиям choice (этап 4); пустая строка, если выборов не было."""
    pairs = storage.choice_pair_stats(db_path, days=days)
    if not pairs:
        return ""
    short = lambda c: c.split(">")[-1].strip()  # noqa: E731
    lines = ["", f"Спорные пары за {days} дн. (выбор специалистов в режиме выбора):"]
    for r in pairs[:limit]:
        mark = f" — {r['mark']}" if r["mark"] else ""
        lines.append(f"• {short(r['a'])} / {short(r['b'])}: {r['pick_a']} / {r['pick_b']} / другое {r['other']} "
                     f"(n={r['n']}){mark}")
    return "\n".join(lines)


def build_digest_text(db_path: str, label: str = "", now: Optional[datetime] = None) -> str:
    """Формирует текстовую сводку за 24ч/7д и топ-10 частых путаниц (по понедельникам — ещё спорные пары выбора)."""
    c1 = storage.event_type_counts(db_path, days=1)
    c7 = storage.event_type_counts(db_path, days=7)
    mismatches = storage.top_mismatch_pairs(db_path, days=7, limit=10)
    total_pred = storage.count_predictions(db_path)

    s1, a1 = c1.get("shown", 0), c1.get("applied", 0)
    p1 = f" ({round(100 * a1 / s1, 1)}%)" if s1 else ""
    s7, a7 = c7.get("shown", 0), c7.get("applied", 0)
    p7 = f" ({round(100 * a7 / s7, 1)}%)" if s7 else ""

    tag = f" [{label}]" if label else ""
    lines = [
        f"🤖 GLPI Ассистент{tag} — ежедневный отчёт",
        "",
        "За последние 24 часа:",
        f"• Показано подсказок: {s1}",
        f"• Применено: {a1}{p1}",
        f"• Исправлений от специалистов: {c1.get('feedback', 0)}",
        "",
        f"За 7 дней (в кэше: {total_pred}):",
        f"• Показано: {s7} · Применено: {a7}{p7}",
        "• " + storage.format_reconciled_line(storage.reconciled_stats(db_path, days=7)),
        "",
        "Топ путаниц за 7 дней (ИИ → Специалист):",
    ]
    if mismatches:
        for i, m in enumerate(mismatches, 1):
            lines.append(f"{i}. {m['predicted']} → {m['chosen']} ({m['count']})")
    else:
        lines.append("• Расхождений пока нет ✅")

    dl = storage.dislike_summary(db_path, days=7, limit=5)
    if dl["cat_dislikes"] or dl["solve_dislikes"]:
        lines.append("")
        lines.append(
            f"Оценки 👎 за 7 дней: Категории: {dl['cat_dislikes']} · Как решить: {dl['solve_dislikes']}"
            + (f" (черновиков вставлено: {dl['solve_draft_used']})" if dl["solve_draft_used"] else "")
        )
        for r in dl["top_reasons"][:3]:
            lines.append(f"• {r['reason']}: {r['count']}")
        if dl["bad_kb_articles"]:
            kb_s = ", ".join(f"БЗ #{a['kb_id']} ({a['count']})" for a in dl["bad_kb_articles"])
            lines.append(f"• Проблемные статьи: {kb_s}")
    if (now or datetime.now()).weekday() == 0:  # понедельник — недельный блок этапа 4
        block = build_choice_block(db_path)
        if block:
            lines.append(block)
    return "\n".join(lines)


def send_telegram_message(token: str, chat_id: str, text: str, parse_mode: str = "") -> bool:
    """Отправляет сообщение через Telegram Bot API без утечки токена в логах."""
    tok = (token or "").strip()
    cid = (chat_id or "").strip()
    if not tok or not cid:
        return False
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    try:
        body = {"chat_id": cid, "text": text}
        if parse_mode:
            body["parse_mode"] = parse_mode
            body["disable_web_page_preview"] = True
        resp = requests.post(url, json=body, timeout=25)
        if resp.status_code >= 400:
            logger.warning("Telegram API вернул HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
            return False
        return True
    except requests.RequestException as e:
        logger.warning("Ошибка сети при отправке в Telegram: %s", type(e).__name__)
        return False


def _already_sent_today(db_path: str, today_prefix: str) -> bool:
    with closing(storage.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT created_at FROM events WHERE type='tg_digest' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return False
    return str(row["created_at"] or "").startswith(today_prefix)


def maybe_send_daily_digest(
    db_path: str,
    token: str = "",
    chat_id: str = "",
    target_hour: int = 9,
    label: str = "",
    now: Optional[datetime] = None,
) -> bool:
    """Шлёт дайджест не чаще 1 раза в день, начиная с `target_hour`."""
    tok = (token or os.getenv("ASSIST_TG_BOT_TOKEN") or "").strip()
    cid = (chat_id or os.getenv("ASSIST_TG_CHAT_ID") or "").strip()
    if not tok or not cid:
        return False
    cur = now or datetime.now()
    if cur.hour < int(target_hour):
        return False
    today_prefix = cur.strftime("%Y-%m-%d")
    if _already_sent_today(db_path, today_prefix):
        return False
    lbl = (label or os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    text = build_digest_text(db_path, label=lbl, now=cur)
    if send_telegram_message(tok, cid, text):
        storage.log_event(db_path, 0, "tg_digest", {"date": today_prefix, "label": lbl})
        logger.info("Ежедневный дайджест отправлен в Telegram (%s)", today_prefix)
        return True
    return False
