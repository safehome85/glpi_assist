"""Тесты CategoriesService: prompt_hash, дедуп, кэш, reconcile (фейк-клиент)."""
import threading
import time

import pytest

from assist.features.categories.service import CategoriesService, compute_prompt_hash


TAXONOMY = [
    "Системы > Платёжные системы > Kaspi",
    "Системы > Платёжные системы",
    "Сервис > Прочее",
]


class FakeClient:
    def __init__(self, ticket=None, categories=None):
        self._ticket = ticket or {}
        self._categories = categories or []
        self.base_url = "http://fake-glpi"
        self.get_ticket_calls = []

    def get_ticket(self, ticket_id):
        self.get_ticket_calls.append(ticket_id)
        return self._ticket

    def fetch_all_items(self, itemtype, **kwargs):
        if itemtype == "ITILCategory":
            return list(self._categories)
        return []


class FakeLLM:
    def __init__(self, response='{"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.93, "type": "2", "type_confidence": 0.8, "alternatives": ["Сервис > Прочее"], "reason": "qr-оплата"}'):
        self.response = response
        self.calls = 0

    def complete(self, messages, **kwargs):
        self.calls += 1
        return self.response


def make_service(tmp_path, client=None, llm=None, taxonomy=None):
    return CategoriesService(
        client=client or FakeClient(),
        llm=llm or FakeLLM(),
        db_path=str(tmp_path / "t.sqlite3"),
        taxonomy=taxonomy or TAXONOMY,
        corrections_path=str(tmp_path / "corrections.json"),
        parent_set={"Системы > Платёжные системы"},
        pool_parquet="",
        group_filter="первой линии",
        model_label="fake-model",
    )


def test_compute_prompt_hash_changes_with_rules(tmp_path):
    rules = tmp_path / "rules.txt"
    rules.write_text("правило 1", encoding="utf-8")
    h1 = compute_prompt_hash("m", str(rules), ["A"])
    h2 = compute_prompt_hash("m", str(rules), ["A"])
    assert h1 == h2  # стабилен
    rules.write_text("правило 2", encoding="utf-8")
    assert compute_prompt_hash("m", str(rules), ["A"]) != h1  # правка правил меняет hash
    assert compute_prompt_hash("m2", str(rules), ["A"]) != compute_prompt_hash("m", str(rules), ["A"])


def test_predict_ticket_full_flow(tmp_path):
    svc = make_service(tmp_path)
    res = svc.predict_ticket(
        title="Не проходит оплата Kaspi QR",
        description="Касса №4, оплата не проходит",
        location="ALA 12",
        ticket_id=77,
    )
    assert res["category"] == "Системы > Платёжные системы > Kaspi"
    assert not res["needs_review"]
    assert res["model"] == "fake-model"


def test_suggest_by_id_caches_and_events(tmp_path):
    client = FakeClient(ticket={
        "id": 55, "name": "Не работает Kaspi",
        "content": "оплата не проходит", "locations_id": "ALA 3",
        "groups_id_recipient": "первой линии", "users_id_requester": "Иванов И",
    })
    svc = make_service(tmp_path, client=client)
    out = svc.suggest_by_id(55)
    assert out["found"] is True
    assert out["category"]
    # кэш записан (needs_review=False) и повтор отдаёт из кэша без второго вызова LLM
    llm = svc.llm
    calls_after_first = llm.calls
    out2 = svc.suggest_by_id(55)
    assert out2["found"] is True and out2["category"] == out["category"]
    assert llm.calls == calls_after_first
    from assist import storage
    counts = storage.event_type_counts(svc.db_path, 7)
    assert counts.get("predicted") == 1
    # этап 1: показанная подсказка попала в журнал served
    served = storage.latest_served(svc.db_path, 55)
    assert served and served["category"] == out["category"] and served["source"] == "interactive"


def test_suggest_by_id_ticket_not_found(tmp_path):
    client = FakeClient(ticket=None)
    svc = make_service(tmp_path, client=client)
    out = svc.suggest_by_id(999)
    assert out == {"found": False, "error": "заявка не найдена", "status": 404}


