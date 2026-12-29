"""Фаза 3-4 PPC: сравнение кандидатов с base на той же когорте (контраст).

Читает base_*.jsonl и probe_*_*.jsonl, строит per-тикет контраст и агрегаты
top-1/top-3/ручная проверка. Вывод: out/compare_<tag>.md (таблица) + stdout.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "eval" / "ppc" / "out"

VARIANTS = ["A", "B", "AB"]


def load(path: Path) -> dict[int, dict]:
    d = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        d[int(r["id"])] = r
    return d


def cat_short(cat: str) -> str:
    if not cat:
        return "(manual)"
    return cat.split(">")[-1].strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="", help="суффикс файлов: '_prod' для прод-снэпшота")
    ap.add_argument("--base", default=None, help="имя base-файла (по умолчанию base<tag>.jsonl)")
    ap.add_argument("--variants", default="A,B,AB", help="метки кандидатов через запятую")
    ap.add_argument("--out", default=None, help="куда писать markdown (по умолчанию out/compare<tag>.md)")
    args = ap.parse_args()
    tag = args.tag

    base_file = Path(args.base) if args.base else OUT / f"base{tag}.jsonl"
    base = load(base_file)
    probes = {v: load(OUT / f"probe_{v}{tag}.jsonl") for v in args.variants.split(",")
              if (OUT / f"probe_{v}{tag}.jsonl").exists()}
    if not probes:
        print("нет probe-файлов — сначала probe_rollout.py для A/B/AB")
        sys.exit(1)

    ids = sorted(base)
    lines = ["| id | truth | base | " + " | ".join(p for p in probes) + " |",
             "|---:|------|-----" + "|-----" * len(probes) + "|"]
    stats = {v: {"n": 0, "top1": 0, "top3": 0, "manual": 0, "changed": 0} for v in probes}
    for tid in ids:
        b = base[tid]
        vals = {"base": b}
        for v, d in probes.items():
            if tid in d:
                vals[v] = d[tid]
        bl = cat_short(b.get("predicted") or "")
        cells = [f"#{tid}", cat_short(b.get("truth") or ""), f"**{bl}**"]
        for v in probes:
            d = vals.get(v)
            if d is None:
                cells.append("—")
                continue
            p = cat_short(d.get("predicted") or "")
            changed = d.get("predicted") != b.get("predicted")
            mark = ""
            if changed:
                mark = " ⟵"
            top1 = bool(d.get("top1"))
            top3 = bool(d.get("top3"))
            stats[v]["n"] += 1
            stats[v]["top1"] += top1
            if top3:
                stats[v]["top3"] += 1
            if not d.get("predicted"):
                stats[v]["manual"] += 1
            if changed:
                stats[v]["changed"] += 1
                cells.append(f"**{p}**{mark}")
            else:
                cells.append(p or "(manual)")
        lines.append("| " + " | ".join(cells) + " |")

    lines.append("")
    lines.append("| вариант | n | top-1 | top-3 | manual | изменено предсказаний |")
    lines.append("|---:|---:|---:|---:|---:|---:|")
    nb = len(ids)
    b_top1 = sum(1 for r in base.values() if r.get("top1"))
    b_top3 = sum(1 for r in base.values() if r.get("top3"))
    b_manual = sum(1 for r in base.values() if not r.get("predicted"))
    lines.append(f"| **base** | {nb} | {b_top1} ({b_top1/nb:.0%}) | {b_top3} ({b_top3/nb:.0%}) | {b_manual} | — |")
    for v in probes:
        s = stats[v]
        lines.append(f"| **{v}** | {s['n']} | {s['top1']} ({s['top1']/s['n']:.0%}) | "
                     f"{s['top3']} ({s['top3']/s['n']:.0%}) | {s['manual']} | {s['changed']} |")

    out_md = "\n".join(lines)
    print(out_md)
    out_path = Path(args.out) if args.out else (OUT / f"compare{tag}.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(out_md + "\n", encoding="utf-8")
    print("\nсохранено:", out_path)


if __name__ == "__main__":
    main()
