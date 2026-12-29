"""A1: самообучение на реальных ошибках — override-цепочка специалиста.

Мост watchFeedback шлёт POST /feedback при смене категории после подсказки.
Ядро обязано: 1) принять коррекцию только для категории из таксономии,
2) хранить 1 коррекцию на тикет (замена, не дубликат), 3) писать событие
'feedback' с suggested/chosen И identity специалиста (заголовки прокси),
4) пул few-shot применяет коррекции (truth wins).
"""
import json

import pytest

from assist.features.categories.corrections import CorrectionStore


@pytest.fixture()
def corrections_file(tmp_path):
    return str(tmp_path / "category_corrections.json")


@pytest.fixture()
def api(client, corrections_file, monkeypatch):
    # routes.feedback берёт путь из assist.paths.CORRECTIONS_FILE
    import assist.paths
    monkeypatch.setattr(assist.paths, "CORRECTIONS_FILE", corrections_file)
    return client


def _hdr():
    return {
        "X-Assist-Token": "secret-token",
        "X-GLPI-User-Id": "4",
        "X-GLPI-User-Login": "tech",
    }


def test_feedback_writes_correction_and_event(api, corrections_file, tmp_path):
    r = api.post("/api/v1/feedback", headers=_hdr(), json={
        "ticket_id": 11, "chosen": "Системы > Сеть и Интернет",
        "suggested": "Системы > Платёжные системы > Kaspi (Каспи)",
        "title": "тема", "location": "касса 4", "description": "text",
    })
    assert r.status_code == 200
    store = CorrectionStore(corrections_file)
    assert store.contains(11)
    assert store.get(11)["category"] == "Системы > Сеть и Интернет"
    assert store.get(11)["location"] == "касса 4"


def test_feedback_replaces_correction_same_ticket(api, corrections_file):
    for chosen in ("A > B", "A > C"):
        api.post("/api/v1/feedback", headers=_hdr(),
                 json={"ticket_id": 12, "chosen": chosen, "suggested": "X"})
    store = CorrectionStore(corrections_file)
    assert store.get(12)["category"] == "A > C"  # заменил, не задублировал
    assert len(store.all()) == 1


def test_feedback_rejects_category_outside_taxonomy(api, corrections_file, monkeypatch):
    # svc.category_ids контролируем напрямую
    monkeypatch.setattr(api.app.state.svc, "category_ids",
                        {"A > B": 5, "A > C": 6}, raising=False)
    r = api.post("/api/v1/feedback", headers=_hdr(),
                 json={"ticket_id": 13, "chosen": "Мусорная категория", "suggested": "X"})
    assert r.status_code == 400
    assert not CorrectionStore(corrections_file).contains(13)


def test_feedback_allows_taxonomy_leaf_when_map_populated(api, corrections_file, monkeypatch):
    monkeypatch.setattr(api.app.state.svc, "category_ids",
                        {"A > B": 5}, raising=False)
    r = api.post("/api/v1/feedback", headers=_hdr(),
                 json={"ticket_id": 14, "chosen": "A > B", "suggested": "X"})
    assert r.status_code == 200
    assert CorrectionStore(corrections_file).contains(14)


def test_feedback_accepts_short_leaf_name_and_normalizes_to_completename(api, corrections_file, monkeypatch):
    monkeypatch.setattr(api.app.state.svc, "taxonomy",
                        ["Системы > Платёжные системы > Kaspi (Каспи)", "Сервис > Прочее"], raising=False)
    monkeypatch.setattr(api.app.state.svc, "category_ids",
                        {"Системы > Платёжные системы > Kaspi (Каспи)": 10, "Сервис > Прочее": 20}, raising=False)
    r = api.post("/api/v1/feedback", headers=_hdr(),
                 json={"ticket_id": 140, "chosen": "Kaspi (Каспи)", "suggested": "Сервис > Прочее"})
    assert r.status_code == 200
    store = CorrectionStore(corrections_file)
    assert store.contains(140)
    assert store.get(140)["category"] == "Системы > Платёжные системы > Kaspi (Каспи)"


def test_feedback_enriches_empty_title_and_description_from_glpi_and_updates_pool(api, corrections_file, monkeypatch):
    class DummyClient:
        def get_ticket(self, tid):
            assert tid == 141
            return {
                "id": 141,
                "name": "Касса №2",
                "content": "<p>Не печатает <b>принтер чеков</b></p>",
                "locations_id": "ALA 5",
            }

    svc = api.app.state.svc
    monkeypatch.setattr(svc, "client", DummyClient(), raising=False)
    monkeypatch.setattr(svc, "corrections_path", corrections_file, raising=False)
    monkeypatch.setattr(svc, "pool", [{"id": 1, "title": "старая", "description": "д", "category": "Сервис > Прочее"}], raising=False)

    r = api.post("/api/v1/feedback", headers=_hdr(), json={
        "ticket_id": 141,
        "chosen": "Оборудование > Кассовое оборудование > Принтер чеков",
        "suggested": "Сервис > Прочее",
        "title": "",
        "location": "",
        "description": "",
    })
    assert r.status_code == 200
    store = CorrectionStore(corrections_file)
    saved = store.get(141)
    assert saved["title"] == "Касса №2"
    assert saved["description"] == "Не печатает принтер чеков"
    assert saved["location"] == "ALA 5"
    by_id = {item["id"]: item for item in svc.pool}
    assert 141 in by_id
    assert by_id[141]["title"] == "Касса №2"
    assert by_id[141]["source"] == "correction"


def test_feedback_event_carries_user_identity(api, tmp_path):
    api.post("/api/v1/feedback", headers=_hdr(),
             json={"ticket_id": 15, "chosen": "A > B", "suggested": "X"})
    from assist import storage
    events = [e for e in storage.event_type_counts(str(tmp_path / "fake.sqlite3"), days=1).items()]
    # точную структуру payload проверяем через события
    db = str(tmp_path / "fake.sqlite3")
    import sqlite3
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT payload FROM events WHERE type='feedback'").fetchone()
    payload = json.loads(row[0])
    assert payload["user_login"] == "tech"
    assert payload["user_id"] == 4
    assert payload["suggested"] == "X"
    assert payload["chosen"] == "A > B"


def test_apply_corrections_to_pool_truth_wins(corrections_file):
    from assist.features.categories.corrections import apply_corrections_to_pool
    store = CorrectionStore(corrections_file)
    store.add(11, "A > C")
    store.save()
    pool = [{"id": 11, "category": "A > B", "text": "t"}, {"id": 99, "category": "Z", "text": "z"}]
    merged = apply_corrections_to_pool(pool, corrections_file)
    assert merged[0]["category"] == "A > C"  # truth wins
    assert merged[1]["category"] == "Z"      # без коррекции не тронут


def test_events_payload_includes_identity(api, tmp_path):
    from assist import storage
    api.post("/api/v1/events", headers=_hdr(),
             json={"ticket_id": 16, "type": "human_override",
                   "predicted": "X", "actual": "A > B"})
    db = str(tmp_path / "fake.sqlite3")
    import sqlite3
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT payload FROM events WHERE type='human_override'").fetchone()
    payload = json.loads(row[0])
    assert payload["user_login"] == "tech"
    assert payload["user_id"] == 4
