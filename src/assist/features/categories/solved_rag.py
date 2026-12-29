"""Wave 36: Семантический индекс успешных закрытых заявок (Solved Tickets RAG)."""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .embeddings import VectorIndex

logger = logging.getLogger("assist.categories.solved_rag")

_JUNK_RES_RE = re.compile(
    r"^\s*(?:дубль|дубликат|отмен[ае]|не актуально|ошибочн|решено пользователем|автозакрыт|тест)\b",
    re.IGNORECASE,
)


def is_useful_resolution(title: str, resolution: str) -> bool:
    """Отсекает пустые, отменённые и дублирующие закрытия."""
    res = (resolution or "").strip()
    if len(res) < 20:
        return False
    if _JUNK_RES_RE.search(res) or _JUNK_RES_RE.search((title or "").strip()):
        return False
    return True


class SolvedTicketsIndex:
    """Хранит векторы (bge-m3) и метаданные успешно закрытых заявок."""

    def __init__(self, vec_path: Optional[str] = None, meta_path: Optional[str] = None):
        self._lock = threading.Lock()
        self.vec_index = VectorIndex(cache_path=vec_path)
        self.meta_path = Path(meta_path) if meta_path else None
        self.meta: Dict[str, Dict[str, Any]] = {}

    def load(self) -> None:
        with self._lock:
            if self.meta_path and self.meta_path.exists():
                try:
                    data = json.loads(self.meta_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self.meta = data
                except Exception as e:
                    logger.warning("solved_rag meta load failed: %s", e)

    def save(self) -> None:
        with self._lock:
            if self.meta_path:
                try:
                    self.meta_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.meta_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(self.meta, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(self.meta_path)
                except Exception as e:
                    logger.warning("solved_rag meta save failed: %s", e)

    def sync_records(self, records: List[Dict[str, Any]], embedder: Any) -> int:
        """Инкрементально доиндексирует новые полезные закрытые заявки."""
        if not embedder or not getattr(embedder, "enabled", False):
            return 0
        items: List[tuple[str, str]] = []
        new_meta: Dict[str, Dict[str, Any]] = {}
        for r in records:
            tid = str(r.get("id") or "").strip()
            title = str(r.get("title") or "").strip()
            resolution = str(r.get("resolution") or "").strip()
            if not tid or not is_useful_resolution(title, resolution):
                continue
            doc = f"{title}\n{r.get('category') or ''}\nРешение: {resolution[:1000]}"
            items.append((tid, doc))
            new_meta[tid] = {
                "id": int(tid) if tid.isdigit() else tid,
                "title": title,
                "category": str(r.get("category") or "").strip(),
                "resolution": resolution[:1200],
            }
        if not items:
            return 0
        self.vec_index.sync(items, embedder, batch_size=8)
        with self._lock:
            self.meta.update(new_meta)
        return len(new_meta)

    def search(self, query_vec: Any, top_k: int = 3, min_score: float = 0.42) -> List[Dict[str, Any]]:
        if query_vec is None:
            return []
        import numpy as np
        q_arr = np.asarray(query_vec, dtype=np.float32)
        scores = self.vec_index.score(q_arr)
        if not scores:
            return []
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        out: List[Dict[str, Any]] = []
        for tid, sc in ranked:
            if sc < min_score:
                break
            info = self.meta.get(tid)
            if not info:
                continue
            out.append({
                "id": info["id"],
                "title": info["title"],
                "category": info.get("category") or "",
                "resolution": info["resolution"],
                "answer": info["resolution"],
                "score": round(float(sc), 3),
            })
            if len(out) >= top_k:
                break
        return out


def refresh_from_glpi(client: Any, embedder: Any, limit: int = 200) -> Dict[str, Any]:
    """Подтягивает свежие решённые/закрытые заявки из GLPI и доиндексирует их в SolvedTicketsIndex."""
    from assist.text import clean_html_text
    from .followups import fetch_followups_batch

    if not client or not embedder or not getattr(embedder, "enabled", False):
        return {"ok": False, "indexed": 0}
    try:
        url = f"{client.base_url}/apirest.php/search/Ticket"
        params = {
            "criteria[0][field]": 12,
            "criteria[0][searchtype]": "equals",
            "criteria[0][value]": "5",
            "criteria[1][link]": "OR",
            "criteria[1][field]": 12,
            "criteria[1][searchtype]": "equals",
            "criteria[1][value]": "6",
            "forcedisplay[0]": 2,
            "forcedisplay[1]": 1,
            "forcedisplay[2]": 7,
            "sort": 19,
            "order": "DESC",
            "range": f"0-{max(10, limit - 1)}",
        }
        resp = client.request_with_retry("GET", url, headers=client._get_headers(), params=params, timeout=60)
        rows = (resp.json().get("data", []) if resp.status_code in (200, 206) else []) or []
    except Exception as e:
        logger.warning("solved_rag search failed: %s", e)
        return {"ok": False, "indexed": 0, "error": str(e)[:120]}

    tids = []
    meta_by_id: Dict[int, Dict[str, str]] = {}
    for r in rows:
        try:
            tid = int(r.get("2") or 0)
        except (TypeError, ValueError):
            continue
        if tid <= 0:
            continue
        tids.append(tid)
        meta_by_id[tid] = {
            "title": clean_html_text(str(r.get("1") or "")),
            "category": str(r.get("7") or "").strip(),
        }
    fups = fetch_followups_batch(client, tids[:limit], max_chars=800) if tids else {}
    records: List[Dict[str, Any]] = []
    for tid in tids:
        sol_text = (fups.get(tid) or "").strip()
        if not sol_text:
            continue
        m = meta_by_id[tid]
        records.append({
            "id": tid,
            "title": m["title"],
            "category": m["category"],
            "resolution": sol_text,
        })
    return {"ok": True, "records": records}
