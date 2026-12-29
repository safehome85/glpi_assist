"""Память исправлений: правильные категории, указанные человеком.

Порт category_corrections.py. Канонический файл — data/corrections/
category_corrections.json (перенесён из старой системы, формат сохранён).
"""
from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Set

SOURCE = "correction"

logger = logging.getLogger("assist.categories.corrections")

_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: str) -> threading.Lock:
    key = os.path.abspath(path)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _key(ticket_id: Any) -> str:
    return str(int(ticket_id))


class CorrectionStore:
    """Устойчивое хранилище исправлений (JSON по пути `path`).

    Запись: {category, source, corrected_at, title, location, description}.
    """

    def __init__(self, path: str):
        self.path = path
        self._data: Dict[str, Dict[str, Any]] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                self._data = {str(k): v for k, v in raw.items()}
            except (OSError, ValueError) as e:
                logger.warning("Не удалось прочитать память исправлений %s: %s", path, e)

    def contains(self, ticket_id) -> bool:
        return _key(ticket_id) in self._data

    def get(self, ticket_id) -> Optional[Dict[str, Any]]:
        return self._data.get(_key(ticket_id))

    def add(
        self,
        ticket_id,
        category: str,
        *,
        title: str = "",
        location: str = "",
        description: str = "",
        ticket_type: str = "",
        not_category: str = "",
        not_type: str = "",
        source: str = SOURCE,
    ) -> None:
        rec: Dict[str, Any] = {
            "category": str(category or "").strip(),
            "source": str(source or SOURCE),
            "corrected_at": datetime.now().isoformat(timespec="seconds"),
            "title": str(title or "").strip(),
            "location": str(location or "").strip(),
            "description": str(description or "").strip(),
        }
        if str(ticket_type or "").strip() in ("1", "2"):
            rec["ticket_type"] = str(ticket_type).strip()
        if str(not_category or "").strip():
            rec["not_category"] = str(not_category).strip()
        if str(not_type or "").strip() in ("1", "2"):
            rec["not_type"] = str(not_type).strip()
        self._data[_key(ticket_id)] = rec

    def remove(self, ticket_id) -> bool:
        key = _key(ticket_id)
        if key in self._data:
            del self._data[key]
            return True
        return False

    def ids(self) -> Set[int]:
        out = set()
        for k in self._data:
            try:
                out.add(int(k))
            except (TypeError, ValueError):
                continue
        return out

    def all(self) -> List[Dict[str, Any]]:
        out = []
        for k in sorted(self._data, key=lambda x: int(x)):
            rec = dict(self._data[k])
            rec["ticket_id"] = int(k)
            out.append(rec)
        return out

    def merge_into_pool(self, pool: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Коррекции в few-shot-пул: помечаются source='correction' (приоритет ретривера),
        заменяют записи пула с тем же id."""
        if not self._data:
            return pool
        by_id = {int(r.get("id") or 0): dict(r) for r in pool if r.get("id")}
        for tid, corr in self._data.items():
            item: Dict[str, Any] = {
                "id": int(tid),
                "title": corr.get("title", ""),
                "description": corr.get("description", ""),
                "location": corr.get("location", ""),
                "category": corr.get("category", ""),
                # source="choice" (выбор специалиста в режиме выбора, этап 4) сохраняется: бонус автокоррекций ему не даётся
                "source": corr.get("source") if corr.get("source") == "choice" else SOURCE,
            }
            if corr.get("ticket_type"):
                item["ticket_type"] = corr["ticket_type"]
            if corr.get("not_category"):
                item["not_category"] = corr["not_category"]
            if corr.get("not_type"):
                item["not_type"] = corr["not_type"]
            by_id[int(tid)] = item
        return list(by_id.values())

    def save(self) -> None:
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2, default=str)
            os.replace(tmp, self.path)
        except OSError as e:
            logger.error("Не удалось записать память исправлений %s: %s", self.path, e)

    def __len__(self) -> int:
        return len(self._data)


@contextmanager
def correction_store(path: str) -> Iterator["CorrectionStore"]:
    """Атомарный load-modify-save для одного файла коррекций.

    Блокировка по пути устраняет гонку между /feedback (пишет на каждый запрос)
    и фоновым reconcile_once (читает-пишет раз в несколько часов): без неё два
    независимых CorrectionStore читают старую версию файла и последний save()
    молча затирает правку специалиста.
    """
    lock = _lock_for(path)
    with lock:
        store = CorrectionStore(path)
        yield store
        store.save()


def apply_corrections_to_pool(pool: List[Dict[str, Any]], corrections_path: str) -> List[Dict[str, Any]]:
    """Подмешивает память исправлений в пул (правки имеют приоритет)."""
    store = CorrectionStore(corrections_path)
    if pool:
        return store.merge_into_pool(pool)
    # записи коррекций приводим к формату пула (ключ id, как ожидает ретривер)
    return [
        {**{k: v for k, v in rec.items() if k != "ticket_id"}, "id": rec.get("ticket_id")}
        for rec in store.all()
    ]


def overlay_truth(records: List[Dict[str, Any]], corrections_path: str) -> List[Dict[str, Any]]:
    """Для eval: истина из коррекций перекрывает исходную разметку (шум меток)."""
    store = CorrectionStore(corrections_path)
    fixed = []
    for rec in records:
        out = dict(rec)
        corr = store.get(int(rec.get("id") or 0))
        if corr and corr.get("category"):
            out["category"] = corr["category"]
        fixed.append(out)
    return fixed
