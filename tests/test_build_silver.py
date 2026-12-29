"""Этап 1: правила отбора серебряного набора по истории GLPI."""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
from build_silver import analyse_log, norm_key, strip_id  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, 0)


def e(i, opt, old, new, date="2026-12-02 09:12:53", action=0):
    return {"id": i, "id_search_option": opt, "old_value": old, "new_value": new,
            "date_mod": date, "user_name": "Иванов (1)", "linked_action": action}


BASE = [e(1, 12, "1", "2"), e(2, 5, "", "Тех (5)", action=15),
        e(3, 7, " (0)", "Системы > Коммуникации > Почта (15)"), e(4, 12, "2", "5")]


def test_ok_single_set_solved():
    ok, why, info = analyse_log(BASE, NOW)
    assert ok and why == "ok" and info["final"] == "Системы > Коммуникации > Почта"


def test_category_changed():
    ok, why, _ = analyse_log(BASE + [e(5, 7, "Системы > Коммуникации > Почта (15)", "Сервис (2)")], NOW)
    assert (ok, why) == (False, "category_changed")


def test_reopened_after_set():
    ok, why, _ = analyse_log(BASE + [e(5, 12, "5", "2"), e(6, 12, "2", "5")], NOW)
    assert (ok, why) == (False, "reopened")


def test_too_fresh_and_not_solved():
    assert analyse_log(BASE, datetime(2026, 12, 2, 20, 0))[1] == "solved_lt_24h"
    assert analyse_log(BASE[:3], NOW)[1] == "not_solved"


def test_many_assignments_and_no_history():
    extra = [e(10 + i, 5, "", f"T{i} ({i})", action=15) for i in range(2)]
    assert analyse_log(BASE + extra, NOW)[1] == "many_assignments"
    assert analyse_log([e(1, 12, "1", "5")], NOW)[1] == "no_category_history"


def test_helpers():
    assert strip_id("A > B (12)") == "A > B" and strip_id(" (0)") == ""
    assert norm_key({"title": "Касса 4: Ёлка!", "description": ""}) == norm_key({"title": "касса 7 елка", "description": ""})
