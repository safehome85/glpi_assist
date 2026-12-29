"""Реестр фич ассистента.

Фича = модуль с `routes` (APIRouter), опциональными фоновыми задачами и флагом в
config.yaml. Мост (bridge.js) узнаёт включённые фичи из /bridge-manifest.json.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from fastapi import APIRouter


@dataclass
class Feature:
    name: str
    title: str
    router: APIRouter
    enabled: bool = True
    slots: Dict[str, dict] = field(default_factory=dict)   # UI-слоты для моста
    jobs: List[Callable] = field(default_factory=list)     # daemon-функции без аргументов
    description: str = ""


_registry: List[Feature] = []


def register(feature: Feature) -> Feature:
    for i, f in enumerate(_registry):
        if f.name == feature.name:      # идемпотентно: повторная регистрация заменяет
            _registry[i] = feature
            return feature
    _registry.append(feature)
    return feature


def all_features() -> List[Feature]:
    return list(_registry)


def enabled_features() -> List[Feature]:
    return [f for f in _registry if f.enabled]


def manifest(token: str, version: str) -> dict:
    return {
        "version": version,
        "api_base": "/api/v1",
        "token": token,
        "features": [
            {"name": f.name, "title": f.title, "slots": f.slots}
            for f in enabled_features()
        ],
    }
