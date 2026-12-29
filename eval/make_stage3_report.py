"""Сводка этапа 3: точка отсчёта (k10-diverse ×3), прогоны ансамбля, цена, охват↔точность, попарно, примеры расхождений.

  python eval/make_stage3_report.py --out docs/ACCURACY_STAGE3_REPORT_auto.md
Вердиты не выносит: «улучшение» — только если выходит за шум (решает человек по таблицам). Только stdlib + calibrate.
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from calibrate import best_precision_at, render, row_view, decide  # noqa: E402
from compare_runs import compare  # noqa: E402

HERE = Path(__file__).resolve().parent
RES = HERE / "silver" / "results"
BASE_LABELS = ["k10-diverse", "k10-diverse-r2", "base-k10-3"]
COVS = [20, 30, 40, 50, 60]


def latest(res=RES):
    out = {}
    for p in sorted(Path(res).glob("*.json")):
        d = json.load(open(p, encoding="utf-8"))
        if isinstance(d, dict) and "summary" in d and "rows" in d:
            out[d["summary"]["label"]] = (p, d)
    return out


def desc(cfg):
    if cfg.get("ensemble"):
        return f"{'nothink ' if cfg.get('nothink') else ''}N={cfg['ensemble']} {cfg['sampler']}" + (
            f" ({cfg['sampler_model'].split('/')[-1]})" if cfg["sampler"] == "deepseek" else "")
    return "nothink" if cfg.get("nothink") else "один вызов"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--results", default=str(RES))
    ap.add_argument("--silver", default=str(HERE / "silver" / "silver_v1.json"))
    args = ap.parse_args()
    runs = latest(args.results)
    base = [l for l in BASE_LABELS if l in runs]
    if len(base) < 2:
        sys.exit(f"нет точки отсчёта: {BASE_LABELS}")
    S = {l: runs[l][1]["summary"] for l in runs}
    L = ["# Этап 3: сводка прогонов (авто-черновик, без вердиктов)", "", "## 1. Точка отсчёта (k10-diverse, один вызов, с рассуждением)", "",
         "| прогон | top1 | top3 | «Авто» % | точность «Авто» | p50 с | p90 с |", "|---|---|---|---|---|---|---|"]
    for l in base:
        s = S[l]
        L.append(f"| {l} | {s['top1_pct']} | {s['top3_pct']} | {s['auto_pct']} | {s['auto_precision_pct']} | {s['sec_p50']} | {s['sec_p90']} |")
    keys = ("top1_pct", "top3_pct", "auto_pct", "auto_precision_pct")
    mean = {k: statistics.mean(S[l][k] for l in base) for k in keys}
    spread = {k: max(S[l][k] for l in base) - min(S[l][k] for l in base) for k in keys}
    L += ["", f"Среднее: top1 {mean['top1_pct']:.1f}, top3 {mean['top3_pct']:.1f}, «Авто» {mean['auto_pct']:.1f}, точность «Авто» {mean['auto_precision_pct']:.1f}. "
          f"Шум (макс−мин по {len(base)} прогонам): top1 {spread['top1_pct']:.1f}, top3 {spread['top3_pct']:.1f}, «Авто» {spread['auto_pct']:.1f}, "
          f"точность «Авто» {spread['auto_precision_pct']:.1f} п.п.", ""]
    ens = [l for l in runs if S[l]["config"].get("ensemble") or l in ("ens-nothink-all",)]
    L += ["## 2. Прогоны ансамбля", "", "| прогон | конфигурация | правило | top1 | top3 | «Авто» % | точность «Авто» | вызовов/заявку | prompt tok | completion tok | p50 с | p90 с | откат к 1 ответу |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for l in ens:
        s = S[l]
        L.append(f"| {l} | {desc(s['config'])} | {s['config'].get('rule')} | {s['top1_pct']} | {s['top3_pct']} | {s['auto_pct']} | "
                 f"{s['auto_precision_pct']} | {s.get('calls_avg')} | {s.get('prompt_tok_avg')} | {s.get('tok_avg')} | "
                 f"{s['sec_p50']} | {s['sec_p90']} | {s.get('ensemble_fallback')} |")
    L += ["", "Колонки top1/«Авто» в этой таблице — по правилу, с которым шёл прогон; остальные правила и пороги — в п. 3 (пересчёт из голосов).", "",
          "## 3. Охват ↔ точность (лучшая точность «Авто» при охвате не ниже X; перебор правил и порогов, n «Авто» ≥ 20)", "",
          "| прогон | " + " | ".join(f"охват ≥{c}%" for c in COVS) + " |", "|---|" + "---|" * len(COVS)]
    for l in base + ens:
        rows = [r for r in runs[l][1]["rows"] if "exc" not in r and r.get("flag") != "Ошибка"]
        cells = []
        for c in COVS:
            b = best_precision_at(rows, c)
            cells.append(f"{b[0]}% (охв. {b[1]}%, {b[2]} {b[3]})" if b else "—")
        L.append(f"| {l} | " + " | ".join(cells) + " |")
    L += ["", "Внимание: перебор правил/порогов на том же наборе слегка завышает цифры (подгонка); выбор варианта — на повторном прогоне.", "",
          "## 4. Попарно против точки отсчёта (top1 / top3: стало верно / стало неверно)", "",
          "| прогон | vs " + " | vs ".join(base) + " |", "|---|" + "---|" * len(base)]
    for l in ens:
        cells = []
        for b in base:
            m = compare(str(runs[b][0]), str(runs[l][0]))["metrics"]
            cells.append(f"top1 +{m['top1']['only_b']}/−{m['top1']['only_a']}; top3 +{m['top3']['only_b']}/−{m['top3']['only_a']}")
        L.append(f"| {l} | " + " | ".join(cells) + " |")
    L += ["", "(top1/top3 здесь — итоговая категория ансамбля, независимо от правила уверенности.)", "", "## 5. Кривые по прогонам (calibrate)", ""]
    for l in base[:1] + ens:
        L.append(render(str(runs[l][0])))
    # примеры расхождений
    silver = {int(r["id"]): r for r in json.load(open(args.silver, encoding="utf-8"))["records"]}
    L += ["## 6. Примеры заявок, где голоса разошлись", ""]
    shown = 0
    for l in ens:
        for r in runs[l][1]["rows"]:
            v = r.get("votes")
            if not v or len(set(x for x in v if x)) < 2:
                continue
            rec = silver.get(int(r["id"]), {})
            vv = ["[основной] " + (v[0] or "—")] + [f"[выборка {i}] {x or '—'}" for i, x in enumerate(v[1:], 1)]
            right = [i for i, x in enumerate(v) if x == r["truth"]]
            L += [f"- **{l} #{r['id']}** «{(rec.get('title') or '')[:80]}»: правильная — {r['truth']}", "  - " + "; ".join(vv),
                  "  - верные голоса: " + (", ".join("основной" if i == 0 else f"выборка {i}" for i in right) if right else "ни одного")]
            shown += 1
            if shown >= 6:
                break
        if shown >= 6:
            break
    # ошибки при единогласии — вход для этапа 4
    from collections import Counter

    L += ["", "## 7. Ошибки при единогласии (все ответы совпали, но категория неверна) — вход для этапа 4", ""]
    for l in ens:
        rows = [r for r in runs[l][1]["rows"] if "exc" not in r and r.get("flag") != "Ошибка" and r.get("votes")]
        una = []
        for r in rows:
            ok = r.get("vote_ok") or [bool(x) for x in r["votes"]]
            vs = [x for x, f in zip(r["votes"], ok) if f]
            if len(vs) == len(r["votes"]) and len(vs) >= 2 and vs[0] and len(set(vs)) == 1:
                una.append(r)
        wrong = [r for r in una if r["votes"][0] != r["truth"]]
        L += [f"### {l}: единогласно {len(una)} из {len(rows)} ({100 * len(una) / max(1, len(rows)):.1f}%), "
              f"из них неверно **{len(wrong)}** ({100 * len(wrong) / max(1, len(una)):.1f}%)", ""]
        pairs = Counter((r["votes"][0], r["truth"]) for r in wrong)
        unordered = Counter(tuple(sorted(k)) for k in pairs.elements())
        if pairs:
            L += ["Пары (предсказано → истина):", ""] + [f"- {n} × {a} → {b}" for (a, b), n in pairs.most_common(15)]
            L += ["", "Те же пары без учёта направления:", ""] + [f"- {n} × {a} ↔ {b}" for (a, b), n in unordered.most_common(10)]
        L.append("")
    Path(args.out).write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"записано {args.out}")


if __name__ == "__main__":
    main()
