"""Wave 24: Anti-Hallucination Guard — пост-проверка П-NN, групп эскалации и ссылок."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set, Tuple

_PROC_RE = re.compile(r"(?:→\s*)?\bП-(\d{2})\b")
_KB_REF_RE = re.compile(r"\bБЗ\s*#(\d+)\b", re.IGNORECASE)
_TICKET_REF_RE = re.compile(r"(?<!БЗ\s)#(\d{5,6})\b")

_GROUP_SYNONYMS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(вторая\s+линия|2[\s-]*я?\s*линия|сетевые\s+специалисты)\b", re.I), "Группа специалистов второй линии ИТ-поддержки"),
    (re.compile(r"\b(выездн\w+\s+специалист\w*|полевая\s+поддержка|дежурный\s+инженер)\b", re.I), "Команда поддержки ИТ-оборудования (<город>)"),
    (re.compile(r"\b(кристал+\w*|crystals?)\b", re.I), "Кристалл"),
    (re.compile(r"\b(главный\s+бухгалтер|бухгалтери[яи])\b", re.I), "Бухгалтерия"),
    (re.compile(r"\b(мониторинг\w*)\b", re.I), "Группа специалистов мониторинга"),
    (re.compile(r"\b(каспи|kaspi)\b", re.I), "Kaspi Bank (техподдержка)"),
    (re.compile(r"\b(халык|halyk)\b", re.I), "Halyk Bank / обслуживающая организация"),
]


def _clean_procs(
    text: str,
    valid_procedures: Set[str],
    warnings: List[str],
) -> str:
    if not text or not valid_procedures:
        return text

    def _repl(m: re.Match[str]) -> str:
        code = f"П-{m.group(1)}"
        if code in valid_procedures:
            return m.group(0)
        warnings.append(f"Удалена несуществующая процедура {code}")
        return ""

    cleaned = _PROC_RE.sub(_repl, text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
    return cleaned


def _normalize_and_check_group(
    group: str,
    valid_groups: Set[str],
    warnings: List[str],
) -> Tuple[str, bool]:
    g = (group or "").strip()
    if not g:
        return "", False

    # Нормализация по синонимам глоссария (если точного совпадения ещё нет)
    low_valid = {v.lower() for v in valid_groups}
    if g.lower() not in low_valid:
        for pat, canon in _GROUP_SYNONYMS:
            if pat.search(g):
                if not valid_groups or canon.lower() in low_valid or any(canon.lower() in v for v in low_valid):
                    g = canon
                    break

    if not valid_groups:
        return g, False

    gl = g.lower()
    for v in valid_groups:
        vl = v.lower()
        if gl == vl or (len(gl) >= 5 and (gl in vl or vl in gl)):
            return g, False

    warnings.append(f"Неподтверждённая группа эскалации: {g}")
    return g, True


def _check_refs(
    text: str,
    allowed_ticket_ids: Set[int],
    allowed_kb_ids: Set[int],
    warnings: List[str],
) -> None:
    if not text:
        return
    for m in _KB_REF_RE.finditer(text):
        kid = int(m.group(1))
        if kid not in allowed_kb_ids:
            warnings.append(f"Неподтверждённая ссылка на БЗ #{kid}")
    for m in _TICKET_REF_RE.finditer(text):
        tid = int(m.group(1))
        if tid not in allowed_ticket_ids:
            warnings.append(f"Неподтверждённая ссылка на заявку #{tid}")


def validate_solution_facts(
    *,
    steps: List[str],
    draft_reply: str,
    escalation: Optional[Dict[str, Any]],
    ticket_id: int,
    valid_procedures: Set[str],
    valid_groups: Set[str],
    allowed_ticket_ids: Optional[Set[int]] = None,
    allowed_kb_ids: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """Проверяет и санитизирует ответ LLM: процедуры П-NN, группу эскалации и ссылки."""
    warnings: List[str] = []
    t_ids = set(allowed_ticket_ids or ()) | {int(ticket_id)}
    k_ids = set(allowed_kb_ids or ())

    new_steps: List[str] = []
    for st in steps or []:
        c = _clean_procs(str(st), valid_procedures, warnings)
        _check_refs(c, t_ids, k_ids, warnings)
        if c:
            new_steps.append(c)

    new_reply = _clean_procs(str(draft_reply or ""), valid_procedures, warnings)
    _check_refs(new_reply, t_ids, k_ids, warnings)

    new_esc: Optional[Dict[str, Any]] = None
    if isinstance(escalation, dict) and (escalation.get("group") or escalation.get("attach")):
        grp, unverified = _normalize_and_check_group(
            str(escalation.get("group") or ""), valid_groups, warnings,
        )
        new_esc = {
            "group": grp,
            "attach": str(escalation.get("attach") or "").strip(),
        }
        if unverified:
            new_esc["unverified"] = True

    # Дедупликация предупреждений с сохранением порядка
    uniq_warnings = list(dict.fromkeys(warnings))
    return {
        "steps": new_steps,
        "draft_reply": new_reply,
        "escalation": new_esc,
        "warnings": uniq_warnings,
    }
