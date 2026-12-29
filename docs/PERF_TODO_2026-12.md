# TODO: оптимизация скорости и качества GLPI-ассистента (аудит 2026-12-01)

> Документ для исполнителя-модели. Выполнять задачи **строго по порядку**, каждую —
> отдельной итерацией: изменение → тесты → проверка → короткий отчёт пользователю.
> Все цифры «Доказательство» сняты с прод-контура (:8778) за 7 дней до 2026-12-01.

---

## 0. Контекст, который нужно знать до начала

### Что это
FastAPI-ядро ИИ-подсказок категорий для GLPI 11 (`src/assist/`) + JS-мост
`src/assist/bridge/static/bridge.js`, который ядро само раздаёт браузеру через
PHP-плагин `skillassist`. Подробности — `ARCHITECTURE.md`, но **README/ARCHITECTURE
частично устарели** (описывают Mac + launchd). Реальность:

| Контейнер | Порт | GLPI | Конфиг | Данные | Лог |
|---|---|---|---|---|---|
| `glpi-assist` (dev/server) | 8777 | glpi-dev.example.com | `.env` | `data/` | `logs/assist_server.log` |
| `glpi-assist-prod` (ПРОД) | 8778 | glpi.example.com | `.env-prod` | `data-prod/` | `logs-prod/assist_prod.log` |

Оба собираются из `deploy/docker-compose.yml`; код **копируется в образ** (`COPY src`),
не монтируется — изменения видны только после пересборки.

### Жёсткие правила проекта (нарушать нельзя)
1. **GLPI — только GET.** В `glpi_client.py` не появляется ни одного write-метода.
2. **Автоподстановка категорий запрещена** — человек жмёт «Сохранить».
3. Изменения качества доказываются **дельтой eval на одинаковых входах**, не обещаниями.
4. Тяжёлые eval-прогоны — вечером/ночью (днём шлюз LLM под нагрузкой).
5. **Прод-контейнер `glpi-assist-prod` не пересобирать и не перезапускать без явного
   «да» пользователя.** Все проверки — на dev-контуре `glpi-assist` (:8777).
6. Не трогать `data-prod/`, `.env*`, `data/corrections/`, `data/rules/` (кроме чтения).
7. Не коммитить и не пушить без просьбы пользователя.
8. Отвечать пользователю на русском.

### Окружение (важно — грабли)
- У ядра **нет своего git** (папка untracked внутри репо okdesk-бота `/home/user/work`).
  Репо плагина (`https://git.example.com/small/products/glpi/plugin-skillassist/`) к ядру не относится.
- На хосте **нет `.venv` и fastapi**, `python3 -m venv` не работает (нет ensurepip).
  Тесты гонять во **временном контейнере** из образа прода (сеть нужна только для pip):

  ```bash
  W=/opt/glpi-assist
  docker run --rm -v $W:/w:ro deploy-assist-prod sh -c \
    'pip install -q pytest httpx >/dev/null 2>&1; cp -r /w /tmp/w && cd /tmp/w && \
     PYTHONPATH=src python -m pytest tests -q -p no:cacheprovider'
  ```
  Если появилась новая зависимость (Pillow в T7) — добавить её в `pip install` этой команды.
- JS-аудит моста: `node tests/js/bridge-match-test.js` (node есть на хосте).
- `scripts/test_all.sh` на этом хосте не работает целиком (нет `.venv`, контейнера
  `dev-glpi-1` для `php -l`) — используйте команды выше. PHP в этом TODO не меняется.
- **Базовая линия тестов ДО изменений: 3 теста уже падают** —
  `test_prompt.py::test_parse_parent_requires_higher_confidence`,
  `test_reason.py::test_truncation_with_ellipsis`,
  `test_reason.py::test_truncates_at_sentence_boundary_not_mid_word`.
  Не «чинить» их правкой assert'ов. Новых падений быть не должно. Об этих трёх —
  сообщить пользователю отдельно (задача T13).
- Пересборка dev-контура после изменений:
  ```bash
  cd /opt/glpi-assist/deploy && docker compose up -d --build assist
  curl -s localhost:8777/health
  tail -f ../logs/assist_server.log
  ```
- Бенчмарк/анализ на копии прод-данных без сети (read-only, прод не трогает):
  ```bash
  docker run --rm -i --network none -v $W/src:/src:ro -v $W/data-prod:/d:ro \
    deploy-assist-prod python - < script.py   # в скрипте: sys.path.insert(0,'/src')
  ```
  Пул: `/d/eval/category_pool_30d.parquet`, коррекции: `/d/prod/corrections.json`,
  таксономия: `/d/taxonomy_prod.json`.

