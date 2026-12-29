"""SQLite-хранилище: кэш предсказаний, события, миграции.

Ключ кэша предсказаний — (ticket_id, prompt_hash): смена промпта/правил меняет hash
и поллер пересчитывает сам, ручная чистка таблицы не нужна.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger("assist.storage")

_db_lock = threading.RLock()

_MIGRATIONS: List[tuple] = [
    (1, """
    CREATE TABLE IF NOT EXISTS predictions (
        ticket_id INTEGER NOT NULL,
        prompt_hash TEXT NOT NULL DEFAULT '',
        category TEXT, confidence REAL, alternatives TEXT, reason TEXT,
        needs_review INTEGER, model TEXT, created_at TEXT,
        PRIMARY KEY (ticket_id, prompt_hash)
    );
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER, type TEXT, payload TEXT, created_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_events_type_time ON events(type, created_at);
    CREATE INDEX IF NOT EXISTS idx_events_ticket ON events(ticket_id);
    """),
    (2, """
    ALTER TABLE predictions ADD COLUMN ticket_type TEXT NOT NULL DEFAULT '';
    ALTER TABLE predictions ADD COLUMN type_confidence REAL NOT NULL DEFAULT 0.0;
    """),
    # Этап 1 точности (2026-12): журнал всех подсказок, которые могли быть показаны специалисту,
    # включая неуверенные (needs_review) — их нет в predictions, и сверка раньше их не видела.
    (3, """
    CREATE TABLE IF NOT EXISTS served (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER NOT NULL,
        category TEXT, confidence REAL, alternatives TEXT,
        needs_review INTEGER, model TEXT, source TEXT, created_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_served_ticket ON served(ticket_id, id);
    """),
    # Триаж критичности 1-й линии: P1–P4 + маршрут. Ключ — (ticket_id, prompt_hash),
    # content_hash — чтобы переоценить заявку при правке темы/описания.
    (4, """
    CREATE TABLE IF NOT EXISTS triage (
        ticket_id INTEGER NOT NULL,
        prompt_hash TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL DEFAULT '',
        priority TEXT, route TEXT, reasoning TEXT, short_summary TEXT,
        needs_clarification INTEGER, parse_error INTEGER NOT NULL DEFAULT 0,
        time_window TEXT, glpi_priority TEXT, title TEXT, location TEXT,
        ticket_date TEXT, model TEXT, created_at TEXT, alerted_at TEXT,
        PRIMARY KEY (ticket_id, prompt_hash)
    );
    CREATE INDEX IF NOT EXISTS idx_triage_created ON triage(created_at);
    """),
]


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str) -> None:
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, applied_at TEXT)"
        )
        applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        for version, sql in _MIGRATIONS:
            if version in applied:
                continue
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?,?)",
                (version, datetime.now().isoformat(timespec="seconds")),
            )
            logger.info("миграция %s применена", version)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def log_event(db_path: str, ticket_id: int, ev_type: str, payload: Dict[str, Any]) -> None:
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO events (ticket_id, type, payload, created_at) VALUES (?,?,?,?)",
            (int(ticket_id), ev_type, json.dumps(payload, ensure_ascii=False), _now()),
        )


def events_for_ticket(db_path: str, ticket_id: int, ev_types: List[str]) -> List[Dict[str, Any]]:
    """Payload'ы событий заявки заданных типов (старые первыми); битые payload пропускаются."""
    q = ",".join("?" for _ in ev_types)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT type, payload, created_at FROM events WHERE ticket_id=? AND type IN ({q}) ORDER BY id",
            (int(ticket_id), *ev_types),
        ).fetchall()
    out = []
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(p, dict):
            out.append({"type": r["type"], "created_at": r["created_at"], **p})
    return out


