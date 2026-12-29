"""Этап 3: клиент для выборок ансамбля (отдельный от основного)."""
from __future__ import annotations

from typing import Optional

from assist.llm_client import LLMClient

SAMPLERS = ("glm_think", "glm_nothink", "deepseek")


def make_sampler_llm(
    sampler: str, api_key: str, base_url: str, main_model: str,
    sampler_model: str = "vllm/deepseek-v4.1-flash", timeout: int = 120, max_retries: int = 2,
    max_tokens: Optional[int] = None,
) -> LLMClient:
    """glm_think — тот же GLM с рассуждением; glm_nothink — GLM с chat_template_kwargs.enable_thinking=false;
    deepseek — отдельная модель БЕЗ GLM-специфичных параметров и без reasoning_effort (быстрый режим)."""
    if sampler not in SAMPLERS:
        raise ValueError(f"unknown sampler: {sampler}")
    if sampler == "deepseek":
        model, nothink = sampler_model, False
    else:
        model, nothink = main_model, sampler == "glm_nothink"
    return LLMClient(api_key=api_key, base_url=base_url, model=model, temperature=0.0, timeout=timeout,
                     max_retries=max_retries, json_mode=True, max_tokens=max_tokens, disable_thinking=nothink)
