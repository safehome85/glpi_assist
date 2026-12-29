"""Этап 3.2: калибровка «охват ↔ точность» по сырым голосам из eval/silver/results/*.json (без вызовов LLM).

  python eval/calibrate.py <результат.json> [...] [--min-auto 20] [--md out.md]

Для каждого файла и каждого правила печатает таблицу порогов: охват «Авто» %, точность «Авто» %, top1 %, top3 %.
Правила: self (самоуверенность основного ответа — как сейчас), unanimous, majority, agreement_only,
main_any (основной ответ совпал хотя бы с одной выборкой; + минимальная самоуверенность основного).
Точка «точность ≥ 90%» отмечена ★ (учитываются строки, где под «Авто» ≥ --min-auto заявок).
Для обычных прогонов без ансамбля доступно только правило self.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assist.features.categories.orchestrator import (  # noqa: E402
    ensemble_confidence, merge_alternatives, tally_votes,
)

GRID = [0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 1.0]
MAIN_ANY_SELF = [0.0, 0.7, 0.9]


def row_view(r):
    """Нормализованные данные строки: основной ответ и (если есть) итог голосования."""
    votes = r.get("votes")
    if not votes:
        # не ансамбль: единственный ответ
        top3 = r["pred"] == r["truth"] or r["truth"] in (r.get("alts") or [])
        return {"ens": False, "main_cat": r["pred"], "main_conf": r["conf"],
                "main_top3": top3, "truth": r["truth"], "valid": bool(r["pred"]) and not r.get("error")}
    ok = r.get("vote_ok") or [bool(v) for v in votes]
    confs = r["vote_confs"]
    alts = r.get("vote_alts") or [[] for _ in votes]
    truth = r["truth"]
    main_cat = votes[0]
    d = {"ens": True, "truth": truth, "votes": votes, "ok": ok, "confs": confs,
         "main_cat": main_cat, "main_conf": confs[0], "main_top3": main_cat == truth or truth in (alts[0] or []),
         "valid": bool(main_cat), "fallback": False}
    n_ok = sum(1 for f in ok if f)
    if not main_cat or n_ok < 2:
        # как в сервисе: основной невалиден или ни одна выборка не ответила → результат основного вызова
        d["fallback"] = True
        d["ens_cat"], d["ens_top3"] = r["pred"], r["pred"] == truth or truth in (r.get("alts") or [])
        return d
    winner, agree_idx, agreement = tally_votes(votes, ok)
    d.update(winner=winner, agree_idx=agree_idx, agreement=agreement, ens_cat=winner)
    ma = merge_alternatives(winner, votes, ok, alts)
    d["ens_top3"] = winner == truth or truth in ma
    d["main_matches_sample"] = any(ok[i] and votes[i] == main_cat for i in range(1, len(votes)))
    return d


def decide(v, rule, thr):
    """(категория, top3, под_Авто?) для правила и порога."""
    if rule == "self" or not v["ens"]:
        return v["main_cat"], v["main_top3"], bool(v["valid"] and v["main_conf"] >= thr)
    if v["fallback"]:  # результат основного, порог по его самоуверенности
        return v["ens_cat"], v["ens_top3"], bool(v["valid"] and v["main_conf"] >= thr)
    if rule == "main_any":
        return v["main_cat"], v["main_top3"], bool(v["main_matches_sample"] and v["main_conf"] >= thr)
    conf = ensemble_confidence(rule, v["agreement"], [v["confs"][i] for i in v["agree_idx"]], v["main_conf"],
                               v["agreement"] == 1.0)
    return v["ens_cat"], v["ens_top3"], conf >= thr


def table(rows, rule, thrs):
    views = [row_view(r) for r in rows]
    out = []
    for thr in thrs:
        n = auto = ok_auto = t1 = t3 = 0
        for v in views:
            cat, top3, is_auto = decide(v, rule, thr)
            n += 1
            t1 += cat == v["truth"]
            t3 += bool(top3)
            if is_auto:
                auto += 1
                ok_auto += cat == v["truth"]
        out.append({"thr": thr, "coverage": round(100 * auto / n, 1), "precision": round(100 * ok_auto / auto, 1) if auto else None,
                    "n_auto": auto, "top1": round(100 * t1 / n, 1), "top3": round(100 * t3 / n, 1)})
    return out


def rules_for(rows):
    if not any(r.get("votes") for r in rows):
        return [("self", GRID)]
    rs = [("self", GRID), ("unanimous", [0.7, 0.8, 0.85, 0.9, 0.95]), ("majority", [0.5, 0.6, 0.7, 0.8, 0.9]),
          ("agreement_only", [0.5, 0.67, 0.7, 1.0])]
    rs += [(f"main_any+self≥{m}", [m]) for m in MAIN_ANY_SELF]
    return rs


def best_precision_at(rows, coverage_min, min_auto=20):
    """Лучшая точность «Авто» среди всех (правило, порог) с охватом ≥ coverage_min %: (точность, охват, правило, порог)."""
    best = None
    for rule, thrs in rules_for(rows):
        base = rule.split("+")[0]
        for t in table(rows, "main_any" if base == "main_any" else rule, thrs):
            if t["precision"] is None or t["n_auto"] < min_auto or t["coverage"] < coverage_min:
                continue
            if best is None or t["precision"] > best[0]:
                best = (t["precision"], t["coverage"], rule, t["thr"])
    return best


def render(path, min_auto=20):
    d = json.load(open(path, encoding="utf-8"))
    rows = [r for r in d["rows"] if "exc" not in r and r.get("flag") != "Ошибка"]
    L = [f"### {d['summary']['label']} (n={len(rows)})", "",
         "| правило | порог | охват «Авто» % | точность «Авто» % | n «Авто» | top1 % | top3 % |", "|---|---|---|---|---|---|---|"]
    best = None
    for rule, thrs in rules_for(rows):
        base = rule.split("+")[0]
        for t in table(rows, "main_any" if base == "main_any" else rule, thrs):
            star = ""
            if t["precision"] is not None and t["precision"] >= 90 and t["n_auto"] >= min_auto:
                star = " ★"
                if best is None or t["coverage"] > best[0]:
                    best = (t["coverage"], rule, t["thr"], t["precision"])
            L.append(f"| {rule} | {t['thr']} | {t['coverage']} | {t['precision']}{star} | {t['n_auto']} | {t['top1']} | {t['top3']} |")
    L.append("")
    L.append(f"**Точка ≥90%:** охват {best[0]}% (правило {best[1]}, порог {best[2]}, точность {best[3]}%)" if best
             else f"**Точки с точностью «Авто» ≥90% (при n «Авто» ≥ {min_auto}) нет.**")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--min-auto", type=int, default=20)
    ap.add_argument("--md", default="")
    args = ap.parse_args()
    text = "\n".join(render(f, args.min_auto) for f in args.files)
    print(text)
    if args.md:
        Path(args.md).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