def has_event(db_path: str, ticket_id: int, ev_type: str,
              payload_match: Optional[Dict[str, Any]] = None) -> bool:
    """Есть ли событие ev_type по заявке; payload_match — поля payload, которые должны совпасть."""
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE ticket_id = ? AND type = ?",
            (int(ticket_id), ev_type),
        ).fetchall()
    if not payload_match:
        return bool(rows)
    for r in rows:
        try:
            payload = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and all(payload.get(k) == v for k, v in payload_match.items()):
            return True
    return False


def _row_to_cached(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "ticket_id": int(row["ticket_id"]),
        "category": row["category"] or "",
        "confidence": row["confidence"],
        "alternatives": [a.strip() for a in (row["alternatives"] or "").split(";") if a.strip()],
        "reason": row["reason"] or "",
        "needs_review": bool(row["needs_review"]),
        "model": row["model"] or "",
        "created_at": row["created_at"] or "",
        "ticket_type": row["ticket_type"] or "",
        "type_confidence": float(row["type_confidence"] or 0.0),
    }


def cache_prediction(db_path: str, ticket_id: int, prompt_hash: str, result: Dict[str, Any]) -> None:
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO predictions "
            "(ticket_id, prompt_hash, category, confidence, alternatives, reason, needs_review, model, created_at, ticket_type, type_confidence) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(ticket_id), str(prompt_hash), result.get("category") or "",
                float(result.get("confidence") or 0.0),
                "; ".join(result.get("alternatives") or []),
                result.get("reason") or "",
                int(bool(result.get("needs_review"))),
                result.get("model") or "",
                _now(),
                str(result.get("ticket_type") or ""),
                float(result.get("type_confidence") or 0.0),
            ),
        )