### Шаг T0 — подготовка (обязательно перед любыми правками)
1. Снять резервную копию:
   `tar czf /opt/glpi-assist-backup-$(date +%F-%H%M).tgz -C /home/user/work glpi-assist/src glpi-assist/tests glpi-assist/eval glpi-assist/pyproject.toml glpi-assist/requirements-lock.txt`
2. Спросить пользователя, можно ли сделать `git init` + первый коммит в
   `/opt/glpi-assist` (локально, без remote) — чтобы дальше каждая
   задача была отдельным коммитом. Без согласия — только tar-бэкапы.
3. Прогнать тесты (команда выше), зафиксировать базовую линию (ожидается 3 падения).
4. Прочитать целиком: `src/assist/features/categories/service.py`, `retrieval.py`,
   `prompt.py`, `candidates.py`, `orchestrator.py`, `solutions.py`,
   `src/assist/llm_client.py`, `src/assist/glpi_client.py`, `src/assist/storage.py`,
   `src/assist/text.py`, `src/assist/main.py`, `features/categories/routes.py`.

---

## Порядок задач

| # | Задача | Приоритет |
|---|---|---|
| T1 | Поллер не видит новые заявки + очередь C1 | 🔴 критично |
| T2 | Лимит пересчётов `needs_review` | 🔴 |
| T3 | Очистка HTML и лимит длины в живом пути | 🔴 (влияет на качество → eval) |
| T4 | Индекс для подбора few-shot (0,7 с → ~20 мс) | 🟠 |
| T5 | LLM: раздельные таймауты, `max_tokens`, логирование задержки, пауза при 503 | 🟠 |
| T6 | Дедупликация пула и разнообразие примеров | 🟠 (→ eval) |
| T7 | Сжатие и кэш картинок для Vision | 🟡 |
| T8 | Дубли событий `mismatch` | 🟡 |
| T9 | `shown` один раз на заявку + честная метрика top-1/top-3 | 🟡 |
| T10 | TTL кэша базы знаний | 🟢 |
| T11 | Кэш `needs_review` для интерактивного `/suggest` | 🟢 |
| T12 | Обновить README/ARCHITECTURE под реальность | 🟢 |
| T13 | Отчёт по 3 падающим тестам | 🟢 |
| T14 | Кэширование префикса на шлюзе vLLM (не код) | 🟢 |

После T3, T4 и T6 обязательна eval-проверка (раздел «Eval» в конце).

---

## T1. Поллер не видит новые заявки (🔴 главная причина медленной работы)

**Проблема.** `candidates.search_tickets_without_category` ищет заявки за окно
(`WINDOW_HOURS=48`) с `sort=15, order=ASC`, `range=0-499`; фильтр «без категории»
делается **после** выборки (`filter_candidates` в `service.poller_once`). На проде за
48 ч заявок > 500, поэтому в выборку попадают 500 **самых старых** (почти все уже с
категорией), а новые не видны никогда.

**Доказательство.** 4090 из 4098 заявок, где панель показана в режиме `suggest`,
считались по требованию (`predicted` из `suggest_by_id`) — кэш поллера не сработал.
В логе 2026-12-01 03:10 поллер считал #111203 при текущих номерах ~#111700.
Итог для пользователя: каждое открытие новой заявки = ожидание LLM (PHP-прокси
рвёт через 5 с, мост ещё до 22,5 с опрашивает `/cached`).

**Тот же баг в очереди C1:** `CategoriesService.queue_items` берёт `range 0..limit-1`
по возрастанию даты за 7 дней и **вообще не фильтрует по категории** — «входящие
без категории» показывают 50–100 самых старых заявок недели, включая категоризированные.

**Файлы:** `src/assist/features/categories/candidates.py`, `service.py`
(`poller_once`, `queue_items`), тесты.

**Шаги.**
1. В `search_tickets_without_category` добавить параметры:
   - `order: str = "DESC"` (по умолчанию теперь DESC — свежие первыми);
   - `only_uncategorized: bool = True` → критерий
     `criteria[i][link]=AND, [field]=7, [searchtype]=equals, [value]=0`;
   - `only_open: bool = True` → критерий
     `criteria[i][link]=AND, [field]=12, [searchtype]=equals, [value]=notold`.
   Индексы `criteria[idx]` считать тем же счётчиком `idx`, что сейчас для group/entity.
