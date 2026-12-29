"""Тесты таксономии и хранилища."""
import json

import pytest

from assist import storage
from assist.features.categories.taxonomy import SEPARATOR, is_parent, load_taxonomy, parent_categories


# ---------------------------------------------------------------- taxonomy

def test_parent_categories():
    cats = ["A", "A > B", "A > B > C", "D"]
    parents = parent_categories(cats)
    assert parents == {"A", "A > B"}


def test_is_parent():
    cats = ["A", "A > B"]
    assert is_parent("A", cats)
    assert not is_parent("A > B", cats)
    assert not is_parent("", cats)


def test_load_taxonomy_real_file():
    cats = load_taxonomy()
    assert len(cats) == 161
    assert all(SEPARATOR not in c or " > " in c for c in cats[:5])


def test_load_taxonomy_missing_raises(tmp_path):
    from assist.features.categories.taxonomy import TaxonomyError

    with pytest.raises(TaxonomyError):
        load_taxonomy(str(tmp_path / "nope.json"))


# ---------------------------------------------------------------- storage

def test_init_and_cache_roundtrip(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    storage.init_db(db)
    storage.cache_prediction(db, 1, "h1", {
        "category": "Cat > Leaf", "confidence": 0.9, "alternatives": ["A", "B"],
        "reason": "r", "needs_review": False, "model": "m",
    })
    got = storage.get_cached(db, 1)
    assert got["category"] == "Cat > Leaf"
    assert got["alternatives"] == ["A", "B"]
    assert got["needs_review"] is False


def test_get_cached_prefers_newest(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    storage.init_db(db)
    storage.cache_prediction(db, 1, "h1", {"category": "Old", "confidence": 0.5, "alternatives": [], "reason": "", "needs_review": True, "model": "m"})
    import time
    time.sleep(1.1)  # created_at с точностью до секунды
    storage.cache_prediction(db, 1, "h2", {"category": "New", "confidence": 0.9, "alternatives": [], "reason": "", "needs_review": False, "model": "m"})
    got = storage.get_cached(db, 1)
    assert got["category"] == "New"


def test_fresh_known_ids_filters_by_hash(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    storage.init_db(db)
    storage.cache_prediction(db, 1, "h1", {"category": "C", "confidence": 1, "alternatives": [], "reason": "", "needs_review": False, "model": "m"})
    storage.cache_prediction(db, 2, "h2", {"category": "C", "confidence": 1, "alternatives": [], "reason": "", "needs_review": False, "model": "m"})
    assert storage.fresh_known_ids(db, "h1", 24) == {1}
    assert 2 in storage.fresh_known_ids(db, "h2", 24)


def test_events_counts_and_recent(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    storage.init_db(db)
    storage.log_event(db, 5, "shown", {"n": 3})
    storage.log_event(db, 5, "applied", {})
    storage.log_event(db, 6, "shown", {})
    assert storage.event_type_counts(db, 7) == {"shown": 2, "applied": 1}
    assert sorted(storage.recent_event_ticket_ids(db, ["shown", "applied"], 7)) == [5, 6]


def test_cleanup_old_predictions(tmp_path):
    db = str(tmp_path / "t.sqlite3")
    storage.init_db(db)
    storage.cache_prediction(db, 1, "h1", {"category": "C", "confidence": 1, "alternatives": [], "reason": "", "needs_review": False, "model": "m"})
    # подделываем дату старше 14 дней
    with storage.connect(db) as conn:
        conn.execute("UPDATE predictions SET created_at = '2020-01-01T00:00:00'")
        conn.commit()
    assert storage.cleanup_old_predictions(db, 14) == 1
    assert storage.count_predictions(db) == 0
