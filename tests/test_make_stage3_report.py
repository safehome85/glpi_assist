import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
A, B = "Системы > A", "Системы > B"


def base_run(tmp, label, n_wrong):
    rows = [{"id": i, "truth": A, "pred": A if i >= n_wrong else B, "alts": [A], "conf": 0.9, "flag": "Авто", "error": "",
             "top1": i >= n_wrong, "top3": True, "seconds": 5.0} for i in range(60)]
    s = {"label": label, "config": {"k": 10, "diverse": True}, "top1_pct": 100 * (60 - n_wrong) / 60, "top3_pct": 100.0,
         "auto_pct": 100.0, "auto_precision_pct": 100 * (60 - n_wrong) / 60, "sec_p50": 5, "sec_p90": 9}
    (tmp / f"x-{label}.json").write_text(json.dumps({"summary": s, "rows": rows}), encoding="utf-8")


def ens_run(tmp, label):
    rows = []
    for i in range(60):
        wrong = i < 10
        votes = [B, A, A] if i < 5 else ([B, B, B] if wrong else [A, A, A])
        rows.append({"id": i, "truth": A, "pred": votes[1] if i < 5 else votes[0], "alts": [], "conf": 0.5, "flag": "Ручная проверка",
                     "error": "", "votes": votes, "vote_confs": [0.9] * 3, "vote_ok": [True] * 3, "vote_alts": [[], [], []],
                     "agreement": 1.0, "ensemble": True, "calls": 3, "top1": not wrong, "top3": True, "seconds": 6.0})
    s = {"label": label, "config": {"k": 10, "ensemble": 2, "sampler": "glm_think", "rule": "unanimous"}, "top1_pct": 80.0,
         "top3_pct": 100.0, "auto_pct": 50.0, "auto_precision_pct": 90.0, "sec_p50": 6, "sec_p90": 11, "calls_avg": 3,
         "tok_avg": 900, "prompt_tok_avg": 6000, "ensemble_fallback": 0}
    (tmp / f"x-{label}.json").write_text(json.dumps({"summary": s, "rows": rows}), encoding="utf-8")


def test_report_builds(tmp_path):
    base_run(tmp_path, "k10-diverse", 20)
    base_run(tmp_path, "k10-diverse-r2", 22)
    ens_run(tmp_path, "ens-glm-think")
    silver = tmp_path / "silver.json"
    silver.write_text(json.dumps({"records": [{"id": i, "title": f"заявка {i}"} for i in range(60)]}), encoding="utf-8")
    out = tmp_path / "r.md"
    r = subprocess.run([sys.executable, str(ROOT / "eval" / "make_stage3_report.py"), "--out", str(out),
                        "--results", str(tmp_path), "--silver", str(silver)],
                       capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src")})
    assert r.returncode == 0, r.stderr
    txt = out.read_text(encoding="utf-8")
    assert "Точка отсчёта" in txt and "ens-glm-think" in txt and "верные голоса" in txt and "охват ≥20%" in txt
    assert "Ошибки при единогласии" in txt and "неверно **5**" in txt and "Системы > B → Системы > A" in txt
