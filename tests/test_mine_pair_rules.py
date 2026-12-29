import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
from mine_pair_rules import cat_key, doc_terms, log_odds, rank_pairs, verdict  # noqa: E402


def r(title):
    return {"title": title, "description": ""}


def test_cat_key_strips_paren():
    assert cat_key("Системы > Kaspi (Каспи)") == "Системы > Kaspi"


def test_separable_pair_has_rule():
    a = [doc_terms(r(f"Не работает halyk терминал {i}")) for i in range(30)]
    b = [doc_terms(r(f"Не работает kaspi qr {i}")) for i in range(30)]
    terms = log_odds(a, b)
    sa, sb, ok = verdict(terms)
    assert ok and any("halyk" in t[0] for t in sa) and any("kaspi" in t[0] for t in sb)


def test_indistinguishable_pair_has_no_rule():
    same = [doc_terms(r("Не проходит оплата картой")) for _ in range(30)]
    _, _, ok = verdict(log_odds(same, [set(d) for d in same]))
    assert not ok


def test_rank_pairs_folds_directions_and_adds_baseline():
    ev = {("A", "B"): 5, ("B", "A"): 4, ("C", "D"): 1}
    rs = {("E", "F"): 3, ("B", "A"): 1}
    pairs, evf, _ = rank_pairs(ev, rs, top_events=1, top_results=2)
    assert pairs == [("A", "B"), ("E", "F")] and evf[("A", "B")] == 9


def test_one_sided_rule_and_digits_dropped():
    from mine_pair_rules import draft_rule
    assert "2026" not in doc_terms({"title": "отчёт 2026 касса", "description": ""})
    txt = draft_rule("A", "B", [], [("доступ", -5.0, 0, 30)])
    assert "«доступ» -> «B»" in txt and "confidence ≤0,65" in txt