2. **Проверить семантику на dev-GLPI до выкладки.** Синтаксис `field=7 equals 0` и
   `field=12 equals notold` — стандартный для GLPI search API, но его нужно
   подтвердить одним GET-запросом к `glpi-dev.example.com` (только GET!). Если
   прямой запрос к GLPI блокируется правами — попросить пользователя выполнить
   проверку или разрешить её. Критерий успеха: в ответе нет заявок с непустым полем
   `7`, и первая запись — самая свежая по полю `15`.
   Если серверный фильтр по категории не работает — оставить только `order=DESC`
   (этого уже достаточно, чтобы новые заявки попадали в первые 500).
3. **Не удалять** клиентский `filter_candidates` в `poller_once` — оставить как страховку.
4. `poller_once`: сохранить логику `fresh`/`known`/`_poller_backoff`; батч `MAX_PER_POLL`
   теперь берётся из самых свежих — это и нужно.
5. `queue_items`: использовать тот же поиск (DESC, только без категории, только
   открытые), дополнительно прогнать через `filter_candidates(page, set())`, затем
   `[:limit]`. Порядок — новые сверху.
6. Логировать в `poller_once` одной INFO-строкой за цикл: сколько пришло из поиска,
   сколько без категории, сколько в батче, `max(ticket_id)` в выборке — чтобы по логу
   было видно, что поллер работает со свежими заявками.

**Тесты** (`tests/test_service.py` или новый `tests/test_candidates.py`):
- фейковый клиент с `request_with_retry`, который сохраняет `params` → проверить,
  что в params есть `order=DESC`, критерий `field 7 equals 0`, `field 12 equals notold`,
  и индексы `criteria[n]` идут без пропусков вместе с `group_filter`;
- `queue_items` не возвращает записи с непустым полем `"7"` и отдаёт их в порядке выдачи.

**Приёмка.** После пересборки dev через 2–3 цикла (по 90 с) в `logs/assist_server.log`
поллер логирует номера, близкие к самым свежим заявкам dev-GLPI. Открытие только что
созданной заявки на glpi-dev (подождать ~2 мин) показывает подсказку сразу из кэша
(`GET /api/v1/categories/cached/{id}` → `found: true`).

---

## T2. Бесконечные пересчёты `needs_review` (🔴)

**Проблема.** `poller_once._process_rec`: если результат `needs_review` (низкая
уверенность / нет категории / мало текста), заявка ставится в `_poller_backoff` на
15 минут и потом пересчитывается снова — и так все 48 ч окна, без лимита.

**Доказательство.** В прод-логе 589 строк `пропущен (needs_review, backoff 15m)` против
334 успешных; #94590 — 93 раза, #101738 — 71, #102759 — 69.

**Файлы:** `service.py`.

**Шаги.**
1. Ввести состояние `self._review_state: Dict[int, dict]` = `{"hash": str, "attempts": int, "next_ts": float}`
   (под `self._inflight_lock` или отдельным локом — `_process_rec` идёт в нескольких потоках).
2. `content_hash` = `sha1(title + "\n" + description + "\n" + followups)` по тем же
   строкам, что идут в `_predict_with_vision_fallback`.
3. Перед расчётом заявки в батче:
   - если запись есть, хэш тот же и `attempts >= ASSIST_REVIEW_MAX_ATTEMPTS` (env, по
     умолчанию 3) — **пропустить без вызова LLM**;
   - если хэш изменился (появился followup/правка) — сбросить `attempts=0`, считать сразу;
   - если `now < next_ts` — пропустить.
4. После `needs_review`: `attempts += 1`, `next_ts = now + 900 * 4**(attempts-1)`
   (15 мин → 1 ч → 4 ч).
5. Важно: followups сейчас докачиваются в `poller_once` **до** фильтрации
   (`fetch_followups_batch` по всему батчу). Порядок: сначала отфильтровать по
   `next_ts`/attempts (без хэша), затем докачать followups, затем сверить хэш.
6. Чистить `_review_state` от записей старше окна (`WINDOW_HOURS`), чтобы словарь не рос.
7. `_poller_backoff` заменить на `_review_state` (не держать два механизма).
   В логе: `poller: #N needs_review (попытка k/3, следующая через X мин)` и
   `poller: #N пропущен — исчерпаны попытки, текст не менялся` (DEBUG).

**Тесты:** фейковый LLM всегда даёт `needs_review` → после 3 вызовов `poller_once`
(с подменой `time.time`) LLM больше не вызывается; при изменении описания — вызывается снова.

