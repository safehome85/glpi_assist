# TEST-PLAN: покрытие системы GLPI-ассистента

> Правило проекта: **каждая новая фича или изменение функционала обязаны
> добавлять пункты в этот план и тесты в код.** Перед каждым коммитом —
> `bash scripts/test_all.sh` (pytest + JS-аудит + php -l). Перед слиянием
> итерации — E2E-чеклисты на дев-контуре.

Система = 4 компонента: **ядро** (FastAPI, src/assist), **плагин** (PHP,
glpi-plugin/skillassist), **мост** (bridge.js), **связка ядро↔GLPI↔браузер** (E2E).

---

## 1. Ядро — pytest (базовый гейт)

Запуск: `env -u PYTHONPATH .venv/bin/python -m pytest` (из корня репо).

### 1.1 HTTP-слой (tests/test_api.py)
- [x] /health: ok, модель, prompt_hash
- [x] авторизация: без X-Assist-Token → 401 на POST; с токеном → 200
- [x] /suggest: найденная категория → 200 + found:true; тикет не найден → 404;
      ядро/LLM недоступен → 502
- [x] /cached: попадание и промах кэша
- [x] /predict-text: пустой текст → 400; валидный → подсказка
- [x] /feedback: пишет коррекцию
- [x] /stats: счётчики
- [x] /bridge-manifest.json и /bridge.js отдаются (манифест: фичи, токен, порог)
- [x] /events: невалидное тело → 400; dict → ok; запись в events (test_storage_events)
- [x] /feedback: валидация chosen по таксономии (вне таксономии → 400) — test_overrides
- [x] /feedback + /events несут identity специалиста (X-GLPI-User-Id/Login → payload)
- [x] override-цепочка: chosen≠suggested → коррекция; 1 коррекция на тикет;
      коррекция только из таксономии; truth wins в пуле (test_overrides.py)
- [x] attach_ids: category_id/alternative_ids в ответах suggest/cached

### 1.2b Отчёт применимости (tests/test_report.py — A2)
- [x] weekly_report: счётчики shown/applied/adoption_pct, undo/overrides
- [x] топ расхождений (suggested→chosen) с сортировкой
- [x] разбивка по user_login + проценты
- [x] окно days: старые события не считаются
- [x] format_report: человекочитаемый текст, пустая неделя → «нет данных»
- [x] CLI: `python -m assist.features.categories.report --db <path> --days N`
- [x] Cron: `dbe94d1717a0`, пн 09:00 → telegram:536648286 (~/.hermes/scripts/weekly_report.sh)

### 1.2 Телеметрия и хранилище (tests/test_storage_events.py — НОВЫЙ)
- [x] log_event пишет строку (ticket_id, type, payload)
- [x] recent_event_ticket_ids: фильтр по типам и дням, лимит
- [x] event_type_counts: агрегат по типам за окно
- [x] cache_prediction / get_cached: roundtrip по (ticket_id, prompt_hash)
- [x] has_fresh_prediction: окно свежести
- [x] cleanup_old_predictions удаляет только старое
- [x] POST /events пишет событие (через TestClient) — критично после фикса CSRF
- [x] **при A1**: override → коррекция создана (`tests/test_overrides.py`)
- [x] **при A2**: отчёт на фиксированных events (`tests/test_report.py`)

### 1.3 Категории: LLM-разбор (tests/test_service.py, test_text.py)
- [x] parse ответа LLM: валидный JSON, fenced, embedded, мусор
- [x] leaf-only требует низкой уверенности; родительская — всегда отклоняется (ручная проверка)
- [x] категория вне списка → needs_review; alternatives: дедуп + лимит
- [x] осмысленность контекста (стоп-слова)

### 1.4 Кандидаты/поиск (tests/test_retrieval.py, test_prompt.py)
- [x] матчинг категорий: точный, casefold, без попадания
- [x] промпт: человеческий reason в инструкции

### 1.5 Коррекции (tests/test_corrections.py, test_taxonomy_storage.py)
- [x] add/contains, save/reload
- [x] merge в пул: замена по id; коррекции перекрывают метку (truth wins)
- [x] хранение таксономии

