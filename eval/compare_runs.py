"""Попарное сравнение двух прогонов silver_eval: python eval/compare_runs.py a.json b.json

Совпадение по id. Для top1/top3/«Авто верно» печатает: только_a_верно, только_b_верно, разницу,
и пометку «в пределах шума» по порогу --noise (п.п., разброс двух baseline-прогонов).
"""
import argparse
import json


def load(path):
    d = json.load(open(path, encoding="utf-8"))
    return d["summary"], {r["id"]: r for r in d["rows"] if "exc" not in r and r.get("flag") != "Ошибка"}


def pair(a, b, pred):
    ids = sorted(set(a) & set(b))
    only_a = sum(1 for i in ids if pred(a[i]) and not pred(b[i]))
    only_b = sum(1 for i in ids if pred(b[i]) and not pred(a[i]))
    return len(ids), only_a, only_b


def compare(pa, pb, noise=0.0):
    sa, ra = load(pa)
    sb, rb = load(pb)
    metrics = {
        "top1": lambda r: r["top1"],
        "top3": lambda r: r["top3"],
        "авто_верно": lambda r: r["flag"] == "Авто" and r["top1"],
        "авто_неверно": lambda r: r["flag"] == "Авто" and not r["top1"],
    }
    out = {"a": sa["label"], "b": sb["label"], "metrics": {}}
    for name, f in metrics.items():
        n, oa, ob = pair(ra, rb, f)
        diff_pp = round(100 * (ob - oa) / n, 2) if n else 0.0
        out["metrics"][name] = {"n": n, "only_a": oa, "only_b": ob, "diff_pp": diff_pp,
                                "within_noise": abs(diff_pp) <= noise}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--noise", type=float, default=0.0, help="разброс baseline, п.п.")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = compare(args.a, args.b, args.noise)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        return
    print(f"{res['a']}  →  {res['b']}")
    print("метрика       | n   | только_a | только_b | Δ п.п. | вывод")
    for k, v in res["metrics"].items():
        verdict = "в пределах шума" if v["within_noise"] else ("лучше" if v["diff_pp"] > 0 else "хуже")
        if k == "авто_неверно":
            verdict = "в пределах шума" if v["within_noise"] else ("хуже" if v["diff_pp"] > 0 else "лучше")
        print(f"{k:13} | {v['n']:3} | {v['only_a']:8} | {v['only_b']:8} | {v['diff_pp']:+6} | {verdict}")


if __name__ == "__main__":
    main()
