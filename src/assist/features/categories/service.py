"""Сервис фичи «Категории»: предсказание, кэш, фоновые задачи.

Порт боевой логики glpi_assistant_server.py с улучшением: кэш предсказаний ключуется
(ticket_id, prompt_hash) — смена промпта/правил пересчитывается сама.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from assist import storage
from assist.llm_client import LLMError
from assist.paths import RULES_FILE
from assist.text import clean_html_text
from assist.settings import (
    CONFIDENCE_THRESHOLD,
    EMBEDDING_WEIGHT,
    EVENTS_CLEANUP_DAYS,
    GROUP_FILTER,
    MAX_PER_POLL,
    MIN_CONTEXT_TOKENS,
    POOL_DAYS,
    PREDICT_CLEANUP_DAYS,
    PREDICT_TTL_HOURS,
    RECONCILE_HOURS,
    RECONCILE_LIMIT,
    WINDOW_HOURS,
)

from .candidates import filter_candidates, search_tickets_without_category
from .corrections import apply_corrections_to_pool, correction_store
from .fewshot import dedupe_labeled, fetch_pool
from .followups import fetch_followups, fetch_followups_batch, followups_to_text
from .orchestrator import predict_single
from .prompt import TICKET_TYPE_MAP, TicketContext
from .retrieval import PoolIndex, build_examples

logger = logging.getLogger("assist.categories.service")

POLL_PAGE_SIZE = 500
SUGGEST_REVIEW_TTL_SEC = 1800  # T11: кэш интерактивных результатов, включая needs_review

# Ссылки на номера правил («правило v4», «по правилу №5») — служебный шум для специалиста:
# убираем только номер, само слово «правило» оставляем («Совпадает с правилом: оплата Kaspi»).
_RULE_NUM_RE = re.compile(r"(?iu)(правил[аоие]\w*)\s*(?:v(?=\d)|N(?=\d)|№|#)?\s*\d+")


def humanize_reason(reason: str, examples: Optional[List[Dict[str, Any]]], category: str, max_len: int = 650) -> str:
    """Обоснование для панели: без служебных ссылок на номера правил + якорь few-shot.

    Якорь добавляется, только если самый похожий пример попал в ту же категорию —
    тогда он честно усиливает доверие. Похожая заявка помечается маркером
    [[ticket:N]] — мост рендерит её кликальной ссылкой (B2).

    Если текст превышает допустимую длину, урезаем основное описание (по границе
    предложения), но не режем якорь «Похожая заявка [[ticket:N]]», чтобы ссылка
    не обрывалась на полуслове («…Похожая заявка…»).
    """
    text = _RULE_NUM_RE.sub(r"\1", str(reason or ""))
    text = re.sub(r"\s{2,}", " ", text).strip(" .;,")
    anchor = ""
    if category:
        for ex in examples or []:
            ex_cat = str(ex.get("category") or "").strip()
            ex_id = str(ex.get("id") or "").strip()
            if ex_cat == category and ex_id and ex_id != "0":
                title = str(ex.get("title") or "").strip()
                anchor = " Похожая заявка [[ticket:" + ex_id + "]]"
                if title:
                    anchor += " «" + title[:60] + "»"
                anchor += " была отнесена к этой же категории."
                break
    text_budget = max_len - len(anchor) if anchor else max_len
    if text_budget >= 80 and len(text) > text_budget:
        lo = int(text_budget * 0.7)
        cut = _last_sentence_boundary(text, text_budget)
        if cut is not None and cut >= lo:
            text = text[:cut].rstrip(" ,;.") + "…"
        else:
            text = text[:text_budget].rsplit(" ", 1)[0].rstrip(" ,;.") + "…"
    full = (text + ("" if not text else "") + anchor).strip()
    if len(full) > max_len and not anchor:
        lo = int(max_len * 0.7)
        cut = _last_sentence_boundary(full, max_len)
        if cut is not None and cut >= lo:
            full = full[:cut].rstrip(" ,;.") + "…"
        else:
            full = full[:max_len].rsplit(" ", 1)[0].rstrip(" ,;.") + "…"
    return full


def _last_sentence_boundary(text: str, limit: int) -> Optional[int]:
    """Индекс последнего конца предложения (точка/! /? с пробелом или в конце)
    в text[:limit]; None, если предложений нет."""
    head = text[:limit]
    best = None
    for marker in (". ", "! ", "? "):
        idx = head.rfind(marker)
        if idx != -1:
            pos = idx + 1  # включая точку, без пробела
            if best is None or pos > best:
                best = pos
    # конец абзаца/точка без пробела прямо перед лимитом
    if head.endswith(".") or head.endswith("!") or head.endswith("?"):
        m = max(head.rfind(".", max(0, head.rfind(" ") + 1)),
                head.rfind("!", max(0, head.rfind(" ") + 1)),
                head.rfind("?", max(0, head.rfind(" ") + 1)))
        if m != -1 and (best is None or m + 1 > best):
            best = m + 1
    return best


def compute_prompt_hash(model: str, rules_path: str, taxonomy: List[str]) -> str:
    """Стабильный хэш всех входов, влияющих на результат предсказания."""
    h = hashlib.sha256()
    h.update(model.encode("utf-8"))
    h.update(b"|prompt-v3-2026-12|")
    try:
        h.update(open(rules_path, "rb").read())
    except OSError:
        h.update(b"|no-rules|")
    from .retrieval import fewshot_diverse_enabled

    h.update(b"|fewshot-diverse|" if fewshot_diverse_enabled() else b"|fewshot-plain|")
    from assist import settings as _settings

    if getattr(_settings, "LLM_DISABLE_THINKING", False):
        h.update(b"|think-off|")
    # этап 2: учитываем только отличия от прежнего поведения (хэш при дефолтах не меняется)
    if getattr(_settings, "POOL_RESOLVE", False):
        h.update(f"|pool-resolve:{getattr(_settings, 'POOL_RESOLVE_SHARE', 0.6)}|".encode())
    if getattr(_settings, "FEWSHOT_K", 4) != 4:
        h.update(f"|fewshot-k:{_settings.FEWSHOT_K}|".encode())
    if getattr(_settings, "CORRECTION_BOOST", 0.5) != 0.5:
        h.update(f"|corr-boost:{_settings.CORRECTION_BOOST}|".encode())
    if getattr(_settings, "CACHE_UNSURE", False):
        h.update(b"|cache-unsure|")  # этап 4: в кэше лежат и неуверенные результаты (CHOICE_THRESHOLD/MAX на предсказание не влияют)
    if getattr(_settings, "ENSEMBLE", False):
        h.update(("|ensemble:%s:%s:%s:%s:%s|" % (
            _settings.ENSEMBLE_SAMPLES, _settings.ENSEMBLE_TEMP, _settings.ENSEMBLE_SAMPLER,
            _settings.ENSEMBLE_RULE, _settings.ENSEMBLE_MODEL)).encode())
    h.update(b"|taxonomy|")
    h.update("\n".join(taxonomy).encode("utf-8"))
    return h.hexdigest()[:12]


class CategoriesService:
    def __init__(
        self,
        client,
        llm,
        db_path: str,
        taxonomy: List[str],
        corrections_path: str,
        parent_set: Optional[set] = None,
        pool_parquet: str = "",
        group_filter: str = GROUP_FILTER,
        threshold: float = CONFIDENCE_THRESHOLD,
        model_label: str = "",
        llm_interactive=None,
    ):
        self.client = client
        self.llm = llm
        # интерактивный клиент (короткий таймаут, без повтора timeout); по умолчанию — общий
        self.llm_interactive = llm_interactive if llm_interactive is not None else llm
        self._llm_cooldown_until: float = 0.0
        self.db_path = db_path
        self.taxonomy = taxonomy
        self.parent_set = parent_set or set()
        self.corrections_path = corrections_path
        self.pool_parquet = pool_parquet
        self.group_filter = group_filter
        self.threshold = threshold
        self.model_label = model_label
        self.prompt_hash = compute_prompt_hash(model_label, str(RULES_FILE), taxonomy)
        self.category_ids: Dict[str, int] = {}  # полное имя категории -> GLPI id
        self.pool: List[Dict[str, Any]] = []
        self.pool_ts: float = 0.0
        self._pool_index: Optional[PoolIndex] = None
        self.last_poll: Optional[str] = None
        self.last_reconcile: Optional[str] = None
        self._pool_lock = threading.Lock()
        self._inflight: Dict[int, Dict[str, Any]] = {}
        self._inflight_lock = threading.Lock()
        # T2: состояние needs_review по заявкам: {"hash", "attempts", "next_ts", "ts"}
        self._review_state: Dict[int, Dict[str, Any]] = {}
        self._review_lock = threading.Lock()
        self._suggest_cache: Dict[int, Dict[str, Any]] = {}
        storage.init_db(db_path)

    # ------------------------------------------------------------ few-shot пул
    def reload_pool_from_cache(self) -> int:
        if not self.pool_parquet:
            return 0
        try:
            from .fewshot import load_pool

            pool = load_pool(self.pool_parquet)
        except Exception as e:
            logger.warning("Не удалось прочитать кэш пула: %s", e)
            return 0
        # кэш мог быть собран до дедупликации; коррекции добавляются после неё
        self.set_pool(apply_corrections_to_pool(dedupe_labeled(pool), self.corrections_path))
        return len(self.pool)

    def refresh_pool_from_glpi(self, days: int | None = None) -> int:
        # окно по умолчанию — POOL_DAYS из настроек (CATEGORY_POOL_DAYS), а не хардкод
        days = days if days is not None else POOL_DAYS
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        pool = fetch_pool(self.client, since)
        if not pool:
            return 0
        if self.pool_parquet:
            try:
                from .fewshot import save_pool

                save_pool(pool, self.pool_parquet)
            except Exception as e:
                logger.warning("Не удалось записать кэш пула: %s", e)
        merged = apply_corrections_to_pool(pool, self.corrections_path)
        self.set_pool(merged)
        logger.info("Пул few-shot обновлён: %s записей", len(merged))
        return len(merged)

    def set_pool(self, pool: List[Dict[str, Any]]) -> None:
        """Заменяет пул и перестраивает индекс (индекс строится вне лока — это секунды на 25k записей)."""
        from assist import settings as _settings

        if getattr(_settings, "POOL_RESOLVE", False):
            from .fewshot import resolve_contradictions

            pool, st = resolve_contradictions(pool, getattr(_settings, "POOL_RESOLVE_SHARE", 0.6))
            logger.info("Пул: чистка противоречий %s", json.dumps(st, ensure_ascii=False))
        index = PoolIndex(pool)
        with self._pool_lock:
            self.pool = pool
            self._pool_index = index
            self.pool_ts = time.time()

    def _index_snapshot(self):
        """Согласованная пара (пул, индекс) для подбора примеров."""
        with self._pool_lock:
            idx = self._pool_index
            # индекс годится только для того же объекта пула (self.pool могли подменить напрямую)
            return self.pool, (idx if idx is not None and idx.pool is self.pool else None)

    def _pool_snapshot(self) -> List[Dict[str, Any]]:
        with self._pool_lock:
            return list(self.pool)

    # ------------------------------------------------------------ GLPI-id категорий
    def reload_taxonomy(self) -> Dict[str, Any]:
        """B3: перечитывает таксономию из GLPI, обновляет parent_set и prompt_hash.

        Возвращает дельту (добавленные/удалённые пути) для лога; сама база
        правил/синонимов не трогается — только список допустимых категорий.
        """
        from .taxonomy import fetch_taxonomy, parent_categories

        # force_refresh=True: без него fetch_taxonomy видит уже существующий кэш-файл
        # (записанный этим же джобом в прошлый раз) и просто перечитывает его же,
        # ни разу не обращаясь к GLPI — периодический job был бы no-op навсегда.
        new_tax = fetch_taxonomy(self.client, force_refresh=True)
        if not new_tax:
            logger.warning("taxonomy_reload: пустой список — сохраняю прежнюю таксономию")
            return {"added": [], "removed": [], "count": len(self.taxonomy)}
        old = set(self.taxonomy or [])
        new = set(new_tax)
        added, removed = sorted(new - old), sorted(old - new)
        with self._pool_lock:
            self.taxonomy = new_tax
            self.parent_set = parent_categories(new_tax)
            self.prompt_hash = compute_prompt_hash(self.model_label, str(RULES_FILE), new_tax)
            self.taxonomy_updated_at = datetime.now().isoformat(timespec="seconds")
        if added or removed:
            logger.info("taxonomy_reload: +з %d, -%d (изменён prompt_hash → кэш пересчитается)",
                        len(added), len(removed))
        else:
            logger.info("taxonomy_reload: без изменений (%d категорий)", len(new_tax))
        return {"added": added, "removed": removed, "count": len(new_tax)}

    def queue_items(self, limit: int = 50) -> List[Dict[str, Any]]:
        """C1: открытые заявки без категории + предсказания из кэша.

        Только чтение: GLPI пишет специалист на странице заявки (панель
        разворачивается сама, т.к. категория пустая).
        """
        from .candidates import search_tickets_without_category

        since = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:00")
        # свежие первыми; серверный фильтр + клиентская страховка (limit берём с запасом)
        page = search_tickets_without_category(self.client, since, 0, max(0, limit * 2 - 1),
                                               group_filter=self.group_filter)
        records = filter_candidates(page, set())[:limit]
        tids = [_rec_id(rec) for rec in records]
        cached_map = storage.get_cached_bulk(self.db_path, tids, prompt_hash=self.prompt_hash)
        items = []
        for rec in records:
            tid = _rec_id(rec)
            cached = cached_map.get(tid)
            items.append({
                "id": tid,
                "title": str(rec.get("1", "") or "").strip(),
                "date": str(rec.get("15", "") or ""),
                "requester": str(rec.get("4", "") or "").strip(),
                "predicted": (cached or {}).get("category") or None,
                "confidence": (cached or {}).get("confidence") if cached else None,
            })
        return items

    def refresh_category_ids(self) -> int:
        """Карта «полное имя категории → GLPI id» для подстановки мостом.

        GLPI 11 лениво рендерит дропдауны (select2): на заявке с категорией в селекте
        одна опция, ajax-догрузка закрыта IDOR-токеном. Поэтому мост получает id от нас
        и сам внедряет опцию в селект.
        """
        from .taxonomy import _is_active

        try:
            items = self.client.fetch_all_items("ITILCategory", expand_dropdowns=False)
        except Exception as e:
            logger.warning("Не удалось получить id категорий: %s", e)
            return len(self.category_ids)
        mapping: Dict[str, int] = {}
        leaf_candidates: Dict[str, List[int]] = {}
        for it in items or []:
            if not _is_active(it.get("is_active")):
                continue
            try:
                cid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if cid <= 0:
                continue
            full_name = str(it.get("completename") or it.get("name") or "").strip()
            short_name = str(it.get("name") or "").strip()
            if full_name:
                mapping[full_name] = cid
            if short_name:
                leaf_candidates.setdefault(short_name, []).append(cid)
        for short_name, cids in leaf_candidates.items():
            if len(cids) == 1 and short_name not in mapping:
                mapping[short_name] = cids[0]
        self.category_ids = mapping
        return len(mapping)

    def attach_ids(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """Добавляет GLPI-id категории/альтернатив к ответу (для моста)."""
        cat = str(result.get("category") or "").strip()
        if cat:
            cid = self.category_ids.get(cat)
            if cid:
                result["category_id"] = cid
        alts = list(result.get("alternatives") or [])
        result["alternative_ids"] = [self.category_ids.get(a) for a in alts]
        tt = str(result.get("ticket_type") or "").strip()
        if tt in TICKET_TYPE_MAP:
            result["ticket_type_name"] = TICKET_TYPE_MAP[tt]
        from assist import settings as _st

        if getattr(_st, "CACHE_UNSURE", False):
            self.attach_choices(result)
        return result

    def attach_choices(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """Этап 4: choices — до CHOICE_MAX вариантов (основной + альтернативы, без дублей, только листья таксономии,
        с GLPI-id) и choice_mode — показывать ли панели режим выбора (уверенность ниже CHOICE_THRESHOLD)."""
        from assist import settings as _st

        limit = max(1, int(getattr(_st, "CHOICE_MAX", 3) or 3))
        known = set(self.taxonomy or [])
        options: List[str] = []
        for c in [result.get("category")] + list(result.get("alternatives") or []):
            c = str(c or "").strip()
            if not c or c in options or c in self.parent_set or (known and c not in known):
                continue
            options.append(c)
            if len(options) >= limit:
                break
        result["choices"] = [{"category": c, "category_id": self.category_ids.get(c)} for c in options]
        conf = float(result.get("confidence") or 0.0)
        result["choice_mode"] = bool(
            len(options) >= 2 and (result.get("needs_review") or conf < float(getattr(_st, "CHOICE_THRESHOLD", 0.7))))
        return result

    # ------------------------------------------------------------ предсказание
    def predict_ticket(
        self,
        title: str,
        description: str,
        location: str = "",
        group: str = "",
        requester: str = "",
        followups: str = "",
        ticket_id: int = 0,
        images: Optional[List[Dict[str, str]]] = None,
        interactive: bool = False,
    ) -> Dict[str, Any]:
        pool, pool_index = self._index_snapshot()
        w_emb, w_lex = EMBEDDING_WEIGHT, 1.0 - EMBEDDING_WEIGHT
        # живой путь получает сырой HTML (Ticket.content / search API) — чистим так же, как пул и eval
        ctx = TicketContext(
            ticket_id=int(ticket_id or 0),
            title=clean_html_text(str(title or "")),
            description=clean_html_text(str(description or "")),
            location=clean_html_text(str(location or "")),
            group=clean_html_text(str(group or "")),
            requester=clean_html_text(str(requester or "")),
            source="",
        )
        ctx.followups = clean_html_text(str(followups or ""))
        from assist import settings as _settings

        examples = build_examples(
            pool, ctx, k=_settings.FEWSHOT_K, corrected_boost=_settings.CORRECTION_BOOST,
            embedder=None, w_emb=w_emb, w_lex=w_lex, index=pool_index,
        ) if pool else None
        pred = predict_single(
            ctx, self.taxonomy, self.llm_interactive if interactive else self.llm,
            threshold=self.threshold,
            examples=examples,
            parent_categories=self.parent_set,
            min_context_tokens=MIN_CONTEXT_TOKENS,
            images=images,
        )
        tt = pred.ticket_type or ""
        used_llm = self.llm_interactive if interactive else self.llm
        model = self.model_label
        if getattr(used_llm, "disable_thinking", False) is True:
            model = f"{model}+nothink"  # видно в predictions.model, какой режим дал ответ
        return {
            "category": pred.category or "",
            "confidence": pred.confidence,
            "alternatives": list(pred.alternatives or []),
            "reason": humanize_reason(pred.reason, examples, pred.category or ""),
            "needs_review": bool(pred.needs_review),
            "model": model,
            "ticket_type": tt,
            "ticket_type_name": TICKET_TYPE_MAP.get(tt, ""),
            "type_confidence": float(pred.type_confidence or 0.0),
        }

    def _predict_with_vision_fallback(
        self,
        *,
        ticket_id: int,
        title: str,
        description: str,
        location: str = "",
        group: str = "",
        requester: str = "",
        followups: str = "",
        interactive: bool = False,
    ) -> Dict[str, Any]:
        """Если к заявке прикреплены картинки — сразу делает Текст+Vision; при ошибке Vision — fallback на текст."""
        imgs: List[Dict[str, str]] = []
        if hasattr(self.client, "get_ticket_images"):
            try:
                imgs = self.client.get_ticket_images(
                    int(ticket_id), raw_html=description, followups_html=followups,
                )
            except Exception as e:
                logger.warning("vision fetch #%s: %s", ticket_id, e)
                imgs = []
        if imgs:
            try:
                v_res = self.predict_ticket(
                    title=title, description=description, location=location,
                    group=group, requester=requester, followups=followups,
                    ticket_id=ticket_id, images=imgs, interactive=interactive,
                )
                if v_res.get("category"):
                    return v_res
                logger.warning("vision empty category #%s, falling back to text-only", ticket_id)
            except Exception as e:
                logger.warning("vision predict #%s failed (%s), falling back to text-only", ticket_id, e)
        return self.predict_ticket(
            title=title, description=description, location=location,
            group=group, requester=requester, followups=followups, ticket_id=ticket_id,
            interactive=interactive,
        )

    def _log_served(self, ticket_id: int, result: Dict[str, Any], source: str) -> None:
        """Журнал показанных подсказок для честной сверки; сбой записи не ломает подсказку."""
        try:
            storage.log_served(self.db_path, ticket_id, result, source)
        except Exception as e:
            logger.warning("served #%s: %s", ticket_id, e)

    def predict_and_cache(self, ticket_id: int, result: Dict[str, Any]) -> None:
        storage.cache_prediction(self.db_path, ticket_id, self.prompt_hash, result)

    def get_recent_suggest(self, ticket_id: int, ttl_sec: int = 300) -> Optional[Dict[str, Any]]:
        """Короткий кэш интерактивных подсказок (включая needs_review=True) для pollCached."""
        with self._inflight_lock:
            entry = self._suggest_cache.get(int(ticket_id))
        if not entry:
            return None
        if entry.get("prompt_hash") != self.prompt_hash or (time.time() - entry.get("ts", 0.0)) > ttl_sec:
            return None
        return dict(entry["data"])

    def suggest_by_id(self, ticket_id: int) -> Dict[str, Any]:
        """Сервер сам читает заявку из GLPI (GET) и предсказывает.

        Возвращает {'found': True, ...result} или {'found': False, 'error': ...}.
        Ошибка LLM → {'found': False, 'error': 'модель недоступна'} (роутер даст 502).
        """
        cached = storage.get_cached(self.db_path, ticket_id, prompt_hash=self.prompt_hash)
        if cached and cached["category"]:
            return {"found": True, **cached}

        with self._inflight_lock:
            slot = self._inflight.get(ticket_id)
            is_owner = slot is None
            if is_owner:
                slot = {"event": threading.Event(), "result": None}
                self._inflight[ticket_id] = slot
        ev: threading.Event = slot["event"]
        if not is_owner:
            ev.wait(timeout=90)
            shared = slot.get("result")
            if isinstance(shared, dict):
                return dict(shared)
            cached = storage.get_cached(self.db_path, ticket_id, prompt_hash=self.prompt_hash)
            if cached and cached["category"]:
                return {"found": True, **cached}
            return {"found": False, "error": "модель занята, повторите", "status": 503}
        try:
            with ThreadPoolExecutor(max_workers=2) as io_pool:
                fut_t = io_pool.submit(self.client.get_ticket, ticket_id)
                fut_fu = io_pool.submit(fetch_followups, self.client, int(ticket_id))
                t = fut_t.result()
                if not t:
                    out = {"found": False, "error": "заявка не найдена", "status": 404}
                    slot["result"] = out
                    return out
                requester_id = t.get("users_id_recipient") or t.get("users_id_requester")
                t_fu = followups_to_text(fut_fu.result(), requester_id=requester_id)
            t_title, t_desc = str(t.get("name") or ""), str(t.get("content") or "")
            chash = _content_hash(t_title, t_desc, t_fu)
            # неуверенный результат (needs_review) не пересчитываем, пока текст заявки не изменился
            with self._inflight_lock:
                entry = self._suggest_cache.get(int(ticket_id))
            if (entry and entry.get("prompt_hash") == self.prompt_hash and entry.get("hash") == chash
                    and (time.time() - entry.get("ts", 0.0)) < SUGGEST_REVIEW_TTL_SEC):
                out = {"found": True, **entry["data"]}
                slot["result"] = out
                return out
            result = self._predict_with_vision_fallback(
                title=t_title,
                description=t_desc,
                location=str(t.get("locations_id") or ""),
                group=str(t.get("groups_id_recipient") or ""),
                requester=str(t.get("users_id_requester") or ""),
                followups=t_fu,
                ticket_id=int(ticket_id),
                interactive=True,
            )
            if not result["needs_review"]:
                self.predict_and_cache(ticket_id, result)
            self._log_served(ticket_id, result, "interactive")
            with self._inflight_lock:
                self._suggest_cache[int(ticket_id)] = {
                    "ts": time.time(), "prompt_hash": self.prompt_hash, "hash": chash, "data": dict(result),
                }
                if len(self._suggest_cache) > 500:  # не растёт бесконечно
                    horizon = time.time() - SUGGEST_REVIEW_TTL_SEC
                    for k in [k for k, v in self._suggest_cache.items() if v.get("ts", 0.0) < horizon]:
                        del self._suggest_cache[k]
            storage.log_event(self.db_path, ticket_id, "predicted", {
                "category": result["category"], "confidence": result["confidence"],
            })
            out = {"found": True, **result}
            slot["result"] = out
            return out
        except Exception as e:
            logger.error("suggest_by_id %s: %s", ticket_id, e)
            out = {"found": False, "error": "модель недоступна", "status": 502}
            slot["result"] = out
            return out
        finally:
            with self._inflight_lock:
                self._inflight.pop(ticket_id, None)
            ev.set()

    # ------------------------------------------------------------ фоновые задачи
    def _note_llm_overload(self, err: Exception, cooldown_sec: int = 120) -> None:
        """Шлюз перегружен (502/503/timeout) — поллер замолкает на cooldown_sec; интерактив не затрагивается."""
        msg = str(err)
        if "HTTP 503" in msg or "HTTP 502" in msg or "network error" in msg:
            self._llm_cooldown_until = time.time() + cooldown_sec
            logger.warning("poller: LLM перегружен (%s) — пауза %d с", msg[:120], cooldown_sec)

    def poller_once(self) -> int:
        if time.time() < self._llm_cooldown_until:
            logger.debug("poller: пауза из-за перегрузки LLM, цикл пропущен")
            self.last_poll = datetime.now().isoformat(timespec="seconds")
            return 0
        since = (datetime.now() - timedelta(hours=WINDOW_HOURS)).strftime("%Y-%m-%d %H:%M:00")
        page = search_tickets_without_category(self.client, since, 0, POLL_PAGE_SIZE - 1, group_filter=self.group_filter)
        from assist import settings as _st

        cache_unsure = bool(getattr(_st, "CACHE_UNSURE", False))
        # при кэше неуверенных они не «известны»: перепроверка идёт по расписанию _review_state (15 мин → 1 ч → 4 ч)
        known = storage.fresh_known_ids(self.db_path, self.prompt_hash, PREDICT_TTL_HOURS, only_confident=cache_unsure)
        now_ts = time.time()
        max_attempts = max(1, _env_int("ASSIST_REVIEW_MAX_ATTEMPTS", 3))
        self._review_cleanup(now_ts)
        uncategorized = filter_candidates(page, set())
        fresh = []
        for r in uncategorized:
            tid = _rec_id(r)
            if tid in known:
                continue
            with self._review_lock:
                st = self._review_state.get(tid)
            if st and now_ts < st["next_ts"]:
                continue
            fresh.append(r)
        batch = fresh[:MAX_PER_POLL]
        logger.info(
            "poller: из поиска %d, без категории %d, новых %d, в батче %d, max(id) в выборке %s",
            len(page), len(uncategorized), len(fresh), len(batch),
            max((_rec_id(r) for r in page), default=0),
        )
        if not batch:
            self.last_poll = datetime.now().isoformat(timespec="seconds")
            return 0
        fu_map = fetch_followups_batch(self.client, [_rec_id(r) for r in batch])
        # сверка хэша текста: исчерпавшие попытки и не менявшиеся заявки не считаем
        to_process = []
        hashes: Dict[int, str] = {}
        for r in batch:
            tid = _rec_id(r)
            h = _content_hash(r.get("1"), r.get("21"), fu_map.get(tid, ""))
            hashes[tid] = h
            with self._review_lock:
                st = self._review_state.get(tid)
                if st and st["hash"] != h:
                    st["attempts"] = 0
                    st["next_ts"] = 0.0
                    st["hash"] = h
                elif st and st["attempts"] >= max_attempts:
                    st["next_ts"] = now_ts + 900 * 4 ** (max_attempts - 1)
                    st["ts"] = now_ts
                    logger.debug("poller: #%s пропущен — исчерпаны попытки, текст не менялся", tid)
                    continue
            to_process.append(r)
        batch = to_process
        done = 0
        workers = max(1, min(_env_int("ASSIST_POLLER_WORKERS", 3), len(batch))) if batch else 1

        def _process_rec(rec: Dict[str, Any]) -> bool:
            tid = _rec_id(rec)
            if time.time() < self._llm_cooldown_until:
                return False  # шлюз перегружен — остаток батча не считаем
            try:
                res = self._predict_with_vision_fallback(
                    title=str(rec.get("1") or ""),
                    description=str(rec.get("21") or ""),
                    location=str(rec.get("83") or ""),
                    group=str(rec.get("8") or ""),
                    requester=str(rec.get("4") or ""),
                    followups=fu_map.get(tid, ""),
                    ticket_id=tid,
                )
                if not res.get("needs_review") and res.get("category"):
                    self.predict_and_cache(tid, res)
                    self._log_served(tid, res, "poller")
                    with self._review_lock:
                        self._review_state.pop(tid, None)
                    logger.info("poller: #%s -> %s (%s)", tid, (res["category"] or "")[:60], res["confidence"])
                    return True
                if cache_unsure and res.get("category"):
                    # этап 4: неуверенный результат тоже в кэш и в журнал — специалист увидит его сразу (режим выбора),
                    # а перепроверка ниже (state/attempts) остаётся: вдруг текст дополнили
                    self.predict_and_cache(tid, res)
                    self._log_served(tid, res, "poller")
                    logger.info("poller: #%s неуверенный результат в кэше -> %s (%s)", tid,
                                (res["category"] or "")[:60], res["confidence"])
                # Не морозим заявку в SQLite на 24ч: пересчёт с растущей паузой (15м → 1ч → 4ч),
                # после max_attempts — только если изменился текст/followups
                t_now = time.time()
                with self._review_lock:
                    st = self._review_state.setdefault(
                        tid, {"hash": hashes.get(tid, ""), "attempts": 0, "next_ts": 0.0, "ts": t_now})
                    st["hash"] = hashes.get(tid, st["hash"])
                    st["attempts"] += 1
                    st["next_ts"] = t_now + 900 * 4 ** (st["attempts"] - 1)
                    st["ts"] = t_now
                    attempts, wait_min = st["attempts"], (st["next_ts"] - t_now) / 60
                logger.info("poller: #%s needs_review (попытка %d/%d, следующая через %d мин)",
                            tid, attempts, max_attempts, wait_min)
            except LLMError as e:
                logger.warning("poller: #%s: %s", tid, e)
                self._note_llm_overload(e)
            except Exception as e:
                logger.warning("poller: #%s: %s", tid, e)
            return False

        if workers == 1:
            for rec in batch:
                if _process_rec(rec):
                    done += 1
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool_ex:
                futures = [pool_ex.submit(_process_rec, rec) for rec in batch]
                for fut in as_completed(futures):
                    if fut.result():
                        done += 1
        self.last_poll = datetime.now().isoformat(timespec="seconds")
        return done

    def _review_cleanup(self, now_ts: float) -> None:
        """Чистит состояние needs_review от заявок старше окна поллера."""
        horizon = WINDOW_HOURS * 3600
        with self._review_lock:
            for tid in [t for t, st in self._review_state.items() if now_ts - st.get("ts", 0.0) > horizon]:
                del self._review_state[tid]

    def reconcile_once(self) -> Dict[str, int]:
        """Пассивная правда: предсказания vs то, что выбрали специалисты.

        Сетевой обход заявок (до ~40с на 200 тикетов) идёт БЕЗ блокировки
        файла коррекций — файл открывается и коммитится одним коротким
        locked-блоком в конце, чтобы не держать лок на всё время reconcile
        и не блокировать параллельный /feedback дольше, чем нужно.
        """
        checked = mismatches = 0
        # Этап 1 (2026-12): берём ВСЕ показанные заявки, ещё не сверенные (раньше — 200 последних,
        # т.е. малая часть потока), старые первыми.
        shown_ids = storage.unreconciled_event_ticket_ids(
            self.db_path, ["shown", "applied"], days=7, limit=RECONCILE_LIMIT)
        if not shown_ids:
            self.last_reconcile = datetime.now().isoformat(timespec="seconds")
            return {"checked": 0, "mismatches": 0}
        pending: List[tuple] = []
        for tid in shown_ids:
            t = self.client.get_ticket(tid)
            if not t:
                continue
            actual = str(t.get("itilcategories_id") or "").strip()
            actual_type = str(t.get("type") or "").strip()
            if actual_type not in ("1", "2"):
                actual_type = ""
            checked += 1
            time.sleep(0.2)
            if not actual or actual in ("0", "&nbsp;"):
                continue
            # Сверяем то, что специалист мог видеть: журнал served (включая неуверенные подсказки),
            # а для заявок до появления журнала — кэш predictions (там только уверенные).
            shown = storage.latest_served(self.db_path, tid)
            src = "served"
            if not shown:
                shown = storage.get_cached(self.db_path, tid)
                src = "cache"
            if not shown or not shown["category"]:
                continue
            pred_cat = str(shown["category"] or "").strip()
            leaf_pred = pred_cat.split(">")[-1].strip()
            leaf_actual = actual.split(">")[-1].strip()
            cat_matches = actual.casefold() == pred_cat.casefold() or (leaf_actual and leaf_actual.casefold() == leaf_pred.casefold())
            try:
                status = int(t.get("status") or 0)
            except (TypeError, ValueError):
                status = 0
            # категорию ставит решающий специалист при «Решена» — сверяем один раз, когда заявка решена/закрыта
            choice_ok = False
            if status >= 5:
                alts_shown = [str(a).strip() for a in (shown.get("alternatives") or [])]

                def _same(a: str, b: str) -> bool:
                    la, lb = a.split(">")[-1].strip().casefold(), str(b).split(">")[-1].strip().casefold()
                    return a.casefold() == str(b).strip().casefold() or (bool(la) and la == lb)

                alt_hit = any(_same(actual, a) for a in alts_shown)
                from assist import settings as _st

                options = [pred_cat] + alts_shown
                options = [c for i, c in enumerate(options) if c and c not in options[:i]][:max(1, int(_st.CHOICE_MAX))]
                in_options = any(_same(actual, c) for c in options)
                choice_events = storage.events_for_ticket(self.db_path, tid, ["choice"])
                picked = [e for e in choice_events if int(e.get("chosen_index", -1)) >= 0 and e.get("chosen")]
                # выбор специалиста подтверждён, если финальная категория GLPI совпала с выбранным вариантом
                choice_ok = any(_same(actual, str(e.get("chosen"))) for e in picked)
                conf_shown = float(shown.get("confidence") or 0.0)
                choice_mode = bool(choice_events) or bool(
                    getattr(_st, "CACHE_UNSURE", False) and len(options) >= 2
                    and (shown.get("needs_review") or conf_shown < float(_st.CHOICE_THRESHOLD)))
                storage.log_event(self.db_path, tid, "reconciled", {
                    "top1": bool(cat_matches), "top3": bool(cat_matches or alt_hit),
                    "auto": not bool(shown.get("needs_review")),
                    "confidence": shown.get("confidence"), "model": shown.get("model") or "",
                    "src": src,
                    "choice_mode": choice_mode, "in_options": bool(in_options),
                    "choice_index": (int(picked[-1]["chosen_index"]) if picked else None),
                })
            # Тип заявки исключён из расхождений (этап 1, Q16): в GLPI он почти всегда «Инцидент» по умолчанию.
            if cat_matches:
                if choice_ok:  # специалист выбрал вариант в режиме выбора и закрыл заявку с ним — метка source="choice"
                    pending.append((
                        tid, actual, str(t.get("name") or ""),
                        str(t.get("locations_id") or ""), str(t.get("content") or "")[:2000],
                        actual_type, "", "", "choice",
                    ))
                continue
            mismatches += 1
            # reconcile перепроверяет нерешённые заявки каждые 6 ч — то же расхождение пишем один раз
            if not storage.has_event(self.db_path, tid, "mismatch",
                                     {"predicted": shown["category"], "chosen": actual}):
                storage.log_event(self.db_path, tid, "mismatch", {
                    "predicted": shown["category"], "chosen": actual,
                    "predicted_type": str(shown.get("ticket_type") or ""), "chosen_type": actual_type,
                    "auto": not bool(shown.get("needs_review")),
                })
            pending.append((
                tid, actual, str(t.get("name") or ""),
                str(t.get("locations_id") or ""), str(t.get("content") or "")[:2000],
                actual_type, pred_cat, "", "choice" if choice_ok else "correction",
            ))
        if pending:
            with correction_store(self.corrections_path) as store:
                for tid, actual, title, location, description, a_type, not_cat, not_t, c_source in pending:
                    if not store.contains(tid):
                        store.add(
                            tid, actual, title=title, location=location, description=description,
                            ticket_type=a_type, not_category=not_cat, not_type=not_t, source=c_source,
                        )
            self.set_pool(apply_corrections_to_pool(self.pool, self.corrections_path))
        if checked:
            logger.info("reconcile: проверено %s, расхождений %s", checked, mismatches)
        self.last_reconcile = datetime.now().isoformat(timespec="seconds")
        return {"checked": checked, "mismatches": mismatches}

    def cleanup_once(self) -> int:
        removed = storage.cleanup_old_predictions(self.db_path, PREDICT_CLEANUP_DAYS)
        removed += storage.cleanup_old_events(self.db_path, EVENTS_CLEANUP_DAYS)
        return removed

    def loops(self) -> List[tuple]:
        """(имя, функция-цикл) для запуска потоков main.py."""
        def _poller():
            while True:
                try:
                    self.poller_once()
                except Exception as e:
                    logger.error("poller: %s", e)
                time.sleep(max(15, _env_int("ASSISTANT_POLL_INTERVAL", 90)))

        def _pool_refresh():
            while True:
                try:
                    self.refresh_pool_from_glpi()
                except Exception as e:
                    logger.error("pool_refresh: %s", e)
                try:
                    self.reload_taxonomy()  # B3: таксономия живёт своей жизнью в GLPI
                except Exception as e:
                    logger.error("taxonomy_reload: %s", e)
                try:
                    self.refresh_category_ids()  # переезжают/переименовываются категории — id должны быть свежими
                except Exception as e:
                    logger.error("category_ids: %s", e)
                time.sleep(max(3600, _env_int("ASSISTANT_POOL_REFRESH_HOURS", 12) * 3600))

        def _reconcile():
            time.sleep(60)  # дать поллеру разогреть кэш
            while True:
                try:
                    self.reconcile_once()
                except Exception as e:
                    logger.error("reconcile: %s", e)
                time.sleep(max(1800, _env_int("ASSISTANT_RECONCILE_HOURS", 6) * 3600))

        def _cleanup():
            while True:
                try:
                    self.cleanup_once()
                except Exception as e:
                    logger.error("cleanup: %s", e)
                time.sleep(6 * 3600)

        def _digest():
            from .digest import maybe_send_daily_digest

            while True:
                try:
                    target_hour = _env_int("ASSIST_TG_DIGEST_HOUR", 9)
                    maybe_send_daily_digest(self.db_path, target_hour=target_hour)
                except Exception as e:
                    logger.error("digest: %s", e)
                time.sleep(900)

        def _kb_curator():
            from .kb_curator import maybe_send_kb_proposals

            time.sleep(120)
            while True:
                try:
                    target_hour = _env_int("ASSIST_TG_KB_HOUR", 10)
                    maybe_send_kb_proposals(self, target_hour=target_hour)
                except Exception as e:
                    logger.error("kb_curator: %s", e)
                time.sleep(1800)

        return [("poller", _poller), ("pool_refresh", _pool_refresh), ("reconcile", _reconcile), ("cleanup", _cleanup), ("digest", _digest), ("kb_curator", _kb_curator)]


def _content_hash(title: Any, description: Any, followups: Any) -> str:
    """Хэш текста заявки (тема + описание + followups) — по тем же строкам, что идут в предсказание."""
    raw = "\n".join(str(x or "") for x in (title, description, followups))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _rec_id(rec: Dict[str, Any]) -> int:
    try:
        return int(str(rec.get("2") or 0))
    except (TypeError, ValueError):
        return 0


def _env_int(name: str, default: int) -> int:
    import os

    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
