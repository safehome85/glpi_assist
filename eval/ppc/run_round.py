"""Оркестратор PPC-раунда (как у Harness2, semi-auto): когорта → base → редактор
(авто-Propose) → probe кандидатов → контраст → отчёт с рекомендацией.

Запуск (в проектном venv, последовательный — шлюз не любит параллельные sweep'и):
    .venv/bin/python eval/ppc/run_round.py --truth-cat "Оборудование > Прочее оборудование" \
        --flip-cat "Оборудование > Инженерное оборудование > Электрооборудование"
или продолжить с готовой base-когортой:
    .venv/bin/python eval/ppc/run_round.py --from-base eval/ppc/out/base_prod.jsonl

GLPI: только GET-выгрузка снэпшота (если нет parquet). Деплой — только после «ок» Михаила
и подтверждения свежим ночным eval.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PPC = ROOT / "eval" / "ppc"
OUT = PPC / "out"
SNAPSHOT_DEFAULT = OUT / "prod_pool_30d.parquet"


def sh(cmd: list[str], *, env_extra: dict | None = None) -> str:
    import os
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    print("+", " ".join(str(c) for c in cmd))
    res = subprocess.run([str(c) for c in cmd], capture_output=True, text=True,
                         cwd=str(ROOT), env=env)
    tail = (res.stdout or "")[-1500:]
    if res.returncode != 0:
        print(f"  [!] exit={res.returncode}\n{tail}\n{(res.stderr or '')[-500:]}")
        raise SystemExit(f"шаг упал: {cmd}")
    print("  ok. " + tail.strip().splitlines()[-1] if tail.strip() else "  ok")
    return res.stdout or ""


def slugify(text: str) -> str:
    import re
    s = re.sub(r"[^A-Za-zА-Яа-я0-9]+", "_", text).strip("_")
    return s[:40] or "round"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--truth-cat", required=True)
    ap.add_argument("--flip-cat", default=None, help="обратная сторона коллизии (выборка 30)")
    ap.add_argument("--snapshot", default=str(SNAPSHOT_DEFAULT))
    ap.add_argument("--from-base", default=None, help="готовый base-*.jsonl (пропустить cohort+base)")
    ap.add_argument("--max-candidates", type=int, default=3)
    args = ap.parse_args()

    ts = datetime.now().strftime("%Y%m%d-%H%M")
    truth_leaf = args.truth_cat.split(">")[-1].strip()
    round_dir = PPC / "rounds" / f"{ts}_{slugify_local(truth_leaf)}"
    round_dir.mkdir(parents=True, exist_ok=True)
    print(f"=== PPC-раунд: истина «{args.truth_cat}» | раунд: {round_dir.name} ===")

    snapshot = Path(args.snapshot)
    if not snapshot.exists():
        print("снэпшота нет — GET-выгрузка с прода")
        sh([sys.executable, PPC / "pull_prod_snapshot.py"])

    if args.from_base:
        base_jsonl = Path(args.from_base)
        assert base_jsonl.exists(), base_jsonl
        print(f"base из готового: {base_jsonl}")
    else:
        base_tag = f"base_{round_dir.name}"
        sh([sys.executable, PPC / "base_rollout.py", "--snapshot", snapshot,
            "--tag", base_tag, "--truth-cat", args.truth_cat,
            "--flip-cat", args.flip_cat or args.truth_cat])
        base_jsonl = OUT / f"{base_tag}.jsonl"

    # 1) Propose: авто-редакторы
    sh([sys.executable, PPC / "editor_propose.py", "--base", base_jsonl, "--out", round_dir])
    cands = json.loads((round_dir / "candidates.json").read_text(encoding="utf-8"))["candidates"]
    valid = [c for c in cands if c["validation"]["ok"]][: args.max_candidates]
    if not valid:
        print("Редакторы не дали валидных кандидатов → KEEP_BASE (раунд завершён, отчёт ниже)")
        write_report(round_dir, base_jsonl, cands, [], {})
        return

    # 2) Probe каждого валидного кандидата (последовательно)
    labels = []
    for i, c in enumerate(valid, 1):
        label = f"cand{i}_{c['label']}".replace(" ", "_")[:40]
        cmd = [sys.executable, PPC / "probe_rollout.py", "--snapshot", snapshot,
               "--cohort", base_jsonl, "--tag", label, "--guard",
               "on" if c["kind"] == "guard" else "off"]
        if c["kind"] == "rule":
            cmd += ["--rules", c["rules_file"]]
        sh(cmd)
        labels.append(label)

    # 3) Контраст
    compare_md = round_dir / "compare.md"
    sh([sys.executable, PPC / "compare_ppc.py", "--base", base_jsonl,
        "--variants", ",".join(labels), "--out", compare_md])
    shutil.copy2(base_jsonl, round_dir / Path(base_jsonl).name)

    # 4) Авто-рекомендация
    base_rows = {int(json.loads(l)["id"]): json.loads(l)
                 for l in (round_dir / Path(base_jsonl).name).read_text(encoding="utf-8").splitlines()
                 if l.strip()}
    reco = recommend(base_rows, labels)
    write_report(round_dir, base_jsonl, cands, labels, reco)
    print("\n=== РЕКОМЕНДАЦИЯ ===")
    print(reco.get("text", "KEEP_BASE"))


def slugify_local(text: str) -> str:
    import re
    return re.sub(r"[^A-Za-zА-Яа-я0-9]+", "_", text).strip("_")[:40] or "round"


def aggregate(rows: list[dict]) -> dict:
    n = len(rows)
    return {
        "n": n,
        "top1": sum(1 for r in rows if r.get("top1")),
        "top3": sum(1 for r in rows if r.get("top3")),
        "manual": sum(1 for r in rows if not r.get("predicted")),
    }


def recommend(base_rows: dict[int, dict], labels: list[str]) -> dict:
    b = aggregate(list(base_rows.values()))
    out = []
    for label in labels:
        path = OUT / f"probe_{label}.jsonl"
        rows = {int(json.loads(l)["id"]): json.loads(l)
                for l in path.read_text(encoding="utf-8").splitlines() if l.strip()}
        a = aggregate(list(rows.values()))
        changed = [tid for tid, r in rows.items()
                   if tid in base_rows and r.get("predicted") != base_rows[tid].get("predicted")]
        out.append({"label": label, **a,
                    "d_top1": a["top1"] - b["top1"], "d_top3": a["top3"] - b["top3"],
                    "changed": changed})
    best = max(out, key=lambda x: (x["d_top1"], x["d_top3"]), default=None)
    if best and (best["d_top1"] > 0 or best["d_top3"] > 0):
        best["text"] = (f"Кандидат {best['label']}: top-1 {best['top1']}/{best['n']} "
                        f"({best['d_top1']:+d}), top-3 {best['d_top3']:+d}, изменено {len(best['changed'])}. "
                        "ДО принятия: подтвердить свежим ночным eval (когорта ≠ обучение) и получить «ок» Михаила.")
    else:
        best = {"text": "KEEP_BASE: ни один кандидат не улучшает контраст — изменений не вносим."}
    return {"candidates": out, "best": best}


def write_report(round_dir: Path, base_jsonl: Path, cands: list[dict], labels: list[str],
                 reco: dict) -> None:
    lines = [f"# PPC-раунд {round_dir.name}", "",
             f"- base: `{base_jsonl}`",
             f"- снэпшот: prod (GET-only), когорта и траектории: `{base_jsonl}`", "",
             "## Кандидаты (авто-редакторы)"]
    for c in cands:
        v = c["validation"]
        lines.append(f"- **{c['label']}** [{c['kind']}, {c['proposed_by']}] "
                     f"валиден: {v['ok']} — {c['rationale'][:200]}")
        if c["kind"] == "rule":
            lines.append(f"  - правило: `{c['rule_text'][:300]}`")
        else:
            lines.append(f"  - regex: `{c['guard_regex']}`")
        lines.append(f"  - валидация: {json.dumps(v, ensure_ascii=False)[:300]}")
    if labels:
        lines += ["", "| кандидат | n | top-1 | top-3 | manual | изменено |",
                  "|---|---:|---:|---:|---:|---:|"]
        for c in reco.get("candidates", []):
            lines.append(f"| {c['label']} | {c['n']} | {c['top1']} ({c['d_top1']:+d}) | "
                         f"{c['top3']} ({c['d_top3']:+d}) | {c['manual']} | {len(c['changed'])} |")
        lines += ["", f"**Вердикт:** {reco.get('text', 'KEEP_BASE')}"]
    else:
        lines += ["", "**Вердикт:** KEEP_BASE — валидных кандидатов нет."]
    lines += ["", "Принятие: только после свежего ночного eval (некогортные заявки) и «ок» Михаила."]
    (round_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("отчёт:", round_dir / "report.md")


if __name__ == "__main__":
    main()
