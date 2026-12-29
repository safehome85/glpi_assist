"""Серебряный eval-набор (этап 1 плана точности, 2026-12).

Людей для ручной («золотой») разметки нет, поэтому берём заявки, у которых финальная
категория, скорее всего, верна:
  * ассистент показывал по заявке подсказку (events shown/predicted) — набор из реального
    потока, независимо от того, угадала подсказка или нет (иначе оценка смещена);
  * по истории GLPI (GET Ticket/{id}/Log): категорию поставили ОДИН раз и не меняли,
    заявку не возобновляли после этого, назначений специалистов ≤2, решена/закрыта >24 ч назад;
  * метка не противоречит подавляющему большинству (≥80%) почти-дубликатов (группа ≥3) —
    такие откладываются в «спорные», а не выбрасываются молча;
  * пропорции категорий как в жизни, но одна категория ≤10% набора.

Две фазы (данные прода — только чтение; GLPI — только GET):
  select  — офлайн: пул прода + sqlite событий → кандидаты (с запасом);
  verify  — история заявок из GLPI (1 запрос/с, с докачкой), итог: silver_v1.json.

Запуск (из корня проекта; вывод в eval/silver/, каталог в .gitignore):
  mkdir -p eval/silver && chmod 777 eval/silver
  docker run --rm -i --network none -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval \
    -v $PWD/data-prod:/d:ro deploy-assist-prod \
    sh -c 'cp /d/prod_assist.sqlite3* /tmp/ && python eval/build_silver.py select'
  docker run --rm -i --env-file .env-prod -e ASSIST_DATA_DIR=/tmp -v $PWD/src:/app/src:ro \
    -v $PWD/eval:/app/eval deploy-assist-prod python eval/build_silver.py verify
"""
import argparse
import json
import random
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

OUT_DIR = Path(__file__).resolve().parent / "silver"
POOL = "/d/eval/category_pool_30d.parquet"
TAXONOMY = "/d/taxonomy_prod.json"
DB = "/tmp/prod_assist.sqlite3"

_ID_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")


from assist.features.categories.fewshot import norm_key  # noqa: E402,F401  (общая нормализация с пулом)


def strip_id(v: str) -> str:
    return _ID_SUFFIX.sub("", str(v or "")).strip()


