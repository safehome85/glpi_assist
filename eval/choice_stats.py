"""Этап 4.4: статистика выборов специалистов (событие choice) по КОПИИ БД прода — офлайн.

  docker run --rm -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro -v $PWD/data-prod:/d:ro deploy-assist-prod \
    sh -c 'mkdir -p /tmp/db && cp /d/prod_assist.sqlite3* /tmp/db/ && python eval/choice_stats.py --db /tmp/db/prod_assist.sqlite3'
WAL: файл нужно копировать вместе с -wal/-shm. Прод не трогается.
"""
import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assist import storage  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--min-n", type=int, default=10)
    args = ap.parse_args()
    pairs = storage.choice_pair_stats(args.db, days=args.days, min_n=args.min_n)
    total = sum(r["n"] for r in pairs)
    print(f"выборов за {args.days} дн.: {total}, пар: {len(pairs)}")
    # куда кликали: индекс варианта 1/2/3/другое — по событиям
    import json
    from contextlib import closing
    from datetime import datetime, timedelta
    cutoff = (datetime.now() - timedelta(days=args.days)).isoformat(timespec="seconds")
    with closing(storage.connect(args.db)) as conn:
        rows = conn.execute("SELECT ticket_id, payload FROM events WHERE type='choice' AND created_at > ? ORDER BY id", (cutoff,)).fetchall()
    last = {}
    for r in rows:
        try:
            last[r["ticket_id"]] = json.loads(r["payload"] or "{}")
        except ValueError:
            pass
    idx = Counter(("другое" if int(p.get("chosen_index", -1)) < 0 else f"вариант {int(p['chosen_index']) + 1}") for p in last.values())
    print("распределение кликов:", dict(idx))
    print("\n| пара (A / B) | выбрали A | выбрали B | другое | n | пометка |\n|---|---|---|---|---|---|")
    for r in pairs:
        print(f"| {r['a']} / {r['b']} | {r['pick_a']} | {r['pick_b']} | {r['other']} | {r['n']} | {r['mark']} |")


if __name__ == "__main__":
    main()
