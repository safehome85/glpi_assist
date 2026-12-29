"""Автоматический Propose-шаг PPC (как у Harness2): LLM-редакторы читают траектории
base-роллаутов и предлагают кандидатов харнесса.

INV-редактор (как работает агент): гарды «не вызывать LLM вообще» — до 2 кандидатов.
DOM-редактор (что практик знает): проверяемые правила-границы — до 2 кандидатов.

Каждый кандидат механически валидируется (regex не должен ловить не-тесты,
правило ≤700 знаков, цитирует ≥2 заявки когорты, не дублирует существующие правила).
Выход: <out>/candidates.json + rules_<label>.txt для DOM-кандидатов.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import assist.paths as paths  # noqa: E402
from assist.settings import (  # noqa: E402
    LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_TEMPERATURE, LLM_TIMEOUT,
)
from assist.llm_client import LLMClient  # noqa: E402
from assist.features.categories.prompt import _extract_json  # noqa: E402

MAX_GUARD_MATCH_SHARE = 0.25   # guard, ловящий >25% когорты, — явно слишком широкий
MAX_RULE_LEN = 700
FORBIDDEN_IN_RULE = ("правильный ответ", "оцен", "балл", "грейд")


def load_base(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def cohort_digest(rows: list[dict], max_title: int = 90) -> str:
    """Компактная таблица траекторий для редактора: id | истина | предсказано | conf | тема | reason."""
    lines = []
    for r in rows:
        title = (r.get("title") or "")[:max_title]
        pred = r.get("predicted") or "(manual)"
        err = r.get("error") or ""
        reason = (r.get("reason") or "").replace("\n", " ")[:160]
        lines.append(f"#{r['id']} | {r.get('truth')} | {pred} | conf={r.get('confidence')} "
                     f"| {title} | {reason}{' | ОШИБКА: ' + err if err else ''}")
    return "\n".join(lines)


INV_PROMPT = """Ты — INV-редактор харнесса категоризатора заявок. Улучшаешь то, КАК работает агент \
(механика до/вместо LLM), а не предметные правила.

Ниже траектории base-роллаутов: id | истина | предсказано | conf | тема | обоснование модели.

Найди КЛАССЫ заявок, которые вообще не нужно отдавать LLM (песочницы: тесты, trainings, \
вырожденные тексты), и предложи ДО 2 гард-кандидатов: детектор (Python regex, re.IGNORECASE) + \
ручная проверка вместо LLM-вызова.

Жёсткие требования:
- Регекс проверяется МЕХАНИЧЕСКИ на когорте; ловушка «тестомес»/«тестораскатка» уже известна — \
не наступи на неё (используй negative lookahead при необходимости).
- Гард консервативен: лучше пропустить (не предложить), чем заблокировать боевую заявку.
- Каждый кандидат: name, regex, rationale (1-2 предложения), cites — минимум 2 id заявок из когорты.
- Если классов нет — верни пустой список. НЕ выдумывай авторитеты и стандарты.

Ответь ТОЛЬКО валидным JSON: {"candidates": [{"name": "...", "regex": "...", "rationale": "...", "cites": [id, id]}]}
"""

DOM_PROMPT = """Ты — DOM-редактор харнесса категоризатора заявок ИТ-поддержки. Улучшаешь то, ЧТО \
знает практик: проверяемые правила разграничения похожих категорий.

Ниже: (1) траектории base-роллаутов (id | истина | предсказано | conf | тема | обоснование модели), \
(2) текущие правила.

Найди границы, на которых модель систематически расходится с практикой команды, и предложи ДО 2 \
НОВЫХ нумерованных правил-строк (стиль существующих: «X. УСЛОВИЕ -> КАТЕГОРИЯ. НЕ <частая ошибка>: \
<объяснение>»). Требования:
- Правило ПРОВЕРЯЕМО: решает конкретную границу, а не «справочный фон». Общие фразы \
(«будь внимательнее») — дефект.
- Каждое правило цитирует минимум 2 id заявок из когорты, где оно МЕНЯЕТ исход (cites).
- Не выдумывай авторитеты/стандарты/регламенты — только наблюдаемые контрасты из траекторий.
- Не противоречь существующим правилам; не предлагай менять пороги, парсер, таксономию.
- Если систематического контраста нет — верни пустой список (это валидный исход).

