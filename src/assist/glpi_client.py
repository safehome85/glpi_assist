"""GLPI REST API клиент с управлением сессией, ретраями и кэшем токена.

СТРОГО read-only: только GET и lifecycle сессии. Write-методов в модуле нет и не
должно появиться (жёсткое правило проекта).

Порт из ~/glpi-assistant/glpi_client.py (боевой, проверен) с тремя отличиями:
- метод request_with_retry публичный (вызывается модулями фич);
- добавлен get_ticket() — точечное чтение заявки с expand_dropdowns;
- токен сессии кэшируется в data/.glpi_session_token.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Set

import requests
from requests.adapters import HTTPAdapter

from .paths import session_token_file_for
from .settings import GLPI_APP_TOKEN, GLPI_LOGIN, GLPI_PASSWORD, GLPI_URL, GLPI_USER_TOKEN

logger = logging.getLogger("assist.glpi")


# ---- Vision: сжатие и кэш картинок -------------------------------------------------
VISION_MAX_SIDE = int(os.getenv("ASSIST_VISION_MAX_SIDE", "1024") or 1024)
_IMG_CACHE_MAX = 200
_img_cache: "OrderedDict[str, Optional[Dict[str, str]]]" = OrderedDict()
_img_cache_lock = threading.Lock()
_pillow_warned = False


def _img_cache_get(doc_id: str):
    with _img_cache_lock:
        if doc_id in _img_cache:
            _img_cache.move_to_end(doc_id)
            return True, _img_cache[doc_id]
    return False, None


def _img_cache_put(doc_id: str, value: Optional[Dict[str, str]]) -> None:
    with _img_cache_lock:
        _img_cache[doc_id] = value
        _img_cache.move_to_end(doc_id)
        while len(_img_cache) > _IMG_CACHE_MAX:
            _img_cache.popitem(last=False)


def _compress_image(raw: bytes, max_side: int = 0) -> Optional[bytes]:
    """JPEG q80, длинная сторона ≤ max_side, EXIF-поворот применён. None — Pillow не смог открыть."""
    from PIL import Image, ImageOps

    max_side = max_side or VISION_MAX_SIDE
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            else:
                im = im.convert("RGB")
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80, optimize=True)
            return buf.getvalue()
    except Exception as e:  # битый файл, decompression bomb и т.п.
        logger.warning("vision: не удалось обработать изображение: %s", e)
        return None


class GLPIConfigError(RuntimeError):
    pass


class GLPIClient:
    """Read-only клиент GLPI API.

    persistent=True (сервис/cron): переиспользует живой session_token с диска,
    НЕ убивает сессию по выходе, при 401 автоматически пересоздаёт.
    """

    def __init__(
        self,
        base_url: str = "",
        app_token: str = "",
        user_token: str = "",
        login: str = "",
        password: str = "",
        persistent: bool = False,
        session_token_file: Optional[str] = None,
    ):
        self.base_url = (base_url or GLPI_URL).rstrip("/")
        self.app_token = app_token or GLPI_APP_TOKEN
        self.user_token = user_token or GLPI_USER_TOKEN
        self.login = login or GLPI_LOGIN
        self.password = password or GLPI_PASSWORD
        has_creds = bool(self.login and self.password)
        if not (self.base_url and self.app_token and (self.user_token or has_creds)):
            raise GLPIConfigError(
                "Нужны GLPI_URL, GLPI_APP_TOKEN и (GLPI_USER_TOKEN или GLPI_LOGIN+GLPI_PASSWORD) в .env"
            )
        self.persistent = persistent
        self.session_token: Optional[str] = None
        self._token_file = session_token_file or str(session_token_file_for(self.base_url))
        self._reauth_lock = threading.Lock()
        self._session = requests.Session()
        adapter = HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=0)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    # ---- кэш сессионного токена ----
    def _load_cached_token(self) -> Optional[str]:
        if not os.path.exists(self._token_file):
            return None
        try:
            with open(self._token_file, "r", encoding="utf-8") as f:
                return f.read().strip() or None
        except Exception:
            return None

    def _save_cached_token(self, tok: str) -> None:
        try:
            os.makedirs(os.path.dirname(self._token_file), exist_ok=True)
            fd = os.open(self._token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(tok)
            os.chmod(self._token_file, 0o600)
        except Exception as e:
            logger.warning("Не удалось закэшировать session token: %s", e)

    def _drop_cached_token(self) -> None:
        try:
            if os.path.exists(self._token_file):
                os.remove(self._token_file)
        except Exception:
            pass

    def __enter__(self):
        self.init_session()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self.persistent:
            self.kill_session()

    def _get_headers(self, with_session: bool = True) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "App-Token": self.app_token or ""}
        if with_session and self.session_token:
            headers["Session-Token"] = self.session_token
        elif not with_session and self.user_token:
            headers["Authorization"] = f"user_token {self.user_token}"
        return headers

    def request_with_retry(self, method: str, url: str, max_retries: int = 5, **kwargs) -> requests.Response:
        """GET-запрос с экспоненциальным бэкоффом; при 401 в persistent-режиме
        один раз пересоздаёт сессию."""
        delay = 1.0
        req_kwargs = kwargs.copy()
        req_kwargs.setdefault("timeout", 120)
        reauth_done = False

        for attempt in range(1, max_retries + 1):
            try:
                response = self._session.request(method, url, **req_kwargs)
                if response.status_code in (200, 206):
                    return response
                if (
                    response.status_code == 401
                    and self.persistent
                    and self.session_token
                    and not reauth_done
                ):
                    reauth_done = True
                    # Лок + повторная проверка токена: без них несколько потоков,
                    # получивших 401 одновременно (поллер/reconcile/live-трафик,
                    # один requests.Session на клиент), независимо пересоздавали бы
                    # сессию и гонялись за файлом кэша токена.
                    token_before = self.session_token
                    with self._reauth_lock:
                        if self.session_token == token_before:
                            logger.warning("GLPI session expired (401) — reinitializing.")
                            self.session_token = None
                            self._drop_cached_token()
                            self.init_session()
                        else:
                            logger.info("GLPI session уже переавторизована другим потоком.")
                    req_kwargs["headers"] = self._get_headers(with_session=True)
                    attempt = 0
                    delay = 1.0
                    continue
                if response.status_code in (500, 502, 503, 504):
                    logger.warning(
                        "Server error %s on %s. Retry %s/%s in %.1fs",
                        response.status_code, url, attempt, max_retries, delay,
                    )
                    time.sleep(delay)
                    delay = min(delay * 2, 30.0)
                    continue
                return response
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                logger.warning("Network error on %s: %s. Retry %s/%s in %.1fs", url, e, attempt, max_retries, delay)
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
                if attempt == max_retries:
                    raise

        raise RuntimeError(f"Failed to execute {method} on {url} after {max_retries} retries.")

    def init_session(self) -> str:
        if self.persistent:
            cached = self._load_cached_token()
            if cached:
                self.session_token = cached
                logger.info("Reusing cached GLPI session token.")
                return cached
        url = f"{self.base_url}/apirest.php/initSession"
        headers = self._get_headers(with_session=False)
        params = None
        if not self.user_token and self.login and self.password:
            # дев-режим: базовая авторизация логином/паролем (GLPI 11: login/password открытым текстом)
            params = {"login": self.login, "password": self.password}
        res = self.request_with_retry("GET", url, headers=headers, params=params, timeout=30)
        if res.status_code != 200:
            raise GLPIConfigError(f"Failed to init GLPI session: HTTP {res.status_code} - {res.text[:200]}")
        self.session_token = res.json().get("session_token")
        if self.persistent and self.session_token:
            self._save_cached_token(self.session_token)
        logger.info("GLPI API session initialized.")
        return self.session_token or ""

    def kill_session(self) -> None:
        if not self.session_token:
            return
        if not self.persistent:
            url = f"{self.base_url}/apirest.php/killSession"
            try:
                self._session.get(url, headers=self._get_headers(with_session=True), timeout=10)
            except Exception as e:
                logger.warning("Error killing GLPI session: %s", e)
        self.session_token = None

    def get_ticket(self, ticket_id: int) -> Optional[Dict[str, Any]]:
        """Читает заявку (GET Ticket/{id}, expand_dropdowns) → dict или None."""
        url = f"{self.base_url}/apirest.php/Ticket/{int(ticket_id)}"
        try:
            res = self.request_with_retry(
                "GET", url, headers=self._get_headers(),
                params={"expand_dropdowns": "true"}, timeout=30,
            )
        except Exception as e:
            logger.warning("get_ticket #%s: %s", ticket_id, e)
            return None
        if res.status_code not in (200, 206):
            return None
        try:
            data = res.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("id") else None

    def fetch_all_items(self, itemtype: str, page_size: int = 1000, expand_dropdowns: bool = True) -> List[Dict[str, Any]]:
        """Все элементы типа с пагинацией (для таксономии ITILCategory)."""
        all_items: List[Dict[str, Any]] = []
        start = 0
        total_count: Optional[int] = None
        while True:
            end = start + page_size - 1
            url = f"{self.base_url}/apirest.php/{itemtype}/"
            params = {
                "range": f"{start}-{end}",
                "expand_dropdowns": "true" if expand_dropdowns else "false",
            }
            res = self.request_with_retry("GET", url, headers=self._get_headers(), params=params, timeout=60)
            if res.status_code not in (200, 206):
                logger.error("Error fetching %s [%s-%s]: %s", itemtype, start, end, res.status_code)
                break
            items = res.json()
            if not isinstance(items, list) or not items:
                break
            all_items.extend(items)
            cr = res.headers.get("Content-Range", "")
            if "/" in cr:
                try:
                    total_count = int(cr.split("/")[-1])
                except ValueError:
                    pass
            if total_count is not None and len(all_items) >= total_count:
                break
            if len(items) < page_size:
                break
            start += page_size
        logger.info("Fetched %s items for %s.", len(all_items), itemtype)
        return all_items

    @staticmethod
    def _signature_doc_ids(html: str) -> Set[str]:
        """ID документов, встроенных в email-подпись (moz-signature), чтобы не кормить их Vision."""
        if not html or "moz-signature" not in html:
            return set()
        sig_ids: Set[str] = set()
        for part in html.split("moz-signature")[1:]:
            sig_ids.update(re.findall(r"docid=(\d+)", part))
        return sig_ids

    def get_ticket_images(
        self,
        ticket_id: int,
        raw_html: str = "",
        followups_html: str = "",
        max_images: int = 4,
        min_bytes: int = 5_000,
        max_bytes: int = 3_000_000,
    ) -> List[Dict[str, str]]:
        """Скачивает до `max_images` изображений заявки для Vision-анализа (GET-only)."""
        url = f"{self.base_url}/apirest.php/Ticket/{int(ticket_id)}"
        try:
            res = self.request_with_retry(
                "GET", url, headers=self._get_headers(),
                params={"with_documents": "true"}, timeout=15,
            )
        except Exception as e:
            logger.warning("get_ticket_images #%s: %s", ticket_id, e)
            return []
        if res.status_code not in (200, 206):
            return []
        try:
            data = res.json()
        except ValueError:
            return []
        docs = data.get("_documents") if isinstance(data, dict) else None
        if not isinstance(docs, list) or not docs:
            return []

        sig_ids = self._signature_doc_ids(raw_html) | self._signature_doc_ids(followups_html)
        candidates = []
        for d in docs:
            did = str(d.get("id") or "").strip()
            if not did or did in sig_ids:
                continue
            mime = str(d.get("mime") or "").lower()
            fname = str(d.get("filename") or "").lower()
            if mime.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
                candidates.append((did, mime or "image/png"))

        out: List[Dict[str, str]] = []
        for did, mime in candidates[-max_images:]:
            hit, cached_img = _img_cache_get(did)
            if hit:  # уже скачано и сжато — повторный расчёт заявки не ходит за файлами
                if cached_img:
                    out.append(dict(cached_img))
                continue
            doc_url = f"{self.base_url}/apirest.php/Document/{did}"
            try:
                dl = self.request_with_retry(
                    "GET", doc_url,
                    headers={**self._get_headers(), "Accept": "application/octet-stream"},
                    params={"alt": "media"}, timeout=15,
                )
            except Exception as e:
                logger.warning("download doc %s for #%s: %s", did, ticket_id, e)
                continue
            if dl.status_code not in (200, 206):
                continue
            raw = dl.content or b""
            if len(raw) < min_bytes or len(raw) > max_bytes:  # фильтр — по исходному файлу
                _img_cache_put(did, None)
                continue
            try:
                packed = _compress_image(raw)
                out_mime = "image/jpeg"
            except ImportError:  # Pillow не установлен в образе — шлём как есть
                global _pillow_warned
                if not _pillow_warned:
                    logger.warning("Pillow не установлен — изображения не сжимаются")
                    _pillow_warned = True
                packed, out_mime = raw, mime
            if packed is None:
                _img_cache_put(did, None)
                continue
            item = {"mime": out_mime, "b64": base64.b64encode(packed).decode("ascii")}
            _img_cache_put(did, item)
            out.append(dict(item))
        logger.debug("vision #%s: %d изображений, base64 %d КБ (исходных файлов не сохраняем)",
                     ticket_id, len(out), sum(len(i["b64"]) for i in out) // 1024)
        return out

    def get_knowbase_items(self) -> List[Dict[str, Any]]:
        """Возвращает активные статьи Базы знаний GLPI с названиями категорий (GET-only)."""
        from assist.text import clean_html_text

        cats_raw = self.fetch_all_items("KnowbaseItemCategory")
        cat_map: Dict[str, str] = {}
        for c in cats_raw:
            cid = str(c.get("id") or "").strip()
            cname = str(c.get("completename") or c.get("name") or "").strip()
            if cid and cname:
                cat_map[cid] = cname

        items_raw = self.fetch_all_items("KnowbaseItem")
        out: List[Dict[str, Any]] = []
        for it in items_raw:
            try:
                iid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if not iid:
                continue
            name = clean_html_text(it.get("name"))
            answer = clean_html_text(it.get("answer"))
            if not name and not answer:
                continue
            cid = str(it.get("knowbaseitemcategories_id") or "").strip()
            out.append({
                "id": iid,
                "name": name,
                "answer": answer[:4000],
                "category": cat_map.get(cid, ""),
                "is_faq": bool(it.get("is_faq")),
            })
        return out

    def get_ticket_solutions(self, ticket_id: int) -> str:
        """Возвращает очищенный текст решений (ITILSolution) по заявке (GET-only)."""
        from assist.text import clean_html_text

        url = f"{self.base_url}/apirest.php/Ticket/{int(ticket_id)}/ITILSolution"
        try:
            res = self.request_with_retry("GET", url, headers=self._get_headers(), timeout=10)
        except Exception as e:
            logger.warning("get_ticket_solutions #%s: %s", ticket_id, e)
            return ""
        if res.status_code not in (200, 206):
            return ""
        try:
            data = res.json()
        except ValueError:
            return ""
        if not isinstance(data, list):
            return ""
        parts = [clean_html_text(s.get("content")) for s in data if isinstance(s, dict)]
        return " | ".join(p for p in parts if p)[:2000]