def get_cached(db_path: str, ticket_id: int, prompt_hash: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Свежайший кэш заявки (при переданном prompt_hash — только актуальной версии промпта/правил)."""
    cols = "ticket_id, category, confidence, alternatives, reason, needs_review, model, created_at, ticket_type, type_confidence"
    with closing(connect(db_path)) as conn:
        if prompt_hash:
            row = conn.execute(
                f"SELECT {cols} FROM predictions WHERE ticket_id=? AND prompt_hash=? ORDER BY created_at DESC LIMIT 1",
                (int(ticket_id), str(prompt_hash)),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT {cols} FROM predictions WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                (int(ticket_id),),
            ).fetchone()
    return _row_to_cached(row) if row else None


def get_cached_bulk(db_path: str, ticket_ids: List[int], prompt_hash: Optional[str] = None) -> Dict[int, Dict[str, Any]]:
    """Пакетное чтение кэша предсказаний за одно соединение к SQLite (для очереди без категории)."""
    clean_ids = sorted({int(tid) for tid in ticket_ids if tid})
    if not clean_ids:
        return {}
    cols = "ticket_id, category, confidence, alternatives, reason, needs_review, model, created_at, ticket_type, type_confidence"
    placeholders = ",".join("?" for _ in clean_ids)
    with closing(connect(db_path)) as conn:
        if prompt_hash:
            rows = conn.execute(
                f"SELECT {cols} FROM predictions WHERE ticket_id IN ({placeholders}) AND prompt_hash=? "
                f"ORDER BY created_at ASC",
                (*clean_ids, str(prompt_hash)),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {cols} FROM predictions WHERE ticket_id IN ({placeholders}) "
                f"ORDER BY created_at ASC",
                (*clean_ids,),
            ).fetchall()
    out: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        item = _row_to_cached(row)
        out[item["ticket_id"]] = item
    return out


def has_fresh_prediction(db_path: str, ticket_id: int, prompt_hash: str, since_iso: str) -> bool:
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            "SELECT 1 FROM predictions WHERE ticket_id=? AND prompt_hash=? AND created_at > ?",
            (int(ticket_id), str(prompt_hash), since_iso),
        ).fetchone()
    return row is not None


def fresh_known_ids(db_path: str, prompt_hash: str, hours: int, only_confident: bool = False) -> set:
    """Заявки со свежим предсказанием. only_confident — не считать «известными» неуверенные (needs_review),
    чтобы поллер продолжал их перепроверять (этап 4: неуверенные теперь тоже лежат в кэше)."""
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    extra = " AND needs_review = 0" if only_confident else ""
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT DISTINCT ticket_id FROM predictions WHERE prompt_hash=? AND created_at > ?" + extra,
            (str(prompt_hash), cutoff),
        ).fetchall()
    return {int(r["ticket_id"]) for r in rows}


def recent_event_ticket_ids(db_path: str, ev_types: List[str], days: int, limit: int = 200) -> List[int]:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    q = ",".join("?" for _ in ev_types)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT ticket_id FROM events WHERE type IN ({q}) AND created_at > ? "
            f"ORDER BY id DESC LIMIT ?",
            (*ev_types, cutoff, int(limit)),
        ).fetchall()
    return [int(r["ticket_id"]) for r in rows]


def event_type_counts(db_path: str, days: int) -> Dict[str, int]:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT type, COUNT(*) AS c FROM events WHERE created_at > ? GROUP BY type",
            (cutoff,),
        ).fetchall()
    return {r["type"]: int(r["c"]) for r in rows}


def reconciled_stats(db_path: str, days: int = 7) -> Dict[str, int]:
    """Совпадение выбора специалиста с подсказкой по сверке reconcile (по одному событию на заявку)."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT ticket_id, payload FROM events WHERE type = 'reconciled' AND created_at > ? ORDER BY id",
            (cutoff,),
        ).fetchall()
    latest: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(p, dict):
            latest[int(r["ticket_id"])] = p
    choice = [p for p in latest.values() if p.get("choice_mode") is True]
    # «Авто» — уверенные подсказки вне режима выбора; «выбор» — режим выбора (этап 4); «ручное» — остальные неуверенные
    auto = [p for p in latest.values() if p.get("auto") is True and p.get("choice_mode") is not True]
    manual = [p for p in latest.values() if p.get("auto") is False and p.get("choice_mode") is not True]
    return {
        "n": len(latest),
        "top1": sum(1 for p in latest.values() if p.get("top1")),
        "top3": sum(1 for p in latest.values() if p.get("top3")),
        # с этапа 1 (2026-12) payload несёт auto: подсказка была уверенной («Авто»)
        "n_auto": len(auto),
        "top1_auto": sum(1 for p in auto if p.get("top1")),
        "n_manual": len(manual),
        "top1_manual": sum(1 for p in manual if p.get("top1")),
        # этап 4: режим выбора. top3_choice — верная категория была среди показанных вариантов
        "n_choice": len(choice),
        "top1_choice": sum(1 for p in choice if p.get("top1")),
        "top3_choice": sum(1 for p in choice if p.get("in_options", p.get("top3"))),
        # главная метрика этапа 4: «уверенно неверно» — Авто-подсказка, которая оказалась ошибкой (доля от ВСЕХ заявок)
        "auto_wrong": sum(1 for p in auto if not p.get("top1")),
    }


def format_reconciled_line(stats: Dict[str, int]) -> str:
    n = stats.get("n", 0)
    if not n:
        return "Совпадение с подсказкой: нет данных"
    line = (f"Совпадение с вариантом №1: {round(100 * stats['top1'] / n)}% · "
            f"с одним из трёх: {round(100 * stats['top3'] / n)}% ({n} заявок)")
    na, nm, nc = stats.get("n_auto", 0), stats.get("n_manual", 0), stats.get("n_choice", 0)
    if na:
        line += f" · точность «Авто»: {round(100 * stats['top1_auto'] / na)}% ({na})"
    if nc:
        line += (f" · выбор: верный среди вариантов {round(100 * stats['top3_choice'] / nc)}%, "
                 f"вариант №1 {round(100 * stats['top1_choice'] / nc)}% ({nc})")
    if nm:
        line += f" · неуверенные: {round(100 * stats['top1_manual'] / nm)}% ({nm})"
    if na or nc:  # главная метрика этапа 4 (цель ≤10%)
        line += f" · уверенно неверно: {round(100 * stats.get('auto_wrong', 0) / n, 1)}% всех (цель ≤10%)"
    return line