**Приёмка.** На dev за сутки ни одна заявка не появляется в логе `needs_review` больше
3 раз подряд без изменения текста.

---

## T3. Очистка HTML и лимит длины в живом пути (🔴, влияет на качество)

**Проблема.** Пул few-shot и eval строятся через `clean_html_text`
(`fewshot._structured`, `eval._rec_to_ctx`), а живой путь — нет:
- `suggest_by_id` передаёт `t.get("content")` (HTML из `GET Ticket/{id}`);
- `poller_once` передаёт `rec.get("21")` из search API (HTML);
- `CategoriesService.predict_ticket` строит `TicketContext` **без очистки**.
Последствия: в промпте теги/сущности (лишние токены, шум), токены разметки ломают
лексический поиск примеров, а ночной eval оценивает не тот путь, что в проде.
Плюс **нет лимита длины**: в пуле есть описания до 36 730 символов, и ни заявка, ни
примеры в промпте не обрезаются.

**Файлы:** `src/assist/text.py`, `service.py` (`predict_ticket`), `prompt.py`
(`build_prediction_prompt`, `build_fewshot_section`), `settings.py`.

**Шаги.**
1. `text.clean_html_text`: поддержать **экранированный** HTML (GLPI иногда отдаёт
   `&lt;p&gt;…`). Алгоритм: если в строке есть `&lt;` или `&#60;` — сначала
   `html.unescape`, затем текущая логика (замена `<br|p|div|li>` на `\n`, удаление
   тегов, `unescape`, `\xa0`→пробел, схлопывание пустых строк). Существующие тесты
   `tests/test_text.py` должны проходить.
2. `predict_ticket`: прогнать через `clean_html_text` поля `title`, `description`,
   `location`, `group`, `requester`, `followups` перед созданием `TicketContext`.
   **Не** чистить строки, которые передаются в `client.get_ticket_images(raw_html=…)` —
   там нужен сырой HTML для поиска `moz-signature` (в `_predict_with_vision_fallback`
   сырые значения уже уходят в `get_ticket_images` до вызова `predict_ticket` — так и оставить).
3. Лимиты длины в `prompt.py` (через env в `settings.py`):
   - `CATEGORY_PROMPT_DESC_MAX` = 1500 — описание заявки в контексте;
   - `CATEGORY_PROMPT_EXAMPLE_DESC_MAX` = 500 — описание каждого few-shot примера;
   - followups уже ограничены `FOLLOWUP_MAX_CHARS=1500` — не трогать.
   Обрезать по границе слова, добавлять `…`.
4. Поднять версию промпта в `compute_prompt_hash`: `b"|prompt-v1-2026-11|"` →
   `b"|prompt-v2-2026-12|"`, чтобы кэш предсказаний пересчитался с новым входом.
   Учесть: после выкладки поллер начнёт пересчитывать свежие заявки — это ожидаемо.
5. Проверить, что `eval._rec_to_ctx` применяет те же лимиты (иначе eval снова
   разойдётся с продом): лимиты должны жить в `build_prediction_prompt`, тогда они
   общие для обоих путей автоматически.

**Тесты:**
- `test_text.py`: экранированный HTML `&lt;p&gt;Касса&lt;/p&gt;` → `Касса`;
- `test_prompt.py`: описание 10 000 символов → в промпте ≤ 1500 + `…`; пример с
  длинным описанием обрезан до 500;
- `test_service.py`: `predict_ticket(description="<p>Не работает <b>касса</b></p>")` →
  в промпт, полученный фейковым LLM, не попадает `<p>`.

**Приёмка:** eval-дельта (см. раздел «Eval») — top-1/top-3 не хуже базовой линии.

---

## T4. Индекс для подбора few-shot (🟠, 0,7 с CPU → ~20 мс)

**Проблема.** `retrieval.score_examples` на каждый запрос проходит весь пул (25 109
записей на проде), для каждой записи собирает текст и токенизирует его.
`_significant_tokens_cached` — `lru_cache(maxsize=8192)` меньше пула → при
последовательном обходе кэш вытесняется полностью.

**Доказательство (замер на копии прод-пула):** 0,71–0,75 с на вызов,
`CacheInfo(hits=11624, misses=139018, maxsize=8192)`. Это CPU под GIL: блокирует
остальные потоки (поллер ×3, live-запросы, `/categories/solve`).

