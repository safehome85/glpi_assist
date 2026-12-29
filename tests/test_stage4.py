"""Этап 4: кэш неуверенных результатов, choices/choice_mode, выбор специалиста → метки, статистика."""
import json

from assist import settings, storage
from assist.features.categories import service as svc_mod
from assist.features.categories.service import compute_prompt_hash
from test_service import FakeClient, FakeLLM, make_service

TAX = [
    "Системы > Платёжные системы > Kaspi",
    "Системы > Платёжные системы > Halyk",
    "Оборудование > Кассовое оборудование > Касса",
    "Сервис > Прочее",
    "Системы > Платёжные системы",   # родитель
]
KASPI, HALYK, KASSA, OTHER = TAX[0], TAX[1], TAX[2], TAX[3]


def svc_with(tmp_path, client=None, llm=None):
    s = make_service(tmp_path, client=client, llm=llm, taxonomy=TAX)
    s.category_ids = {KASPI: 11, HALYK: 12, KASSA: 13, OTHER: 14}
    return s


def unsure_llm(conf=0.55):
    return FakeLLM(json.dumps({"category": KASPI, "confidence": conf, "alternatives": [HALYK, KASSA, OTHER],
                               "type": "1", "reason": "r"}))


def poller_setup(monkeypatch):
    monkeypatch.setattr(svc_mod, "search_tickets_without_category", lambda client, since, start, end, group_filter="": [
        {"2": "701", "1": "не проходит оплата kaspi qr", "21": "касса 4, оплата не проходит", "7": ""}])
    monkeypatch.setattr(svc_mod, "fetch_followups_batch", lambda client, ids: {})


# ------------------------------------------------------------ 4.1: кэш неуверенных
def test_flag_off_unsure_not_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", False)
    poller_setup(monkeypatch)
    s = svc_with(tmp_path, llm=unsure_llm())
    s.poller_once()
    assert storage.get_cached(s.db_path, 701) is None
    assert storage.latest_served(s.db_path, 701) is None


