# Локальный GLPI 11 для разработки моста (этап 2)

**Боевой GLPI не участвует.** Локальный инстанс в Docker Desktop на http://localhost:8081.

## Команды

```bash
# поднять (при первом запуске скачает образы ~1 ГБ)
docker compose -f ~/glpi-assist/deploy/dev/docker-compose.dev.yml up -d

# статус/логи
docker compose -f ~/glpi-assist/deploy/dev/docker-compose.dev.yml ps
docker compose -f ~/glpi-assist/deploy/dev/docker-compose.dev.yml logs -f glpi

# консоль GLPI (установка БД, задачи)
docker compose -f ~/glpi-assist/deploy/dev/docker-compose.dev.yml exec glpi php bin/console --help

# погасить
docker compose -f ~/glpi-assist/deploy/dev/docker-compose.dev.yml down
```

Плагин монтируется из `~/glpi-assist/glpi-plugin/skillassist` — правки PHP видны сразу (F5).
БД живёт в volume `dev_glpidb`; чтобы начать с чистого листа: `down -v`.

## Дев-контур целиком

- GLPI 11: http://localhost:8081 (логин задаётся при установке, см. README этапа)
- ядро ассистента (дев): `ASSIST_PORT=8778`, своя БД и коррекции — `~/glpi-assist/.env.dev`,
  запуск: `env -u PYTHONPATH ASSIST_ENV=dev .venv/bin/uvicorn assist.main:app --env-file .env.dev --port 8778`
  (или скрипт `deploy/dev/run_assist_dev.sh`)
- в плагине адрес ассистента: `http://host.docker.internal:8778`
  (host.docker.internal = Мак из контейнера GLPI)