**Файлы:** `retrieval.py`, `service.py`, `routes.py` (`feedback`), `solutions.py`
(`_collect_similar_solutions`), тесты.

**Шаги.**
1. В `retrieval.py` добавить класс `PoolIndex`:
   - `__init__(pool)`: для каждой записи `i` — `tokens[i] = frozenset(significant tokens(_candidate_text(rec)))`
     (считать напрямую, **без** lru-кэша); `postings: Dict[str, List[int]]`
     (токен → индексы записей); `loc_postings: Dict[str, List[int]]`
     (`location.strip().casefold()` → индексы); `corr_idx: List[int]` — записи с
     `source == "correction"`; `empty: Set[int]` — записи без title и description.
   - метод `score(query, query_location, same_store_boost, corrected_boost) -> List[dict]`.
2. **Результат `PoolIndex.score` обязан совпадать с текущим `score_examples`**
   (без эмбеддера) — те же записи, те же `_score`, тот же порядок. Подводные камни:
   - запись **без** пересечения слов, но с той же локацией получает `0 + 0.3 − 0.03 > 0`
     и сейчас попадает в выдачу → кандидаты = объединение postings по токенам запроса
     ∪ `loc_postings[q_loc]` ∪ `corr_idx`, минус `empty`;
   - тай-брейкер `−0.03` для нелистовых/«Прочее» может сделать скор ≤ 0 → такие
     записи отбрасываются, как сейчас (`if s > 0 or is_corr`);
   - стабильность сортировки: обрабатывать кандидатов **в порядке возрастания индекса**
     (как в исходном пуле), затем `sort(key=_score, reverse=True)` — тогда порядок при
     равных скорах совпадёт;
   - Dice считать по `tokens[i]` (то же, что `significant_tokens(_candidate_text(rec))`).
3. `score_examples(...)` и `build_examples(...)` получают необязательный аргумент
   `index: Optional[PoolIndex] = None`; при наличии индекса и отсутствии эмбеддера —
   идти через индекс, иначе старый путь (обратная совместимость для тестов и eval).
4. `CategoriesService`:
   - метод `set_pool(pool)`: под `_pool_lock` присваивает `self.pool`, строит
     `self._pool_index = PoolIndex(pool)`, обновляет `pool_ts`;
   - использовать `set_pool` везде, где сейчас присваивается `self.pool`
     (`reload_pool_from_cache`, `refresh_pool_from_glpi`, `reconcile_once`);
   - `_pool_snapshot` → возвращать `(pool, index)` или добавить отдельный
     `_index_snapshot()`; в `predict_ticket` передавать индекс в `build_examples`.
   - Построение индекса на 25k записей — секунды; строить **вне** лока, присваивать под локом.
5. `routes.feedback._write_correction` сейчас присваивает `svc.pool = apply_corrections_to_pool(...)`
   напрямую → заменить на `svc.set_pool(...)`, если метод есть (`hasattr`), иначе
   старое поведение (FakeSvc в `tests/conftest.py` его не имеет).
6. `solutions._collect_similar_solutions`: использовать индекс сервиса, если есть.
7. Удалить `lru_cache` с `_significant_tokens_cached` или оставить маленьким только
   для запросов — решить по месту, но индекс не должен от него зависеть.

**Тесты** (`tests/test_retrieval.py`):
- эквивалентность: на синтетическом пуле (~300 записей: повторяющиеся слова,
  одинаковые локации, коррекции, пустые записи, категории без `>` и с «Прочее»)
  для 20 запросов `PoolIndex.score(...)` == `score_examples(pool, ...)` по списку
  `(id, round(_score, 9))`;
- запрос без общих слов, но с той же локацией → запись присутствует в обоих вариантах.

**Бенчмарк (приложить в отчёт):** скрипт в офлайн-контейнере на
`/d/eval/category_pool_30d.parquet` + `/d/prod/corrections.json`: время построения
индекса и время `build_examples` для 3–5 запросов до/после; плюс сравнение, что
top-4 совпадает со старой реализацией.

**Приёмка:** `build_examples` ≤ 50 мс на прод-пуле, top-4 идентичен старому.

---

## T5. LLM-клиент: таймауты, `max_tokens`, логирование, пауза при 503 (🟠)

**Проблема.** `LLMClient`: `timeout=120`, `max_retries=3` одинаково для фона и для
интерактивного запроса специалиста → худший случай > 6 мин, а мост ждёт ≤ ~30 с.
Повторы на 503 добивают перегруженный шлюз. Нет `max_tokens`. **Задержка вызовов не
логируется вообще** — скорость модели сейчас неизмерима.

