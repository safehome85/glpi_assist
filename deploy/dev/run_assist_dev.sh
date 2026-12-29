#!/bin/bash
# Дев-экземпляр ядра ассистента (этап 2): изолированная БД/коррекции, GLPI = локальный Docker.
# Запускать только при поднятом docker-GLPI (deploy/dev/docker-compose.dev.yml).
# Слушает 127.0.0.1:8779 (для docker-GLPI через host.docker.internal:8779).
# Серверный glpi-dev.example.com обслуживает второй инстанс: run_assist_server.sh (:8778).
cd /Users/user/Desktop/script/glpi-assist
exec env -u PYTHONPATH ASSIST_ENV_FILE=/Users/user/Desktop/script/glpi-assist/.env.dev \
    /Users/user/Desktop/script/glpi-assist/.venv/bin/python -m uvicorn assist.main:app \
    --host "${ASSIST_HOST:-127.0.0.1}" --port 8779 --env-file /Users/user/Desktop/script/glpi-assist/.env.dev
