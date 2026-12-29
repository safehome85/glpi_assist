"""Генерирует .env-prod для docker-контура ядра на ПРОДОВОМ GLPI (glpi.example.com).

Источники: боевые GLPI-токены — из старой боевой системы ~/glpi-assistant/.env
(той же пары app_token/user_token, что уже ходит в прод GET-ом);
LLM/panel-конфиг — из .env glpi-assist. Секреты не печатаются.
Выход: /tmp/glpi_assist_prod.env (контейнерные пути /app/data/...).
"""
from pathlib import Path

OLD_ENV = Path("/Users/user/glpi-assistant/.env")          # боевые GLPI-токены
CORE_ENV = Path("/Users/user/Desktop/script/glpi-assist/.env")  # LLM + панель
OUT = Path("/tmp/glpi_assist_prod.env")

def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out

old, core = read_env(OLD_ENV), read_env(CORE_ENV)

values = {
    # GLPI = БОЕВОЙ (живые заявки; доступ только GET)
    "GLPI_URL": old["GLPI_URL"].rstrip("/"),
    "GLPI_APP_TOKEN": old["GLPI_APP_TOKEN"],
    "GLPI_USER_TOKEN": old["GLPI_USER_TOKEN"],
    # ядро
    "ASSIST_HOST": "0.0.0.0",
    "ASSIST_PORT": "8778",
    "ASSISTANT_TOKEN": core.get("ASSISTANT_TOKEN") or old["ASSISTANT_TOKEN"],
    # данные: отдельный том data-prod (dev-данные контура 8777 не трогаем)
    "ASSIST_DATA_DIR": "/app/data",
    "ASSIST_DB_PATH": "/app/data/prod_assist.sqlite3",
    "ASSIST_CORRECTIONS_PATH": "/app/data/prod/corrections.json",
    "ASSIST_TAXONOMY_PATH": "/app/data/taxonomy_prod.json",
    "ASSIST_RULES_PATH": "/app/data/rules/category_rules_text.txt",
    "ASSIST_LOG_FILE": "/app/logs/assist_prod.log",
    # как в старой боевой системе: без фильтра группы (все группы)
    "ASSISTANT_GROUP_FILTER": "",
    # LLM — тот же внутренний шлюз
    "CATEGORY_LLM_API_KEY": core.get("CATEGORY_LLM_API_KEY") or old["CATEGORY_LLM_API_KEY"],
    "CATEGORY_LLM_BASE_URL": core.get("CATEGORY_LLM_BASE_URL") or old["DEEPSEEK_BASE_URL"],
    "CATEGORY_LLM_MODEL": core.get("CATEGORY_LLM_MODEL") or old["DEEPSEEK_MODEL"],
}

header = [
    "# glpi-assist v2 — ПРОД-контур (glpi.example.com) в docker на glpi-tbot-1a-vlu-01",
    "# Сгенерирован 04.11.2026 из ~/glpi-assistant/.env (боевые GLPI-токены) + .env ядра (LLM).",
    "# Групповой фильтр пустой = все группы (как старая боевая система).",
    "",
]
with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(header + [f"{k}={v}" for k, v in values.items()]) + "\n")

print("ключи:", ", ".join(values))
print("GLPI_URL:", values["GLPI_URL"], "| порт:", values["ASSIST_PORT"],
      "| модель:", values["CATEGORY_LLM_MODEL"])
print("OK ->", OUT)