# ------------------------------------------------------------------ select
def cmd_select(args):
    from assist.features.categories.fewshot import load_pool
    from assist.features.categories.taxonomy import load_taxonomy, parent_categories

    taxonomy = load_taxonomy(TAXONOMY)
    leaves = set(taxonomy) - parent_categories(taxonomy)
    pool = load_pool(POOL)
    conn = sqlite3.connect(DB)
    shown = {int(r[0]) for r in conn.execute(
        "SELECT DISTINCT ticket_id FROM events WHERE type IN ('shown','predicted','applied')")}
    applied = {int(r[0]) for r in conn.execute("SELECT DISTINCT ticket_id FROM events WHERE type='applied'")}

    groups = defaultdict(list)
    for r in pool:
        groups[norm_key(r)].append(r)
    disputed_ids = set()
    for recs in groups.values():
        if len(recs) < 3:
            continue
        cnt = Counter(r["category"] for r in recs)
        maj, n_maj = cnt.most_common(1)[0]
        if n_maj / len(recs) >= 0.8:
            disputed_ids.update(int(r["id"]) for r in recs if r["category"] != maj)

    cands, disputed, skipped = [], [], Counter()
    for r in pool:
        tid = int(r["id"])
        if tid not in shown:
            skipped["not_shown"] += 1
            continue
        if r["category"] not in leaves:
            skipped["not_leaf_or_unknown"] += 1
            continue
        rec = dict(r, id=tid, applied=tid in applied)
        (disputed if tid in disputed_ids else cands).append(rec)

    rnd = random.Random(args.seed)
    rnd.shuffle(cands)
    cap = max(1, int(args.oversample * args.cap))
    per_cat, picked = Counter(), []
    for r in cands:
        if per_cat[r["category"]] >= cap:
            continue
        per_cat[r["category"]] += 1
        picked.append(r)
        if len(picked) >= args.oversample:
            break
    OUT_DIR.mkdir(exist_ok=True)
    json.dump({"created": datetime.now().isoformat(timespec="seconds"), "seed": args.seed,
               "candidates": picked, "disputed": disputed},
              open(OUT_DIR / "candidates.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    print(f"пул {len(pool)}; показанных и листовых {len(cands)}; спорных {len(disputed)}; "
          f"пропущено {dict(skipped)}; кандидатов {len(picked)} (потолок {cap} на категорию), "
          f"категорий {len(per_cat)}, с applied {sum(r['applied'] for r in picked)}")


# ------------------------------------------------------------------ verify
def analyse_log(entries, now_local):
    """→ (ok, reason, info) по истории заявки."""
    entries = sorted(entries, key=lambda e: int(e.get("id") or 0))
    cat = [e for e in entries if int(e.get("id_search_option") or 0) == 7]
    sets = [e for e in cat if strip_id(e.get("new_value"))]
    status = [e for e in entries if int(e.get("id_search_option") or 0) == 12]
    assigns = [e for e in entries if int(e.get("id_search_option") or 0) == 5 and int(e.get("linked_action") or 0) == 15]
    info = {"cat_changes": len(cat), "assigns": len(assigns)}
    if not cat:
        return False, "no_category_history", info
    if len(cat) > 1:
        return False, "category_changed", info
    final = strip_id(cat[-1].get("new_value"))
    info["final"] = final
    info["setter"] = strip_id(cat[-1].get("user_name"))
    if not sets:
        return False, "category_cleared", info
    set_id = int(cat[-1].get("id") or 0)
    for e in status:
        if int(e.get("id") or 0) > set_id and str(e.get("old_value")) in ("5", "6") and str(e.get("new_value")) in ("1", "2", "3", "4"):
            return False, "reopened", info
    if len(assigns) > 2:
        return False, "many_assignments", info
    if not status or str(status[-1].get("new_value")) not in ("5", "6"):
        return False, "not_solved", info
    try:
        solved_at = datetime.strptime(str(status[-1].get("date_mod")), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False, "bad_date", info
    if now_local - solved_at < timedelta(hours=24):
        return False, "solved_lt_24h", info
    return True, "ok", info


def cmd_verify(args):
    from assist.glpi_client import GLPIClient

    data = json.load(open(OUT_DIR / "candidates.json", encoding="utf-8"))
    cands = data["candidates"]
    cache_path = OUT_DIR / "logs_cache.jsonl"
    cache = {}
    if cache_path.exists():
        for line in open(cache_path, encoding="utf-8"):
            d = json.loads(line)
            cache[int(d["id"])] = d["log"]
    todo = [r for r in cands if int(r["id"]) not in cache]
    print(f"кандидатов {len(cands)}, в кэше {len(cache)}, запросить {len(todo)}", flush=True)
    if todo:
        client = GLPIClient(persistent=False)
        client.init_session()
        try:
            with open(cache_path, "a", encoding="utf-8") as fc:
                for i, r in enumerate(todo, 1):
                    t0 = time.monotonic()
                    try:
                        res = client.request_with_retry(
                            "GET", f"{client.base_url}/apirest.php/Ticket/{int(r['id'])}/Log",
                            headers=client._get_headers(), params={"range": "0-499"}, timeout=30)
                        log = res.json() if res.status_code in (200, 206) else []
                    except Exception as e:  # заявка пропускается, прогон продолжается
                        print(f"#{r['id']}: {e}", flush=True)
                        log = None
                    if log is not None:
                        slim = [{k: e.get(k) for k in ("id", "id_search_option", "old_value", "new_value",
                                                       "date_mod", "user_name", "linked_action")}
                                for e in (log if isinstance(log, list) else [])
                                if int(e.get("id_search_option") or 0) in (5, 7, 12)]
                        cache[int(r["id"])] = slim
                        fc.write(json.dumps({"id": int(r["id"]), "log": slim}, ensure_ascii=False) + "\n")
                        fc.flush()
                    if i % 50 == 0:
                        print(f"  {i}/{len(todo)}", flush=True)
                    time.sleep(max(0.0, args.interval - (time.monotonic() - t0)))
        finally:
            client.kill_session()

    now_local = datetime.utcnow() + timedelta(hours=args.tz)
    keep, rejected, reasons = [], [], Counter()
    for r in cands:
        log = cache.get(int(r["id"]))
        if log is None:
            reasons["no_log"] += 1
            continue
        ok, why, info = analyse_log(log, now_local)
        if ok and info.get("final") != r["category"]:
            ok, why = False, "label_drift"
        reasons[why] += 1
        (keep if ok else rejected).append(dict(r, **info, reason=why))
    cap = max(1, int(args.size * args.cap))
    per_cat, silver = Counter(), []
    for r in keep:  # порядок кандидатов уже случайный (seed)
        if per_cat[r["category"]] >= cap:
            continue
        per_cat[r["category"]] += 1
        silver.append(r)
        if len(silver) >= args.size:
            break
    out = {"version": "silver_v1", "created": datetime.now().isoformat(timespec="seconds"),
           "size": len(silver), "categories": len(per_cat), "reasons": dict(reasons),
           "records": silver, "disputed": data.get("disputed", []), "rejected": rejected}
    json.dump(out, open(OUT_DIR / "silver_v1.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    print(f"серебряный набор: {len(silver)} заявок, {len(per_cat)} категорий, "
          f"с applied {sum(r['applied'] for r in silver)}; причины: {dict(reasons)}")
    print("топ категорий:", per_cat.most_common(8))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["select", "verify"])
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--oversample", type=int, default=750)
    ap.add_argument("--size", type=int, default=500)
    ap.add_argument("--cap", type=float, default=0.10, help="доля набора на одну категорию")
    ap.add_argument("--interval", type=float, default=1.0, help="секунд между запросами к GLPI")
    ap.add_argument("--tz", type=int, default=5, help="смещение времени GLPI от UTC, ч")
    args = ap.parse_args()
    cmd_select(args) if args.phase == "select" else cmd_verify(args)


if __name__ == "__main__":
    main()
