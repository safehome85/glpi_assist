# GLPI AI-ассистент v2 (`glpi-assist`)

Система ИИ-подсказок для специалистов 1-й линии в GLPI 11. Ядро на нашем сервере,
встраивание в GLPI — через нативный плагин-мост (однократная установка, обновления
логики — только на нашем сервере, без админов GLPI).

- Дизайн и обоснование: [ARCHITECTURE.md](ARCHITECTURE.md)
- План работ: [docs/plans/2026-11-02-v2-core.md](docs/plans/2026-11-02-v2-core.md)
- Предшественница: `~/glpi-assistant` (Tampermonkey-панель, Flask :8765) — историческая.

## Быстрый старт (локально, вне Docker)

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
# воспроизводимо (те же версии зависимостей, что проверены в проде):
#   .venv/bin/pip install -r requirements-lock.txt && .venv/bin/pip install -e '.[dev]'
cp .env.example .env   # заполнить ключи (или скопировать из ~/glpi-assistant/.env)
.venv/bin/uvicorn assist.main:app --host 0.0.0.0 --port 8777
# health: http://127.0.0.1:8777/health
```

## Контуры (актуально на 2026-12-01)

Работает в **Docker на Linux-хосте** (оба контейнера собираются из `deploy/docker-compose.yml`).
Код **копируется в образ** (`COPY src`), не монтируется — правки видны только после пересборки.

| Контейнер | Порт | GLPI | Конфиг | Данные | Лог |
|---|---|---|---|---|---|
| `glpi-assist` (dev/server) | 8777 | `glpi-dev.example.com` | `.env` | `data/` | `logs/assist_server.log` |
| `glpi-assist-prod` (**ПРОД**) | 8778 | `glpi.example.com` | `.env-prod` | `data-prod/` | `logs-prod/assist_prod.log` |

Плагин `skillassist` на проде **установлен и работает** (~18k событий `shown` за неделю).
У каждого контура свои БД, коррекции, таксономия и пул few-shot; общие — правила
разграничения и ключ LLM.

Пересборка и проверка dev:

```bash
cd deploy && docker compose up -d --build assist
curl -s localhost:8777/health
tail -f ../logs/assist_server.log
```

**Прод** (`docker compose up -d --build assist-prod`) пересобирать только осознанно,
после проверки на dev.

> История: до 2026-11 ядро жило на Mac под launchd (`deploy/launchd/`, `deploy/dev/run_assist_*.sh`,
> порты 8777/8778/8779). Эти файлы оставлены как справка, актуальной схемой они не являются.

## Тесты на хосте

На хосте нет `.venv`/fastapi — тесты гоняются во временном контейнере из образа прода:

```bash
W=$PWD
docker run --rm -v $W:/w:ro deploy-assist-prod sh -c \
  'pip install -q pytest httpx pillow >/dev/null 2>&1; cp -r /w /tmp/w && cd /tmp/w && \
   PYTHONPATH=src python -m pytest tests -q -p no:cacheprovider'
