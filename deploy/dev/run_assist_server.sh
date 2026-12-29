#!/bin/bash
# Ядро ассистента для СЕРВЕРНОГО дев-GLPI (glpi-dev.example.com).
# Слушает 0.0.0.0:8778 — адрес прописан в конфиге серверного плагина (192.0.2.20:8778).
# Заявки читаются REST-ом glpi-dev (GET-only); данные изолированы (.env.server).
# Локальный docker-GLPI обслуживает второй инстанс: deploy/dev/run_assist_dev.sh (:8779).
cd /Users/user/Desktop/script/glpi-assist
exec env -u PYTHONPATH ASSIST_ENV_FILE=/Users/user/Desktop/script/glpi-assist/.env.server \
    /Users/user/Desktop/script/glpi-assist/.venv/bin/python -m uvicorn assist.main:app \
    --host "${ASSIST_HOST:-0.0.0.0}" --port 8778 --env-file /Users/user/Desktop/script/glpi-assist/.env.server
