"""Wave 25: детерминированное извлечение реквизитов заявки (магазин, касса/КСО, POS, IP, ШК, AnyDesk)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

_ERROR_CODES_PATH = Path(__file__).resolve().parents[4] / "data" / "error_codes.json"
_ERROR_CODES_CACHE: Optional[List[Dict[str, Any]]] = None


def load_error_codes(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    global _ERROR_CODES_CACHE
    if path is None and _ERROR_CODES_CACHE is not None:
        return _ERROR_CODES_CACHE
    p = path or _ERROR_CODES_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            if path is None:
                _ERROR_CODES_CACHE = data
            return data
    except Exception:
        pass
    return []


def match_error_codes(text: str, limit: int = 2) -> List[Dict[str, Any]]:
    """Находит точные совпадения кодов ошибок по справочнику data/error_codes.json."""
    if not text:
        return []
    hits: List[Dict[str, Any]] = []
    for entry in load_error_codes():
        for pat in entry.get("patterns") or []:
            try:
                if re.search(pat, text, re.IGNORECASE):
                    hits.append(entry)
                    break
            except re.error:
                continue
        if len(hits) >= limit:
            break
    return hits

_STORE_CODE_RE = re.compile(r"\bS-[A-Z]{2,5}\d{2,4}\b", re.IGNORECASE)
_STORE_NUM_RE = re.compile(
    r"(?:\b(\d{1,3})\s*маг(?:азин|\.)?\b|\bмаг(?:азин|\.)?\s*(?:№\s*)?(\d{1,3})\b)",
    re.IGNORECASE,
)
_KASSA_RE = re.compile(
    r"(?:\bкасс[аеуы]?\s*(?:№\s*)?(\d{1,3})\b|\b(ксо\s*(?:№\s*)?\d{1,3})\b)",
    re.IGNORECASE,
)
_TERM_RE = re.compile(r"\b(?:Kaspi|Halyk)[-_ ]?\d{1,3}\b", re.IGNORECASE)
_IP_RE = re.compile(r"\b(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b")
_ANYDESK_RE = re.compile(r"(?:anydesk|энидеск|анидеск)[^\d]{0,12}(\d{9,10})\b", re.IGNORECASE)
_BARCODE_RE = re.compile(r"(?<![+#\d])\b(\d{8}|\d{12,14})\b")


def _uniq_join(items: List[str], limit: int = 3) -> str:
    seen: set[str] = set()
    out: List[str] = []
    for it in items:
        s = it.strip()
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        out.append(s)
        if len(out) >= limit:
            break
    return ", ".join(out)


def extract_ticket_entities(
    title: str = "",
    description: str = "",
    followups: str = "",
    location: str = "",
) -> Dict[str, str]:
    """Извлекает реквизиты заявки из текста и поля location GLPI."""
    blob = "\n".join(p for p in (title, description, followups) if p)
    loc_blob = f"{location}\n{blob}"

    stores: List[str] = [m.group(0).upper() for m in _STORE_CODE_RE.finditer(loc_blob)]
    if not stores:
        for m in _STORE_NUM_RE.finditer(loc_blob):
            num = m.group(1) or m.group(2)
            if num:
                stores.append(num)

    kassas: List[str] = []
    for m in _KASSA_RE.finditer(blob):
        if m.group(1):
            kassas.append(f"касса №{m.group(1)}")
        elif m.group(2):
            kassas.append(re.sub(r"\s+", " ", m.group(2).upper()))

    terminals = [re.sub(r"[-_\s]+", "", m.group(0)) for m in _TERM_RE.finditer(blob)]
    ips = [m.group(0) for m in _IP_RE.finditer(blob)]
    anydesks = [m.group(1) for m in _ANYDESK_RE.finditer(blob)]

    # Маскируем телефоны +7... и AnyDesk ID перед поиском штрихкодов
    masked = re.sub(r"\+?7\d{10}\b", " ", blob)
    for ad in anydesks:
        masked = masked.replace(ad, " ")
    barcodes = [m.group(1) for m in _BARCODE_RE.finditer(masked)]

    err_hits = match_error_codes(blob, limit=2)
    err_labels = [str(e.get("label") or e.get("code") or "") for e in err_hits]

    return {
        "store": _uniq_join(stores, 2),
        "kassa": _uniq_join(kassas, 3),
        "terminal": _uniq_join(terminals, 3),
        "ip": _uniq_join(ips, 2),
        "barcode": _uniq_join(barcodes, 3),
        "anydesk": _uniq_join(anydesks, 2),
        "error_code": _uniq_join(err_labels, 2),
    }


def merge_entities(base: Dict[str, str], extra: Dict[str, str]) -> Dict[str, str]:
    """Дополняет реквизиты значениями из фото, не перезаписывая уже найденное регулярками."""
    keys = ("store", "kassa", "terminal", "ip", "barcode", "anydesk", "error_code")
    out: Dict[str, str] = {}
    for k in keys:
        v_base = str((base or {}).get(k) or "").strip()
        v_extra = str((extra or {}).get(k) or "").strip()
        out[k] = v_base or v_extra
    return out


def format_entities_line(entities: Dict[str, str]) -> str:
    """Форматирует непустые реквизиты в компактную строку для промпта."""
    labels = (
        ("store", "Магазин"),
        ("kassa", "Касса/КСО"),
        ("terminal", "POS"),
        ("ip", "IP"),
        ("barcode", "ШК"),
        ("anydesk", "AnyDesk"),
        ("error_code", "Код ошибки"),
    )
    parts = [f"{lbl}: {entities[k]}" for k, lbl in labels if entities.get(k)]
    return " | ".join(parts)
