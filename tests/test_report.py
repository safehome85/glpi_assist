"""A2: отчёт применимости — агрегация events (доли, топ расхождений, по юзерам)."""
import json

import pytest

from assist import storage
from assist.features.categories.report import format_report, weekly_report


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "report.sqlite3")
    storage.init_db(path)
    return path


def _ev(db, ticket, etype, **payload):
    storage.log_event(db, ticket, e_type(etype), payload)


def e_type(t):
    return t


def test_weekly_report_counts(db):
    storage.log_event(db, 1, "shown", {"user_login": "tech"})
    storage.log_event(db, 1, "shown", {"user_login": "tech"})
    storage.log_event(db, 1, "applied", {"user_login": "tech"})
    storage.log_event(db, 2, "shown", {"user_login": "glpi"})
    storage.log_event(db, 2, "undo", {"user_login": "glpi"})
    rep = weekly_report(db, days=7)
    assert rep["shown"] == 3
    assert rep["applied"] == 1
    assert rep["undo"] == 1
    assert rep["adoption_pct"] == 33.3


def test_weekly_report_top_mismatches(db):
    for _ in range(3):
        storage.log_event(db, 1, "feedback", {"suggested": "A > Kaspi", "chosen": "A > Сеть"})
    storage.log_event(db, 2, "feedback", {"suggested": "A > Kaspi", "chosen": "B > Принтеры"})
    rep = weekly_report(db, days=7)
    assert rep["overrides"] == 4
    assert rep["top_mismatches"][0]["count"] == 3
    assert rep["top_mismatches"][0]["suggested"] == "A > Kaspi"
    assert rep["top_mismatches"][0]["chosen"] == "A > Сеть"


def test_weekly_report_by_user(db):
    storage.log_event(db, 1, "shown", {"user_login": "tech"})
    storage.log_event(db, 1, "applied", {"user_login": "tech"})
    storage.log_event(db, 2, "shown", {"user_login": "ivanov"})
    rep = weekly_report(db, days=7)
    by_login = {u["login"]: u for u in rep["users"]}
    assert by_login["tech"]["pct"] == 100.0
    assert by_login["ivanov"]["pct"] == 0.0
    assert rep["users"][0]["login"] == "tech"  # сортировка по shown


def test_weekly_report_empty(db):
    rep = weekly_report(db, days=7)
    assert rep["shown"] == 0
    assert rep["adoption_pct"] is None
    assert "нет данных" in format_report(rep)


def test_format_report_contains_key_lines(db):
    storage.log_event(db, 1, "shown", {"user_login": "tech"})
    storage.log_event(db, 1, "applied", {"user_login": "tech"})
    storage.log_event(db, 2, "feedback", {"suggested": "A > Kaspi", "chosen": "A > Сеть"})
    rep = weekly_report(db, days=7)
    text = format_report(rep)
    assert "Показано: 1, принято: 1 (100.0%)" in text
    assert "Специалисты предложили другое: 1" in text
    assert "A > Kaspi → A > Сеть (1)" in text
    assert "tech: показано 1, принято 1 (100.0%)" in text


def test_days_window_excludes_old(db):
    storage.log_event(db, 1, "shown", {})
    # подсунем событие 30-дневной давности
    import sqlite3
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE events SET created_at='2000-01-01T00:00:00' WHERE ticket_id=1")
    rep = weekly_report(db, days=7)
    assert rep["shown"] == 0


def test_report_reconciled_percentages(db):
    storage.log_event(db, 1, "shown", {})
    for tid, top1, top3 in [(1, True, True), (2, False, True), (3, False, False), (4, True, True)]:
        storage.log_event(db, tid, "reconciled", {"top1": top1, "top3": top3})
    rep = weekly_report(db, days=7)
    r = rep["reconciled"]
    assert (r["n"], r["top1"], r["top3"]) == (4, 2, 3)
    assert "Совпадение с вариантом №1: 50% · с одним из трёх: 75% (4 заявок)" in format_report(rep)


def test_report_reconciled_auto_split(db):
    for tid, top1, auto in [(1, True, True), (2, False, True), (3, True, False), (4, False, False), (5, False, False)]:
        storage.log_event(db, tid, "reconciled", {"top1": top1, "top3": top1, "auto": auto})
    line = storage.format_reconciled_line(storage.reconciled_stats(db, 7))
    assert "точность «Авто»: 50% (2)" in line and "неуверенные: 33% (3)" in line


def test_report_reconciled_empty_week(db):
    storage.log_event(db, 1, "shown", {})
    assert "нет данных" in format_report(weekly_report(db, days=7))
