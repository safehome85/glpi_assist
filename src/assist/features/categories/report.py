"""A2: отчёт применимости подсказок по специалистам.

Источники — таблица events ядра: shown/applied/apply_fail/undo/feedback.
Ключевая метрика — доля принятых подсказок (applied/shown) и топ расхождений
(feedback: suggested → chosen). CLI: python -m assist.features.categories.report.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Dict, List

import sqlite3

from assist import storage


def _read_events(db_path: str, days: int) -> List[Dict[str, Any]]:
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ticket_id, type, payload, created_at FROM events "
            "WHERE created_at >= ? ORDER BY created_at",
            (since,),
        ).fetchall()
    out = []
    for r in rows:
        try:
            payload = dict(json.loads(r["payload"] or "{}"))
        except (ValueError, TypeError):
            payload = {}
        out.append({"ticket_id": r["ticket_id"], "type": r["type"],
                    "created_at": r["created_at"], **payload})
    return out


def weekly_report(db_path: str, days: int = 7) -> Dict[str, Any]:
    """Сводка применимости: показано/принято, топ расхождений, по специалистам."""
    events = _read_events(db_path, days)
    types: Counter = Counter(e["type"] for e in events)
    shown = types.get("shown", 0)
    applied = types.get("applied", 0)
    adoption = round(applied * 100.0 / shown, 1) if shown else None

    mism: Counter = Counter()
    by_user: Dict[str, Dict[str, int]] = defaultdict(lambda: {"shown": 0, "applied": 0, "feedback": 0})
    for e in events:
        login = str(e.get("user_login") or "неизвестно")
        if e["type"] == "shown":
            by_user[login]["shown"] += 1
        elif e["type"] == "applied":
            by_user[login]["applied"] += 1
        elif e["type"] == "feedback":
            by_user[login]["feedback"] += 1
            s = str(e.get("suggested") or "")
            c = str(e.get("chosen") or "")
            if s and c and s != c:
                mism[(s, c)] += 1

    top_mismatches = [
        {"suggested": s, "chosen": c, "count": n}
        for (s, c), n in mism.most_common(5)
    ]
    users = [
        {"login": login, **stats,
         "pct": round(stats["applied"] * 100.0 / stats["shown"], 1) if stats["shown"] else None}
        for login, stats in sorted(by_user.items(), key=lambda kv: -kv[1]["shown"])
    ]
    return {
        "days": days,
        "shown": shown,
        "applied": applied,
        "apply_fail": types.get("apply_fail", 0),
        "undo": types.get("undo", 0),
        "overrides": types.get("feedback", 0),
        "adoption_pct": adoption,
        "top_mismatches": top_mismatches,
        "users": users,
        "reconciled": storage.reconciled_stats(db_path, days),
    }


def format_report(rep: Dict[str, Any]) -> str:
    """Человекочитаемый текст для Telegram/чата ведущих."""
    lines = [f"📊 Подсказки категорий за {rep['days']} дн."]
    if not rep["shown"]:
        lines.append("Пока нет данных — панель никто не открывал.")
        return "\n".join(lines)
    adoption = f"{rep['adoption_pct']}%" if rep["adoption_pct"] is not None else "—"
    lines.append(f"Показано: {rep['shown']}, принято: {rep['applied']} ({adoption})")
    lines.append(storage.format_reconciled_line(rep.get("reconciled") or {}))
    if rep["overrides"]:
        lines.append(f"Специалисты предложили другое: {rep['overrides']}")
    if rep["top_mismatches"]:
        lines.append("Топ расхождений (ИИ → специалист):")
        for m in rep["top_mismatches"]:
            lines.append(f"• {m['suggested']} → {m['chosen']} ({m['count']})")
    by_user = [u for u in rep["users"] if u["login"] != "неизвестно" or u["shown"]]
    if by_user:
        lines.append("По специалистам:")
        for u in by_user[:10]:
            pct = f"{u['pct']}%" if u["pct"] is not None else "—"
            lines.append(f"• {u['login']}: показано {u['shown']}, принято {u['applied']} ({pct})")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Отчёт применимости подсказок")
    parser.add_argument("--db", required=True, help="путь к SQLite ядра")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    print(format_report(weekly_report(args.db, args.days)))


if __name__ == "__main__":
    main()