def test_flag_on_unsure_cached_served_and_rechecked(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    poller_setup(monkeypatch)
    s = svc_with(tmp_path, llm=unsure_llm())
    assert s.poller_once() == 0                     # «готовых уверенных» нет
    c = storage.get_cached(s.db_path, 701, prompt_hash=s.prompt_hash)
    assert c and c["needs_review"] is True and c["category"] == KASPI   # needs_review сохранён и отдаётся
    assert storage.latest_served(s.db_path, 701)["needs_review"] is True
    # перепроверка сохраняется: неуверенный не считается «известным»
    assert 701 not in storage.fresh_known_ids(s.db_path, s.prompt_hash, 24, only_confident=True)
    assert 701 in storage.fresh_known_ids(s.db_path, s.prompt_hash, 24)
    assert s._review_state[701]["attempts"] == 1


def test_recheck_replaces_unsure_with_confident(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    poller_setup(monkeypatch)
    s = svc_with(tmp_path, llm=unsure_llm())
    s.poller_once()
    s.llm = FakeLLM(json.dumps({"category": KASPI, "confidence": 0.95, "alternatives": [], "type": "1", "reason": "r"}))
    s._review_state[701]["next_ts"] = 0.0
    assert s.poller_once() == 1
    c = storage.get_cached(s.db_path, 701, prompt_hash=s.prompt_hash)
    assert c["needs_review"] is False and c["confidence"] == 0.95
    assert 701 in storage.fresh_known_ids(s.db_path, s.prompt_hash, 24, only_confident=True)


def test_suggest_by_id_returns_unsure_poller_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    s = svc_with(tmp_path, client=FakeClient(ticket={"id": 5}))
    s.predict_and_cache(5, {"category": KASPI, "confidence": 0.6, "alternatives": [HALYK], "needs_review": True,
                            "model": "m", "reason": ""})
    r = s.suggest_by_id(5)
    assert r["found"] and r["needs_review"] is True and r["category"] == KASPI   # без вызова GLPI/LLM
    assert s.client.get_ticket_calls == []


# ------------------------------------------------------------ choices / choice_mode
def test_choices_up_to_3_unique_leaves_with_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_THRESHOLD", 0.9)
    monkeypatch.setattr(settings, "CHOICE_MAX", 3)
    s = svc_with(tmp_path)
    r = s.attach_ids({"category": KASPI, "confidence": 0.8,
                      "alternatives": [KASPI, "Системы > Платёжные системы", HALYK, "Нет такой", KASSA, OTHER],
                      "needs_review": False})
    assert [c["category"] for c in r["choices"]] == [KASPI, HALYK, KASSA]   # без дублей, родителя и чужой категории
    assert [c["category_id"] for c in r["choices"]] == [11, 12, 13]
    assert r["choice_mode"] is True


def test_choice_max_setting(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_MAX", 4)
    s = svc_with(tmp_path)
    r = s.attach_ids({"category": KASPI, "confidence": 0.5, "alternatives": [HALYK, KASSA, OTHER], "needs_review": True})
    assert len(r["choices"]) == 4
    monkeypatch.setattr(settings, "CHOICE_MAX", 2)
    assert len(s.attach_ids({"category": KASPI, "confidence": 0.5, "alternatives": [HALYK, KASSA]})["choices"]) == 2


def test_choice_mode_threshold_and_single_option(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_THRESHOLD", 0.9)
    s = svc_with(tmp_path)
    sure = s.attach_ids({"category": KASPI, "confidence": 0.95, "alternatives": [HALYK], "needs_review": False})
    assert sure["choice_mode"] is False and len(sure["choices"]) == 2
    edge = s.attach_ids({"category": KASPI, "confidence": 0.9, "alternatives": [HALYK], "needs_review": False})
    assert edge["choice_mode"] is False                                  # порог строгий: conf < 0.9
    lonely = s.attach_ids({"category": KASPI, "confidence": 0.5, "alternatives": [], "needs_review": True})
    assert lonely["choice_mode"] is False                                # из одного варианта выбора нет


def test_flag_off_no_choice_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", False)
    r = svc_with(tmp_path).attach_ids({"category": KASPI, "confidence": 0.5, "alternatives": [HALYK], "needs_review": True})
    assert "choices" not in r and "choice_mode" not in r


def test_choice_threshold_defaults_to_confidence_threshold():
    assert settings.CHOICE_MAX == 3 and settings.CACHE_UNSURE is False
    assert settings.CHOICE_THRESHOLD == settings.CONFIDENCE_THRESHOLD


def test_manifest_panel_only_when_flag_on(monkeypatch):
    from assist.bridge.routes import _manifest
    monkeypatch.setattr(settings, "ASSISTANT_TOKEN", "t")
    monkeypatch.setattr(settings, "CACHE_UNSURE", False)
    assert "choice_threshold" not in _manifest(None)["panel"] and "conf_threshold" in _manifest(None)["panel"]
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_THRESHOLD", 0.9)
    p = _manifest(None)["panel"]
    assert p["choice_threshold"] == 0.9 and p["choice_max"] == 3 and "conf_threshold" in p


def test_hash_depends_on_cache_unsure(tmp_path, monkeypatch):
    rules = tmp_path / "r.txt"
    rules.write_text("r", encoding="utf-8")
    base = compute_prompt_hash("m", str(rules), ["A"])
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    assert compute_prompt_hash("m", str(rules), ["A"]) != base
    monkeypatch.setattr(settings, "CACHE_UNSURE", False)
    assert compute_prompt_hash("m", str(rules), ["A"]) == base


# ------------------------------------------------------------ 4.3: выбор → метки, сверка
def solved_client(cat, tid):
    return FakeClient(ticket={"id": tid, "name": "Тема", "content": "текст заявки", "itilcategories_id": cat,
                              "status": 5, "locations_id": "ALA 1"})


def corr(s):
    try:
        return json.load(open(s.corrections_path, encoding="utf-8"))
    except OSError:
        return {}


def served_unsure(s, tid, conf=0.6):
    s._log_served(tid, {"category": KASPI, "confidence": conf, "alternatives": [HALYK, KASSA], "needs_review": conf < 0.7,
                        "model": "m"}, "poller")
    storage.log_event(s.db_path, tid, "shown", {})


def test_choice_matching_final_category_writes_choice_label(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_THRESHOLD", 0.9)
    s = svc_with(tmp_path, client=solved_client(HALYK, 61))
    served_unsure(s, 61)
    storage.log_event(s.db_path, 61, "choice", {"options": [KASPI, HALYK, KASSA], "chosen_index": 1, "chosen": HALYK})
    s.reconcile_once()
    c = corr(s)["61"]
    assert c["category"] == HALYK and c["source"] == "choice"
    st = storage.reconciled_stats(s.db_path, 7)
    assert (st["n_choice"], st["top1_choice"], st["top3_choice"], st["n_auto"], st["n_manual"]) == (1, 0, 1, 0, 0)


def test_choice_equal_to_top1_also_labelled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    s = svc_with(tmp_path, client=solved_client(KASPI, 62))
    served_unsure(s, 62)
    storage.log_event(s.db_path, 62, "choice", {"options": [KASPI, HALYK], "chosen_index": 0, "chosen": KASPI})
    s.reconcile_once()
    assert corr(s)["62"]["source"] == "choice"


def test_choice_then_changed_trusts_final_glpi_category(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    s = svc_with(tmp_path, client=solved_client(OTHER, 63))     # выбрал Halyk, финал — «Прочее»
    served_unsure(s, 63)
    storage.log_event(s.db_path, 63, "choice", {"options": [KASPI, HALYK], "chosen_index": 1, "chosen": HALYK})
    s.reconcile_once()
    c = corr(s)["63"]
    assert c["category"] == OTHER and c["source"] == "correction"   # обычная автокоррекция по финалу, не «choice»


def test_other_option_does_not_write_choice_label(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    s = svc_with(tmp_path, client=solved_client(KASPI, 64))
    served_unsure(s, 64)
    storage.log_event(s.db_path, 64, "choice", {"options": [KASPI, HALYK], "chosen_index": -1, "chosen": None})
    s.reconcile_once()
    assert "64" not in corr(s)                                      # финал совпал с top1, «другое» — метки нет
    assert storage.reconciled_stats(s.db_path, 7)["n_choice"] == 1  # но заявка считается «выбором»


def test_choice_label_not_before_solved(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    c = FakeClient(ticket={"id": 65, "name": "Т", "content": "т", "itilcategories_id": HALYK, "status": 2})
    s = svc_with(tmp_path, client=c)
    served_unsure(s, 65)
    storage.log_event(s.db_path, 65, "choice", {"options": [KASPI, HALYK], "chosen_index": 1, "chosen": HALYK})
    s.reconcile_once()
    assert corr(s)["65"]["source"] == "correction"   # не решена: метка «choice» ещё не ставится (обычное расхождение)


def test_choice_source_not_boosted_in_pool(tmp_path):
    from assist.features.categories.corrections import CorrectionStore
    p = str(tmp_path / "c.json")
    st = CorrectionStore(p)
    st.add(1, HALYK, title="a", source="choice")
    st.add(2, KASPI, title="b")
    pool = {r["id"]: r for r in st.merge_into_pool([])}
    assert pool[1]["source"] == "choice" and pool[2]["source"] == "correction"


def test_reconciled_split_auto_choice_manual_and_main_metric(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_UNSURE", True)
    monkeypatch.setattr(settings, "CHOICE_THRESHOLD", 0.9)
    db = str(tmp_path / "x.sqlite3")
    storage.init_db(db)
    for tid, p in enumerate([
        {"top1": True, "top3": True, "auto": True, "choice_mode": False},    # Авто верно
        {"top1": False, "top3": True, "auto": True, "choice_mode": False},   # Авто неверно → «уверенно неверно»
        {"top1": True, "top3": True, "auto": True, "choice_mode": True, "in_options": True},   # выбор
        {"top1": False, "top3": False, "auto": False, "choice_mode": True, "in_options": False},
        {"top1": True, "top3": True, "auto": False, "choice_mode": False},   # ручное (старый стиль)
    ], 1):
        storage.log_event(db, tid, "reconciled", p)
    st = storage.reconciled_stats(db, 7)
    assert (st["n"], st["n_auto"], st["top1_auto"], st["n_choice"], st["top3_choice"], st["n_manual"]) == (5, 2, 1, 2, 1, 1)
    assert st["auto_wrong"] == 1
    line = storage.format_reconciled_line(st)
    assert "уверенно неверно: 20.0% всех (цель ≤10%)" in line and "выбор:" in line


# ------------------------------------------------------------ 4.4: статистика выборов
def _choice(db, tid, options, chosen_index, chosen=None):
    storage.log_event(db, tid, "choice", {"options": options, "chosen_index": chosen_index, "chosen": chosen})


def test_choice_pair_stats_marks(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    storage.init_db(db)
    for i in range(10):   # Kaspi/Halyk: 9 из 10 → Halyk (≥80%) → кандидат в правило
        _choice(db, i, [KASPI, HALYK, KASSA], 1, HALYK) if i < 9 else _choice(db, i, [KASPI, HALYK], 0, KASPI)
    for i in range(100, 110):   # Касса/Прочее: 5/5 → вопрос бизнесу (порядок вариантов не важен для пары)
        _choice(db, i, [KASSA, OTHER], 0, KASSA) if i < 105 else _choice(db, i, [OTHER, KASSA], 0, OTHER)
    for i in range(200, 205):   # мало данных (n<10) → без пометки; «другое» и третий вариант
        _choice(db, i, [KASPI, KASSA, HALYK], -1) if i < 203 else _choice(db, i, [KASPI, KASSA, HALYK], 2, HALYK)
    st = {(r["a"], r["b"]): r for r in storage.choice_pair_stats(db, 7)}
    k = st[tuple(sorted((KASPI, HALYK)))]
    assert (k["n"], k["mark"]) == (10, "кандидат в правило") and sorted([k["pick_a"], k["pick_b"]]) == [1, 9]
    b = st[tuple(sorted((KASSA, OTHER)))]
    assert (b["n"], b["mark"], b["pick_a"] + b["pick_b"]) == (10, "вопрос бизнесу", 10)
    m = st[tuple(sorted((KASPI, KASSA)))]
    assert (m["n"], m["other"], m["mark"]) == (5, 5, "")


def test_choice_pair_stats_last_choice_per_ticket(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    storage.init_db(db)
    _choice(db, 1, [KASPI, HALYK], 0, KASPI)
    _choice(db, 1, [KASPI, HALYK], 1, HALYK)    # передумал — считается последний
    (r,) = storage.choice_pair_stats(db, 7)
    assert r["n"] == 1 and r["pick_b" if HALYK > KASPI else "pick_a"] == 1


def test_digest_choice_block_only_on_monday(tmp_path):
    from datetime import datetime
    from assist.features.categories.digest import build_digest_text
    db = str(tmp_path / "d.sqlite3")
    storage.init_db(db)
    for i in range(10):
        _choice(db, i, [KASPI, HALYK], 1, HALYK)
    mon, tue = datetime(2026, 12, 7, 9), datetime(2026, 12, 8, 9)
    assert "Спорные пары" in build_digest_text(db, now=mon) and "кандидат в правило" in build_digest_text(db, now=mon)
    assert "Спорные пары" not in build_digest_text(db, now=tue)


def test_digest_monday_without_choices_has_no_block(tmp_path):
    from datetime import datetime
    from assist.features.categories.digest import build_digest_text
    db = str(tmp_path / "d.sqlite3")
    storage.init_db(db)
    assert "Спорные пары" not in build_digest_text(db, now=datetime(2026, 12, 7, 9))
