"""Сводка этапа 2 из eval/silver/results: таблица прогонов + попарное сравнение с обоими baseline.

Вердикт автоматический (предварительный): шум = |Δtop1| между baseline-think и baseline-think-2 (не меньше 0,5 п.п.);
принять — top1 выше среднего baseline больше шума, top3 и точность «Авто» не упали более чем на 0,5 п.п.
Для --nothink сравнение с baseline-nothink. Только stdlib.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_runs import compare  # noqa: E402

RES = Path(__file__).resolve().parent / "silver" / "results"
TOL = 0.5


def latest():
    out = {}
    for p in sorted(RES.glob("*.json")):
        d = json.load(open(p, encoding="utf-8"))
        out[d["summary"]["label"]] = (p, d["summary"])
    return out


def flags(cfg):
    f = []
    if cfg.get("nothink"):
        f.append("nothink")
    if cfg.get("k", 4) != 4:
        f.append(f"k={cfg['k']}")
    if cfg.get("diverse"):
        f.append("diverse")
    if cfg.get("corr_boost", 0.5) != 0.5:
        f.append(f"corr={cfg['corr_boost']}")
    if cfg.get("resolve"):
        f.append(f"resolve={cfg.get('resolve_share')}")
    return " ".join(f) or "—"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    runs = latest()
    need = ("baseline-think", "baseline-think-2", "baseline-nothink")
    miss = [n for n in need if n not in runs]
    if miss:
        sys.exit(f"нет baseline: {miss}")
    (p1, s1), (p2, s2), (pn, sn) = runs["baseline-think"], runs["baseline-think-2"], runs["baseline-nothink"]
    c12 = compare(str(p1), str(p2))["metrics"]
    noise = max(abs(s1["top1_pct"] - s2["top1_pct"]), TOL)
    L = ["# Этап 2: сводка прогонов (авто-черновик)", "",
         "## 1. Baseline и разброс", "",
         "| прогон | top1 | top3 | «Авто» % | точность «Авто» | examples_have_truth | p50 с |", "|---|---|---|---|---|---|---|"]
    for n in need:
        s = runs[n][1]
        L.append(f"| {n} | {s['top1_pct']} | {s['top3_pct']} | {s['auto_pct']} | {s['auto_precision_pct']} | "
                 f"{s['examples_have_truth_pct']} | {s['sec_p50']} |")
    L += ["", f"Разброс двух think-прогонов: top1 {abs(s1['top1_pct']-s2['top1_pct']):.1f}, top3 {abs(s1['top3_pct']-s2['top3_pct']):.1f}, "
          f"точность «Авто» {abs(s1['auto_precision_pct']-s2['auto_precision_pct']):.1f} п.п.; попарно top1: только_1 {c12['top1']['only_a']}, "
          f"только_2 {c12['top1']['only_b']} (из {c12['top1']['n']}). Порог шума для вердикта: {noise:.1f} п.п.", "",
          "## 2. Прогоны (попарно: «стало верно / стало неверно» по top1 относительно baseline)", "",
          "| label | флаги | top1 | top3 | «Авто» % | точн. «Авто» | ex_truth | p50 | vs think-1 (+/−) | vs think-2 (+/−) | Δtop1 vs ср. baseline | вердикт |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    mt1 = (s1["top1_pct"] + s2["top1_pct"]) / 2
    mt3 = (s1["top3_pct"] + s2["top3_pct"]) / 2
    ma = (s1["auto_precision_pct"] + s2["auto_precision_pct"]) / 2
    for label, (p, s) in runs.items():
        if label in need:
            continue
        nt = s["config"].get("nothink")
        if nt:
            ref1, ref2, r1, r3, ra = pn, pn, sn["top1_pct"], sn["top3_pct"], sn["auto_precision_pct"]
        else:
            ref1, ref2, r1, r3, ra = p1, p2, mt1, mt3, ma
        a = compare(str(ref1), str(p))["metrics"]["top1"]
        b = compare(str(ref2), str(p))["metrics"]["top1"]
        d1, d3, da = s["top1_pct"] - r1, s["top3_pct"] - r3, s["auto_precision_pct"] - ra
        if d3 < -TOL or da < -TOL or d1 < -noise:
            v = "отклонить"
        elif d1 > noise:
            v = "принять"
        else:
            v = "шум"
        L.append(f"| {label} | {flags(s['config'])} | {s['top1_pct']} | {s['top3_pct']} | {s['auto_pct']} | {s['auto_precision_pct']} | "
                 f"{s['examples_have_truth_pct']} | {s['sec_p50']} | +{a['only_b']}/−{a['only_a']} | +{b['only_b']}/−{b['only_a']} | "
                 f"{d1:+.1f} (top3 {d3:+.1f}, Авто {da:+.1f}) | {v} |")
    L += ["", "Вердикт предварительный и автоматический: для --nothink база — baseline-nothink; для остальных — среднее двух think-baseline.", ""]
    Path(args.out).write_text("\n".join(L), encoding="utf-8")
    print(f"записано {args.out}")


if __name__ == "__main__":
    main()
