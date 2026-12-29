"""Переигровка триажа «было/стало» на прошедших заявках (GLPI только GET, прод-БД только чтение, алертов нет).

Берёт заявки, которые прод уже оценил промптом с хэшем --old-hash, заново оценивает их новым промптом
(+ детектор всплесков и страж P1, как при TRIAGE_BURSTS=1 TRIAGE_P1_GUARD=1) в условиях «свежей заявки»:
без переписки специалистов, всплеск — только по заявкам, открытым ДО неё.

  docker run --rm -i --env-file .env-prod -v "$PWD":/w -w /w --entrypoint python deploy-assist-prod \
      scripts/triage_replay.py --old-hash 98dfcd38302b --since "2026-12-07 12:00" \
      --prompt data/rules/triage_prompt_v2.txt --out /w/eval/triage_replay.md
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assist import settings  # noqa: E402
from assist.features.triage.bursts import BurstDetector, item_from_search, search_group_history  # noqa: E402
from assist.features.triage.prompt import (  # noqa: E402
    TriageTicket, build_messages, p1_has_evidence, parse_glpi_date, parse_holidays, parse_triage,
)
from assist.glpi_client import GLPIClient  # noqa: E402
from assist.llm_client import LLMClient  # noqa: E402
from assist.text import clean_html_text  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-hash", required=True)
    ap.add_argument("--since", required=True, help="местное время created_at записи триажа, напр. 2026-12-07 12:00")
    ap.add_argument("--prompt", default="data/rules/triage_prompt_v2.txt")
    ap.add_argument("--db", default="data/prod/prod_assist.sqlite3")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM triage WHERE prompt_hash=? AND ticket_date>=? ORDER BY ticket_date",
        (args.old_hash, args.since)).fetchall()
    old = {}
    for r in rows:                       # первая оценка заявки — та, что была в момент появления
        old.setdefault(r["ticket_id"], dict(r))
    ids = list(old)
    print(f"заявок со старой оценкой: {len(ids)}", file=sys.stderr)

    client = GLPIClient(persistent=False, session_token_file=os.path.join(tempfile.gettempdir(), "replay.tok"))
    client.init_session()
    start = min(parse_glpi_date(o["ticket_date"]) for o in old.values())
    hist_since = (start - timedelta(days=settings.TRIAGE_BURST_HISTORY_DAYS + 1)).strftime("%Y-%m-%d 00:00:00")
    hist = search_group_history(client, hist_since, settings.TRIAGE_GROUP_ID)
    items = [i for i in (item_from_search(r) for r in hist) if i]
    print(f"история для фона: {len(items)}", file=sys.stderr)

    det_by_day = {}

    def detector(day):
        if day not in det_by_day:
            d = BurstDetector(window_min=settings.TRIAGE_BURST_WINDOW_MIN, min_stores=settings.TRIAGE_BURST_MIN_STORES,
                              p_max=settings.TRIAGE_BURST_P, history_days=settings.TRIAGE_BURST_HISTORY_DAYS)
            d.add(items)
            d.rebuild_baseline(datetime.combine(day, datetime.min.time()))
            d.add(items)             # rebuild выкидывает старое; сегодняшние заявки нужны для окна
            det_by_day[day] = d
        return det_by_day[day]

    def fetch(tid):
        r = client.request_with_retry("GET", f"{client.base_url}/apirest.php/Ticket/{tid}",
                                      headers=client._get_headers(), timeout=60)
        return r.json() if r.status_code == 200 else {}

    prompt = Path(args.prompt).read_text(encoding="utf-8")
    llm = LLMClient(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL, model=settings.LLM_MODEL,
                    temperature=0.0, timeout=90, max_retries=2, json_mode=True,
                    max_tokens=settings.LLM_MAX_TOKENS or None, disable_thinking=not settings.TRIAGE_THINKING)
    holidays = parse_holidays(settings.TRIAGE_HOLIDAYS)

    def one(tid):
        o = old[tid]
        g = fetch(tid)
        opened = parse_glpi_date(g.get("date") or o["ticket_date"])
        t = TriageTicket(tid, title=g.get("name") or o["title"] or "",
                         description=clean_html_text(g.get("content") or ""),
                         location=o["location"] or "", glpi_priority=o["glpi_priority"] or "", opened=opened,
                         burst_checked=True)
        t.burst = detector(opened.date()).check(tid, opened, t.location, t.title, t.description)
        try:
            raw = llm.complete(build_messages(prompt, t, holidays=holidays, now=opened))
        except Exception as e:  # noqa: BLE001
            return tid, None, t, str(e)[:100]
        res = parse_triage(raw, title=t.title)
        res["raw_priority"] = res["priority"]
        if res["priority"] == "P1" and not p1_has_evidence(t):
            res["priority"], res["needs_clarification"] = "P2", True
        return tid, res, t, ""

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(one, ids))

    # всплески, которые ушли бы одним сообщением (по всем заявкам группы, не только оценённым)
    end = max(parse_glpi_date(o["ticket_date"]) for o in old.values())
    burst_alerts, last = [], {}
    for it in sorted((i for i in items if start <= i.opened <= end), key=lambda i: i.opened):
        b = detector(it.opened.date()).check(it.ticket_id, it.opened, it.location, it.title)
        if b and (b["symptom"] not in last or it.opened - last[b["symptom"]] > timedelta(hours=3)):
            last[b["symptom"]] = it.opened
            burst_alerts.append((it.opened, b))

    old_p = Counter(old[t]["priority"] for t, r, _, _ in results if r)
    new_p = Counter(r["priority"] for t, r, _, _ in results if r)
    old_alert = [t for t, r, _, _ in results if r and old[t]["priority"] == "P1"]
    new_alert = [t for t, r, tt, _ in results if r and r["priority"] == "P1" and not tt.burst]
    errors = [t for t, r, _, e in results if not r]

    L = [f"# Триаж: переигровка «было/стало» ({args.since} … {end:%Y-%m-%d %H:%M})", "",
         f"Заявок: {len(results)}, ошибок LLM: {len(errors)}. Промпт: `{args.prompt}`, всплески+страж P1 включены.", "",
         "| | P1 | P2 | P3 | P4 |", "|---|---|---|---|---|",
         "| было | " + " | ".join(str(old_p.get(p, 0)) for p in ("P1", "P2", "P3", "P4")) + " |",
         "| стало | " + " | ".join(str(new_p.get(p, 0)) for p in ("P1", "P2", "P3", "P4")) + " |", "",
         f"**«Бросай всё» по заявкам:** было {len(old_alert)}, стало {len(new_alert)} "
         f"(+ {len(burst_alerts)} сообщений о массовом сбое вместо пачек P1).", "",
         "## Сообщения о массовом сбое", ""]
    for at, b in burst_alerts:
        L.append(f"- {at:%m-%d %H:%M} «{b['label']}»: {b['stores']} магазинов за час (обычно ≈ {b['expected']:.1f}) — "
                 + ", ".join(f"#{x['ticket_id']} {x['location']}" for x in b["tickets"][-6:]))
    L += ["", "## Все заявки, где было или стало P1", "",
          "| # | магазин | тема | было | стало | всплеск | почему (стало) |", "|---|---|---|---|---|---|---|"]
    for t, r, tt, _ in results:
        if not r or not ("P1" in (old[t]["priority"], r["priority"], r["raw_priority"])):
            continue
        guard = " (страж: модель P1)" if r["raw_priority"] == "P1" and r["priority"] != "P1" else ""
        L.append(f"| {t} | {tt.location} | {tt.title[:40]} | {old[t]['priority']} | {r['priority']}{guard} | "
                 f"{(tt.burst or {}).get('label', '')} | {(r['reasoning'] or '')[:160].replace('|', '/')} |")
    L += ["", "## Переходы приоритетов (было → стало)", ""]
    trans = Counter((old[t]["priority"], r["priority"]) for t, r, _, _ in results if r)
    for (a, b), n in sorted(trans.items()):
        L.append(f"- {a} → {b}: {n}")
    text = "\n".join(L) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
