"""Этап 2.1: чистка противоречий пула."""
from assist import settings
from assist.features.categories.fewshot import norm_key, resolve_contradictions
from assist.features.categories.service import compute_prompt_hash
from test_service import make_service

A, B, C = "Системы > Платёжные системы > Kaspi", "Системы > Платёжные системы > Halyk", "Сервис > Прочее"


def rec(i, title, cat, source=""):
    return {"id": i, "title": title, "description": "", "category": cat, "source": source}


def cats(pool):
    return sorted((r["id"], r["category"]) for r in pool)


def test_norm_key_normalizes():
    assert norm_key({"title": "Касса №4!", "description": "ЁЖ 12"}) == norm_key({"title": "касса  №7", "description": "еж 99"})


def test_majority_kept():
    pool = [rec(1, "Не работает QR", A), rec(2, "не работает qr", A), rec(3, "Не работает QR", A), rec(4, "Не работает QR", B)]
    out, st = resolve_contradictions(pool, 0.6)
    assert cats(out) == [(1, A), (2, A), (3, A)]
    assert st["groups"] == 1 and st["removed"] == 1
    assert st["top_pairs"][0] == {"removed_cat": B, "kept_cat": A, "n": 1}


def test_split_group_removed():
    pool = [rec(1, "Ошибка оплаты", A), rec(2, "Ошибка оплаты", B), rec(3, "другое", C)]
    out, st = resolve_contradictions(pool, 0.6)
    assert cats(out) == [(3, C)]
    assert st["removed"] == 2


def test_singletons_and_consistent_groups_untouched():
    pool = [rec(1, "один", A), rec(2, "два", B), rec(3, "три", A), rec(4, "три", A)]
    out, st = resolve_contradictions(pool, 0.6)
    assert out == pool and st["groups"] == 0 and st["removed"] == 0


def test_share_threshold_changes_result():
    pool = [rec(1, "x", A), rec(2, "x", A), rec(3, "x", A), rec(4, "x", B), rec(5, "x", B)]  # 60% A
    assert len(resolve_contradictions(pool, 0.6)[0]) == 3
    assert len(resolve_contradictions(pool, 0.8)[0]) == 0


def test_corrections_participate_equally():
    pool = [rec(1, "x", A), rec(2, "x", B, "correction"), rec(3, "x", B, "correction")]
    out, _ = resolve_contradictions(pool, 0.6)
    assert cats(out) == [(2, B), (3, B)]


def test_set_pool_flag_off_keeps_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "POOL_RESOLVE", False)
    svc = make_service(tmp_path)
    pool = [rec(1, "x", A), rec(2, "x", B)]
    svc.set_pool(pool)
    assert svc.pool is pool


def test_set_pool_flag_on_resolves(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "POOL_RESOLVE", True)
    monkeypatch.setattr(settings, "POOL_RESOLVE_SHARE", 0.6)
    svc = make_service(tmp_path)
    svc.set_pool([rec(1, "x", A), rec(2, "x", B), rec(3, "y", C)])
    assert [r["id"] for r in svc.pool] == [3]