Ответь ТОЛЬКО валидным JSON: {"candidates": [{"name": "...", "text": "<строка правила>", \
"rationale": "...", "cites": [id, id]}]}
"""


def call_editor(llm: LLMClient, prompt: str, payload: str) -> dict:
    raw = llm.complete([{"role": "user", "content": prompt + "\n\nДАННЫЕ:\n" + payload}],
                       json_mode=True)
    obj = _extract_json(raw)
    if not isinstance(obj, dict) or not isinstance(obj.get("candidates"), list):
        return {"error": "редактор вернул не-JSON или без candidates", "raw": raw[:400]}
    return {"candidates": obj["candidates"]}


def validate_guard(cand: dict, rows: list[dict]) -> dict:
    name = str(cand.get("name") or "guard")
    regex = str(cand.get("regex") or "")
    cites = [int(c) for c in (cand.get("cites") or []) if str(c).strip().lstrip("-").isdigit()]
    out = {"label": name, "kind": "guard", "guard_regex": regex, "rationale": cand.get("rationale", ""),
           "cites": cites}
    try:
        rx = re.compile(regex, re.IGNORECASE)
    except re.error as e:
        out["validation"] = {"ok": False, "note": f"regex не компилируется: {e}"}
        return out
    matched = [int(r["id"]) for r in rows
               if rx.search(" ".join([str(r.get("title") or ""), str(r.get("reason") or "")]))]
    # лексические ловушки должны проходить
    trap_hit = bool(rx.search("тестомес") or rx.search("тестораскатка"))
    share = len(matched) / max(1, len(rows))
    ok = (0 < len(matched) <= max(2, round(MAX_GUARD_MATCH_SHARE * len(rows)))) and not trap_hit
    out["validation"] = {"ok": ok, "matched_ids": matched, "trap_hit": trap_hit,
                         "note": (f"ловит {len(matched)}/{len(rows)} заявок когорты"
                                  + ("; ЗАДЕТЫ ЛОВУШКИ тестомес/тестораскатка" if trap_hit else ""))}
    return out


def validate_rule(cand: dict, rows: list[dict]) -> dict:
    name = str(cand.get("name") or "rule")
    text = str(cand.get("text") or "").strip()
    cites = [int(c) for c in (cand.get("cites") or [])
             if str(c).strip().lstrip("-").isdigit()]
    ids = {int(r["id"]) for r in rows}
    out = {"label": name, "kind": "rule", "rule_text": text, "rationale": cand.get("rationale", ""),
           "cites": cites}
    notes = []
    ok = True
    if not text:
        ok, _ = False, notes.append("пустой текст")
    if len(text) > MAX_RULE_LEN:
        ok, _ = False, notes.append(f"длиннее {MAX_RULE_LEN} знаков")
    if ("->" not in text) and ("→" not in text):
        ok, _ = False, notes.append("нет стрелки условия->категория")
    if any(w in text.lower() for w in FORBIDDEN_IN_RULE):
        ok, _ = False, notes.append("упоминает оценку/правильный ответ")
    if not cites or not set(cites) <= ids:
        ok, _ = False, notes.append("cites вне когорты или пусто")
    # дубликат существующего правила?
    try:
        cur = Path(str(paths.RULES_FILE)).read_text(encoding="utf-8")
        for block in re.split(r"\n(?=\d+\.)", cur):
            if block.strip() and text[:60] and text[:60] in block:
                ok, _ = False, notes.append("дублирует существующее правило")
    except OSError:
        pass
    out["validation"] = {"ok": ok, "matched_ids": cites, "notes": notes}
    return out


def write_rules_file(out_dir: Path, label: str, rule_text: str) -> Path:
    src = Path(str(paths.RULES_FILE)).read_text(encoding="utf-8")
    dst = out_dir / f"rules_{label}.txt"
    dst.write_text(src.rstrip() + "\n\n" + rule_text + "\n", encoding="utf-8")
    return dst


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="base-*.jsonl с траекториями")
    ap.add_argument("--out", required=True, help="каталог раунда")
    ap.add_argument("--max-per-editor", type=int, default=2)
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = load_base(Path(args.base))
    if not rows:
        print("пустая когорта")
        sys.exit(1)
    digest = cohort_digest(rows)
    llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                    temperature=LLM_TEMPERATURE, timeout=LLM_TIMEOUT, json_mode=True)

    inv = call_editor(llm, INV_PROMPT, digest)
    dom = call_editor(llm, DOM_PROMPT, digest)

    candidates = []
    if "candidates" in inv:
        for c in inv["candidates"][: args.max_per_editor]:
            v = validate_guard(c, rows)
            v["proposed_by"] = "INV-editor"
            candidates.append(v)
    if "candidates" in dom:
        for c in dom["candidates"][: args.max_per_editor]:
            v = validate_rule(c, rows)
            v["proposed_by"] = "DOM-editor"
            if v["validation"]["ok"]:
                v["rules_file"] = str(write_rules_file(out_dir, v["label"], v["rule_text"]))
            candidates.append(v)

    errors = {k: v for k, v in (("inv", inv), ("dom", dom)) if "error" in v}
    payload = {
        "base": str(args.base),
        "n_cohort": len(rows),
        "candidates": candidates,
        "editor_errors": errors,
    }
    (out_dir / "candidates.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                             encoding="utf-8")
    print(f"кандидатов предложено: {len(candidates)} "
          f"(валидных: {sum(1 for c in candidates if c['validation']['ok'])})")
    for c in candidates:
        print(f"  [{c['kind']}] {c['label']} ok={c['validation']['ok']} "
              f"{c['validation'].get('notes') or c['validation'].get('note','')}")
        if c["kind"] == "rule":
            print(f"    правило: {c['rule_text'][:180]}")
        else:
            print(f"    regex: {c['guard_regex']}")
    print("OK ->", out_dir / "candidates.json")


if __name__ == "__main__":
    main()
