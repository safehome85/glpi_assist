"""Тесты очистки HTML."""
from assist.text import clean_html_text


def test_plain_text_unchanged():
    assert clean_html_text("Принтер не работает") == "Принтер не работает"


def test_empty_inputs():
    assert clean_html_text("") == ""
    assert clean_html_text(None) == ""
    assert clean_html_text(123) == ""


def test_strips_tags():
    assert clean_html_text("<p>Привет</p><br>мир") == "Привет\nмир"


def test_decodes_entities():
    assert clean_html_text("A&nbsp;B &amp; C") == "A B & C"


def test_collapses_blank_lines():
    assert clean_html_text("<div>а</div><div></div><div>б</div>") == "а\nб"


def test_multiline_preserved():
    assert clean_html_text("строка1<br>строка2") == "строка1\nстрока2"


def test_escaped_html():
    assert clean_html_text("&lt;p&gt;Касса&lt;/p&gt;") == "Касса"
    assert clean_html_text("&lt;p&gt;a&lt;/p&gt;&lt;p&gt;b&lt;/p&gt;") == "a\nb"


def test_truncate_words():
    from assist.text import truncate_words
    assert truncate_words("короткий", 100) == "короткий"
    out = truncate_words("слово " * 100, 50)
    assert out.endswith("…") and len(out) <= 51 and not out[:-1].endswith("сло")
