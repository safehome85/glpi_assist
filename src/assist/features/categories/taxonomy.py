"""Таксономия категорий GLPI (ITILCategory), закрытый список для модели.

Порт category_taxonomy.py. Кэш — data/taxonomy/category_list.json
({"categories": ["Родитель > Ребёнок", ...], ...}).
"""
from __future__ import annotations

import bisect
import json
import logging
import os
from typing import List, Optional, Set

from assist.paths import TAXONOMY_FILE
from assist.text import clean_html_text  # noqa: F401  (используется внешними модулями)

SEPARATOR = " > "

logger = logging.getLogger("assist.categories.taxonomy")


class TaxonomyError(Exception):
    pass


def load_taxonomy(cache_path: Optional[str] = None) -> List[str]:
    """Читает закрытый список категорий из кэша. Ошибка, если кэша нет/пуст."""
    path = cache_path or str(TAXONOMY_FILE)
    if not os.path.exists(path):
        raise TaxonomyError(f"Кэш таксономии не найден: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    categories = [str(c) for c in (data.get("categories") if isinstance(data, dict) else data) or [] if c]
    if not categories:
        raise TaxonomyError(f"Кэш таксономии пуст: {path}")
    logger.info("Таксономия загружена: %s категорий.", len(categories))
    return categories


def parent_categories(category_list: List[str]) -> Set[str]:
    """Родительские категории (те, у которых есть потомки).

    O(n log n) через сортировку + bisect вместо прежнего O(n²) двойного
    цикла: в отсортированном списке все потомки "Родитель > ..." стоят
    сразу после "Родитель > " (как нижней границы), поэтому один
    bisect_left + проверка следующего элемента заменяют внутренний цикл.
    """
    names = sorted(set(category_list))
    parents: Set[str] = set()
    for name in names:
        prefix = name + SEPARATOR
        idx = bisect.bisect_left(names, prefix)
        if idx < len(names) and names[idx].startswith(prefix):
            parents.add(name)
    return parents


def is_parent(name: str, category_list: List[str]) -> bool:
    if not name:
        return False
    prefix = name + SEPARATOR
    return any(c.startswith(prefix) for c in category_list)


def _is_active(val) -> bool:
    if val is None:
        return True
    return str(val).strip() not in ("0", "false", "False")


def fetch_taxonomy(client, cache_path: Optional[str] = None, force_refresh: bool = False) -> List[str]:
    """Кэш → иначе выгрузка ITILCategory из GLPI (GET) с записью кэша."""
    path = cache_path or str(TAXONOMY_FILE)
    if not force_refresh and os.path.exists(path):
        try:
            return load_taxonomy(path)
        except TaxonomyError as e:
            logger.warning("Кэш таксономии повреждён (%s), перечитываем из GLPI.", e)

    items = client.fetch_all_items("ITILCategory", expand_dropdowns=True)
    names = set()
    for it in items:
        if not _is_active(it.get("is_active")):
            continue
        name = str(it.get("completename") or it.get("name") or "").strip()
        if name:
            names.add(name)

    categories = sorted(names)
    if not categories:
        raise TaxonomyError("GLPI вернул пустой список категорий ITILCategory.")

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"categories": categories}, f, ensure_ascii=False, indent=2)
        logger.info("Выгружено %s категорий из GLPI → %s", len(categories), path)
    except OSError as e:
        logger.warning("Не удалось записать кэш таксономии: %s", e)

    return categories
