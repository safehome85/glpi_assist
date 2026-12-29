# План исправления и оптимизации системы (2026-11-03)

> **Ограничение:** Все изменения выполняются строго в ядре (`src/assist/`) и раздаваемом им мосте (`src/assist/bridge/static/bridge.js`). Файлы PHP-плагина (`glpi-plugin/skillassist/`) не изменяются, переустановка плагина на сервере GLPI не требуется.

---

## Выполненные фазы (Waves 1–3)
- [x] **Wave 1:** Согласование `completename` и `name` в `refresh_category_ids`, `reconcile_once` и `/feedback`.
- [x] **Wave 2:** Поддержка `ASSIST_ENV_FILE`, перевод `/admin/status` и `/categories/queue*` на `run_in_threadpool`, переиспользование сессии в `_ping_llm`, структурные тесты `tests/test_infra.py`.
- [x] **Wave 3:** Чистка `bridge.js`, актуализация `ROADMAP.md` и `TEST-PLAN.md`.

---

## Новые фазы оптимизации и надёжности (Waves 4–6)

### Wave 4: Надёжность данных, кэша и самообучения (Пункты 1, 2, 3, 4)
- [x] **Task 4.1 (TDD — тесты):** Добавить тесты в `tests/test_overrides.py`, `tests/test_retrieval.py`, `tests/test_storage_events.py`, `tests/test_service.py`:
  1. `POST /api/v1/feedback` при пустых `title`/`description` дочитывает их из `svc.client.get_ticket(ticket_id)` (с очисткой HTML через `clean_html_text`) и сразу обновляет `svc.pool` в памяти.
  2. `score_examples` в `retrieval.py` игнорирует кандидатов с пустыми `title` и `description`, не позволяя пустым коррекциям вытеснять полезные примеры из топ-k.
  3. `storage.get_cached(db_path, ticket_id, prompt_hash=...)` и `suggest_by_id` не возвращают протухший кэш от старого `prompt_hash`, а пересчитывают заявку.
  4. `poller_once` не кэширует в `predictions` заявки с `needs_review=True` или пустой категорией (вместо 24ч блокировки использует короткий in-memory backoff 15 мин).
  5. Конкурентный `suggest_by_id` (`_inflight`) передаёт результат расчёта первого потока второму потоку в памяти даже при `needs_review=True`, не вызывая ложный `503`.
- [x] **Task 4.2 (Реализация):** Внести изменения в `routes.py`, `retrieval.py`, `storage.py`, `service.py`.
  - **DoD:** Все тесты Wave 4 зелёные.

### Wave 5: Быстродействие и оптимизация I/O, БД и поллера (Пункты 5, 8, 9)
- [x] **Task 5.1 (TDD — тесты):** Добавить тесты в `tests/test_prompt.py`, `tests/test_storage_events.py`, `tests/test_service.py`:
  1. `_disambiguation_rules()` кэширует правила в памяти по `(path, mtime_ns)` и автоматически инвалидирует кэш при изменении файла.
  2. `suggest_by_id` запрашивает `get_ticket` и `fetch_followups_batch` параллельно.
  3. `storage.get_cached_bulk(db_path, ticket_ids, prompt_hash=...)` возвращает словарь кэшированных предсказаний за 1 запрос к SQLite; `queue_items` использует `get_cached_bulk`; `storage.connect` выставляет `PRAGMA synchronous=NORMAL` и `PRAGMA busy_timeout=30000`.
  4. `poller_once` обрабатывает батч параллельно через пул потоков (`ASSIST_POLLER_WORKERS`, по умолчанию 3).
- [x] **Task 5.2 (Реализация):** Внести изменения в `prompt.py`, `storage.py`, `service.py`.
  - **DoD:** Все тесты Wave 5 зелёные.

### Wave 6: Оптимизация моста `bridge.js` и защита манифеста (Пункты 6, 7, 10, 11)
- [x] **Task 6.1 (TDD — тесты):** Добавить тесты в `tests/js/bridge-match-test.js` и `tests/test_infra.py`:
  1. Ранний выход в `bridge.js` на страницах вне `/front/ticket.form.php` **до** сетевого запроса `fetch(manifestUrl)` (отсечение 80–90% холостых запросов к прокси на других страницах GLPI).
  2. В `watchFeedback` (`bridge.js`) чтение актуального `getTicketId()` при событии `change` (защита от SPA-переходов) и защита от повторной регистрации слушателя.
  3. Опциональный фильтр `ASSIST_TRUSTED_IPS` для `/bridge-manifest.json` (`src/assist/bridge/routes.py`): если задан, отдаёт манифест с токеном только доверенным IP, остальным — `403`.
- [x] **Task 6.2 (Реализация):** Обновить `src/assist/bridge/static/bridge.js`, `src/assist/bridge/routes.py`, `src/assist/settings.py`.
- [x] **Task 6.3 (Верификация):** Запустить `bash scripts/test_all.sh` и обновить `docs/TEST-PLAN.md`.
  - **DoD:** Все тесты (`pytest`, `js-audit`, `php -l`) проходят без ошибок, `git diff glpi-plugin/` пуст.

---

### Wave 7: Автообновление плагина и релиз v1.5.0 для боевого GLPI
- [x] **Task 7.1:** Реализация эндпоинтов на ядре (`src/assist/features/categories/routes.py`):
  - `GET /api/v1/admin/plugin-info`: возвращает информацию о последней версии плагина (`1.5.0`).
  - `GET /api/v1/admin/plugin-download`: отдача zip-архива плагина.
  - Написание unit-тестов в `tests/test_admin_status.py` / `tests/test_infra.py`.
- [x] **Task 7.2:** Реализация самообновления и безопасности токена в плагине (`glpi-plugin/skillassist/`):
  - `inc/proxy.php` и `public/js/manifest.php`: кэширование токена ядра в сессии на сервере GLPI (`$_SESSION['skillassist_core_token']`), автоматическая подстановка в `api.php`.
  - `front/config.php`: блок проверки прав (`is_writable`), отображение статуса ФС (доступна ли папка для записи веб-серверу `www-data`), проверка версии на ядре и AJAX-обработчик `action=self_update` (скачивание zip с ядра, распаковка через `ZipArchive`, обновление записи версии в таблице `glpi_plugins`, сброс `opcache_reset`).
  - `setup.php` и `plugin.xml`: поднятие версии плагина до `1.5.0`.
  - `INSTALL.md`: добавление инструкций по правам `chown -R www-data:www-data` для автообновления.
- [x] **Task 7.3:** Сборка релизного архива `deploy/skillassist-1.5.0.zip`:
  - Обновление `deploy/make_plugin_zip.sh` для создания `deploy/skillassist-1.5.0.zip` и `deploy/skillassist-latest.zip`.
  - Запуск `bash scripts/test_all.sh` (включая проверку `php -l` по всем обновлённым файлам плагина).
  - Проверка содержимого архива для передачи администратору.