**Доказательство.** Прод-лог: 234 `LLM network error` (в основном read timeout 120 с),
81 `LLM HTTP` (почти все 503 `litellm.ServiceUnavailableError`). Пик запросов
`predicted` — 04–08 UTC.

**Файлы:** `llm_client.py`, `settings.py`, `main.py` (`build_real_components`),
`service.py`, `orchestrator.py`.

**Шаги.**
1. `LLMClient.complete(...)`: добавить необязательные `timeout`, `max_retries`,
   `max_tokens` (override на вызов). `max_tokens` класть в payload, только если задан.
2. Логирование каждого успешного вызова (INFO):
   `LLM ok %.1fs prompt_tokens=%s completion_tokens=%s` — из `res.json().get("usage")`,
   если есть; на ошибках — время до ошибки в WARNING.
3. Не повторять **read timeout** в интерактивном режиме (повтор ещё одного 25-секундного
   ожидания бессмыслен): параметр `retry_on_timeout: bool`.
4. `settings.py`: `LLM_INTERACTIVE_TIMEOUT` (по умолчанию 25), `LLM_INTERACTIVE_RETRIES`
   (по умолчанию 1), `LLM_MAX_TOKENS` (по умолчанию **не задано** — см. п.7).
5. `main.build_real_components`: создать второй клиент `llm_interactive` с этими
   настройками (тот же `requests.Session` можно не делить). Передать в
   `CategoriesService(..., llm_interactive=...)` (необязательный, по умолчанию = `llm`).
6. `predict_ticket(..., interactive: bool = False)` → выбирает клиента;
   `suggest_by_id` и `/categories/predict-text` вызывают с `interactive=True`, поллер — нет.
   `solutions._synthesize_with_llm` — тоже interactive-клиент (`svc.llm_interactive`
   через `getattr(svc, "llm_interactive", svc.llm)`).
7. **`max_tokens` включать только после замера:** выкатить логирование (п.2) на dev,
   собрать `completion_tokens` за день, взять p99 × 1.5 (ориентир 400–800). Если
   модель «думающая» и тратит токены на рассуждение — слишком малый лимит обрежет JSON
   и даст ошибки парсинга. Значение согласовать с пользователем.
8. Пауза поллера при перегрузке шлюза: если в `_process_rec` пойман `LLMError` с
   `HTTP 503`/`502` или timeout — выставить `self._llm_cooldown_until = now + 120`;
   `poller_once` в начале: если `now < _llm_cooldown_until` — выйти, ничего не считая;
   оставшиеся задачи батча прекращать (проверять флаг перед каждым расчётом).
   Интерактивные запросы паузе **не подчиняются**.

**Тесты** (`tests/test_infra.py` или новый `tests/test_llm_client.py`, сессия-фейк):
- override `timeout`/`max_tokens` доходит до `session.post`;
- при `retry_on_timeout=False` один timeout → сразу `LLMError`, один вызов post;
- поллер: LLM кидает `LLMError("LLM HTTP 503")` → следующий `poller_once` в пределах
  120 с не вызывает LLM.

**Приёмка:** в логе dev видны строки `LLM ok …s`; `/suggest` при недоступном LLM
отвечает 502 не позже ~30 с.

---

## T6. Дедупликация пула и разнообразие примеров (🟠, влияет на качество)

**Проблема.** В прод-пуле 2671 из 25 106 записей (10,6%) дублируют `(title, description)`.
На замере для запроса «касса» два из четырёх примеров в промпте были одинаковыми —
место в промпте тратится впустую.

**Файлы:** `fewshot.py` (`filter_labeled`), `retrieval.py` (`build_examples`).

**Шаги.**
1. `filter_labeled`: дедуп по ключу `(norm(title), norm(description), category)`,
   где `norm` = casefold + схлопнутые пробелы; оставлять запись с наибольшим `id`
   (самую свежую). Коррекции (`apply_corrections_to_pool`) не дедуплицировать —
   они добавляются позже.
2. `build_examples`: при наборе top-k пропускать кандидата, если его
   `(norm(title), norm(description))` уже есть среди выбранных. Дополнительно — не
   больше 2 примеров одной категории в top-4 (параметр `max_per_category=2`), если в
   кандидатах есть другие с `_score ≥ 0.5 × top_score`. Это изменение качества —
   делать отдельным флагом env `CATEGORY_FEWSHOT_DIVERSE=1` и сравнить eval с ним и без.
