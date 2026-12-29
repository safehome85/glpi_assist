"""Векторные эмбеддинги (bge-m3 через Ollama) и кэш cosine-поиска для БЗ GLPI и kb_pilot."""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests

from assist.text import clean_html_text

logger = logging.getLogger("assist.categories.embeddings")


def _text_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]


def _l2_normalize(mat: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return (mat / norms).astype(np.float32)


class OllamaEmbedder:
    """Клиент для получения L2-нормализованных эмбеддингов через Ollama /api/embed."""

    def __init__(self, url: str, model: str = "bge-m3:latest", timeout: float = 2.0) -> None:
        self.url = (url or "").strip().rstrip("/")
        self.model = (model or "bge-m3:latest").strip()
        self.timeout = float(timeout or 2.0)

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def embed(self, texts: List[str]) -> Optional[np.ndarray]:
        if not self.enabled or not texts:
            return None
        try:
            r = requests.post(
                f"{self.url}/api/embed",
                json={"model": self.model, "input": [t[:4000] for t in texts]},
                timeout=self.timeout,
            )
            if r.status_code != 200:
                logger.warning("ollama embed HTTP %s", r.status_code)
                return None
            raw = (r.json() or {}).get("embeddings")
            if not raw or len(raw) != len(texts):
                return None
            mat = np.asarray(raw, dtype=np.float32)
            if mat.ndim != 2 or mat.shape[0] != len(texts):
                return None
            return _l2_normalize(mat)
        except Exception as e:
            logger.warning("ollama embed error: %s", e)
            return None

    def embed_one(self, text: str) -> Optional[np.ndarray]:
        mat = self.embed([text])
        if mat is None or mat.shape[0] == 0:
            return None
        return mat[0]


class VectorIndex:
    """Инкрементальный векторный индекс в памяти с опциональным .npz-кэшем на диске."""

    def __init__(self, cache_path: Optional[str] = None) -> None:
        self.cache_path = (cache_path or "").strip()
        self._lock = threading.RLock()
        self._ids: List[str] = []
        self._hashes: Dict[str, str] = {}
        self._matrix: Optional[np.ndarray] = None
        self._loaded_from_disk = False
        if self.cache_path:
            self._load_disk()

    def _load_disk(self) -> None:
        if not self.cache_path or not os.path.exists(self.cache_path):
            return
        try:
            with np.load(self.cache_path, allow_pickle=False) as npz:
                ids = [str(x) for x in npz["ids"].tolist()]
                hashes = [str(x) for x in npz["hashes"].tolist()]
                mat = np.asarray(npz["matrix"], dtype=np.float32)
            if len(ids) == len(hashes) == (mat.shape[0] if mat.ndim == 2 else 0):
                self._ids = ids
                self._hashes = dict(zip(ids, hashes))
                self._matrix = mat
                self._loaded_from_disk = True
        except Exception as e:
            logger.warning("VectorIndex load(%s): %s", self.cache_path, e)

    def _save_disk(self) -> None:
        if not self.cache_path or self._matrix is None or not self._ids:
            return
        try:
            p = Path(self.cache_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp.npz")
            np.savez(
                tmp,
                ids=np.asarray(self._ids),
                hashes=np.asarray([self._hashes[i] for i in self._ids]),
                matrix=self._matrix,
            )
            os.replace(tmp, p)
        except Exception as e:
            logger.warning("VectorIndex save(%s): %s", self.cache_path, e)

    def sync(self, docs: List[Tuple[str, str]], embedder: Any, *, batch_size: int = 32) -> None:
        """Синхронизирует индекс с актуальным списком (doc_id, text); довычисляет только изменённые."""
        if not docs or not getattr(embedder, "enabled", False):
            return
        with self._lock:
            existing: Dict[str, Tuple[str, np.ndarray]] = {}
            if self._matrix is not None and len(self._ids) == self._matrix.shape[0]:
                for idx, doc_id in enumerate(self._ids):
                    existing[doc_id] = (self._hashes.get(doc_id, ""), self._matrix[idx])

            to_compute: List[Tuple[str, str, str]] = []
            ordered_meta: List[Tuple[str, str]] = []
            for doc_id, text in docs:
                did = str(doc_id)
                h = _text_hash(text)
                ordered_meta.append((did, h))
                if did not in existing or existing[did][0] != h:
                    to_compute.append((did, h, text))

            if not to_compute and len(ordered_meta) == len(self._ids):
                return

            new_vecs: Dict[str, Tuple[str, np.ndarray]] = dict(existing)
            for i in range(0, len(to_compute), batch_size):
                chunk = to_compute[i : i + batch_size]
                vecs = embedder.embed([c[2] for c in chunk])
                if vecs is None:
                    return
                for j, (did, h, _) in enumerate(chunk):
                    new_vecs[did] = (h, vecs[j])

            final_ids: List[str] = []
            final_hashes: Dict[str, str] = {}
            rows: List[np.ndarray] = []
            for did, h in ordered_meta:
                if did in new_vecs:
                    final_ids.append(did)
                    final_hashes[did] = new_vecs[did][0]
                    rows.append(new_vecs[did][1])

            if rows:
                self._ids = final_ids
                self._hashes = final_hashes
                self._matrix = np.vstack(rows).astype(np.float32)
                if to_compute or not self._loaded_from_disk:
                    self._save_disk()

    def score(self, query_vec: Optional[np.ndarray]) -> Dict[str, float]:
        if query_vec is None:
            return {}
        with self._lock:
            if self._matrix is None or not self._ids:
                return {}
            if self._matrix.shape[1] != query_vec.shape[0]:
                return {}
            sims = np.clip(self._matrix @ query_vec, 0.0, 1.0)
            return {doc_id: float(sims[i]) for i, doc_id in enumerate(self._ids)}


def article_embed_text(art: Dict[str, Any]) -> str:
    """Компактное текстовое представление статьи kb_pilot для векторизации."""
    parts = [
        str(art.get("title") or ""),
        str(art.get("section_name") or ""),
        str(art.get("short") or ""),
        str(art.get("when_to_use") or ""),
    ]
    return "\n".join(p.strip() for p in parts if p and p.strip())[:2500]


def glpi_kb_embed_text(item: Dict[str, Any]) -> str:
    """Компактное текстовое представление статьи штатной БЗ GLPI для векторизации."""
    parts = [
        str(item.get("name") or ""),
        str(item.get("category") or ""),
        clean_html_text(str(item.get("answer") or ""))[:1200],
    ]
    return "\n".join(p.strip() for p in parts if p and p.strip())[:2000]
