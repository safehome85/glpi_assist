"""Этап 4.5: офлайн-таблица порогов режима выбора по уже готовым результатам (без вызовов LLM).

  python eval/choice_threshold.py [--runs k10-diverse k10-diverse-r2 base-k10-3] [--max-options 3] [--md out.md]

Режим выбора включается, когда самоуверенность основного ответа (conf) < порога. В нём специалисту показывают
до --max-options вариантов (основной + альтернативы модели в её порядке). Вне режима выбора — «Авто» (одна подсказка).
"""
import argparse
import glob
import json
import statistics
from pathlib import Path

RES = Path(__file__).resolve().parent / "silver" / "results"
THRS = [0.7, 0.8, 0.85, 0.9, 0.95]


def load(label):
    p = sorted(glob.glob(str(RES / f"*-{label}.json")))
    if not p:
        return None
    d = json.load(open(p[-1], encoding="utf-8"))
    return [r for r in d["rows"] if "exc" not in r and r.get("flag") != "Ошибка"]


def options(r, k):
    out = []
    for c in [r.get("pred")] + list(r.get("alts") or []):
        if c and c not in out:
            out.append(c)
    return out[:k]


def evaluate(rows, thr, k):
    n = len(rows)
    choice = [r for r in rows if r["conf"] < thr]
    auto = [r for r in rows if r["conf"] >= thr]
    cov = [r for r in choice if r["truth"] in options(r, k)]
    pos = [options(r, k).index(r["truth"]) + 1 for r in cov]
    auto_ok = sum(r["pred"] == r["truth"] for r in auto)
    return {
        "thr": thr,
        "choice_pct": 100 * len(choice) / n,
        "choice_cover_pct": 100 * len(cov) / len(choice) if choice else 0.0,
        "choice_top1_pct": 100 * sum(r["pred"] == r["truth"] for r in choice) / len(choice) if choice else 0.0,
        "pos1": 100 * pos.count(1) / len(choice) if choice else 0.0,
        "pos2": 100 * pos.count(2) / len(choice) if choice else 0.0,
        "pos3": 100 * pos.count(3) / len(choice) if choice else 0.0,
        "auto_pct": 100 * len(auto) / n,
        "auto_prec_pct": 100 * auto_ok / len(auto) if auto else 0.0,
        "auto_wrong_pct": 100 * (len(auto) - auto_ok) / n,          # уверенно неверно, от всех заявок
        "one_click_pct": 100 * (auto_ok + len(cov)) / n,            # Авто верно + выбор с верной опцией
        "miss_pct": 100 * (len(choice) - len(cov)) / n,             # в режиме выбора верного нет → «другое»
    }


def avg(rows_list, thr, k):
    ms = [evaluate(r, thr, k) for r in rows_list]
    return {key: statistics.mean(m[key] for m in ms) for key in ms[0]}, ms


def render(runs, k):
    data = {l: load(l) for l in runs}
    data = {l: r for l, r in data.items() if r}
    rl = list(data.values())
    L = [f"## Режим выбора: до {k} вариантов, прогоны: {', '.join(data)} (n={len(rl[0])}; среднее по прогонам, ± — размах)", "",
         "«Сейчас» (без режима выбора): одним кликом верно только top1 = "
         f"{statistics.mean(100 * sum(r['pred'] == r['truth'] for r in rows) / len(rows) for rows in rl):.1f}% заявок; "
         "«Авто» (conf ≥ 0,7) — "
         f"{statistics.mean(100 * sum(1 for r in rows if r['conf'] >= .7) / len(rows) for rows in rl):.1f}% заявок "
         f"с точностью {statistics.mean(100 * sum(r['pred'] == r['truth'] for r in rows if r['conf'] >= .7) / sum(1 for r in rows if r['conf'] >= .7) for rows in rl):.1f}%.",
         "",
         "| порог выбора | в режиме выбора, % заявок | верная среди показанных, % (в режиме) | из них: 1-й / 2-й / 3-й вариант, % | «Авто» вне выбора, % | точность «Авто», % | уверенно неверно, % всех | **верно одним кликом, % всех** | в режиме выбора верного нет, % всех |",
         "|---|---|---|---|---|---|---|---|---|"]
    for t in THRS:
        m, ms = avg(rl, t, k)
        sp = lambda key: max(x[key] for x in ms) - min(x[key] for x in ms)  # noqa: E731
        L.append(f"| {t} | {m['choice_pct']:.1f} | {m['choice_cover_pct']:.1f} ±{sp('choice_cover_pct'):.1f} | "
                 f"{m['pos1']:.0f} / {m['pos2']:.0f} / {m['pos3']:.0f} | {m['auto_pct']:.1f} | {m['auto_prec_pct']:.1f} ±{sp('auto_prec_pct'):.1f} | "
                 f"{m['auto_wrong_pct']:.1f} | **{m['one_click_pct']:.1f}** ±{sp('one_click_pct'):.1f} | {m['miss_pct']:.1f} |")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="+", default=["k10-diverse", "k10-diverse-r2", "base-k10-3"])
    ap.add_argument("--max-options", type=int, nargs="+", default=[3, 4])
    ap.add_argument("--md", default="")
    args = ap.parse_args()
    out = "\n".join(render(args.runs, k) for k in args.max_options)
    print(out)
    if args.md:
        Path(args.md).write_text(out, encoding="utf-8")


if __name__ == "__main__":
    main()
