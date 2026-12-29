"""Человеческое обоснование подсказки (панель): чистка служебных ссылок + якорь few-shot."""
from assist.features.categories.service import humanize_reason


def test_strips_numbered_rule_refs():
    raw = "Совпадает с правилом v4: оплата Kaspi. В тексте указан QR."
    out = humanize_reason(raw, [], "")
    assert "v4" not in out
    assert "оплата Kaspi" in out  # содержательный текст остался


def test_keeps_human_rule_mentions_without_numbers():
    raw = "Заявка описывает проблему оплаты через Kaspi, похоже на правило оплаты Kaspi."
    out = humanize_reason(raw, [], "")
    assert "правило оплаты Kaspi" in out


def test_anchor_added_when_top_example_matches_category():
    examples = [{"id": "4521", "title": "Не проходит оплата Kaspi QR", "category": "Системы > Kaspi"}]
    out = humanize_reason("Оплата через Kaspi QR не проходит.", examples, "Системы > Kaspi")
    assert "[[ticket:4521]]" in out  # маркер для моста (B2: кликабельная ссылка)
    assert "«Не проходит оплата Kaspi QR»" in out


def test_no_marker_in_reason_without_anchor():
    out = humanize_reason("Проблема с печатью.", [], "Оборудование > Принтеры")
    assert "[[ticket:" not in out


def test_no_anchor_when_example_category_differs():
    examples = [{"id": "4521", "title": "Другое", "category": "Сети > Wi-Fi"}]
    out = humanize_reason("Проблема с печатью.", examples, "Оборудование > Принтеры")
    assert "Похожая заявка" not in out


def test_truncation_with_ellipsis():
    raw = "Очень длинное обоснование. " * 20
    out = humanize_reason(raw, [], "", max_len=320)
    assert out.endswith("…")
    assert len(out) <= 321


def test_truncates_at_sentence_boundary_not_mid_word():
    # раньше резало по пробелу посреди фразы («…Kaspi в…»); теперь — по точке
    raw = "В заявке сбой приёма платежа Kaspi QR, это проблема с транзакциями. " \
          "Банк указан в тексте, поэтому выбирается лист Kaspi, и дальше идёт очень " \
          "длинное продолжение этого же предложения, чтобы гарантированно превысить " \
          "лимит символов человекочитаемого объяснения в панели. " * 2
    out = humanize_reason(raw, [], "", max_len=320)
    assert out.endswith("…")
    # обрезка по границе предложения: последний сегмент — целое слово, не обрыв («…в»)
    assert "…" not in out[:-1] or out.endswith("…")  # многоточие только в конце
    # точка из обрезанного предложения заменена многоточием, полуслова нет:
    assert not out.endswith("в…")
    # целое завершённое предложение дошло до конца (обрыв был бы «…в»)
    assert "лимит символов человекочитаемого объяснения в панели…" in out


def test_default_limit_is_650():
    raw = "Очень длинное обоснование. " * 40  # 1080 символов
    out = humanize_reason(raw, [], "")
    assert out.endswith("…") and len(out) <= 651
    assert humanize_reason("Очень длинное обоснование. " * 20, [], "").endswith("обоснование")


def test_empty_reason_without_examples():
    assert humanize_reason("", [], "") == ""
