"""Тонкий OpenAI-совместимый клиент чата (requests-based).

Порт deepseek_client.py: экспоненциальные ретраи, явные таймауты, json_mode
с тихим фолбэком, если шлюз не понимает response_format.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("assist.llm")

_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


class LLMError(Exception):
    """LLM-эндпоинт не смог дать валидный ответ."""


class LLMClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        temperature: float = 0.0,
        timeout: int = 120,
        max_retries: int = 3,
        json_mode: bool = True,
        session: Optional[requests.Session] = None,
        max_tokens: Optional[int] = None,
        retry_on_timeout: bool = True,
        disable_thinking: bool = False,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.timeout = timeout
        self.max_retries = max_retries
        self.json_mode = json_mode
        self.max_tokens = max_tokens
        self.retry_on_timeout = retry_on_timeout
        # GLM/Qwen через vLLM: выключает «рассуждение» перед ответом (chat_template_kwargs).
        # Замер 2026-12-01: completion_tokens p50 985 → ~200, ответ в разы быстрее.
        self.disable_thinking = disable_thinking
        self._tls = threading.local()
        self._session = session or requests.Session()

    @property
    def last_usage(self) -> Dict[str, Any]:
        """usage + seconds последнего успешного вызова в ЭТОМ потоке (для eval)."""
        return dict(getattr(self._tls, "last_usage", None) or {})

    def _headers(self) -> Dict[str, str]:
        return {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}

    def complete(
        self,
        messages: List[Dict[str, Any]],
        temperature: Optional[float] = None,
        json_mode: Optional[bool] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
        max_tokens: Optional[int] = None,
        retry_on_timeout: Optional[bool] = None,
    ) -> str:
        use_json = self.json_mode if json_mode is None else json_mode
        timeout = self.timeout if timeout is None else timeout
        max_retries = self.max_retries if max_retries is None else max_retries
        max_tokens = self.max_tokens if max_tokens is None else max_tokens
        retry_on_timeout = self.retry_on_timeout if retry_on_timeout is None else retry_on_timeout
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
        }
        if use_json:
            payload["response_format"] = {"type": "json_object"}
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        if self.disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        url = f"{self.base_url}/chat/completions"
        delay = 1.0

        for attempt in range(1, max_retries + 1):
            t0 = time.monotonic()
            try:
                res = self._session.post(url, json=payload, headers=self._headers(), timeout=timeout)
            except requests.exceptions.RequestException as e:
                logger.warning("LLM network error after %.1fs: %s", time.monotonic() - t0, e)
                if isinstance(e, requests.exceptions.Timeout) and not retry_on_timeout:
                    raise LLMError(f"LLM network error (timeout, без повтора): {e}") from e
                if attempt == max_retries:
                    raise LLMError(f"LLM network error after {attempt} tries: {e}") from e
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
                continue

            if res.status_code in (200, 206):
                try:
                    body = res.json()
                    content = body["choices"][0]["message"]["content"]
                    usage = body.get("usage") if isinstance(body, dict) else None
                    usage = usage if isinstance(usage, dict) else {}
                    elapsed = time.monotonic() - t0
                    self._tls.last_usage = {"seconds": elapsed, **usage}
                    logger.info("LLM ok %.1fs prompt_tokens=%s completion_tokens=%s",
                                elapsed, usage.get("prompt_tokens"), usage.get("completion_tokens"))
                    return content
                except (KeyError, IndexError, TypeError) as e:
                    raise LLMError(f"Unexpected LLM response structure: {res.text[:300]}") from e

            try:
                j = res.json()
                error_text = j.get("error", {}).get("message", "") if isinstance(j, dict) else ""
            except Exception:
                error_text = res.text or ""

            if "chat_template_kwargs" in payload and res.status_code in (400, 422):
                logger.warning("LLM endpoint rejected chat_template_kwargs (HTTP %s), retrying without "
                               "disable_thinking: %s", res.status_code, error_text[:200])
                payload.pop("chat_template_kwargs", None)
                continue

            if use_json and res.status_code in (400, 422):
                logger.warning("LLM endpoint rejected response_format=json_object, retrying plain.")
                payload.pop("response_format", None)
                use_json = False
                continue

            if res.status_code in _RETRY_STATUSES and attempt < max_retries:
                logger.warning("LLM HTTP %s after %.1fs, retry %s/%s in %.1fs",
                               res.status_code, time.monotonic() - t0, attempt, max_retries, delay)
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
                continue

            raise LLMError(f"LLM HTTP {res.status_code}: {error_text or res.text[:300]}")

        raise LLMError("LLM request failed after all retries.")