def test_suggest_by_id_inflight_dedup(tmp_path):
    slow_llm_response = '{"category": "Сервис > Прочее", "confidence": 0.9}'

    class SlowLLM(FakeLLM):
        def complete(self, messages, **kw):
            self.calls += 1
            time.sleep(0.4)
            return slow_llm_response

    svc = make_service(tmp_path, llm=SlowLLM(), client=FakeClient(ticket={"id": 66, "name": "Тема", "content": "описание с деталями принтера"}))
    results = []

    def worker():
        results.append(svc.suggest_by_id(66))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); time.sleep(0.05); t2.start()
    t1.join(); t2.join()
    assert len(results) == 2
    assert all(r["found"] for r in results)
    # оба потока дождались ОДНОГО расчёта: LLM вызван один раз
    assert svc.llm.calls == 1


def test_reconcile_writes_correction_on_mismatch(tmp_path):
    client = FakeClient(ticket={
        "id": 88, "name": "Тема",
        "content": "текст заявки принтер касса",
        "itilcategories_id": "Сервис > Прочее",
        "locations_id": "ALA 1",
    })
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(88, {
        "category": "Системы > Платёжные системы > Kaspi",
        "confidence": 0.95, "alternatives": [], "reason": "", "needs_review": False, "model": "m",
    })
    from assist import storage
    storage.log_event(svc.db_path, 88, "shown", {})
    stats = svc.reconcile_once()
    assert stats["checked"] == 1
    assert stats["mismatches"] == 1
    counts = storage.event_type_counts(svc.db_path, 7)
    assert counts.get("mismatch") == 1
    # коррекция записана в файл
    import json
    corr = json.load(open(svc.corrections_path, encoding="utf-8"))
    assert corr["88"]["category"] == "Сервис > Прочее"
    # повторный reconcile не плодит дубль коррекции
    svc.reconcile_once()
    corr2 = json.load(open(svc.corrections_path, encoding="utf-8"))
    assert len(corr2) == len(corr)
    # T8: событие mismatch тоже не дублируется
    assert storage.event_type_counts(svc.db_path, 7).get("mismatch") == 1


def test_reconcile_no_mismatch_when_leaf_equal(tmp_path):
    client = FakeClient(ticket={
        "id": 89, "name": "Т", "content": "текст с деталями",
        "itilcategories_id": "Kaspi",  # лист pred = 'Kaspi'
        "locations_id": "",
    })
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(89, {
        "category": "Системы > Платёжные системы > Kaspi",
        "confidence": 0.95, "alternatives": [], "reason": "", "needs_review": False, "model": "m",
    })
    from assist import storage
    storage.log_event(svc.db_path, 89, "applied", {})
    stats = svc.reconcile_once()
    assert stats == {"checked": 1, "mismatches": 0}


def test_reconcile_no_mismatch_when_full_completename_equal(tmp_path):
    client = FakeClient(ticket={
        "id": 90, "name": "Т", "content": "текст с деталями",
        "itilcategories_id": "Системы > Платёжные системы > Kaspi",
        "locations_id": "",
    })
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(90, {
        "category": "Системы > Платёжные системы > Kaspi",
        "confidence": 0.95, "alternatives": [], "reason": "", "needs_review": False, "model": "m",
    })
    from assist import storage
    storage.log_event(svc.db_path, 90, "shown", {})
    stats = svc.reconcile_once()
    assert stats == {"checked": 1, "mismatches": 0}


def test_refresh_category_ids_uses_completename_and_attaches_ids(tmp_path):
    client = FakeClient(categories=[
        {"id": 10, "name": "Kaspi", "completename": "Системы > Платёжные системы > Kaspi", "is_active": 1},
        {"id": 20, "name": "Прочее", "completename": "Сервис > Прочее", "is_active": "1"},
        {"id": 99, "name": "Архивная", "completename": "Сервис > Архивная", "is_active": 0},
    ])
    svc = make_service(tmp_path, client=client)
    count = svc.refresh_category_ids()
    assert count >= 2
    assert "Сервис > Архивная" not in svc.category_ids
    attached = svc.attach_ids({
        "category": "Системы > Платёжные системы > Kaspi",
        "alternatives": ["Сервис > Прочее"],
    })
    assert attached["category_id"] == 10
    assert attached["alternative_ids"] == [20]


