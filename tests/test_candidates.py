"""T1: поиск кандидатов — свежие первыми, серверные фильтры, индексы criteria без пропусков."""
import re

from assist.features.categories.candidates import search_tickets_without_category


class _Res:
    status_code = 200
    text = ""

    def __init__(self, data):
        self._data = data

    def json(self):
        return {"data": self._data}


class SpyClient:
    base_url = "http://fake-glpi"

    def __init__(self, data=None):
        self.params = None
        self._data = data or []

    def _get_headers(self):
        return {}

    def request_with_retry(self, method, url, headers=None, params=None, timeout=None):
        self.params = params
        return _Res(self._data)


def _criteria(params):
    out = {}
    for k, v in params.items():
        m = re.match(r"criteria\[(\d+)\]\[(\w+)\]", k)
        if m:
            out.setdefault(int(m.group(1)), {})[m.group(2)] = v
    return out


def test_defaults_desc_and_server_filters():
    c = SpyClient()
    search_tickets_without_category(c, "2026-12-01 00:00:00", 0, 499, group_filter="первой линии")
    assert c.params["order"] == "DESC"
    assert c.params["sort"] == 15
    crit = _criteria(c.params)
    assert sorted(crit) == list(range(len(crit)))  # без пропусков
    fields = {v["field"]: v for v in crit.values()}
    assert fields[7]["searchtype"] == "equals" and fields[7]["value"] == 0
    assert fields[12]["searchtype"] == "equals" and fields[12]["value"] == "notold"
    assert fields[8]["value"] == "первой линии"


def test_indexes_contiguous_with_entity_filter():
    c = SpyClient()
    search_tickets_without_category(c, "x", group_filter="g", entity_filter="e")
    crit = _criteria(c.params)
    assert sorted(crit) == [0, 1, 2, 3, 4]


def test_filters_can_be_disabled_and_asc():
    c = SpyClient()
    search_tickets_without_category(c, "x", order="ASC", only_uncategorized=False, only_open=False)
    assert c.params["order"] == "ASC"
    assert list(_criteria(c.params)) == [0]


def test_queue_items_skips_categorized_and_keeps_order(tmp_path, monkeypatch):
    from assist.features.categories import service as svc_mod
    from test_service import make_service

    page = [
        {"2": "30", "1": "a", "7": "", "15": "d3"},
        {"2": "29", "1": "b", "7": "Сервис > Прочее", "15": "d2"},
        {"2": "28", "1": "c", "7": "0", "15": "d1"},
    ]
    monkeypatch.setattr(svc_mod, "search_tickets_without_category",
                        lambda client, since, start, end, group_filter="": page)
    # queue_items импортирует функцию локально из candidates
    from assist.features.categories import candidates
    monkeypatch.setattr(candidates, "search_tickets_without_category",
                        lambda client, since, start, end, group_filter="": page)
    items = make_service(tmp_path).queue_items(limit=10)
    assert [i["id"] for i in items] == [30, 28]