3. Поднять версию промпта в `compute_prompt_hash` (если не совпадает с выкладкой T3 —
   `prompt-v3-…`).

**Тесты:** дубли в пуле → в результате `filter_labeled` одна запись с max id;
`build_examples` не возвращает два примера с одинаковым текстом.

**Приёмка:** eval-дельта не хуже базовой; решение о включении `CATEGORY_FEWSHOT_DIVERSE`
принимает пользователь по цифрам.

---

## T7. Сжатие и кэш картинок для Vision (🟡)

**Проблема.** `GLPIClient.get_ticket_images` отдаёт до 4 изображений до 3 МБ каждое
в base64 **без сжатия**, качает их **при каждом расчёте** заново и делает лишний
`GET Ticket/{id}?with_documents=true`. Vision-запросы самые медленные и тяжёлые для шлюза.

**Файлы:** `glpi_client.py`, `pyproject.toml`, `requirements-lock.txt`.

**Шаги.**
1. Добавить зависимость `Pillow` (`pyproject.toml` → `dependencies`, версию
   зафиксировать в `requirements-lock.txt`; проверить, что образ собирается).
2. После скачивания: открыть через Pillow, `ImageOps.exif_transpose`, привести к RGB,
   уменьшить так, чтобы длинная сторона ≤ `ASSIST_VISION_MAX_SIDE` (1024), сохранить
   JPEG quality 80, `mime = "image/jpeg"`. Если Pillow не смог открыть — пропустить файл.
3. Кэш обработанных картинок по `doc_id` в памяти (простой LRU на `OrderedDict`,
   ≤ 200 записей, потокобезопасный) — повторный расчёт той же заявки не качает файлы.
4. Фильтр `min_bytes/max_bytes` применять к исходному файлу, как сейчас.

**Тесты:** сгенерировать PNG 3000×2000 в памяти → после обработки длинная сторона
1024, mime `image/jpeg`; повторный вызов с тем же `doc_id` не вызывает скачивание.

**Приёмка:** на dev заявка с картинкой считается, в логе нет ошибок vision; размер
payload к LLM для заявки с 4 фото уменьшился в разы (залогировать суммарный размер
base64 в DEBUG).

---

## T8. Дубли событий `mismatch` (🟡)

**Проблема.** `reconcile_once` каждые 6 ч заново проверяет последние 200 показанных
заявок и пишет `mismatch` для той же заявки повторно (до 3 раз за неделю) → раздутая
статистика (`1599` событий на `994` заявки) в дайджесте и `top_mismatch_pairs`.

**Файлы:** `storage.py`, `service.py`.

**Шаги.**
1. `storage.has_event(db_path, ticket_id, ev_type, payload_match: dict | None) -> bool`
   (или выборка последнего `mismatch` по заявке и сравнение `predicted`/`chosen` в Python).
2. В `reconcile_once` писать `mismatch`, только если для этой заявки ещё нет
   `mismatch` с теми же `predicted` и `chosen`.

**Тесты:** два прогона `reconcile_once` на одинаковых данных → одно событие `mismatch`.

---

## T9. `shown` один раз на заявку + честная метрика пользы (🟡)

**Проблема.** Мост шлёт `shown` при каждом открытии заявки (в среднем 4,1 раза на
заявку) → проценты «показано/применено» бессмысленны. «Подставить» нажали на 155 из
4098 заявок (3,8%), но специалист может выбрать ту же категорию руками — это сейчас
не считается пользой.

**Файлы:** `src/assist/bridge/static/bridge.js`, `tests/js/bridge-match-test.js`,
`service.py` (`reconcile_once`), `features/categories/report.py`, `digest.py`.

**Шаги.**
1. `bridge.js` (функция `main`): перед `sendEvent(ticketId, 'shown', …)` проверять
   ключ `sessionStorage['glpi-assist-shown-' + ticketId]`; если есть — не слать;
   иначе слать и ставить ключ. Все обращения к `sessionStorage` — в `try/catch`.
   `bridge.js` раздаётся ядром — переустановка плагина **не нужна**.
2. JS-аудит: добавить проверку, что `shown` защищён ключом `sessionStorage`.
3. `reconcile_once`: для каждой проверенной заявки с кэшем предсказания и
   выставленной категорией писать (один раз на заявку, см. T8) событие
   `reconciled` с `{"top1": bool, "top3": bool}`, где `top3` = выбранная категория
   совпадает с `category` или одной из `alternatives` (сравнение — как сейчас:
   полный путь casefold или совпадение листа).