def test_suggest_by_id_recomputes_when_prompt_hash_changed(tmp_path):
    from assist import storage
    client = FakeClient(ticket={
        "id": 55, "name": "Не работает Kaspi",
        "content": "оплата не проходит на кассе", "locations_id": "ALA 3",
    })
    svc = make_service(tmp_path, client=client)
    storage.cache_prediction(svc.db_path, 55, "old_stale_hash", {
        "category": "Сервис > Прочее", "confidence": 0.88,
        "alternatives": [], "reason": "старое", "needs_review": False, "model": "old",
    })
    out = svc.suggest_by_id(55)
    assert out["found"] is True
    assert out["category"] == "Системы > Платёжные системы > Kaspi"
    assert svc.llm.calls == 1


def test_suggest_by_id_inflight_shares_needs_review_result_without_503(tmp_path):
    low_conf_response = '{"category": "Сервис > Прочее", "confidence": 0.4, "reason": "мало данных"}'

    class SlowLowConfLLM(FakeLLM):
        def complete(self, messages, **kw):
            self.calls += 1
            time.sleep(0.3)
            return low_conf_response

    svc = make_service(
        tmp_path,
        llm=SlowLowConfLLM(),
        client=FakeClient(ticket={"id": 67, "name": "Тема", "content": "описание принтера кассы"}),
    )
    results = []

    def worker():
        results.append(svc.suggest_by_id(67))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); time.sleep(0.05); t2.start()
    t1.join(); t2.join()
    assert len(results) == 2
    assert all(r.get("found") is True for r in results)
    assert all(r.get("needs_review") is True for r in results)
    assert svc.llm.calls == 1


def test_poller_does_not_cache_needs_review_in_db(tmp_path, monkeypatch):
    from assist import storage
    from assist.features.categories import service as svc_mod

    monkeypatch.setattr(
        svc_mod,
        "search_tickets_without_category",
        lambda client, since, start, end, group_filter="": [
            {"2": "701", "1": "не работает", "21": "нужно это", "7": ""},
        ],
    )
    monkeypatch.setattr(svc_mod, "fetch_followups_batch", lambda client, ids: {})
    svc = make_service(tmp_path)
    done = svc.poller_once()
    assert done == 0
    assert storage.get_cached(svc.db_path, 701) is None


def test_poller_processes_batch_in_parallel(tmp_path, monkeypatch):
    from assist.features.categories import service as svc_mod

    class DelayedLLM(FakeLLM):
        def complete(self, messages, **kw):
            self.calls += 1
            time.sleep(0.25)
            return self.response

    monkeypatch.setattr(
        svc_mod,
        "search_tickets_without_category",
        lambda client, since, start, end, group_filter="": [
            {"2": str(800 + i), "1": f"Касса {i} не работает Kaspi", "21": "оплата QR не проходит", "7": ""}
            for i in range(3)
        ],
    )
    monkeypatch.setattr(svc_mod, "fetch_followups_batch", lambda client, ids: {})
    monkeypatch.setenv("ASSIST_POLLER_WORKERS", "3")
    svc = make_service(tmp_path, llm=DelayedLLM())
    t0 = time.time()
    done = svc.poller_once()
    elapsed = time.time() - t0
    assert done == 3
    # Последовательно заняло бы >= 0.75с + 0.6с sleep = 1.35с; параллельно на 3 потоках < 0.65с
    assert elapsed < 0.65, f"Поллер работал последовательно: {elapsed:.2f}s"



# ---------------------------------------------------------------- T2: лимит пересчётов needs_review
def _review_setup(tmp_path, monkeypatch, desc_box):
    from types import SimpleNamespace
    from assist.features.categories import service as svc_mod

    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(svc_mod, "time", SimpleNamespace(time=lambda: clock["t"], sleep=time.sleep))
    monkeypatch.setattr(
        svc_mod, "search_tickets_without_category",
        lambda client, since, start, end, group_filter="": [
            {"2": "901", "1": "Касса не работает Kaspi", "21": desc_box["d"], "7": ""}],
    )
    monkeypatch.setattr(svc_mod, "fetch_followups_batch", lambda client, ids: {})
    low = FakeLLM(response='{"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.2, "type": "2", "type_confidence": 0.8, "alternatives": [], "reason": "?"}')
    return make_service(tmp_path, llm=low), clock


def test_poller_needs_review_attempts_limited(tmp_path, monkeypatch):
    box = {"d": "оплата QR не проходит"}
    svc, clock = _review_setup(tmp_path, monkeypatch, box)
    for _ in range(3):
        svc.poller_once()
        clock["t"] += 5 * 3600  # дольше любой паузы (макс. 4ч)
    assert svc.llm.calls == 3
    for _ in range(3):
        svc.poller_once()
        clock["t"] += 5 * 3600
    assert svc.llm.calls == 3  # текст не менялся — LLM больше не вызывается


