"""Пробный прогон триажа на реальных заявках (GLPI только GET, БД временная, алертов нет).

Запуск (прод-контур, из корня репо):
  docker run --rm --env-file .env-prod -v "$PWD":/w -w /w --entrypoint python \
      deploy-assist-prod scripts/triage_dry_run.py --limit 30 --hours 72 --out /w/eval/triage_dry_run.md
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assist import settings, storage  # noqa: E402
from assist.features.triage.candidates import search_triage_tickets  # noqa: E402
from assist.features.triage.prompt import find_neighbors, local_now, ticket_from_search  # noqa: E402
from assist.features.triage.service import ROUTE_LABELS, TriageService  # noqa: E402
from assist.glpi_client import GLPIClient  # noqa: E402
from assist.llm_client import LLMClient  # noqa: E402
from assist.paths import TRIAGE_PROMPT_FILE  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--hours", type=int, default=72)
    ap.add_argument("--out", default="")
    ap.add_argument("--all-statuses", action="store_true", help="не только открытые (для истории)")
    args = ap.parse_args()

    settings.TRIAGE_ALERTS = False
    client = GLPIClient(persistent=False, session_token_file=os.path.join(tempfile.gettempdir(), "triage_dry.tok"))
    client.init_session()
    llm = LLMClient(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL, model=settings.LLM_MODEL,
                    temperature=0.0, timeout=90, max_retries=2, json_mode=True,
                    disable_thinking=not settings.TRIAGE_THINKING)
    db = os.path.join(tempfile.mkdtemp(), "triage_dry.sqlite3")
    storage.init_db(db)
    svc = TriageService(client, llm, db, TRIAGE_PROMPT_FILE.read_text(encoding="utf-8"),
                        model_label=settings.LLM_MODEL, send_message=lambda text: False)

    now = local_now(settings.TRIAGE_UTC_OFFSET)
    since = (now - timedelta(hours=args.hours)).strftime("%Y-%m-%d %H:%M:00")
    recs = search_triage_tickets(client, since, settings.TRIAGE_GROUP_ID)
    tickets = [ticket_from_search(r) for r in recs]
    todo = tickets[: args.limit]
    fups = svc._fetch_followups(client, [t.ticket_id for t in todo])
    for t in todo:
        t.followups = fups.get(t.ticket_id, "")
        t.neighbors = find_neighbors(t, tickets, settings.TRIAGE_MASS_WINDOW_MIN)
    print(f"найдено {len(tickets)} открытых заявок группы {settings.TRIAGE_GROUP_ID} за {args.hours} ч, оцениваю {len(todo)}",
          file=sys.stderr)

    rows = []
    for i, t in enumerate(todo, 1):
        r = svc.triage_one(t, now=now) or {}
        rows.append((t, r))
        print(f"  {i}/{len(todo)} #{t.ticket_id} → {r.get('priority', 'ERR')} {r.get('route', '')}", file=sys.stderr)

    cnt = Counter(r.get("priority", "ERR") for _, r in rows)
    lines = [f"# Пробный прогон триажа ({now:%Y-%m-%d %H:%M}, модель {settings.LLM_MODEL})", "",
             "Распределение: " + ", ".join(f"{k}: {cnt[k]}" for k in sorted(cnt)), "",
             "| # | Создана | Локация | Тема | Оценка | Маршрут | ❓ | Почему |", "|---|---|---|---|---|---|---|---|"]
    for t, r in sorted(rows, key=lambda x: (x[1].get("priority", "P9"), -x[0].ticket_id)):
        cell = lambda s: str(s or "").replace("|", "/").replace("\n", " ")  # noqa: E731
        lines.append(
            f"| {t.ticket_id} | {t.opened:%d.%m %H:%M} | {cell(t.location)[:30]} | {cell(t.title)[:70]} | "
            f"**{r.get('priority', 'ERR')}** | {ROUTE_LABELS.get(r.get('route'), '')} | "
            f"{'❓' if r.get('needs_clarification') else ''} | {cell(r.get('reasoning'))} |"
            if t.opened else f"| {t.ticket_id} | ? | | {cell(t.title)} | {r.get('priority')} | | | |")
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"таблица: {args.out}", file=sys.stderr)
    else:
        print(text)


if __name__ == "__main__":
    main()
