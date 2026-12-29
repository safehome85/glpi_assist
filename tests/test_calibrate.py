import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
from calibrate import render, row_view, table  # noqa: E402

A, B = "A", "B"


def ens(truth, votes, confs, ok=None, pred=None, flag="Ручная проверка"):
    ok = ok or [bool(v) or True for v in votes]
    return {"id": 1, "truth": truth, "pred": pred or votes[0], "alts": [], "conf": confs[0], "flag": flag, "error": "",
            "votes": votes, "vote_confs": confs, "vote_ok": ok, "vote_alts": [[] for _ in votes], "top1": votes[0] == truth}


def test_unanimous_vs_self():
    rows = [ens(A, [A, A, A], [0.95] * 3), ens(A, [B, B, B], [0.95] * 3),   # уверенная ошибка при согласии
            ens(A, [A, A, B], [0.9, 0.9, 0.9]), ens(A, [B, A, B], [0.95, 0.9, 0.9])]
    self_t = table(rows, "self", [0.7])[0]
    unan = table(rows, "unanimous", [0.7])[0]
    assert self_t["coverage"] == 100.0 and self_t["precision"] == 50.0  # self: A верно в 1-й и 3-й; в 4-й основной B
    assert unan["n_auto"] == 2 and unan["precision"] == 50.0 and unan["coverage"] == 50.0


def test_agreement_only_and_failed_sample():
    rows = [ens(A, [A, A, ""], [0.8, 0.8, 0.0], ok=[True, True, False]),
            ens(A, [A, B, ""], [0.8, 0.8, 0.0], ok=[True, True, False])]
    t = table(rows, "agreement_only", [1.0])[0]
    assert t["n_auto"] == 1 and t["precision"] == 100.0  # упавшая выборка не в знаменателе


def test_main_any_and_fallback():
    rows = [ens(A, [A, A, B], [0.9] * 3), ens(A, [A, B, B], [0.9] * 3),
            ens(A, [A, "", ""], [0.9, 0, 0], ok=[True, False, False], pred=A)]  # fallback → по самоуверенности основного
    t = table(rows, "main_any", [0.7])[0]
    assert t["n_auto"] == 2  # 1-я (совпал с выборкой) + fallback (self≥0.7)
    assert row_view(rows[2])["fallback"]


def test_plain_rows_only_self_and_star(tmp_path):
    rows = [{"id": i, "truth": A, "pred": A if i < 95 else B, "alts": [], "conf": 0.95, "flag": "Авто", "error": ""}
            for i in range(100)]
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"summary": {"label": "plain"}, "rows": rows}), encoding="utf-8")
    out = render(str(p), min_auto=20)
    assert "★" in out and "unanimous" not in out and "Точка ≥90%" in out
