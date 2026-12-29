"""Тесты ретривера few-shot (Dice, бонусы, негативный пример)."""
from assist.features.categories.retrieval import (
    build_examples,
    dice_coefficient,
    significant_tokens,
    score_examples,
    tokenize,
)


class Ctx:
    def __init__(self, title="", description="", location=""):
        self.title = title
        self.description = description
        self.location = location


def test_tokenize_russian_and_numbers():
    assert tokenize("Принтер HP-4515 не печатает чеки №4") == [
        "принтер", "hp", "4515", "не", "печатает", "чеки", "4",
    ]


def test_significant_tokens_drop_stopwords():
    toks = significant_tokens("не работает и нужно это чеки")
    assert "не" not in toks and "это" not in toks and "нужно" not in toks
    assert "чеки" in toks


def test_dice():
    assert dice_coefficient(set(), {"a"}) == 0.0
    assert dice_coefficient({"a", "b"}, {"a", "b"}) == 1.0
    assert abs(dice_coefficient({"a", "b"}, {"a", "c"}) - 0.5) < 1e-9


def test_score_examples_correction_boost():
    pool = [
        {"id": 1, "title": "принтер кассы чеки", "description": "", "location": "ALA 1", "category": "A"},
        {"id": 2, "title": "совсем другое", "description": "", "location": "ALA 2", "category": "B", "source": "correction"},
    ]
    scored = score_examples(pool, "принтер кассы чеки", "ALA 1")
    assert scored[0]["id"] == 1  # лексика+магазин сильнее у первого


def test_build_examples_k_and_negative():
    pool = [
        {"id": i, "title": f"тема {i} принтер", "description": "", "location": "", "category": f"Cat{i}"}
        for i in range(1, 8)
    ]
    ex = build_examples(pool, Ctx(title="тема 1 принтер"), k=3)
    assert len(ex) == 3
    neg = build_examples(pool, Ctx(title="тема 1 принтер"), k=1, with_negative=True)
    assert len(neg) == 2
    assert neg[1]["not_category"] == neg[0]["category"]


def test_score_examples_skips_empty_text_corrections():
    pool = [
        {"id": 10, "title": "", "description": "", "location": "", "category": "EmptyCorr", "source": "correction"},
        {"id": 11, "title": "принтер чеков не печатает", "description": "", "location": "", "category": "ValidCat"},
    ]
    scored = score_examples(pool, "принтер чеков", "")
    assert [r["id"] for r in scored] == [11]


# ---------------------------------------------------------------- T4: PoolIndex ≡ score_examples
import random

from assist.features.categories.retrieval import PoolIndex


def _synthetic_pool(n=300, seed=7):
    rnd = random.Random(seed)
    words = ["касса", "принтер", "чек", "kaspi", "оплата", "qr", "сеть", "вес", "скуд", "пароль",
             "доступ", "не", "работает", "и", "терминал", "1с", "почта", "ошибка", "экран", "сбой"]
    locs = ["ALA 1", "ALA 2", "NQZ 5", "", "ala 1 "]
    cats = ["Системы > Платёжные системы > Kaspi", "Сервис > Прочее", "Оборудование", "Системы > Касса > ККМ",
            "Доступы > Прочее > Другое"]
    pool = []
    for i in range(1, n + 1):
        pool.append({
            "id": i,
            "title": " ".join(rnd.choice(words) for _ in range(rnd.randint(0, 5))),
            "description": " ".join(rnd.choice(words) for _ in range(rnd.randint(0, 8))),
            "location": rnd.choice(locs),
            "category": rnd.choice(cats),
            "source": "correction" if rnd.random() < 0.08 else "",
        })
    pool.append({"id": 9001, "title": "", "description": "", "location": "ALA 1", "category": "X", "source": "correction"})
    pool.append({"id": 9002, "title": "", "description": "", "location": "ALA 1", "category": "X"})
    return pool


def _key(rows):
    return [(r["id"], round(r["_score"], 9)) for r in rows]


def test_pool_index_equivalent_to_score_examples():
    pool = _synthetic_pool()
    idx = PoolIndex(pool)
    rnd = random.Random(1)
    words = ["касса", "принтер", "чек", "kaspi", "оплата", "qr", "сеть", "неизвестноеслово", "ккм"]
    for _ in range(20):
        q = " ".join(rnd.choice(words) for _ in range(rnd.randint(0, 4)))
        loc = rnd.choice(["ALA 1", "ALA 2", "", "NQZ 5", "нет такой"])
        assert _key(idx.score(q, loc)) == _key(score_examples(pool, q, loc)), (q, loc)
        assert _key(score_examples(pool, q, loc, index=idx)) == _key(score_examples(pool, q, loc))


def test_pool_index_same_location_without_common_words():
    pool = [
        {"id": 1, "title": "совсем иное", "description": "", "location": "ALA 1", "category": "A > B"},
        {"id": 2, "title": "ещё иное", "description": "", "location": "ALA 2", "category": "A > B"},
    ]
    q, loc = "принтер", "ALA 1"
    old = score_examples(pool, q, loc)
    new = PoolIndex(pool).score(q, loc)
    assert [r["id"] for r in old] == [1] == [r["id"] for r in new]


# ---------------------------------------------------------------- T6: дедуп и разнообразие
def test_filter_labeled_dedupes_keeps_latest_id():
    from assist.features.categories.fewshot import filter_labeled
    raw = [
        {"2": "10", "1": "Касса  не работает", "21": "<p>Kaspi</p>", "7": "A > B"},
        {"2": "12", "1": "касса не работает", "21": "Kaspi", "7": "A > B"},   # дубль, свежее
        {"2": "11", "1": "касса не работает", "21": "Kaspi", "7": "A > C"},   # другая категория — не дубль
        {"2": "13", "1": "иное", "21": "", "7": ""},                          # без категории
    ]
    out = filter_labeled(raw)
    assert sorted(r["id"] for r in out) == [11, 12]


def test_build_examples_diverse_no_text_dups_and_category_cap():
    pool = [
        {"id": 1, "title": "касса принтер чеки", "description": "", "location": "", "category": "A > X"},
        {"id": 2, "title": "касса принтер чеки", "description": "", "location": "", "category": "A > X"},  # дубль текста
        {"id": 3, "title": "касса принтер чеки печать", "description": "", "location": "", "category": "A > X"},
        {"id": 4, "title": "касса принтер чеки сбой", "description": "", "location": "", "category": "A > X"},
        {"id": 5, "title": "касса принтер чеки ошибка", "description": "", "location": "", "category": "A > Y"},
    ]
    ctx = Ctx(title="касса принтер чеки")
    plain = build_examples(pool, ctx, k=4, diverse=False)
    assert len(plain) == 4 and sum(e["category"] == "A > X" for e in plain) == 4
    div = build_examples(pool, ctx, k=4, diverse=True)
    texts = [(e["title"], e["description"]) for e in div]
    assert len(texts) == len(set(texts))                       # нет одинаковых текстов
    assert [e["category"] for e in div].count("A > X") == 3 and "A > Y" in [e["category"] for e in div]
    assert len(div) == 4


def test_diverse_env_flag(monkeypatch):
    from assist.features.categories.retrieval import fewshot_diverse_enabled
    monkeypatch.delenv("CATEGORY_FEWSHOT_DIVERSE", raising=False)
    assert not fewshot_diverse_enabled()
    monkeypatch.setenv("CATEGORY_FEWSHOT_DIVERSE", "1")
    assert fewshot_diverse_enabled()