### 1.6 Человеческий «почему» (tests/test_reason.py)
- [x] humanize_reason: снятие номеров правил (v4/№5/#N), сохранение слова
      «правило»; якорь похожей заявки только при совпадении категории
- [x] **при B2**: маркер похожей заявки `[[ticket:N]]` сохраняется в reason

### 1.7 Инфраструктура ядра (tests/test_infra.py)
- [x] glpi_client: GET-only (нет write-методов) — структурный тест: в модуле
      нет def create_/update_/delete_ у публичных методов клиента
- [x] security: проверка токена (верный/неверный/пустой) — параметризованный
- [x] settings: PANEL_CONF_THRESHOLD по умолчанию 0.95, top_n=3, поддержка `ASSIST_ENV_FILE`
- [x] main.py: create_app(start_jobs=False) не стартует потоки
- [x] routes._ping_llm: переиспользует HTTP-сессию `svc.llm._session`

## 2. Мост bridge.js — JS-аудит (tests/js/bridge-match-test.js)

Запуск: `node tests/js/bridge-match-test.js` (структурные проверки исходника, 30 пунктов).

- [x] IIFE + 'use strict'; никаких GM_*; нет перебора хостов; нет скрейпинга textarea
- [x] токен X-Assist-Token; манифест рядом со скриптом
- [x] GET cached; POST suggest (таймаут 60с); inflight-флаг (не штормим)
- [x] POST feedback; события shown/applied/apply_fail/dom_dump/undo
- [x] v2.2: POST несёт X-Requested-With + X-Glpi-Csrf-Token (CSRF GLPI 11)
- [x] v2.1: тихий режим localStorage (assist_quiet_until, 15 мин); чип + чип
      «↩ Вернуть как было»; сверка recheck + авто-разворот по порогу; никакого
      window.alert; нет попапа «категория уже выбрана»
- [x] правила матчинга опций: точное → leaf → endsWith (osq/leafSq)
- [x] select2 trigger('change'); change+input диспатч; gate ticket.form.php
- [x] **при B4**: leaf-имя и тултип чипа
- [x] **при B2**: рендер ссылок похожих заявок (`reasonHtml`)
- [x] **при A1**: антидребезг `watchFeedback` (`sessionStorage`, не шлётся повторно на тот же тикет)

## 3. Плагин PHP — синтаксис + логика

Запуск: `docker exec dev-glpi-1 php -l <файл>` для setup.php, hook.php,
inc/access.php, inc/proxy.php, front/config.php, public/js/{boot,manifest,api}.php.

- [x] php -l чист по всем файлам (в test_all.sh)
- [x] hook.php: не-разрушающая установка (повторный install не перетирает URL/
      списки; enabled по умолчанию '1'; uninstall чистит все ключи)
      — покрывать E2E при изменениях
- [x] access.php: guard (enabled → access) — покрывать E2E при изменениях
- [x] **при B1/B3**: api.php добавляет Content-Type: application/json на POST
      и ядро парсит JSON независимо от Content-Type (`test_suggest_tolerates_form_content_type`)

## 4. E2E-чеклисты (дев-контур, браузер)

Дев-GLPI: http://localhost:8081 (glpi/glpi), ядро :8778. Сессии быстро истекают —
при «Доступ запрещен» релогин через /front/login.php.

### 4.1 Панель — основной сценарий
1. Заявка БЕЗ категории → панель разворачивается сама: топ-вариант, альтернативы,
   человеческое «почему», кнопка «Подставить».
2. «Подставить» заполняет ТОЛЬКО селект (GLPI-заявка не сохраняется сама);
   «Сохранить» жмёт человек.
3. Заявка С категорией, ИИ согласен → тихий чип; клик → сверка.
4. Заявка С категорией, ИИ уверен ≥0.95 и не согласен → панель раскрылась сама.
5. «↩ Вернуть как было» возвращает прежнее значение (кэш 0.93<0.95 → тихий чип).

### 4.2 Доступ и выключатель
1. Пользователь вне списков → 403 на boot.php, ни одного скрипта на странице.
2. Участник дочерней группы при отмеченном родителе → панель есть (вложенные).
3. Мастер-тумблер off → 403 «панель отключена администратором» у всех;
   страница настройки доступна; on → всё вернулось.
4. Режим «Всем» → панель у любого залогиненного.

### 4.3 Устойчивость
1. Ядро остановлено → мост молчит по построению (манифест не отдаётся).
2. LLM недоступен → серый чип; 3 ошибки за 10 мин → 15 мин тишины
   (persist после F5); очистка localStorage снимает досрочно.
3. Категория изменена руками → событие уходит (после A1 — human_override).
4. Долгий LLM (>60с) → мост не висит (таймаут), повторный расчёт не штормится
   (inflight-флаг).

### 4.4 Конфиг-страница
1. Рендер: вкладки, бейджи выбранных, поиск фильтрует, «Отметить все/найденные (N)»,
   «Снять все», пустые состояния.
2. Валидация URL: мусор → ✕/красный/сохранение блокируется; корректный → ✓.
3. Режим «Всем» → списки скрыты; dirty-индикатор + «Сбросить»; тост после
   сохранения без перезагрузки; значения в БД точные.
4. Тёмная тема html[data-glpi-theme-dark="1"] — карточки читаемы.

### 4.5 Связка ядро↔GLPI
1. `/health`: llm_host верный (НЕ 127.0.0.1:9 — признак тестового env),
   prompt_hash стабильный.
2. assist_base_url в БД = ожидаемый (бой 192.0.2.10:8777 / дев host.docker.internal:8778).
3. glpi_plugins: version совпадает с plugin.xml, state=1 (иначе NOTUPDATED-ловушка).
4. Кэш тикета: `DELETE FROM predictions WHERE ticket_id=N` → перезагрузка →
   POST suggest 200 → строка predictions появилась, event shown записан.

## 5. Ночные регрессии (уже есть)
- Cron eval 22:15 → Telegram (точность топ-1/топ-3 на дневном пуле).
- Плановое гашение старой системы: топ-3 ≥ 95% на пассивной сверке 2+ недели.

## 6. Правила расширения плана
1. Новая фича → пункт в этом файле (раздел компонента) + тесты в код + строка
   в E2E-чеклисте, если поведение видно в браузере.
2. Починенный баг → регрессионный тест, который без фикса падает
   (пример: CSRF POST — тест в JS-аудите + pytest /events).
3. Изменение формата ответа ядра → обновить тесты HTTP-слоя в первую очередь.
4. Тесты не должны требовать боевой GLPI/LLM: моки + дев-контур.
