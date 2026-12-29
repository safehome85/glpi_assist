"""Тесты Wave 20: гибридный семантический поиск (bge-m3 через Ollama) для БЗ GLPI и kb_pilot."""
from __future__ import annotations

import numpy as np
import requests

from assist.features.categories import embeddings as emb_mod
from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod


def test_ollama_embedder_success_and_graceful_failure(monkeypatch):
    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    def fake_post(url, json=None, timeout=None):
        assert url.endswith("/api/embed")
        assert json["model"] == "bge-m3:latest"
        return FakeResp(200, {"embeddings": [[3.0, 4.0], [0.0, 5.0]]})

    monkeypatch.setattr(requests, "post", fake_post)
    emb = emb_mod.OllamaEmbedder("http://setretail-ollama:11434", "bge-m3:latest", timeout=2.0)
    vecs = emb.embed(["текст 1", "текст 2"])
    assert vecs is not None
    assert vecs.shape == (2, 2)
    # L2-нормализация: [3, 4] -> [0.6, 0.8]
    assert np.allclose(vecs[0], [0.6, 0.8], atol=1e-5)

    # При таймауте/исключении возвращает None и не падает
    def fail_post(url, json=None, timeout=None):
        raise requests.Timeout("timeout")

    monkeypatch.setattr(requests, "post", fail_post)
    assert emb.embed(["текст"]) is None

    # Пустой URL -> отключено
    disabled = emb_mod.OllamaEmbedder("", "bge-m3:latest")
    assert disabled.enabled is False
    assert disabled.embed(["текст"]) is None


def test_vector_index_incremental_and_npz_persistence(tmp_path):
    calls = []

    class FakeEmbedder:
        enabled = True

        def embed(self, texts):
            calls.append(list(texts))
            out = []
            for t in texts:
                if "акци" in t or "скидк" in t:
                    out.append([1.0, 0.0, 0.0])
                else:
                    out.append([0.0, 1.0, 0.0])
            return np.asarray(out, dtype=np.float32)

    cache_path = tmp_path / "kb_emb.npz"
    idx = emb_mod.VectorIndex(cache_path=str(cache_path))
    docs = [
        ("kassy-18", "18. Неверная цена товара — не применяется акция"),
        ("kassy-01", "01. Принтер чеков не печатает"),
    ]
    idx.sync(docs, FakeEmbedder())
    assert len(calls) == 1
    assert len(calls[0]) == 2
    assert cache_path.exists()

    # Повторный sync с теми же документами не вызывает embedder
    idx.sync(docs, FakeEmbedder())
    assert len(calls) == 1

    # Новый экземпляр загружает кэш с диска и не вызывает embedder
    idx2 = emb_mod.VectorIndex(cache_path=str(cache_path))
    idx2.sync(docs, FakeEmbedder())
    assert len(calls) == 1

    scores = idx2.score(np.asarray([1.0, 0.0, 0.0], dtype=np.float32))
    assert scores["kassy-18"] > 0.99
    assert scores["kassy-01"] < 0.01


def test_hybrid_local_kb_and_glpi_kb_find_synonyms_without_lexical_overlap():
    idx = {
        "articles": [
            {
                "id": "kassy-18",
                "section_slug": "kassy",
                "section_name": "Кассы и чеки",
                "title": "18. На кассе пробивается неверная цена товара",
                "glpi_categories": ["Касса"],
                "short": "Запустите обновление цен.",
                "when_to_use": "цена не совпадает с ценником",
                "steps": "Обновите цены.",
                "causes": "Не дошло обновление.",
                "procedures": [],
            }
        ],
        "procedures": {},
    }
    # Синоним / казахский текст: ноль общих слов с заголовком, но высокий векторный скор!
    hits, _ = lkb_mod.match_local_kb(
        "жеңілдік шықпайды",
        "Snickers сникерс по полной стоимости",
        "Касса",
        idx,
        vec_scores={"kassy-18": 0.85},
    )
    assert len(hits) == 1
    assert hits[0]["id"] == "kassy-18"

    kb = [
        {"id": 99, "name": "Настройка справочника цен", "answer": "Выгрузите прайс на кассу", "category": "Для ИИ"},
    ]
    kb_hits = sol_mod.match_kb_articles(
        "жеңілдік шықпайды",
        "прайс не обновился",
        kb,
        vec_scores={"99": 0.82},
    )
    assert len(kb_hits) == 1
    assert kb_hits[0]["id"] == 99
