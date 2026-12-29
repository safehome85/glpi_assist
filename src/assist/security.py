"""Авторизация API: статический токен в заголовке (LAN-контур).

/health и раздача моста (bridge.js/manifest) — без токена; остальное — с ним.
"""
from __future__ import annotations

import hmac
import logging

from fastapi import HTTPException, Request

from .settings import ASSISTANT_TOKEN

logger = logging.getLogger("assist.security")

ACCEPTED_HEADERS = ("X-Assist-Token", "X-Pilot-Token")  # второй — совместимость со старой панелью

_warned_empty_token = False


def check_token(request: Request) -> None:
    if not ASSISTANT_TOKEN:
        global _warned_empty_token
        if not _warned_empty_token:
            logger.warning(
                "ASSISTANT_TOKEN не задан — авторизация API ОТКЛЮЧЕНА для всех запросов. "
                "Заполните ASSISTANT_TOKEN в .env, если это не намеренно."
            )
            _warned_empty_token = True
        return
    for h in ACCEPTED_HEADERS:
        if hmac.compare_digest(request.headers.get(h, ""), ASSISTANT_TOKEN):
            return
    raise HTTPException(status_code=401, detail="unauthorized")