node tests/js/bridge-match-test.js     # JS-аудит моста
```

Базовая линия: все pytest-тесты проходят (3 ранее падавших исправлены 2026-12-01, T13).
В JS-аудите моста остаются 2 падающих пункта (были до правок): «без ticketText-скрейпинга»
и «v2.1: сверка recheck + авто-разворот по порогу».
Разбор — в [docs/PERF_TODO_2026-12.md](docs/PERF_TODO_2026-12.md), задача T13.

## Эксплуатация / мониторинг

- `/health` — статус живого процесса (без токена); `/api/v1/admin/status` — то же +
  пинг LLM.
- В логе каждый вызов LLM пишет `LLM ok <сек>s prompt_tokens=… completion_tokens=…` —
  по нему измеряется скорость модели. Поллер раз в цикл пишет одну строку
  `poller: из поиска N, без категории M, новых K, в батче B, max(id) …`.
- Ночной контроль качества — `eval/run_nightly.py`, еженедельный отчёт —
  `python -m assist.features.categories.report` (Hermes-задачи в README ранее описаны
  для Mac; на Linux-хосте расписание уточнять).
- Полезные переменные окружения (дефолты): `ASSIST_REVIEW_MAX_ATTEMPTS=3`,
  `LLM_INTERACTIVE_TIMEOUT=25`, `LLM_INTERACTIVE_RETRIES=1`, `LLM_MAX_TOKENS` (не задан —
  модель «думающая», см. T5), `CATEGORY_PROMPT_DESC_MAX=1500`,
  `CATEGORY_PROMPT_EXAMPLE_DESC_MAX=500`, `CATEGORY_FEWSHOT_DIVERSE` (выкл.),
  `ASSIST_VISION_MAX_SIDE=1024`, `ASSIST_KB_TTL_SEC=1800`, `LLM_DISABLE_THINKING` (выкл.;
  `1` — модель отвечает без «рассуждения», A/B-проверка: `eval/think_ab.py`),
  `LLM_DISABLE_THINKING_INTERACTIVE` (выкл.; `1` — без рассуждения только интерактивные
  запросы, поллер считает с рассуждением — рекомендуемый гибрид).
- Этап 2 точности (всё по умолчанию как раньше; на прод — только после eval и «да»):
  `CATEGORY_POOL_RESOLVE` (выкл.; `1` — чистка противоречий в пуле: одинаковый текст с разными
  категориями → остаётся мажоритарная при доле ≥ `CATEGORY_POOL_RESOLVE_SHARE`=0.6, иначе группа
  удаляется), `CATEGORY_FEWSHOT_K` (4; число few-shot примеров, 2.2; вместе с
  `CATEGORY_FEWSHOT_DIVERSE=1`), `CATEGORY_CORRECTION_BOOST` (0.5; буст автокоррекций в подборе
  примеров, 2.3). Все три входят в prompt_hash, только если отличаются от умолчаний.
- Этап 3 (ансамбль: уверенность = согласие; всё выкл., в сервис пока не подключён — 3.4 по команде):
  `CATEGORY_ENSEMBLE` (0/1), `CATEGORY_ENSEMBLE_SAMPLES` (2 доп. выборки), `CATEGORY_ENSEMBLE_TEMP` (0.7),
  `CATEGORY_ENSEMBLE_SAMPLER` (`glm_think`|`glm_nothink`|`deepseek`), `CATEGORY_ENSEMBLE_RULE`
  (`unanimous`|`majority`|`agreement_only`), `CATEGORY_ENSEMBLE_MODEL` (`vllm/deepseek-v4.1-flash`). Входят в
  prompt_hash только при `CATEGORY_ENSEMBLE=1`. Код: `orchestrator.predict_ensemble`, `ensemble.make_sampler_llm`.
- Этап 4 (выбор из вариантов при неуверенности; всё выкл.): `CATEGORY_CACHE_UNSURE=1` включает этап — поллер кэширует и
  неуверенные результаты (перепроверки сохраняются), ответ ядра получает `choices` и `choice_mode`, мост v2.4.0
  показывает режим выбора. `CATEGORY_CHOICE_THRESHOLD` (по умолчанию = `CATEGORY_CONFIDENCE_THRESHOLD`; рекомендовано 0.9) —
  ниже него режим выбора, `CATEGORY_CHOICE_MAX` (3) — число вариантов. `CATEGORY_CACHE_UNSURE` входит в prompt_hash
  (порог и максимум — нет: на предсказание не влияют). Выбор специалиста → событие `choice`; после «Решена» совпавший с
  финальной категорией выбор пишется в коррекции с `source="choice"`. Главная метрика живой сверки — «уверенно неверно,
  % всех заявок» (цель ≤10%).

## Оптимизация 2026-12 (аудит)

План и результаты — [docs/PERF_TODO_2026-12.md](docs/PERF_TODO_2026-12.md). Сделано в коде
(T1–T11): поллер и очередь C1 берут свежие заявки (DESC + серверные фильтры «без категории»/
«не закрыта»); лимит пересчётов `needs_review` (3 попытки, пауза 15 мин → 1 ч → 4 ч);
чистка HTML и лимиты длины в живом пути; индекс few-shot `PoolIndex` (0,7 с → ≤30 мс);
интерактивный LLM-клиент (таймаут 25 с, без повтора timeout) и пауза поллера при 502/503;
дедуп пула и опциональное разнообразие примеров; сжатие и кэш картинок Vision;
дедуп `mismatch`, `shown` раз на заявку, метрика top-1/top-3 (`reconciled`);
TTL базы знаний 30 мин; кэш `needs_review` в `/suggest`.

## Жёсткие правила (не нарушать)

1. **GLPI только GET.** Клиент `assist/glpi_client.py` не содержит write-методов.
2. **Автоподстановка категорий запрещена.** «Подставить» заполняет только селект;
   «Сохранить» нажимает человек.
3. Эталон категорий = практика команды (как реально метят специалисты).
4. Изменения качества показывать дельтой на одинаковых входах (eval), не обещаниями.
5. Тяжёлые eval-прогоны — ночью/вечером: днём шлюз под нагрузкой специалистов.