4. `report.weekly_report` и `digest.build_digest_text`: добавить строки
   «совпадение с вариантом №1: X% · с одним из трёх: Y% (N заявок)».

**Тесты:** `test_report.py` — на фиксированных событиях `reconciled` проценты считаются
верно; пустая неделя → «нет данных».

---

## T10. TTL кэша базы знаний (🟢)

`solutions.KB_TTL_SEC = 120` → статьи БЗ и 190 категорий БЗ перекачиваются из GLPI
каждые 2 минуты активности (видно в логе `Fetched 190 items for KnowbaseItemCategory`).
Заменить на env `ASSIST_KB_TTL_SEC` с дефолтом 1800. Тест: при повторном вызове в
пределах TTL клиент не вызывается.

---

## T11. Кэш `needs_review` для интерактивного `/suggest` (🟢)

`suggest_by_id` кладёт в SQLite только `not needs_review`, а `_suggest_cache` — только
результаты с категорией. Итог: заявка с неуверенным ответом пересчитывается LLM при
каждом открытии каждым специалистом.
**Шаги:** хранить в `_suggest_cache` и `needs_review`-результаты вместе с
`content_hash` (как в T2) и TTL 30 мин; в `suggest_by_id` после `get_ticket`+followups
считать хэш и, если совпал, вернуть закэшированный результат без LLM. Мост
(`/cached`) поведение не меняет. Тест: два вызова `suggest_by_id` для заявки с
`needs_review` → LLM вызван один раз.

---

## T12. Документация (🟢)

Обновить `README.md` (раздел «Контуры», «Эксплуатация») и раздел «Фактическая
топология» в `ARCHITECTURE.md` под реальность: Docker на Linux-хосте, таблица
контейнеров из раздела 0 этого файла, команды пересборки, где логи. Убрать/пометить
как историю launchd/Mac. Отметить, что плагин на проде работает. Добавить ссылку на
этот TODO и итоги выполненных задач.

---

## T13. Отчёт по 3 падающим тестам (🟢)

Не меняя кода, разобрать причины падений базовой линии
(`test_parse_parent_requires_higher_confidence`, `test_truncation_with_ellipsis`,
`test_truncates_at_sentence_boundary_not_mid_word`): что тест ожидает, что делает код,
что из них «правильно» по документации/истории. Изложить пользователю и предложить
вариант. Исправлять — только после его решения.

---

## T14. Кэширование префикса на шлюзе (🟢, не код)

Промпт начинается со статической части ~14,8 тыс. символов (инструкция + правила +
180 категорий + формат ответа) — она одинакова для всех заявок. Если на шлюзе
`llm.example.com` (vLLM за litellm) включено `--enable-prefix-caching`, эта часть не
пересчитывается. **Код не менять** — подготовить для пользователя короткий вопрос
админам шлюза: включено ли кэширование префикса для `glm-5.3-flash` и можно ли
посмотреть метрику `prefix_cache_hit_rate`. Проследить, чтобы правки T3/T6 не
перенесли переменные части (номер заявки, примеры) в начало промпта.

---

## Eval: как доказывать изменения качества (T3, T6, при желании T4)

- Скрипт: `eval/run_nightly.py --limit 300 --days 2` (нужны GLPI + LLM → запускать
  вечером/ночью, правило 4). На хосте нет venv — запуск во временном контейнере с
  `--env-file .env` и смонтированным кодом; так как это использует учётные данные
  dev-контура, **попросить пользователя запустить или явно разрешить запуск**.
- Методика: сначала прогон на **текущем** коде (база), затем на новом — **на тех же
  заявках** (зафиксировать выборку: сохранить id из первого прогона и переиспользовать).
  Сравнить top-1, top-3, долю «Авто»/«Ручная»/«Ошибка», среднее время на заявку.
- Отчёт пользователю — таблица «до / после / дельта».

---

## Шаблон отчёта после каждой задачи

```
Tn — <название>: ГОТОВО / ЧАСТИЧНО / НЕ СДЕЛАНО
Изменено: <файлы>
Тесты: <N passed, 3 failed (базовая линия) / новые падения: …>
Проверка на dev: <что проверено, ссылка на строки лога/ответ curl>
Цифры: <бенчмарк/eval, если применимо>
Риски/вопросы к пользователю: <…>
```

После всех задач — сводный отчёт и вопрос пользователю о выкладке на прод
(`docker compose up -d --build assist-prod` — **только после его «да»**).