def top_mismatch_pairs(db_path: str, days: int = 7, limit: int = 10) -> List[Dict[str, Any]]:
    """Топ частых расхождений (predicted -> chosen) для точечной доработки правил."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE type IN ('mismatch', 'feedback') AND created_at > ?",
            (cutoff,),
        ).fetchall()
    counts: Dict[tuple, int] = {}
    for row in rows:
        try:
            p = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        pred = str(p.get("predicted") or p.get("suggested") or "").strip()
        chosen = str(p.get("chosen") or "").strip()
        if pred and chosen and pred.casefold() != chosen.casefold():
            key = (pred, chosen)
            counts[key] = counts.get(key, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [{"predicted": k[0], "chosen": k[1], "count": v} for k, v in ranked]


def choice_pair_stats(db_path: str, days: int = 7, min_n: int = 10) -> List[Dict[str, Any]]:
    """Статистика выборов специалистов (этап 4): по неупорядоченной паре двух первых вариантов режима выбора —
    сколько раз выбрали A, B, и сколько «другое» (третий вариант или «другое»). По заявке — последний выбор.

    Пометки (n ≥ min_n): ≥80% в одну сторону → «кандидат в правило»; обе стороны в 40–60% → «вопрос бизнесу».
    """
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT ticket_id, payload FROM events WHERE type = 'choice' AND created_at > ? ORDER BY id", (cutoff,),
        ).fetchall()
    latest: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(p, dict) and isinstance(p.get("options"), list) and len(p["options"]) >= 2:
            latest[int(r["ticket_id"])] = p
    pairs: Dict[tuple, Dict[str, Any]] = {}
    for p in latest.values():
        a, b = str(p["options"][0]), str(p["options"][1])
        key = tuple(sorted((a, b)))
        rec = pairs.setdefault(key, {"a": key[0], "b": key[1], "pick_a": 0, "pick_b": 0, "other": 0, "n": 0})
        chosen = str(p.get("chosen") or "")
        idx = int(p.get("chosen_index", -1))
        rec["n"] += 1
        if idx >= 0 and chosen == key[0]:
            rec["pick_a"] += 1
        elif idx >= 0 and chosen == key[1]:
            rec["pick_b"] += 1
        else:
            rec["other"] += 1
    out = []
    for rec in pairs.values():
        n = rec["n"]
        sa, sb = rec["pick_a"] / n, rec["pick_b"] / n
        rec["mark"] = ""
        if n >= min_n:
            if max(sa, sb) >= 0.8:
                rec["mark"] = "кандидат в правило"
            elif 0.4 <= sa <= 0.6 and 0.4 <= sb <= 0.6:
                rec["mark"] = "вопрос бизнесу"
        out.append(rec)
    return sorted(out, key=lambda r: -r["n"])


def log_served(db_path: str, ticket_id: int, result: Dict[str, Any], source: str) -> None:
    """Запоминает подсказку, отданную специалисту (source: poller | interactive)."""
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO served (ticket_id, category, confidence, alternatives, needs_review, model, source, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                int(ticket_id), result.get("category") or "", float(result.get("confidence") or 0.0),
                "; ".join(result.get("alternatives") or []), int(bool(result.get("needs_review"))),
                result.get("model") or "", source, _now(),
            ),
        )


def latest_served(db_path: str, ticket_id: int) -> Optional[Dict[str, Any]]:
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            "SELECT category, confidence, alternatives, needs_review, model, source, created_at FROM served "
            "WHERE ticket_id = ? AND category != '' ORDER BY id DESC LIMIT 1",
            (int(ticket_id),),
        ).fetchone()
    if not row:
        return None
    return {
        "category": row["category"] or "",
        "confidence": float(row["confidence"] or 0.0),
        "alternatives": [a.strip() for a in str(row["alternatives"] or "").split(";") if a.strip()],
        "needs_review": bool(row["needs_review"]),
        "model": row["model"] or "",
        "source": row["source"] or "",
        "created_at": row["created_at"] or "",
    }


def unreconciled_event_ticket_ids(db_path: str, ev_types: List[str], days: int, limit: int) -> List[int]:
    """Заявки с событиями ev_types за days дней, ещё без 'reconciled' — старые первыми, чтобы не голодали."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    q = ",".join("?" for _ in ev_types)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT ticket_id, MIN(id) AS first_id FROM events WHERE type IN ({q}) AND created_at > ? "
            f"AND ticket_id NOT IN (SELECT ticket_id FROM events WHERE type = 'reconciled') "
            f"GROUP BY ticket_id ORDER BY first_id ASC LIMIT ?",
            (*ev_types, cutoff, int(limit)),
        ).fetchall()
    return [int(r["ticket_id"]) for r in rows]


