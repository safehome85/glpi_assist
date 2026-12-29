import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
from compare_runs import compare  # noqa: E402


def row(i, top1, top3=None, flag="Авто"):
    return {"id": i, "top1": top1, "top3": top1 if top3 is None else top3, "flag": flag}


def dump(p, label, rows):
    p.write_text(json.dumps({"summary": {"label": label}, "rows": rows}), encoding="utf-8")
    return str(p)


def test_pairwise_counts(tmp_path):
    a = dump(tmp_path / "a.json", "a", [row(1, True), row(2, True), row(3, False), row(4, False), {"id": 5, "exc": "x"}])
    b = dump(tmp_path / "b.json", "b", [row(1, True), row(2, False), row(3, True), row(4, True), row(5, True)])
    m = compare(a, b, noise=1.0)["metrics"]
    assert m["top1"]["n"] == 4 and m["top1"]["only_a"] == 1 and m["top1"]["only_b"] == 2
    assert m["top1"]["diff_pp"] == 25.0 and not m["top1"]["within_noise"]


def test_within_noise(tmp_path):
    rows = [row(i, i % 2 == 0) for i in range(200)]
    a = dump(tmp_path / "a.json", "a", rows)
    rows2 = [dict(r) for r in rows]
    rows2[0]["top1"] = True
    b = dump(tmp_path / "b.json", "b", rows2)
    assert compare(a, b, noise=1.0)["metrics"]["top1"]["within_noise"]