def test_poller_backoff_grows(tmp_path, monkeypatch):
    box = {"d": "оплата QR не проходит"}
    svc, clock = _review_setup(tmp_path, monkeypatch, box)
    svc.poller_once()
    assert svc.llm.calls == 1
    clock["t"] += 600  # < 15 мин
    svc.poller_once()
    assert svc.llm.calls == 1
    clock["t"] += 400  # > 15 мин
    svc.poller_once()
    assert svc.llm.calls == 2
    assert svc._review_state[901]["attempts"] == 2


def test_poller_text_change_resets_attempts(tmp_path, monkeypatch):
    box = {"d": "оплата QR не проходит"}
    svc, clock = _review_setup(tmp_path, monkeypatch, box)
    for _ in range(4):
        svc.poller_once()
        clock["t"] += 5 * 3600
    assert svc.llm.calls == 3
    box["d"] = "оплата QR не проходит, добавили детали: касса 4"
    svc.poller_once()
    assert svc.llm.calls == 4


def test_review_state_cleaned_after_window(tmp_path, monkeypatch):
    box = {"d": "оплата QR не проходит"}
    svc, clock = _review_setup(tmp_path, monkeypatch, box)
    svc.poller_once()
    assert 901 in svc._review_state
    clock["t"] += 10 * 24 * 3600
    svc._review_cleanup(clock["t"])
    assert 901 not in svc._review_state


def test_predict_ticket_cleans_html_for_llm(tmp_path):
    class SpyLLM(FakeLLM):
        def complete(self, messages, **kw):
            self.prompt = messages[-1]["content"] if isinstance(messages, list) else str(messages)
            return super().complete(messages, **kw)

    llm = SpyLLM()
    svc = make_service(tmp_path, llm=llm)
    svc.predict_ticket(title="Касса", description="<p>Не работает <b>касса</b> Kaspi</p>", ticket_id=5,
                       followups="&lt;p&gt;ответ&lt;/p&gt;")
    assert "<p>" not in llm.prompt and "<b>" not in llm.prompt and "&lt;" not in llm.prompt
    assert "Не работает касса Kaspi" in llm.prompt


def test_has_event_payload_match(tmp_path):
    from assist import storage
    db = str(tmp_path / "e.sqlite3")
    storage.init_db(db)
    storage.log_event(db, 5, "mismatch", {"predicted": "A", "chosen": "B", "x": 1})
    assert storage.has_event(db, 5, "mismatch")
    assert storage.has_event(db, 5, "mismatch", {"predicted": "A", "chosen": "B"})
    assert not storage.has_event(db, 5, "mismatch", {"predicted": "A", "chosen": "C"})
    assert not storage.has_event(db, 6, "mismatch")


def test_reconcile_writes_reconciled_event_once_with_top3(tmp_path):
    from assist import storage

    client = FakeClient(ticket={"id": 90, "name": "Тема", "content": "текст", "itilcategories_id": "Сервис > Прочее",
                                "status": 6})
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(90, {
        "category": "Системы > Платёжные системы > Kaspi", "confidence": 0.9,
        "alternatives": ["Сервис > Прочее"], "reason": "", "needs_review": False, "model": "m",
    })
    storage.log_event(svc.db_path, 90, "shown", {})
    svc.reconcile_once()
    svc.reconcile_once()
    st = storage.reconciled_stats(svc.db_path, 7)
    assert (st["n"], st["top1"], st["top3"]) == (1, 0, 1)
    assert (st["n_auto"], st["top1_auto"]) == (1, 0)
    assert storage.event_type_counts(svc.db_path, 7).get("reconciled") == 1
    # сверенная заявка больше не запрашивается из GLPI
    assert client.get_ticket_calls == [90]


