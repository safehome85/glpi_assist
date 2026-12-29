"""Генерирует .env для docker-контейнера ядра на сервере glpi-tbot-1a-vlu-01
из Mac-файла .env.server. Секреты не печатаются. Выход: /tmp/glpi_assist_server.env
"""
from pathlib import Path

SRC = "/Users/user/Desktop/script/glpi-assist/.env.server"
OUT = "/tmp/glpi_assist_server.env"

values: dict[str, str] = {}
for line in open(SRC, encoding="utf-8"):
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    values[k.strip()] = v.strip()

# логин/пароль в контейнер не тащим (авторизация по user_token)
values.pop("GLPI_LOGIN", None)
values.pop("GLPI_PASSWORD", None)

order = [
    "GLPI_URL", "GLPI_APP_TOKEN", "GLPI_USER_TOKEN",
    "ASSIST_HOST", "ASSIST_PORT", "ASSISTANT_TOKEN",
    "ASSIST_DB_PATH", "ASSIST_CORRECTIONS_PATH", "ASSIST_TAXONOMY_PATH",
    "ASSIST_RULES_PATH", "ASSIST_LOG_FILE", "ASSISTANT_GROUP_FILTER",
    "CATEGORY_LLM_API_KEY", "CATEGORY_LLM_BASE_URL", "CATEGORY_LLM_MODEL",
]
overrides = {
    "ASSIST_HOST": "0.0.0.0",
    "ASSIST_PORT": "8777",
    "ASSIST_DATA_DIR": "/app/data",
    "ASSIST_DB_PATH": "/app/data/server_assist.sqlite3",
    "ASSIST_CORRECTIONS_PATH": "/app/data/server/corrections.json",
    "ASSIST_TAXONOMY_PATH": "/app/data/server/taxonomy.json",
    "ASSIST_RULES_PATH": "/app/data/rules/category_rules_text.txt",
    "ASSIST_LOG_FILE": "/app/logs/assist_server.log",
}
values.update(overrides)

header = [
    "# glpi-assist v2 — ядро в docker на glpi-tbot-1a-vlu-01 (192.0.2.30)",
    "# Сгенерирован из Mac .env.server 04.11.2026; GLPI = glpi-dev (тот же контур, что Mac-ядро 8778)",
    "# Пути контейнерные (/app/...); data/ монтируется томом.",
    "",
]
missing = [k for k in order if k not in values]
if missing:
    raise SystemExit(f"в .env.server нет ключей: {missing}")

with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(header + [f"{k}={values[k]}" for k in order]) + "\n")

print("ключи:", ", ".join(order))
print("неперенесённые ключи Mac-файла:", ", ".join(set(values) - set(order)) or "—")
print("OK ->", OUT)
