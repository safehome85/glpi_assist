"""Майнинг правил для спорных пар категорий (этап 2.4) — офлайн, прод только на чтение.

Источники: события `mismatch` прода (sqlite — копией, WAL!) + частые ошибки прогона baseline-think.
Для каждой пары (A, B): сколько раз специалисты выбирали A вместо подсказанной B и наоборот, отличающие
слова/биграммы (сглаженный log-odds, z-оценка), типичные заголовки, противоречия в пуле, черновик правила.
Результат: docs/rules_draft_stage2.md — на одобрение владельцу. Файл правил НЕ изменяется.

  docker run --rm --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro \
    -v $PWD/data-prod:/app/data:ro -v $PWD/docs:/app/docs deploy-assist-prod \
    sh -c 'cp /app/data/prod_assist.sqlite3* /tmp/ && python eval/mine_pair_rules.py --db /tmp/prod_assist.sqlite3'
"""
import argparse
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assist.features.categories.retrieval import STOPWORDS, _normalize_token, tokenize  # noqa: E402

ALPHA = 0.5
Z_STRONG = 3.0
MIN_DF = 5
_PAREN = re.compile(r"\s*\([^)]*\)\s*$")


def cat_key(c: str) -> str:
    """Имя категории без хвоста-«(id)»/«(алиас)» для сопоставления событий с пулом."""
    return _PAREN.sub("", str(c or "")).strip()


def doc_terms(rec) -> set:
    """Униграммы и биграммы значимых токенов заголовка и первых 300 символов описания (по документу, без повторов)."""
    text = f"{rec.get('title') or ''} {str(rec.get('description') or '')[:300]}"
    toks = [_normalize_token(t) for t in tokenize(text) if len(t) > 1 and t not in STOPWORDS and not t.isdigit()]
    return set(toks) | {f"{a} {b}" for a, b in zip(toks, toks[1:])}


def log_odds(docs_a, docs_b):
    """[(term, z, df_a, df_b)] по сглаженному log-odds A против B (z>0 — признак A, z<0 — признак B)."""
    na, nb = len(docs_a), len(docs_b)
    fa, fb = Counter(), Counter()
    for d in docs_a:
        fa.update(d)
    for d in docs_b:
        fb.update(d)
    out = []
    for t in set(fa) | set(fb):
        a, b = fa[t], fb[t]
        if a + b < MIN_DF:
            continue
        la = math.log((a + ALPHA) / (na - a + ALPHA))
        lb = math.log((b + ALPHA) / (nb - b + ALPHA))
        var = 1 / (a + ALPHA) + 1 / (na - a + ALPHA) + 1 / (b + ALPHA) + 1 / (nb - b + ALPHA)
        out.append((t, (la - lb) / math.sqrt(var), a, b))
    return out


def prune_terms(terms, n):
    """Топ-n по |z|, без биграмм, целиком состоящих из уже взятых слов (шум дублей)."""
    picked, seen = [], set()
    for t, z, a, b in sorted(terms, key=lambda x: -abs(x[1])):
        words = set(t.split())
        if words and words <= seen and " " in t:
            continue
        picked.append((t, z, a, b))
        seen |= words
        if len(picked) >= n:
            break
    return picked


def pair_stats_from_events(db_path):
    """Пары из mismatch (без случаев «категория та же, различается только тип»)."""
    conn = sqlite3.connect(db_path)
    cnt = Counter()
    for (payload,) in conn.execute("SELECT payload FROM events WHERE type='mismatch'"):
        try:
            p = json.loads(payload)
        except (TypeError, ValueError):
            continue
        pred, chosen = cat_key(p.get("predicted")), cat_key(p.get("chosen"))
        if pred and chosen and pred != chosen:
            cnt[(pred, chosen)] += 1
    return cnt


def confusions_from_results(path):
    cnt = Counter()
    d = json.load(open(path, encoding="utf-8"))
    for r in d["rows"]:
        if "exc" in r or r.get("top1") or not r.get("pred"):
            continue
        cnt[(cat_key(r["pred"]), cat_key(r["truth"]))] += 1
    return cnt


def rank_pairs(event_cnt, result_cnt, top_events=15, top_results=10):
    """Неупорядоченные пары: топ-N по mismatch + топ-M по ошибкам baseline (без дублей)."""
    def fold(cnt):
        und = Counter()
        for (p, c), n in cnt.items():
            und[tuple(sorted((p, c)))] += n
        return und

    ev, rs = fold(event_cnt), fold(result_cnt)
    pairs = [p for p, _ in ev.most_common(top_events)]
    for p, _ in rs.most_common(top_results):
        if p not in pairs:
            pairs.append(p)
    return pairs, ev, rs


def verdict(terms):
    strong_a = [t for t in terms if t[1] >= Z_STRONG]
    strong_b = [t for t in terms if t[1] <= -Z_STRONG]
    return strong_a, strong_b, len(strong_a) + len(strong_b) >= 3


def top_titles(recs, n=5):
    c, sample = Counter(), {}
    for r in recs:
        k = re.sub(r"\d", "0", " ".join(str(r.get("title") or "").casefold().split()))
        if k:
            c[k] += 1
            sample.setdefault(k, str(r.get("title")).strip())
    return [(sample[k], v) for k, v in c.most_common(n)]


def short(c):
    return c.split(" > ", 1)[-1] if " > " in c else c


