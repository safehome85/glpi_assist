"""Тесты памяти коррекций (формат канонического файла сохранён)."""
import json

from assist.features.categories.corrections import (
    CorrectionStore,
    apply_corrections_to_pool,
    overlay_truth,
)


def test_add_and_contains(tmp_path):
    store = CorrectionStore(str(tmp_path / "c.json"))
    assert not store.contains(101)
    store.add(101, "Оборудование > Прочее оборудование", title="Провод", location="ALA 12")
    assert store.contains(101)
    entry = store.get(101)
    assert entry["category"] == "Оборудование > Прочее оборудование"
    assert entry["source"] == "correction"
    assert entry["corrected_at"]


def test_save_and_reload(tmp_path):
    path = str(tmp_path / "c.json")
    store = CorrectionStore(path)
    store.add(7, "Cat A", title="t")
    store.save()
    # файл читается и внешним json, и новым инстансом
    raw = json.load(open(path, encoding="utf-8"))
    assert raw["7"]["category"] == "Cat A"
    store2 = CorrectionStore(path)
    assert store2.contains(7)


def test_merge_into_pool_replaces_same_id():
    pool = [{"id": 7, "title": "старая разметка", "category": "Wrong", "location": "X"},
            {"id": 8, "title": "другая", "category": "Right"}]
    store = CorrectionStore(str(tmp_path_store()))
    store.add(7, "Correct", title="новая", location="X")
    merged = store.merge_into_pool(pool)
    by_id = {r["id"]: r for r in merged}
    assert by_id[7]["category"] == "Correct"
    assert by_id[7]["source"] == "correction"
    assert by_id[8]["category"] == "Right"


def test_apply_corrections_to_pool_empty_pool_uses_corrections_only(tmp_path):
    path = str(tmp_path / "c.json")
    store = CorrectionStore(path)
    store.add(5, "Cat", title="t", location="l", description="d")
    store.save()
    out = apply_corrections_to_pool([], path)
    assert len(out) == 1 and out[0]["id"] == 5


def test_overlay_truth_overrides_label():
    records = [{"id": 7, "category": "Wrong"}, {"id": 9, "category": "Ok"}]
    path = str(tmp_path_store())
    store = CorrectionStore(path)
    store.add(7, "Right")
    store.save()  # overlay_truth читает с диска
    fixed = overlay_truth(records, path)
    assert [r["category"] for r in fixed] == ["Right", "Ok"]


def tmp_path_store():
    import tempfile, os
    d = tempfile.mkdtemp()
    return os.path.join(d, "c.json")