def test_reconcile_uses_served_including_needs_review(tmp_path):
    """Этап 1: неуверенная подсказка (не попала в кэш) тоже сверяется, с пометкой auto=False."""
    from assist import storage
    import json as _json

    client = FakeClient(ticket={"id": 91, "name": "Т", "content": "текст", "status": 5,
                                "itilcategories_id": "Системы > Платёжные системы > Kaspi"})
    svc = make_service(tmp_path, client=client)
    svc._log_served(91, {"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.55,
                         "alternatives": [], "needs_review": True, "model": "m+nothink"}, "interactive")
    storage.log_event(svc.db_path, 91, "shown", {})
    svc.reconcile_once()
    st = storage.reconciled_stats(svc.db_path, 7)
    assert (st["n"], st["top1"], st["n_auto"], st["n_manual"], st["top1_manual"]) == (1, 1, 0, 1, 1)
    with storage.closing(storage.connect(svc.db_path)) as conn:
        p = _json.loads(conn.execute("SELECT payload FROM events WHERE type='reconciled'").fetchone()[0])
    assert p["src"] == "served" and p["model"] == "m+nothink" and p["auto"] is False


def test_reconcile_served_wins_over_older_cache(tmp_path):
    from assist import storage

    client = FakeClient(ticket={"id": 92, "name": "Т", "content": "текст", "status": 6,
                                "itilcategories_id": "Сервис > Прочее"})
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(92, {"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.9,
                               "alternatives": [], "reason": "", "needs_review": False, "model": "m"})
    svc._log_served(92, {"category": "Сервис > Прочее", "confidence": 0.6, "alternatives": [],
                         "needs_review": True, "model": "m"}, "interactive")
    storage.log_event(svc.db_path, 92, "shown", {})
    stats = svc.reconcile_once()
    assert stats["mismatches"] == 0
    assert storage.reconciled_stats(svc.db_path, 7)["top1"] == 1


def test_reconcile_type_only_difference_is_not_mismatch(tmp_path):
    """Q16: тип в GLPI почти всегда «Инцидент» по умолчанию — не считаем расхождением."""
    from assist import storage

    client = FakeClient(ticket={"id": 93, "name": "Т", "content": "текст", "status": 6, "type": 1,
                                "itilcategories_id": "Системы > Платёжные системы > Kaspi"})
    svc = make_service(tmp_path, client=client)
    svc.predict_and_cache(93, {"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.9,
                               "alternatives": [], "reason": "", "needs_review": False, "model": "m",
                               "ticket_type": "2"})
    storage.log_event(svc.db_path, 93, "shown", {})
    stats = svc.reconcile_once()
    assert stats["mismatches"] == 0
    assert not storage.event_type_counts(svc.db_path, 7).get("mismatch")


def test_reconcile_waits_until_solved(tmp_path):
    from assist import storage

    client = FakeClient(ticket={"id": 94, "name": "Т", "content": "текст", "status": 2,
                                "itilcategories_id": "Сервис > Прочее"})
    svc = make_service(tmp_path, client=client)
    svc._log_served(94, {"category": "Сервис > Прочее", "confidence": 0.9, "alternatives": [],
                         "needs_review": False, "model": "m"}, "poller")
    storage.log_event(svc.db_path, 94, "shown", {})
    svc.reconcile_once()
    assert not storage.event_type_counts(svc.db_path, 7).get("reconciled")
    client._ticket["status"] = 5
    svc.reconcile_once()
    assert storage.event_type_counts(svc.db_path, 7).get("reconciled") == 1


def test_suggest_needs_review_cached_until_text_changes(tmp_path):
    """T11: неуверенный результат не пересчитывается, пока текст заявки не изменился."""
    low = '{"category": "Сервис > Прочее", "confidence": 0.4, "reason": "мало данных"}'
    client = FakeClient(ticket={"id": 71, "name": "Тема", "content": "описание принтера кассы"})
    svc = make_service(tmp_path, client=client, llm=FakeLLM(response=low))
    a = svc.suggest_by_id(71)
    b = svc.suggest_by_id(71)
    assert a["needs_review"] and b["needs_review"] and b["found"] is True
    assert svc.llm.calls == 1
    client._ticket = {"id": 71, "name": "Тема", "content": "описание принтера кассы, добавили детали"}
    svc.suggest_by_id(71)
    assert svc.llm.calls == 2


def test_kb_cache_ttl_env_default_and_no_refetch():
    from assist.features.categories import solutions

    assert solutions.KB_TTL_SEC == 1800
    solutions.clear_kb_cache()

    class KB:
        calls = 0

        def get_knowbase_items(self):
            self.calls += 1
            return [{"id": 1, "name": "a", "answer": "b"}]

    c = KB()
    solutions.get_cached_kb(c)
    solutions.get_cached_kb(c)
    assert c.calls == 1
    solutions.clear_kb_cache()