def draft_rule(a, b, strong_a, strong_b):
    wa = ", ".join(f"«{t[0]}»" for t in prune_terms(strong_a, 5))
    wb = ", ".join(f"«{t[0]}»" for t in prune_terms(strong_b, 5))
    if not strong_a:  # признаки только у B: «есть признак -> B, иначе не уверен»
        return f"Если в тексте {wb} -> «{b}»; если этого нет — не выбирать «{b}», confidence ≤0,65 (признаков для «{a}» нет)."
    if not strong_b:
        return f"Если в тексте {wa} -> «{a}»; если этого нет — не выбирать «{a}», confidence ≤0,65 (признаков для «{b}» нет)."
    return (f"Если в тексте {wa} -> «{a}»; если {wb} -> «{b}»; "
            f"если ни того, ни другого не указано — confidence ≤0,65.")


def render_pair(i, a, b, pool_by_cat, ev_cnt, res_cnt, contr):
    docs_a = [doc_terms(r) for r in pool_by_cat.get(a, [])]
    docs_b = [doc_terms(r) for r in pool_by_cat.get(b, [])]
    L = [f"## {i}. {a}  ↔  {b}", ""]
    ab, ba = ev_cnt.get((a, b), 0), ev_cnt.get((b, a), 0)
    L.append(f"- Живая сверка (mismatch): подсказано «{short(a)}», выбрано «{short(b)}» — **{ab}**; "
             f"наоборот — **{ba}**." + (f" Ошибки baseline-think: {res_cnt.get((a, b), 0)} / {res_cnt.get((b, a), 0)}." if res_cnt else ""))
    L.append(f"- Пул: «{short(a)}» — {len(docs_a)} заявок, «{short(b)}» — {len(docs_b)}; "
             f"групп с одинаковым текстом в обеих категориях: {contr}.")
    if len(docs_a) < MIN_DF or len(docs_b) < MIN_DF:
        L += ["- Мало примеров в пуле (<5) — признаки не считались.", "",
              "**Черновик правила:** правила из данных не следует — мало данных, нужен ответ бизнеса.", ""]
        return "\n".join(L)
    terms = log_odds(docs_a, docs_b)
    strong_a, strong_b, ok = verdict(terms)
    pa = prune_terms([t for t in terms if t[1] > 0], 8)
    pb = prune_terms([t for t in terms if t[1] < 0], 8)
    fmt = lambda ts: ", ".join(f"{x[0]} ({x[2]}:{x[3]}, z={x[1]:+.1f})" for x in ts) or "—"
    L.append(f"- Слова «{short(a)}» (df A:B): {fmt(pa)}")
    L.append(f"- Слова «{short(b)}» (df A:B): {fmt(pb)}")
    L.append(f"- Типичные заголовки «{short(a)}»: " + "; ".join(f"{t} ×{n}" for t, n in top_titles(pool_by_cat[a])))
    L.append(f"- Типичные заголовки «{short(b)}»: " + "; ".join(f"{t} ×{n}" for t, n in top_titles(pool_by_cat[b])))
    L.append("")
    if ok:
        L.append("**Черновик правила:** " + draft_rule(a, b, strong_a, strong_b))
    else:
        L.append("**Черновик правила:** правила из данных не следует (нет устойчивых различающих слов: "
                 f"|z|≥{Z_STRONG:g} — {len(strong_a)} за A, {len(strong_b)} за B) — решение бизнеса / вопрос заявителю.")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="КОПИЯ prod_assist.sqlite3 (WAL)")
    ap.add_argument("--results", default="", help="результат baseline-think (eval/silver/results/*.json), необязательно")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "docs" / "rules_draft_stage2.md"))
    ap.add_argument("--top", type=int, default=15)
    args = ap.parse_args()

    from assist.paths import POOL_FILE
    from assist.features.categories.fewshot import dedupe_labeled, load_pool, norm_key

    pool = dedupe_labeled(load_pool(str(POOL_FILE)))
    by_cat = defaultdict(list)
    for r in pool:
        by_cat[cat_key(r.get("category"))].append(r)
    keys = defaultdict(set)
    for r in pool:
        keys[norm_key(r)].add(cat_key(r.get("category")))

    ev = pair_stats_from_events(args.db)
    rs = confusions_from_results(args.results) if args.results else Counter()
    pairs, ev_fold, _ = rank_pairs(ev, rs, args.top)
    parts = ["# Черновик правил для спорных пар (этап 2.4)", "",
             "Сгенерировано `eval/mine_pair_rules.py` из пула 30 дней и событий mismatch прода. "
             "**Черновик на одобрение владельцу — в промпт не подключён.** Признаки — сглаженный log-odds "
             f"(|z|≥{Z_STRONG:g}, df≥{MIN_DF}); «df A:B» — в скольких заявках A и B слово встречается.", "",
             f"Пар: {len(pairs)}; mismatch всего учтено: {sum(ev.values())}.", ""]
    for i, (a, b) in enumerate(pairs, 1):
        contr = sum(1 for cs in keys.values() if a in cs and b in cs)
        parts.append(render_pair(i, a, b, by_cat, ev, rs, contr))
    Path(args.out).write_text("\n".join(parts), encoding="utf-8")
    print(f"записано {args.out}: {len(pairs)} пар")


if __name__ == "__main__":
    main()