def count_predictions(db_path: str) -> int:
    with closing(connect(db_path)) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0])


def cleanup_old_predictions(db_path: str, days: int) -> int:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with _db_lock, closing(connect(db_path)) as conn, conn:
        cur = conn.execute("DELETE FROM predictions WHERE created_at < ?", (cutoff,))
        return cur.rowcount or 0


def cleanup_old_events(db_path: str, days: int) -> int:
    """events льётся постоянно (поллинг/feedback/mismatch/произвольные POST) и,
    в отличие от predictions, раньше не чистился вообще — рос неограниченно."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with _db_lock, closing(connect(db_path)) as conn, conn:
        cur = conn.execute("DELETE FROM events WHERE created_at < ?", (cutoff,))
        return cur.rowcount or 0


def dislike_summary(db_path: str, days: int = 7, limit: int = 5) -> Dict[str, Any]:
    """Агрегирует 👎 (cat_dislike, solve_dislike) и solve_draft_used за `days` дней."""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT ticket_id, type, payload FROM events "
            "WHERE type IN ('cat_dislike', 'solve_dislike', 'solve_draft_used') AND created_at >= ?",
            (cutoff,),
        ).fetchall()
    cat_d = solve_d = draft_used = 0
    reasons: Dict[str, int] = {}
    kb_bad: Dict[int, int] = {}
    for row in rows:
        t = str(row["type"] or "")
        if t == "solve_draft_used":
            draft_used += 1
            continue
        if t == "cat_dislike":
            cat_d += 1
        elif t == "solve_dislike":
            solve_d += 1
        try:
            p = json.loads(row["payload"] or "{}")
        except ValueError:
            p = {}
        rtag = str(p.get("reason_tag") or "").strip()
        if rtag:
            reasons[rtag] = reasons.get(rtag, 0) + 1
        kb_id = p.get("kb_id")
        if t == "solve_dislike" and kb_id:
            try:
                kid = int(kb_id)
                kb_bad[kid] = kb_bad.get(kid, 0) + 1
            except (TypeError, ValueError):
                pass
    top_reasons = sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    bad_kb = sorted(kb_bad.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return {
        "cat_dislikes": cat_d,
        "solve_dislikes": solve_d,
        "solve_draft_used": draft_used,
        "top_reasons": [{"reason": k, "count": v} for k, v in top_reasons],
        "bad_kb_articles": [{"kb_id": k, "count": v} for k, v in bad_kb],
    }


# --- Триаж критичности (features/triage) ---
_TRIAGE_COLS = (
    "ticket_id", "prompt_hash", "content_hash", "priority", "route", "reasoning", "short_summary",
    "needs_clarification", "parse_error", "time_window", "glpi_priority", "title", "location",
    "ticket_date", "model", "created_at", "alerted_at",
)


def _triage_row(row: sqlite3.Row) -> Dict[str, Any]:
    d = {k: row[k] for k in row.keys()}
    d["needs_clarification"] = bool(d.get("needs_clarification"))
    d["parse_error"] = bool(d.get("parse_error"))
    return d


def save_triage(db_path: str, rec: Dict[str, Any]) -> None:
    """Upsert оценки по (ticket_id, prompt_hash); alerted_at сохраняется, если уже был алерт."""
    data = {k: rec.get(k) for k in _TRIAGE_COLS}
    data["ticket_id"] = int(data["ticket_id"])
    data["prompt_hash"] = str(data.get("prompt_hash") or "")
    data["content_hash"] = str(data.get("content_hash") or "")
    data["needs_clarification"] = 1 if data.get("needs_clarification") else 0
    data["parse_error"] = 1 if data.get("parse_error") else 0
    data["created_at"] = data.get("created_at") or _now()
    cols = ",".join(_TRIAGE_COLS)
    marks = ",".join("?" for _ in _TRIAGE_COLS)
    updates = ",".join(f"{c}=excluded.{c}" for c in _TRIAGE_COLS if c not in ("ticket_id", "prompt_hash", "alerted_at"))
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute(
            f"INSERT INTO triage ({cols}) VALUES ({marks}) "
            f"ON CONFLICT(ticket_id, prompt_hash) DO UPDATE SET {updates}",
            tuple(data[c] for c in _TRIAGE_COLS),
        )


def triage_known(db_path: str, prompt_hash: str, ticket_ids: List[int]) -> Dict[int, str]:
    """{ticket_id: content_hash} уже оценённых текущим промптом заявок."""
    ids = [int(t) for t in ticket_ids]
    if not ids:
        return {}
    out: Dict[int, str] = {}
    with closing(connect(db_path)) as conn:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT ticket_id, content_hash FROM triage WHERE prompt_hash=? AND ticket_id IN ({q})",
                (str(prompt_hash), *chunk),
            ):
                out[int(r["ticket_id"])] = str(r["content_hash"] or "")
    return out


def latest_triage(db_path: str, ticket_id: int) -> Optional[Dict[str, Any]]:
    """Последняя оценка заявки (любой версии промпта)."""
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM triage WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1", (int(ticket_id),)
        ).fetchone()
    return _triage_row(row) if row else None


def triage_for_ids(db_path: str, ticket_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    ids = [int(t) for t in ticket_ids][:500]
    if not ids:
        return {}
    q = ",".join("?" for _ in ids)
    out: Dict[int, Dict[str, Any]] = {}
    with closing(connect(db_path)) as conn:
        for r in conn.execute(f"SELECT * FROM triage WHERE ticket_id IN ({q}) ORDER BY created_at ASC", ids):
            out[int(r["ticket_id"])] = _triage_row(r)   # поздние перезаписывают ранние
    return out


def triage_was_alerted(db_path: str, ticket_id: int) -> bool:
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            "SELECT 1 FROM triage WHERE ticket_id=? AND alerted_at IS NOT NULL LIMIT 1", (int(ticket_id),)
        ).fetchone()
    return row is not None


def mark_triage_alerted(db_path: str, ticket_id: int, prompt_hash: str) -> None:
    with _db_lock, closing(connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE triage SET alerted_at=? WHERE ticket_id=? AND prompt_hash=?",
            (_now(), int(ticket_id), str(prompt_hash)),
        )


def triage_pending_alerts(db_path: str, prompt_hash: str, hours: int = 24) -> List[Dict[str, Any]]:
    """P1 текущего промпта без алерта, оценённые за последние `hours` часов."""
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM triage WHERE prompt_hash=? AND priority='P1' AND alerted_at IS NULL "
            "AND created_at > ? ORDER BY created_at ASC",
            (str(prompt_hash), cutoff),
        ).fetchall()
    return [_triage_row(r) for r in rows]
