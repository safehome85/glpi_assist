// glpi-assist bridge.js v2.7.0 (auto-served, no-cache)
// Мост GLPI ⇆ сервер подсказок. Инжектится в страницы GLPI нативным плагином
// (плагин проксирует этот файл с нашего сервера), поэтому скрипт работает
// same-origin, БЕЗ GM_* API и без перебора хостов.
//
// Конфиг — bridge-manifest.json, лежащий РЯДОМ СО СКРИПТОМ (URL берётся из
// document.currentScript.src, а не относительно страницы). Каждый API-запрос
// несёт заголовок 'X-Assist-Token' с токеном из манифеста.
//
// ПАНЕЛЬ ТОЛЬКО ПОДСКАЗЫВАЕТ: «Подставить» заполняет ТОЛЬКО селект
// itilcategories_id; «Сохранить» жмёт человек. Автоподстановка и
// автосохранение ЗАПРЕЩЕНЫ. Текст заявки из DOM не читается — сервер читает
// заявку из GLPI сам по ticket_id.
//
// Поведение (v2.1.0):
//  - чип «🤖» в углу; заявка БЕЗ категории → панель разворачивается сразу;
//  - заявка С категорией → тихо; авто-разворот только если ИИ уверен >= порога
//    И предлагает другую категорию (режим «сверка»);
//  - тихий режим: 3 подряд ошибки API → панель скрыта на 15 минут (localStorage);
//  - после «Подставить» — чип «вернуть как было» (30 с);
//  - неудачная подстановка — сообщение в панели (никаких alert).
(function () {
    'use strict';

    // защита от двойной инжекции
    if (window.__glpiAssistBridgeLoaded) return;
    window.__glpiAssistBridgeLoaded = true;

    // id заявки только на форме заявки (bridge грузится на всех страницах GLPI):
    // ранний выход ДО сетевого запроса манифеста экономит 80-90% вызовов прокси.
    function getTicketId() {
        if (!/(^|\/)front\/ticket\.form\.php$/i.test(location.pathname)) return 0;
        const m = location.search.match(/[?&]id=(\d+)/);
        return m ? parseInt(m[1], 10) : 0;
    }

    // ---------- BOOTSTRAP: манифест рядом со скриптом ----------
    var scriptSrc = (document.currentScript && document.currentScript.src) || '';
    if (!scriptSrc) {
        console.warn('[glpi-assist] document.currentScript.src пуст — не найти bridge-manifest.json, мост не запущен');
        return;
    }
    if (!getTicketId()) return;
    var explicitManifest = (window.__GLPI_ASSIST && window.__GLPI_ASSIST.manifestUrl) || '';
    var manifestUrl = explicitManifest || (scriptSrc.replace(/[^/]*$/, '') + 'bridge-manifest.json');

    fetch(manifestUrl, { cache: 'no-store' })
        .then(function (r) {
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return r.json();
        })
        .then(function (m) {
            try { start(m); }
            catch (e) { console.warn('[glpi-assist] ошибка запуска:', e); }
        })
        .catch(function (e) {
            console.warn('[glpi-assist] манифест недоступен (' + manifestUrl + '):',
                e && e.message ? e.message : e);
        });

    // ---------- утилиты ----------
    const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    // «сплющенный» текст: без пробелов и '>', lowercase — не зависит от nbsp/отступов GLPI
    const squeeze = (s) => norm(s).replace(/[\s>]+/g, '').toLowerCase();

    function escapeHtml(s) {
        return String(s || '').replace(/[&<>"']/g, c =>
            ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function timeoutSignal(ms) {
        try {
            if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
                return AbortSignal.timeout(ms);
            }
        } catch (e) { /* старые браузеры — fallback ниже */ }
        const ctrl = new AbortController();
        setTimeout(() => { ctrl.abort(); }, ms);
        return ctrl.signal;
    }

    function findSelect(name) {
        return document.querySelector('select[name="' + name + '"]');
    }

    // ---------- точка входа ----------
    function start(manifest) {
        if (!manifest || typeof manifest !== 'object') {
            console.warn('[glpi-assist] манифест пустой или некорректный — мост не запущен');
            return;
        }
        const api = String(manifest.api_base || '').trim().replace(/\/+$/, '');
        const token = String(manifest.token || '');
        if (!api || !token) {
            console.warn('[glpi-assist] в манифесте нет api_base или token — мост не запущен');
            return;
        }
        const panelCfg = manifest.panel || {};
        // top_n — сколько всего вариантов показывать (основной + альтернативы), по умолчанию топ-3
        const topN = Math.max(1, parseInt(panelCfg.top_n, 10) || 3);
        const confThreshold = (typeof panelCfg.conf_threshold === 'number') ? panelCfg.conf_threshold : 0.95;

        const features = {};
        (Array.isArray(manifest.features) ? manifest.features : []).forEach((f) => {
            if (f && f.name) features[f.name] = f.slots || [];
        });
        // фичи не объявлены в манифесте — считаем всё включённым (обратная совместимость)
        function featureOn(name) {
            const declared = manifest.features;
            if (!Array.isArray(declared) || !declared.length) return true;
            return Object.prototype.hasOwnProperty.call(features, name);
        }

        const apiQueryMode = manifest.api_url_mode === 'query'; // api_base = '…/api.php?p=' (режим прокси плагина)
        function apiUrl(path) {
            const p = String(path || '').replace(/^\/+/, '');
            return apiQueryMode ? api + encodeURIComponent(p) : (api + '/' + p).replace(/([^:])\/\//g, '$1/');
        }

        function apiFetch(method, path, body, timeoutMs) {
            const headers = {
                'Content-Type': 'application/json',
                'X-Assist-Token': token, // токен из манифеста — на каждый API-запрос
            };
            if (method !== 'GET' && method !== 'HEAD') {
                // GLPI 11 проверяет CSRF только для ajax-запросов: нужен ОБА заголовка —
                // X-Requested-With (иначе запрос не считается XMLHttpRequest и GLPI ищет
                // токен в теле) и X-Glpi-Csrf-Token (собственно токен из meta страницы).
                headers['X-Requested-With'] = 'XMLHttpRequest';
                const csrf = document.querySelector('meta[property="glpi:csrf_token"]');
                if (csrf && csrf.content) headers['X-Glpi-Csrf-Token'] = csrf.content;
            }
            return fetch(apiUrl(path), {
                method: method,
                headers: headers,
                body: (body === undefined || body === null) ? undefined : JSON.stringify(body),
                signal: timeoutSignal(timeoutMs || 15000),
            }).then((r) => {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.json();
            });
        }

        function sendEvent(ticketId, type, payload) {
            const body = Object.assign({ ticket_id: ticketId, type: type }, payload || {});
            apiFetch('POST', '/events', body, 10000).catch(() => {});
        }

        // Этап 4: режим выбора. Только для заявки без категории (suggest): ядро прислало >=2 вариантов
        // и пометило choice_mode. Иначе — обычная панель.
        function choiceOptions(state) {
            if (!state || state.mode !== 'suggest' || !state.choice_mode) return [];
            return (Array.isArray(state.choices) ? state.choices : [])
                .filter((c) => c && c.category).slice(0, 4);
        }
        // тело события choice: idx = -1 — «другое» (ничего не подставляли)
        function choicePayload(state, idx) {
            const opts = choiceOptions(state);
            const picked = idx >= 0 && idx < opts.length ? opts[idx] : null;
            return {
                options: opts.map((c) => c.category),
                chosen_index: picked ? idx : -1,
                chosen: picked ? picked.category : '',
                confidence: state.confidence,
                mode: state.mode,
            };
        }
        // end choicePayload

        // структурный дамп (БЕЗ текста заявки) — когда панель не нашла ожидаемые элементы DOM
        function dumpDom(ticketId, reason) {
            try {
                const names = Array.prototype.map.call(
                    document.querySelectorAll('select'),
                    (s) => s.name || '(без имени)'
                ).filter((n, i, a) => a.indexOf(n) === i).slice(0, 30);
                sendEvent(ticketId, 'dom_dump', {
                    reason: reason,
                    url: location.pathname + location.search,
                    selects: names,
                    has_jquery: !!(window.jQuery && window.jQuery.fn),
                });
            } catch (e) { /* не критично */ }
        }

        // ---------- тихий режим (ядро/LLM недоступны → панель молчит 15 минут) ----------
        const QUIET_KEY = 'assist_quiet_until';
        const ERR_KEY = 'assist_err_times';
        const QUIET_MS = 15 * 60 * 1000;
        const MAX_ERRORS_BEFORE_QUIET = 3;
        const ERR_WINDOW_MS = 10 * 60 * 1000;

        function isQuiet() {
            try {
                const until = parseInt(localStorage.getItem(QUIET_KEY) || '0', 10);
                return !!(until && Date.now() < until);
            } catch (e) { return false; }
        }

        // true = включён тихий режим (все элементы спрятаны).
        // Счётчик ошибок — скользящее окно в localStorage: переживает перезагрузки страниц.
        function noteApiFailure() {
            let times = [];
            try { times = JSON.parse(localStorage.getItem(ERR_KEY) || '[]') || []; } catch (e) { times = []; }
            const now = Date.now();
            times = times.filter((t) => now - t < ERR_WINDOW_MS);
            times.push(now);
            try { localStorage.setItem(ERR_KEY, JSON.stringify(times)); } catch (e) { /* ок */ }
            if (times.length >= MAX_ERRORS_BEFORE_QUIET) {
                try {
                    localStorage.setItem(QUIET_KEY, String(now + QUIET_MS));
                    localStorage.removeItem(ERR_KEY);
                } catch (e) { /* ок */ }
                hideAll();
                return true;
            }
            return false;
        }

        function noteApiSuccess() {
            try { localStorage.removeItem(ERR_KEY); } catch (e) { /* ок */ }
        }

        // ---------- UI: чип + панель + чип отмены ----------
        let panel = null;
        let chip = null;
        let undoChip = null;
        let undoTimer = null;
        let suggestedShown = '';        // что панель показала (для пассивного /feedback)
        let suppressNextChange = false; // наша подстановка/отмена — не считать ручным изменением
        let suggestInflight = false;    // локальный inflight: расчёт уже идёт — не штормить повторами
        let lastState = null;           // последний результат подсказки (для разворота чипа)
        let lastTicketId = 0;

        function updatePanelPosition() {
            if (!panel) return;
            const chipEl = document.getElementById('glpi-assist-chip');
            if (chipEl) {
                const r = chipEl.getBoundingClientRect();
                const leftOffset = Math.min(Math.max(16, window.innerWidth - 356), Math.max(16, r.left));
                panel.style.right = 'auto';
                panel.style.left = leftOffset + 'px';
                panel.style.transform = 'none';
                panel.style.overflowY = 'auto';
                if (r.top > window.innerHeight / 2) {
                    const bottomOffset = Math.max(16, window.innerHeight - r.top + 8);
                    panel.style.top = 'auto';
                    panel.style.bottom = bottomOffset + 'px';
                    panel.style.maxHeight = Math.max(160, r.top - 24) + 'px';
                } else {
                    const topOffset = Math.max(16, r.bottom + 8);
                    panel.style.bottom = 'auto';
                    panel.style.top = topOffset + 'px';
                    panel.style.maxHeight = Math.max(160, window.innerHeight - topOffset - 16) + 'px';
                }
            } else {
                panel.style.top = 'auto';
                panel.style.right = 'auto';
                panel.style.left = '16px';
                panel.style.bottom = '64px';
                panel.style.transform = 'none';
            }
        }

        function hidePanel() {
            if (panel) {
                window.removeEventListener('resize', updatePanelPosition);
                window.removeEventListener('scroll', updatePanelPosition);
                panel.remove();
                panel = null;
            }
        }
        function hideChip() { if (chip) { chip.remove(); chip = null; } }
        function hideUndo() {
            if (undoTimer) { clearTimeout(undoTimer); undoTimer = null; }
            if (undoChip) { undoChip.remove(); undoChip = null; }
        }
        function hideAll() { hidePanel(); hideChip(); hideUndo(); }

        // B2: «Похожая заявка [[ticket:123]] ...» → кликабельная ссылка в GLPI
        function reasonHtml(reason) {
            return escapeHtml(reason).replace(
                /\[\[ticket:(\d+)\]\]/g,
                (m, id) => '<a href="/front/ticket.form.php?id=' + id + '" target="_blank" rel="noopener" style="color:#0969da;">заявка #' + id + '</a>'
            );
        }

        // B4: короткое имя версии — последний сегмент пути категории
        function leafName(category) {
            const parts = String(category || '').split('>').map(s => s.trim()).filter(Boolean);
            return parts.length ? parts[parts.length - 1] : '';
        }

        // Ищем место для чипа в свободном пространстве футера таймлайна (левее ▽ ☰),
        // чтобы не теснить узкую правую колонку #right-actions (где ◀ ▶ переносятся на 2 строки
        // и растягивают кнопку «Ответ»). Если не нашли — fallback на #right-actions.
        function findChipHost() {
            const rightActions = document.getElementById('right-actions');
            if (rightActions) {
                const rRect = rightActions.getBoundingClientRect();
                if (rRect.width > 0 && rRect.height > 0) {
                    const rightCol = rightActions.parentElement;
                    const candidates = Array.prototype.slice.call(document.querySelectorAll('button, a.btn, a[role="button"]'))
                        .filter(function (el) {
                            if (el.id === 'glpi-assist-chip' || rightActions.contains(el)) return false;
                            if (rightCol && rightCol.contains(el)) return false;
                            const b = el.getBoundingClientRect();
                            return b.width > 0 && b.height > 0
                                && Math.abs(b.top - rRect.top) < 35
                                && b.right < rRect.left
                                && (rRect.left - b.right) < 250;
                        })
                        .sort(function (a, b) {
                            return a.getBoundingClientRect().left - b.getBoundingClientRect().left;
                        });
                    if (candidates.length > 0 && candidates[0].parentElement) {
                        return { host: candidates[0].parentElement, before: candidates[0], inRightActions: false };
                    }
                }
                return { host: rightActions, before: null, inRightActions: true };
            }
            return null;
        }

        // Подгоняем размер чипа строго под высоту соседних кнопок тулбара.
        function styleToolbarChip(el, host, gray, extra) {
            const refBtn = host.querySelector('button, a.btn, .btn');
            const refH = (refBtn && refBtn.offsetHeight > 20) ? refBtn.offsetHeight : 32;
            const sizeCss = 'height:' + refH + 'px;width:' + refH + 'px;min-width:' + refH + 'px;';
            el.className = 'btn ' + (gray ? 'btn-outline-secondary' : 'btn-primary') + ' btn-square';
            el.style.cssText = 'margin-right:6px;padding:0;font-size:' + ((extra && extra.fontSize) || '15px')
                + ';line-height:1;' + sizeCss
                + 'border-radius:4px;display:inline-flex;align-items:center;justify-content:center;'
                + 'align-self:center;flex-shrink:0;box-sizing:border-box;overflow:hidden;cursor:pointer;'
                + 'border:1px ' + ((extra && extra.dashed) ? 'dashed' : 'solid') + ' ' + (gray ? '#8b949e' : '#1f6feb') + ';'
                + 'background:' + (gray ? 'transparent' : '#1f6feb') + ';color:' + (gray ? ((extra && extra.color) || '#57606a') : '#fff') + ';'
                + ((extra && extra.opacity) ? 'opacity:' + extra.opacity + ';' : '');
        }

        function computeChipLeft() {
            let maxRight = 0;
            const tabEls = document.querySelectorAll(
                '#itil-object-container .nav-link, .itil-form .nav-link, [role="tab"], .nav-tabs .nav-link, .nav-pills .nav-link'
            );
            for (const el of tabEls) {
                const r = el.getBoundingClientRect();
                if (r.width > 60 && r.height > 20 && r.left >= 0 && r.right < window.innerWidth / 2) {
                    if (r.right > maxRight) maxRight = r.right;
                }
            }
            if (maxRight > 0) {
                return Math.min(window.innerWidth - 60, Math.round(maxRight) + 12);
            }
            return 260;
        }

        function getChipUserKey() {
            if (manifest.user_id) return String(manifest.user_id);
            if (manifest.user_login) return String(manifest.user_login);
            const uEl = document.querySelector('a[href*="preference.php"], .user-menu .user-name, [data-glpi-user]');
            const txt = uEl ? String(uEl.getAttribute('title') || uEl.textContent || '').trim() : '';
            return txt ? txt.slice(0, 64) : 'default';
        }

        function getChipPosStorageKey() {
            return 'assist_chip_pos:' + getChipUserKey();
        }

        function clampChipPos(left, top) {
            const maxL = Math.max(8, window.innerWidth - 46);
            const maxT = Math.max(8, window.innerHeight - 46);
            return {
                left: Math.min(maxL, Math.max(8, Math.round(left))),
                top: Math.min(maxT, Math.max(8, Math.round(top))),
            };
        }

        function loadChipPos() {
            try {
                const raw = localStorage.getItem(getChipPosStorageKey());
                if (raw) {
                    const p = JSON.parse(raw);
                    if (p && typeof p.left === 'number' && typeof p.top === 'number') {
                        return clampChipPos(p.left, p.top);
                    }
                }
            } catch (e) { /* ок */ }
            return null;
        }

        function saveChipPos(left, top) {
            try {
                localStorage.setItem(getChipPosStorageKey(), JSON.stringify(clampChipPos(left, top)));
            } catch (e) { /* ок */ }
        }

        function makeChipDraggable(el, onClick) {
            let dragging = false;
            let moved = false;
            let justDragged = false;
            let startX = 0, startY = 0, origLeft = 0, origTop = 0;

            el.addEventListener('mousedown', (e) => {
                if (e.button !== 0) return;
                const r = el.getBoundingClientRect();
                dragging = true;
                moved = false;
                startX = e.clientX;
                startY = e.clientY;
                origLeft = r.left;
                origTop = r.top;
                el.style.cursor = 'grabbing';
                document.addEventListener('mousemove', onMove);
                document.addEventListener('mouseup', onUp);
                e.preventDefault();
            });

            function onMove(e) {
                if (!dragging) return;
                const dx = e.clientX - startX;
                const dy = e.clientY - startY;
                if (!moved && Math.abs(dx) + Math.abs(dy) < 5) return;
                moved = true;
                const pos = clampChipPos(origLeft + dx, origTop + dy);
                el.style.left = pos.left + 'px';
                el.style.top = pos.top + 'px';
                el.style.bottom = 'auto';
                el.style.right = 'auto';
                updatePanelPosition();
            }

            function onUp() {
                if (!dragging) return;
                dragging = false;
                document.removeEventListener('mousemove', onMove);
                document.removeEventListener('mouseup', onUp);
                el.style.cursor = 'grab';
                if (moved) {
                    justDragged = true;
                    const r = el.getBoundingClientRect();
                    saveChipPos(r.left, r.top);
                    setTimeout(() => { justDragged = false; }, 50);
                }
            }

            el.onclick = () => {
                if (justDragged) return;
                onClick();
            };
        }

        function styleCornerChip(el, gray, extra) {
            const saved = loadChipPos();
            const posCss = saved
                ? ('left:' + saved.left + 'px;top:' + saved.top + 'px;bottom:auto;right:auto;')
                : ('left:' + computeChipLeft() + 'px;bottom:16px;right:auto;top:auto;');
            el.style.cssText = 'position:fixed;' + posCss + 'z-index:1050;'
                + 'width:38px;height:38px;border-radius:10px;text-align:center;cursor:grab;'
                + 'user-select:none;padding:0;font-size:' + ((extra && extra.fontSize) || '18px') + ';line-height:1;'
                + 'border:1px ' + ((extra && extra.dashed) ? 'dashed' : 'solid') + ' ' + (gray ? '#8b949e' : '#1f6feb') + ';'
                + 'background:' + (gray ? (extra && extra.bg ? extra.bg : '#8b949e') : '#1f6feb') + ';'
                + 'color:' + (gray && extra && extra.color ? extra.color : '#fff') + ';'
                + 'opacity:' + ((extra && extra.opacity) || '.92') + ';transition:opacity .15s;'
                + 'box-shadow:0 2px 10px rgba(0,0,0,.22);display:flex;align-items:center;justify-content:center;';
        }

        function renderChip(kind, title) {
            hideChip();
            if (!document.body) return;
            chip = document.createElement('div');
            chip.id = 'glpi-assist-chip';
            // B4: тихий чип хранит подсказку в tooltip, в углу — компактная иконка «🤖»
            const leaf = (kind === 'ready' && lastState && lastState.category) ? leafName(lastState.category) : '';
            chip.title = title || (leaf ? ('Подсказка: ' + lastState.category) : 'GLPI Ассистент — показать подсказку категории');
            chip.textContent = '🤖';
            const gray = kind === 'gray';
            styleCornerChip(chip, gray);
            makeChipDraggable(chip, () => {
                if (panel) { hidePanel(); return; }
                if (kind === 'gray') {
                    if (!suggestInflight) {
                        const selNow = findSelect('itilcategories_id');
                        const hasCatNow = !!(selNow && selNow.value && selNow.value !== '0');
                        main(getTicketId(), hasCatNow);
                    }
                    return;
                }
                // SPA-переход на другую заявку без перезагрузки страницы: чип мог
                // остаться от предыдущей заявки — её подсказка больше не актуальна.
                if (lastState && lastTicketId === getTicketId()) { renderFromState(lastTicketId, lastState); }
                else { hideAll(); }
            });
            document.body.appendChild(chip);
        }

        function renderUndoChip(ticketId, prevValue, prevText) {
            hideUndo();
            // Кнопка «Вернуть как было» отключена по запросу пользователя.
            // undoCategory / событие 'undo' сохранены в коде для совместимости.
        }

        function renderPanel(state) {
            hidePanel();
            if (!document.body) return;
            // Чип остаётся видимым вместе с панелью (запрос пользователя): панель
            // сверки — временное окно, а постоянный чип в тулбаре не прячем.
            // Всегда перерисовываем чип под актуальный state (например, заменяем серый
            // чип ожидания «ИИ анализирует…» на активный синий с рабочим onclick).
            renderChip(state.status === 'ok' ? 'ready' : 'gray');
            panel = document.createElement('div');
            panel.id = 'glpi-assist-panel';
            panel.style.cssText = 'position:fixed;z-index:1050;width:360px;max-height:calc(100vh - 90px);'
                + 'display:flex;flex-direction:column;'
                + 'background:#fff;border:1px solid #d0d7de;border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.18);'
                + 'font:13px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;color:#1f2328;overflow:hidden;';
            document.body.appendChild(panel);
            updatePanelPosition();
            window.addEventListener('resize', updatePanelPosition);
            window.addEventListener('scroll', updatePanelPosition, { passive: true });
            const pct = state.confidence != null ? Math.round(state.confidence * 100) + '%' : '';
            const unsure = state.confidence != null && state.confidence < confThreshold;
            let html = '';
            html += '<div style="background:#1f6feb;color:#fff;padding:7px 10px 7px 12px;font-weight:600;font-size:13px;'
                + 'display:flex;align-items:center;justify-content:space-between;gap:8px;flex-shrink:0;">'
                + '<span>🤖 GLPI Ассистент</span>'
                + '<button id="assist-collapse" title="Закрыть" aria-label="Закрыть" style="cursor:pointer;background:none;border:0;color:#fff;'
                + 'font-size:15px;line-height:1;padding:2px 4px;opacity:.85;flex-shrink:0;">✕</button>'
                + '</div>'
                + '<div id="assist-tabs" style="display:flex;border-bottom:1px solid #d0d7de;background:#f6f8fa;flex-shrink:0;">'
                + '<button type="button" class="assist-tab" data-tab="ticket" style="flex:1;cursor:pointer;border:0;border-bottom:2px solid #1f6feb;background:#fff;color:#1f2328;padding:6px 4px;font-size:12px;font-weight:600;">📌 Заявка</button>'
                + '<button type="button" class="assist-tab" data-tab="solve" style="flex:1;cursor:pointer;border:0;border-bottom:2px solid transparent;background:transparent;color:#57606a;padding:6px 4px;font-size:12px;font-weight:500;">💡 Решение</button>'
                + '<button type="button" class="assist-tab" data-tab="kb" style="flex:1;cursor:pointer;border:0;border-bottom:2px solid transparent;background:transparent;color:#57606a;padding:6px 4px;font-size:12px;font-weight:500;">🔎 БЗ</button>'
                + '</div>'
                + '<div style="padding:10px 12px;overflow-y:auto;flex:1;">'
                + '<div id="assist-tab-ticket">';
            if (state.status === 'thinking') {
                html += '<div style="color:#57606a;">⏳ ИИ читает заявку…</div>';
            } else if (state.status === 'msg') {
                html += '<div style="color:#57606a;">' + escapeHtml(state.message || '') + '</div>';
            } else if (state.status === 'error' || state.status === 'empty') {
                html += '<div style="color:#57606a;">ИИ не смог предложить категорию для этой заявки.</div>';
            } else if (state.mode === 'recheck') {
                html += '<div style="margin-bottom:4px;color:#57606a;">Категория заявки: <b>'
                    + escapeHtml(state.current || '—') + '</b></div>';
                if (state.agrees) {
                    html += '<div style="margin-bottom:8px;">ИИ согласен: <b>' + escapeHtml(state.category || '')
                        + '</b> <span style="color:#1a7f37;white-space:nowrap;">' + pct + '</span></div>';
                } else {
                    html += '<div style="margin-bottom:4px;">ИИ считает иначе: <b>' + escapeHtml(state.category || '')
                        + '</b> <span style="color:' + (unsure ? '#9a6700' : '#1a7f37') + ';white-space:nowrap;">'
                        + pct + (unsure ? ' · низкая уверенность' : '') + '</span></div>';
                }
                html += renderTypeBlock(state);
                if (state.alternatives && state.alternatives.length) {
                    const altIds = Array.isArray(state.alternative_ids) ? state.alternative_ids : [];
                    let altHtml = '';
                    state.alternatives.forEach((a, i) => {
                        const cid = (altIds[i] != null && altIds[i] !== null) ? String(altIds[i]) : '';
                        altHtml += '<button data-cat="' + escapeHtml(a) + '"' + (cid ? ' data-cid="' + escapeHtml(cid) + '"' : '')
                            + ' style="text-align:left;cursor:pointer;border:1px solid #d0d7de;background:#f6f8fa;'
                            + 'border-radius:6px;padding:4px 8px;font-size:12px;color:#1f2328;">'
                            + escapeHtml(a) + '</button>';
                    });
                    html += '<div style="color:#57606a;font-size:12px;margin-bottom:6px;">другие варианты:</div>'
                        + '<div style="display:flex;flex-direction:column;gap:4px;margin-bottom:8px;">' + altHtml + '</div>';
                }
                if (!state.agrees) {
                    html += '<div style="display:flex;gap:6px;align-items:center;margin-bottom:4px;">'
                        + '<button id="assist-apply" style="cursor:pointer;background:#1f6feb;border:0;color:#fff;border-radius:6px;padding:6px 12px;font-weight:600;">Заменить</button></div>';
                } else if (state.type_differs && state.type_confident) {
                    html += '<div style="display:flex;gap:6px;align-items:center;margin-bottom:4px;">'
                        + '<button id="assist-apply-type-only" style="cursor:pointer;background:#1f6feb;border:0;color:#fff;border-radius:6px;padding:6px 12px;font-weight:600;">Заменить тип</button></div>';
                }
            } else if (choiceOptions(state).length >= 2) { // suggest, режим выбора (этап 4)
                html += '<div style="margin-bottom:6px;font-weight:600;">ИИ не уверен. Что это?</div>';
                html += renderTypeBlock(state);
                let chHtml = '';
                choiceOptions(state).forEach((c, i) => {
                    const parts = String(c.category).split('>').map((x) => x.trim());
                    const leaf = parts.pop() || '';
                    chHtml += '<button data-choice="' + i + '" style="text-align:left;cursor:pointer;border:1px solid #1f6feb;'
                        + 'background:#fff;border-radius:6px;padding:6px 8px;color:#1f2328;">'
                        + '<div style="font-weight:600;font-size:13px;">' + escapeHtml(leaf) + '</div>'
                        + (parts.length ? '<div style="font-size:11px;color:#57606a;">' + escapeHtml(parts.join(' > ')) + '</div>' : '')
                        + '</button>';
                });
                html += '<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">' + chHtml + '</div>'
                    + '<a id="assist-choice-other" href="#" style="font-size:12px;color:#57606a;">другое</a>';
            } else { // suggest — заявка без категории
                html += '<div style="margin-bottom:6px;"><b>' + escapeHtml(state.category || '') + '</b> '
                    + '<span style="color:' + (unsure ? '#9a6700' : '#1a7f37') + ';white-space:nowrap;">' + pct
                    + (unsure ? ' · низкая уверенность' : '') + '</span></div>';
                html += renderTypeBlock(state);
                if (state.alternatives && state.alternatives.length) {
                    const altIds = Array.isArray(state.alternative_ids) ? state.alternative_ids : [];
                    let altHtml = '';
                    state.alternatives.forEach((a, i) => {
                        const cid = (altIds[i] != null && altIds[i] !== null) ? String(altIds[i]) : '';
                        altHtml += '<button data-cat="' + escapeHtml(a) + '"' + (cid ? ' data-cid="' + escapeHtml(cid) + '"' : '')
                            + ' style="text-align:left;cursor:pointer;border:1px solid #d0d7de;background:#f6f8fa;'
                            + 'border-radius:6px;padding:4px 8px;font-size:12px;color:#1f2328;">'
                            + escapeHtml(a) + '</button>';
                    });
                    html += '<div style="color:#57606a;font-size:12px;margin-bottom:6px;">другие варианты:</div>'
                        + '<div style="display:flex;flex-direction:column;gap:4px;margin-bottom:8px;">' + altHtml + '</div>';
                }
                html += '<div style="display:flex;gap:6px;align-items:center;">'
                    + '<button id="assist-apply" style="cursor:pointer;background:#1f6feb;border:0;color:#fff;border-radius:6px;padding:6px 12px;font-weight:600;">Подставить</button></div>';
            }
            if (state.reason) {
                html += '<details style="margin-top:8px;"><summary style="cursor:pointer;color:#57606a;font-size:12px;">почему</summary>'
                    + '<div style="color:#57606a;font-size:12px;margin-top:4px;">' + reasonHtml(state.reason) + '</div></details>';
            }
            html += '<div id="assist-triage-box"></div>';
            html += '<div id="assist-completeness-box" style="margin-top:8px;"></div>'
                + '<div style="display:flex;gap:6px;align-items:center;margin-top:10px;">'
                + '<button id="assist-solve-btn" type="button" '
                + 'style="flex:1;cursor:pointer;border:0;background:#1f6feb;color:#fff;'
                + 'border-radius:6px;padding:7px 12px;font-size:12.5px;font-weight:600;">💡 Подобрать решение →</button>'
                + '<button id="assist-cat-dislike" type="button" title="Подсказка категории не подошла" '
                + 'style="cursor:pointer;border:1px solid #d0d7de;background:#fff;color:#57606a;'
                + 'border-radius:6px;padding:6px 9px;font-size:12px;">👎</button></div>'
                + '<div id="assist-cat-dislike-box" style="margin-top:4px;"></div>'
                + '</div>'
                + '<div id="assist-tab-solve" style="display:none;">'
                + '<div id="assist-solve-box"><div style="color:#57606a;font-size:12px;">⏳ Подбираю решение…</div></div>'
                + '</div>'
                + '<div id="assist-tab-kb" style="display:none;">'
                + '<input id="assist-kb-search" type="search" placeholder="🔎 Поиск по БЗ и П-01…П-14…" '
                + 'style="width:100%;box-sizing:border-box;padding:6px 9px;border:1px solid #d0d7de;border-radius:6px;font-size:12px;" />'
                + '<div id="assist-kb-results" style="margin-top:6px;"></div>'
                + '<div id="assist-kb-preview" style="display:none;margin-top:6px;padding:8px;background:#f6f8fa;border:1px solid #d0d7de;border-radius:6px;font-size:11.5px;max-height:260px;overflow:auto;"></div>'
                + '</div>'
                + '</div>';
            panel.innerHTML = html;
            try { fillTriageBox(); } catch (e) { console.warn('[glpi-assist] triage:', e); } // сбой триажа не ломает панель

            const applyBtn = panel.querySelector('#assist-apply');
            if (applyBtn) applyBtn.onclick = () => {
                const cb = panel.querySelector('#assist-apply-type');
                const typeToApply = (cb && cb.checked && state.ticket_type) ? state.ticket_type : '';
                applyCategory(tid(), state.category, state.mode, state.category_id, typeToApply);
            };
            panel.querySelectorAll('button[data-choice]').forEach((btn) => {
                btn.onclick = () => {
                    const idx = parseInt(btn.dataset.choice, 10);
                    const opts = choiceOptions(state);
                    if (!(idx >= 0 && idx < opts.length)) return;
                    const cb = panel.querySelector('#assist-apply-type');
                    const typeToApply = (cb && cb.checked && state.ticket_type) ? state.ticket_type : '';
                    sendEvent(tid(), 'choice', choicePayload(state, idx));
                    applyCategory(tid(), opts[idx].category, state.mode, opts[idx].category_id, typeToApply);
                };
            });
            const otherBtn = panel.querySelector('#assist-choice-other');
            if (otherBtn) otherBtn.onclick = (e) => {
                e.preventDefault();
                sendEvent(tid(), 'choice', choicePayload(state, -1));
                hidePanel();
                renderChip('ready');
            };
            const applyTypeOnlyBtn = panel.querySelector('#assist-apply-type-only');
            if (applyTypeOnlyBtn) applyTypeOnlyBtn.onclick = () => {
                applyTicketType(state.ticket_type);
                sendEvent(tid(), 'applied', { category: state.category, ticket_type: state.ticket_type, mode: 'recheck_type' });
                hidePanel();
            };
            const collapseBtn = panel.querySelector('#assist-collapse');
            if (collapseBtn) collapseBtn.onclick = () => {
                hidePanel();
                renderChip('ready');
            };
            panel.querySelectorAll('button[data-cat]').forEach((btn) => {
                btn.onclick = () => applyCategory(tid(), btn.dataset.cat, state.mode, btn.dataset.cid || undefined);
            });
            mountDislikeWidget(
                panel.querySelector('#assist-cat-dislike'),
                panel.querySelector('#assist-cat-dislike-box'),
                ['Неверная категория', 'Неверный тип', 'Непонятно почему'],
                (tag) => {
                    sendEvent(tid(), 'cat_dislike', {
                        category: state.category, mode: state.mode, reason_tag: tag || undefined,
                    });
                    panel.querySelectorAll('button[data-cat]').forEach((b) => {
                        b.style.borderColor = '#1f6feb';
                    });
                }
            );
            const solveBtn = panel.querySelector('#assist-solve-btn');
            const solveBox = panel.querySelector('#assist-solve-box');
            let solveLoadedTid = null;
            let solveLoading = false;
            const loadSolution = async () => {
                if (!solveBox || solveLoading) return;
                const currentTid = tid();
                if (!currentTid || solveLoadedTid === currentTid) return;
                solveLoading = true;
                if (solveBtn) {
                    solveBtn.disabled = true;
                    solveBtn.textContent = '⏳ Ищу решение…';
                }
                solveBox.innerHTML = '<div style="color:#57606a;font-size:12px;">⏳ Анализирую заявку и ищу решение…</div>';
                let res = null;
                let timedOut = false;
                try {
                    res = await apiFetch('POST', '/categories/solve', { ticket_id: currentTid }, 60000);
                } catch (e) {
                    timedOut = true;
                }
                if ((!res || !res.found) && timedOut) {
                    res = await pollSolveCached(currentTid, 20, 1500);
                }
                solveLoading = false;
                if (res && res.found) {
                    solveLoadedTid = currentTid;
                    renderSolveResult(solveBox, res);
                    if (solveBtn) {
                        solveBtn.disabled = false;
                        solveBtn.textContent = '💡 Открыть решение →';
                    }
                } else {
                    solveBox.innerHTML = '<div style="color:#cf222e;font-size:12px;margin-bottom:6px;">Не удалось загрузить решение.</div>'
                        + '<button id="assist-solve-retry" type="button" style="cursor:pointer;border:1px solid #d0d7de;background:#f6f8fa;color:#1f2328;border-radius:6px;padding:4px 10px;font-size:12px;">↻ Повторить</button>';
                    const retryBtn = solveBox.querySelector('#assist-solve-retry');
                    if (retryBtn) retryBtn.onclick = () => loadSolution();
                    if (solveBtn) {
                        solveBtn.disabled = false;
                        solveBtn.textContent = '💡 Подобрать решение →';
                    }
                }
            };
            const switchTab = (name) => {
                ['ticket', 'solve', 'kb'].forEach((t) => {
                    const pane = panel.querySelector('#assist-tab-' + t);
                    const btn = panel.querySelector('.assist-tab[data-tab="' + t + '"]');
                    const active = t === name;
                    if (pane) pane.style.display = active ? 'block' : 'none';
                    if (btn) {
                        btn.style.background = active ? '#fff' : 'transparent';
                        btn.style.color = active ? '#1f2328' : '#57606a';
                        btn.style.fontWeight = active ? '600' : '500';
                        btn.style.borderBottomColor = active ? '#1f6feb' : 'transparent';
                    }
                });
                if (name === 'solve') loadSolution();
                if (name === 'kb') {
                    const kbi = panel.querySelector('#assist-kb-search');
                    if (kbi) setTimeout(() => kbi.focus(), 50);
                }
            };
            panel.querySelectorAll('.assist-tab').forEach((btn) => {
                btn.onclick = () => switchTab(btn.dataset.tab);
            });
            if (solveBtn) {
                solveBtn.onclick = () => switchTab('solve');
            }
            const compBox = panel.querySelector('#assist-completeness-box');
            if (compBox && tid()) {
                const compTid = tid();
                apiFetch('GET', '/categories/completeness/' + compTid, undefined, 15000)
                    .then((c) => {
                        if (tid() !== compTid || !c || !c.found || c.complete || !Array.isArray(c.missing) || !c.missing.length) return;
                        compBox.innerHTML = '<div style="padding:5px 7px;background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;font-size:11.5px;color:#4d2d00;">'
                            + '<div><strong>⚠️ Не хватает для старта:</strong> ' + c.missing.map((m) => escapeHtml(m)).join(', ') + '</div>'
                            + (c.draft_request
                                ? '<button id="assist-req-missing" type="button" style="margin-top:4px;cursor:pointer;background:#fff;border:1px solid #d4a72c;color:#4d2d00;border-radius:5px;padding:3px 8px;font-size:11px;font-weight:600;">📩 Запросить недостающее</button>'
                                : '')
                            + '</div>';
                        const reqBtn = compBox.querySelector('#assist-req-missing');
                        if (reqBtn && c.draft_request) {
                            reqBtn.onclick = () => {
                                sendEvent(tid(), 'completeness_request_used', { missing: c.missing });
                                if (insertReplyDraft(c.draft_request)) reqBtn.textContent = '✓ Вставлено';
                                else if (navigator.clipboard && navigator.clipboard.writeText) {
                                    navigator.clipboard.writeText(c.draft_request);
                                    reqBtn.textContent = '✓ Скопировано';
                                }
                            };
                        }
                    })
                    .catch(() => {});
            }
            const kbInput = panel.querySelector('#assist-kb-search');
            const kbResults = panel.querySelector('#assist-kb-results');
            const kbPreview = panel.querySelector('#assist-kb-preview');
            if (kbInput && kbResults && kbPreview) {
                let kbTimer = null;
                const runKbSearch = async () => {
                    const q = kbInput.value.trim();
                    if (q.length < 2) {
                        kbResults.innerHTML = '';
                        kbPreview.style.display = 'none';
                        return;
                    }
                    try {
                        const data = await apiFetch('GET', '/categories/kb-search?q=' + encodeURIComponent(q), undefined, 5000);
                        const items = (data && Array.isArray(data.items)) ? data.items : [];
                        if (!items.length) {
                            kbResults.innerHTML = '<div style="color:#57606a;font-size:11px;">Ничего не найдено</div>';
                            return;
                        }
                        kbResults.innerHTML = items.map((it, idx) => {
                            const icon = it.type === 'proc' ? '📖' : (it.type === 'glpi_kb' ? '🌐' : '📚');
                            return '<button type="button" data-kb-idx="' + idx + '" style="display:block;width:100%;text-align:left;'
                                + 'cursor:pointer;background:#fff;border:1px solid #d0d7de;border-radius:5px;padding:4px 7px;margin-bottom:3px;font-size:11.5px;">'
                                + icon + ' <strong>' + escapeHtml(it.title || it.id) + '</strong>'
                                + (it.section ? ' <span style="color:#57606a;">(' + escapeHtml(it.section) + ')</span>' : '')
                                + '</button>';
                        }).join('');
                        kbResults.querySelectorAll('button[data-kb-idx]').forEach((btn) => {
                            btn.onclick = () => {
                                const it = items[Number(btn.dataset.kbIdx)];
                                if (!it) return;
                                kbPreview.style.display = 'block';
                                kbPreview.innerHTML = '<div style="font-weight:600;margin-bottom:4px;">' + escapeHtml(it.title || it.id) + '</div>'
                                    + '<div style="white-space:pre-wrap;color:#1f2328;">' + escapeHtml(it.content || it.snippet || '') + '</div>'
                                    + (it.url ? '<div style="margin-top:4px;"><a href="' + escapeHtml(it.url) + '" target="_blank" rel="noopener" style="color:#0969da;">Открыть в БЗ GLPI ↗</a></div>' : '')
                                    + (it.reply_template ? '<button id="assist-kb-tpl-btn" type="button" style="margin-top:5px;cursor:pointer;background:#1f6feb;border:0;color:#fff;border-radius:5px;padding:3px 8px;font-size:11px;font-weight:600;">📋 Вставить шаблон</button>' : '');
                                const tplBtn = kbPreview.querySelector('#assist-kb-tpl-btn');
                                if (tplBtn && it.reply_template) {
                                    tplBtn.onclick = () => {
                                        if (insertReplyDraft(it.reply_template)) tplBtn.textContent = '✓ Вставлено';
                                        else if (navigator.clipboard && navigator.clipboard.writeText) {
                                            navigator.clipboard.writeText(it.reply_template);
                                            tplBtn.textContent = '✓ Скопировано';
                                        }
                                    };
                                }
                            };
                        });
                    } catch (e) {
                        kbResults.innerHTML = '<div style="color:#cf222e;font-size:11px;">Ошибка поиска</div>';
                    }
                };
                kbInput.oninput = () => {
                    clearTimeout(kbTimer);
                    kbTimer = setTimeout(runKbSearch, 300);
                };
                kbInput.onkeydown = (ev) => {
                    if (ev.key === 'Enter') { ev.preventDefault(); clearTimeout(kbTimer); runKbSearch(); }
                };
            }
        }

        async function pollSolveCached(ticketId, maxAttempts, delayMs) {
            for (let i = 0; i < maxAttempts; i++) {
                await new Promise((r) => setTimeout(r, delayMs));
                if (tid() !== ticketId) return null;
                try {
                    const c = await apiFetch('GET', '/categories/solve-cached/' + ticketId, undefined, 5000);
                    if (c && c.found) return c;
                } catch (e) { /* продолжаем ждать расчёт решения */ }
            }
            return null;
        }

        function insertReplyDraft(text) {
            if (!text) return false;
            try {
                if (window.tinymce && Array.isArray(window.tinymce.editors) && window.tinymce.editors.length) {
                    const ed = window.tinymce.activeEditor || window.tinymce.editors[0];
                    if (ed && typeof ed.setContent === 'function') {
                        ed.setContent('<p>' + escapeHtml(text).replace(/\n/g, '<br>') + '</p>');
                        if (typeof ed.fire === 'function') ed.fire('change');
                        if (typeof ed.focus === 'function') ed.focus();
                        return true;
                    }
                }
            } catch (e) { /* fallback на textarea */ }
            const ta = document.querySelector('textarea[name="content"]');
            if (ta) {
                ta.value = text;
                ta.dispatchEvent(new Event('input', { bubbles: true }));
                ta.dispatchEvent(new Event('change', { bubbles: true }));
                ta.focus();
                return true;
            }
            return false;
        }

        function mountDislikeWidget(btn, box, tags, onSend) {
            if (!btn || !box) return;
            btn.onclick = () => {
                btn.disabled = true;
                btn.textContent = '👎 Отмечено';
                btn.style.color = '#cf222e';
                onSend('');
                box.innerHTML = '<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px;">'
                    + tags.map((t) => '<button type="button" data-dtag="' + escapeHtml(t) + '" '
                        + 'style="cursor:pointer;border:1px solid #d0d7de;background:#f6f8fa;color:#57606a;'
                        + 'border-radius:12px;padding:2px 8px;font-size:11px;">' + escapeHtml(t) + '</button>').join('')
                    + '</div>';
                box.querySelectorAll('button[data-dtag]').forEach((tb) => {
                    tb.onclick = () => {
                        const tag = tb.dataset.dtag || '';
                        onSend(tag);
                        box.innerHTML = '<div style="color:#57606a;font-size:11px;">Спасибо, учтём: ' + escapeHtml(tag) + '</div>';
                    };
                });
            };
        }

        function renderSolveResult(box, res) {
            if (!res || !res.found) {
                box.innerHTML = '<div style="color:#57606a;font-size:12px;">Рекомендация не найдена.</div>';
                return;
            }
            const badge = res.source === 'kb'
                ? '<span style="color:#1a7f37;font-weight:600;">📚 Из Базы знаний</span>'
                : (res.source === 'local_kb'
                    ? '<span style="color:#0a6e5c;font-weight:600;">📚 Черновик БЗ ИТ (kb_pilot)</span>'
                    : (res.source === 'setretail_rag'
                        ? '<span style="color:#8250df;font-weight:600;">📖 Документация SetRetail10</span>'
                        : (res.source === 'solved_rag'
                            ? '<span style="color:#0969da;font-weight:600;">🗂 Из успешных закрытых заявок</span>'
                            : (res.source === 'history'
                                ? '<span style="color:#0969da;font-weight:600;">🗂 Из похожих заявок</span>'
                                : '<span style="color:#9a6700;font-weight:600;">❓ Требуется уточнение</span>'))));
            let h = '<div style="font-size:12px;">';
            if (res.uncertain_hint && res.confidence_level && res.confidence_level !== 'high') {
                h += '<div style="margin-bottom:6px;padding:5px 7px;background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;color:#4d2d00;font-size:11.5px;">'
                    + '⚠️ ' + escapeHtml(res.uncertain_hint) + '</div>';
            }
            if (res.entities && typeof res.entities === 'object') {
                const entLabels = [
                    ['store', 'Магазин'], ['kassa', 'Касса'], ['terminal', 'POS'],
                    ['ip', 'IP'], ['barcode', 'ШК'], ['anydesk', 'AnyDesk'], ['error_code', 'Ошибка'],
                ];
                const entParts = entLabels
                    .filter(([k]) => res.entities[k])
                    .map(([k, lbl]) => lbl + ': ' + res.entities[k]);
                if (entParts.length) {
                    h += '<div style="margin-bottom:6px;display:flex;flex-wrap:wrap;gap:4px;">'
                        + entParts.map((p) => '<span style="background:#eaeef2;color:#1f2328;border-radius:10px;padding:1px 7px;font-size:11px;font-weight:500;">🔎 '
                            + escapeHtml(p) + '</span>').join('')
                        + '</div>';
                    h += '<span style="display:none;">Реквизиты:</span>';
                }
            }
            if (Array.isArray(res.missing_info) && res.missing_info.length) {
                h += '<div style="margin-bottom:6px;padding:5px 7px;background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;color:#4d2d00;font-size:11.5px;">'
                    + '<strong>❓ Не хватает в заявке:</strong> '
                    + res.missing_info.map((m) => escapeHtml(m)).join(', ')
                    + '</div>';
            }
            const procMap = {};
            if (Array.isArray(res.procedures)) {
                res.procedures.forEach((p) => { if (p && p.code) procMap[p.code] = p; });
            }
            const formatStepHtml = (stepText) => {
                let s = escapeHtml(stepText);
                return s.replace(/П-(\d{2})\b/g, (m, num) => {
                    const code = 'П-' + num;
                    if (!procMap[code]) return m;
                    return '<button type="button" data-proc="' + escapeHtml(code) + '" '
                        + 'style="cursor:pointer;border:1px solid #0969da;background:#ddf4ff;color:#0969da;'
                        + 'border-radius:4px;padding:0 5px;font-size:11px;font-weight:600;">📖 ' + escapeHtml(code) + '</button>';
                });
            };
            const stepStorageKey = 'assist_steps_' + String(res.ticket_id || tid() || '');
            let checkedSteps = {};
            try {
                checkedSteps = JSON.parse(sessionStorage.getItem(stepStorageKey) || '{}') || {};
            } catch (e) { checkedSteps = {}; }
            const saveCheckedSteps = () => {
                try { sessionStorage.setItem(stepStorageKey, JSON.stringify(checkedSteps)); } catch (e) {}
            };
            if (Array.isArray(res.steps) && res.steps.length) {
                h += '<div style="margin:2px 0 8px 0;">'
                    + '<div style="font-weight:600;color:#1f2328;margin-bottom:4px;font-size:12px;">🛠 Что проверить:</div>'
                    + res.steps.map((s, idx) => {
                        const isDone = Boolean(checkedSteps[idx]);
                        return '<label style="display:flex;align-items:flex-start;gap:6px;margin-bottom:4px;cursor:pointer;">'
                            + '<input type="checkbox" class="assist-step-cb" data-step-idx="' + idx + '"'
                            + (isDone ? ' checked' : '') + ' style="margin-top:2px;cursor:pointer;" />'
                            + '<span class="assist-step-text" style="' + (isDone ? 'color:#57606a;text-decoration:line-through;' : '') + '">'
                            + (idx + 1) + '. ' + formatStepHtml(s) + '</span></label>';
                    }).join('')
                    + '<button id="assist-copy-steps-report" type="button" style="display:none;margin-top:4px;cursor:pointer;background:#f6f8fa;border:1px solid #d0d7de;color:#1f2328;border-radius:5px;padding:3px 8px;font-size:11px;font-weight:600;">📋 Скопировать отчёт</button>'
                    + '</div>'
                    + '<div id="assist-proc-box" style="display:none;margin:4px 0 8px 0;padding:6px 8px;background:#f0f6fc;border:1px solid #0969da;border-radius:6px;font-size:11.5px;"></div>';
            }
            if (res.draft_reply) {
                h += '<div style="background:#f0f6fc;border:1px solid #54aeff;border-radius:8px;padding:8px 10px;margin-bottom:8px;">'
                    + '<div style="color:#0969da;font-size:11.5px;font-weight:600;margin-bottom:4px;">💬 Ответ клиенту:</div>'
                    + '<div style="white-space:pre-wrap;color:#1f2328;">' + escapeHtml(res.draft_reply) + '</div>'
                    + '<button id="assist-insert-draft" type="button" style="margin-top:7px;cursor:pointer;background:#1f6feb;border:0;color:#fff;border-radius:6px;padding:5px 11px;font-size:11.5px;font-weight:600;">📋 Вставить в ответ</button>'
                    + '</div>';
            }
            if (res.escalation && (res.escalation.group || res.escalation.attach)) {
                h += '<div style="margin-bottom:8px;padding:6px 8px;background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;color:#4d2d00;">'
                    + '<div><strong>🔀 Если не помогло — эскалация:</strong> '
                    + escapeHtml(res.escalation.group || '2-я линия')
                    + (res.escalation.unverified ? ' <span style="color:#cf222e;font-weight:600;">(проверьте группу)</span>' : '')
                    + (res.escalation.attach ? ' <span style="color:#57606a;">(приложить: ' + escapeHtml(res.escalation.attach) + ')</span>' : '')
                    + '</div>'
                    + (res.escalation.note
                        ? '<button id="assist-copy-escalation" type="button" style="margin-top:5px;cursor:pointer;background:#fff;border:1px solid #d4a72c;color:#4d2d00;border-radius:5px;padding:3px 8px;font-size:11px;font-weight:600;">🔀 Скопировать заметку</button>'
                        : '')
                    + '</div>';
            }
            h += '<div style="border-top:1px solid #eaeef2;padding-top:6px;font-size:11px;color:#57606a;">'
                + '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">'
                + badge
                + '<button id="assist-solve-dislike" type="button" title="Решение не подошло" '
                + 'style="cursor:pointer;border:1px solid #d0d7de;background:#fff;color:#57606a;'
                + 'border-radius:6px;padding:2px 6px;font-size:11px;">👎</button></div>'
                + '<div id="assist-solve-dislike-box" style="margin-bottom:4px;"></div>';
            if (Array.isArray(res.kb_articles) && res.kb_articles.length) {
                h += '<div style="margin-bottom:3px;">Статьи БЗ: '
                    + res.kb_articles.map((a) => '<a href="/front/knowbaseitem.form.php?id=' + encodeURIComponent(a.id)
                        + '" target="_blank" rel="noopener" style="color:#0969da;">' + escapeHtml(a.title || ('#' + a.id)) + '</a>').join(', ')
                    + '</div>';
            }
            if (Array.isArray(res.local_kb_articles) && res.local_kb_articles.length) {
                h += '<div style="margin-bottom:3px;">Черновики kb_pilot: '
                    + res.local_kb_articles.map((a) => '<span style="color:#0a6e5c;font-weight:500;">'
                        + escapeHtml(a.title || a.id) + (a.section ? ' (' + escapeHtml(a.section) + ')' : '') + '</span>').join(', ')
                    + '</div>';
            }
            if (Array.isArray(res.rag_docs) && res.rag_docs.length) {
                h += '<div style="margin-bottom:3px;">Документация SetRetail10: '
                    + res.rag_docs.map((d) => d.url
                        ? ('<a href="' + escapeHtml(d.url) + '" target="_blank" rel="noopener" style="color:#8250df;">' + escapeHtml(d.title) + '</a>')
                        : escapeHtml(d.title)).join(', ')
                    + '</div>';
            }
            if (Array.isArray(res.similar_tickets) && res.similar_tickets.length) {
                h += '<div style="margin-bottom:2px;">Похожие заявки: '
                    + res.similar_tickets.map((t) => '<a href="/front/ticket.form.php?id=' + encodeURIComponent(t.id)
                        + '" target="_blank" rel="noopener" style="color:#0969da;">#' + escapeHtml(String(t.id)) + '</a>').join(', ')
                    + '</div>';
            }
            h += '</div></div>';
            box.innerHTML = h;
            const kbId = (Array.isArray(res.kb_articles) && res.kb_articles[0]) ? res.kb_articles[0].id : undefined;
            mountDislikeWidget(
                box.querySelector('#assist-solve-dislike'),
                box.querySelector('#assist-solve-dislike-box'),
                ['Не та статья БЗ', 'Устаревшие шаги', 'Неудачный черновик'],
                (tag) => {
                    sendEvent(tid(), 'solve_dislike', {
                        source: res.source, kb_id: kbId, reason_tag: tag || undefined,
                    });
                }
            );
            const procBox = box.querySelector('#assist-proc-box');
            if (procBox) {
                box.querySelectorAll('button[data-proc]').forEach((btn) => {
                    btn.onclick = () => {
                        const code = btn.dataset.proc;
                        const p = procMap[code];
                        if (!p) return;
                        if (procBox.style.display !== 'none' && procBox.dataset.openCode === code) {
                            procBox.style.display = 'none';
                            procBox.dataset.openCode = '';
                            return;
                        }
                        procBox.dataset.openCode = code;
                        procBox.style.display = 'block';
                        procBox.innerHTML = '<div style="font-weight:600;color:#0969da;margin-bottom:4px;">📖 '
                            + escapeHtml(p.code + '. ' + (p.title || '')) + '</div>'
                            + '<div style="white-space:pre-wrap;color:#1f2328;">' + escapeHtml(p.text || '') + '</div>';
                    };
                });
            }
            const getCheckedStepList = () => {
                if (!Array.isArray(res.steps)) return [];
                return res.steps.filter((_, idx) => Boolean(checkedSteps[idx]));
            };
            const reportBtn = box.querySelector('#assist-copy-steps-report');
            const syncReportBtn = () => {
                if (!reportBtn) return;
                const cnt = getCheckedStepList().length;
                reportBtn.style.display = cnt > 0 ? 'inline-block' : 'none';
                reportBtn.textContent = '📋 Скопировать отчёт (' + cnt + ')';
            };
            syncReportBtn();
            box.querySelectorAll('.assist-step-cb').forEach((cb) => {
                cb.onchange = () => {
                    const idx = Number(cb.dataset.stepIdx);
                    if (cb.checked) checkedSteps[idx] = true;
                    else delete checkedSteps[idx];
                    saveCheckedSteps();
                    const lbl = cb.closest('label');
                    const span = lbl ? lbl.querySelector('.assist-step-text') : null;
                    if (span) {
                        span.style.color = cb.checked ? '#57606a' : '';
                        span.style.textDecoration = cb.checked ? 'line-through' : '';
                    }
                    syncReportBtn();
                };
            });
            if (reportBtn) {
                reportBtn.onclick = () => {
                    const done = getCheckedStepList();
                    if (!done.length) return;
                    const txt = 'Выполнено по заявке #' + (res.ticket_id || tid()) + ':\n'
                        + done.map((s) => '✓ ' + s).join('\n');
                    sendEvent(tid(), 'solve_steps_report_copied', { count: done.length, source: res.source });
                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        navigator.clipboard.writeText(txt);
                        reportBtn.textContent = '✓ Отчёт скопирован';
                    }
                };
            }
            const copyEscBtn = box.querySelector('#assist-copy-escalation');
            if (copyEscBtn && res.escalation && res.escalation.note) {
                copyEscBtn.onclick = () => {
                    let noteToCopy = res.escalation.note;
                    const done = getCheckedStepList();
                    if (done.length) {
                        const marker = 'Что проверено / шаги 1-й линии:\n';
                        const idxM = noteToCopy.indexOf(marker);
                        if (idxM !== -1) {
                            const before = noteToCopy.slice(0, idxM + marker.length);
                            const rest = noteToCopy.slice(idxM + marker.length);
                            const attIdx = rest.indexOf('\nПриложено:');
                            const after = attIdx !== -1 ? rest.slice(attIdx) : '';
                            noteToCopy = before + done.map((s) => '- [✓] ' + s).join('\n') + after;
                        }
                    }
                    sendEvent(tid(), 'solve_escalation_copied', {
                        source: res.source, group: res.escalation.group || '',
                    });
                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        navigator.clipboard.writeText(noteToCopy);
                        copyEscBtn.textContent = '✓ Скопировано';
                    }
                };
            }
            const insBtn = box.querySelector('#assist-insert-draft');
            if (insBtn) {
                insBtn.onclick = () => {
                    sendEvent(tid(), 'solve_draft_used', { source: res.source, kb_id: kbId });
                    if (insertReplyDraft(res.draft_reply)) {
                        insBtn.textContent = '✓ Вставлено';
                    } else if (navigator.clipboard && navigator.clipboard.writeText) {
                        navigator.clipboard.writeText(res.draft_reply);
                        insBtn.textContent = '✓ Скопировано';
                    }
                };
            }
        }

        // Очередь без категории (C1) в оверлее: HTML отдаёт ядро, мост грузит его
        // сам со своим токеном — обновление файлов плагина не требуется.
        function openQueueOverlay() {
            const btn = panel && panel.querySelector('#assist-queue');
            if (btn && btn.disabled) return; // запрос уже в полёте — не штормим повторами
            if (btn) btn.disabled = true;
            const status = panel.querySelector('#assist-queue-status');
            if (status) status.textContent = 'загрузка…';
            fetch(apiUrl('/categories/queue_page'), {
                headers: { 'X-Assist-Token': token },
                signal: timeoutSignal(15000),
            }).then((r) => {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.text();
            }).then((html) => {
                if (btn) btn.disabled = false;
                if (status) status.textContent = '';
                // <base> — чтобы относительные ссылки заявок вели на домен GLPI
                const based = html.replace('<head>', '<head><base href="' + location.origin + '/">');
                const overlay = document.createElement('div');
                overlay.id = 'assist-queue-overlay';
                overlay.style.cssText = 'position:fixed;inset:0;background:rgba(31,35,40,.45);z-index:1500;'
                    + 'display:flex;align-items:center;justify-content:center;';
                const box = document.createElement('div');
                box.style.cssText = 'position:relative;background:#fff;border-radius:10px;box-shadow:0 10px 40px rgba(0,0,0,.3);'
                    + 'width:760px;max-width:94vw;height:82vh;overflow:hidden;display:flex;flex-direction:column;';
                const bar = document.createElement('div');
                bar.style.cssText = 'display:flex;justify-content:flex-end;padding:6px 10px;border-bottom:1px solid #d8dee4;';
                const close = document.createElement('button');
                close.textContent = '✕ закрыть';
                close.style.cssText = 'cursor:pointer;background:none;border:0;color:#57606a;font-size:13px;';
                close.onclick = () => overlay.remove();
                bar.appendChild(close);
                const frame = document.createElement('iframe');
                frame.setAttribute('sandbox', 'allow-top-navigation allow-popups allow-same-origin');
                frame.style.cssText = 'border:0;flex:1;width:100%;';
                box.appendChild(bar);
                box.appendChild(frame);
                overlay.appendChild(box);
                overlay.addEventListener('click', (e) => { if (e.target === overlay) overlay.remove(); });
                document.addEventListener('keydown', function esc(ev) {
                    if (ev.key === 'Escape') { overlay.remove(); document.removeEventListener('keydown', esc); }
                });
                document.body.appendChild(overlay);
                frame.srcdoc = based;
            }).catch((e) => {
                if (btn) btn.disabled = false;
                if (status) status.textContent = 'не удалось загрузить (' + e.message + ')';
            });
        }

        const TICKET_TYPE_LABELS = { '1': 'Инцидент', '2': 'Запрос' };
        const TYPE_CONF_THRESHOLD = 0.85;

        function renderTypeBlock(state) {
            if (!state.ticket_type || !state.ticket_type_name) return '';
            const tPct = state.type_confidence ? (' ' + Math.round(state.type_confidence * 100) + '%') : '';
            if (state.type_agrees) {
                return '<div style="margin-bottom:8px;font-size:12px;color:#57606a;">Тип: <b>'
                    + escapeHtml(state.ticket_type_name) + '</b> ✓</div>';
            }
            if (state.type_differs) {
                const checked = state.type_confidence >= 0.75 ? ' checked' : '';
                const prefix = state.current_type_name
                    ? ('стоит ' + escapeHtml(state.current_type_name) + ' → ') : '';
                return '<label style="display:flex;align-items:center;gap:6px;margin-bottom:8px;font-size:12.5px;cursor:pointer;">'
                    + '<input type="checkbox" id="assist-apply-type"' + checked + ' style="margin:0;cursor:pointer;">'
                    + '<span>Тип: ' + prefix + '<b>' + escapeHtml(state.ticket_type_name) + '</b>'
                    + '<span style="color:#1a7f37;">' + tPct + '</span></span></label>';
            }
            return '';
        }

        function buildPanelState(s, hasCat) {
            const sel = findSelect('itilcategories_id');
            const currentText = (sel && sel.selectedOptions && sel.selectedOptions[0])
                ? norm(sel.selectedOptions[0].textContent) : '';
            const typeSel = findSelect('type');
            const currentType = typeSel ? String(typeSel.value || '') : '';
            const predType = (s.ticket_type === '1' || s.ticket_type === '2') ? s.ticket_type : '';
            const typeConf = Number(s.type_confidence || 0);
            const typeDiffers = !!(predType && currentType && currentType !== predType);
            const typeAgrees = !!(predType && currentType === predType);
            return {
                status: 'ok',
                mode: hasCat ? 'recheck' : 'suggest',
                category: s.category,
                confidence: s.confidence,
                alternatives: (s.alternatives || [])
                    .filter((a) => a !== s.category)
                    .slice(0, Math.max(0, topN - 1)),
                alternative_ids: (s.alternative_ids || [])
                    .filter((cid, i) => (s.alternatives || [])[i] !== s.category)
                    .slice(0, Math.max(0, topN - 1)),
                choices: (!hasCat && s.choice_mode && Array.isArray(s.choices)) ? s.choices : [],
                choice_mode: !!(!hasCat && s.choice_mode && Array.isArray(s.choices) && s.choices.length >= 2),
                reason: s.reason,
                current: currentText,
                agrees: hasCat ? categoriesAgree(s.category, currentText) : false,
                category_id: s.category_id,
                ticket_type: predType,
                ticket_type_name: s.ticket_type_name || TICKET_TYPE_LABELS[predType] || '',
                type_confidence: typeConf,
                current_type: currentType,
                current_type_name: TICKET_TYPE_LABELS[currentType] || '',
                type_differs: typeDiffers,
                type_agrees: typeAgrees,
                type_confident: typeConf >= TYPE_CONF_THRESHOLD,
            };
        }

        // перерисовка по последнему известному результату (клик по чипу)
        function renderFromState(ticketId, s) {
            const sel = findSelect('itilcategories_id');
            const hasCat = !!(sel && sel.value && sel.value !== '0');
            const state = buildPanelState(s, hasCat);
            suggestedShown = s.category || '';
            renderPanel(state);
        }

        // ---------- подстановка категории ----------
        // на странице бывает несколько select[name="itilcategories_id"] — перебираем ВСЕ;
        // приоритет матчинга: по GLPI-id (от ядра) → точное совпадение текста → лист → «…>лист»
        function findOption(selects, fullPath, categoryId) {
            if (categoryId !== undefined && categoryId !== null && String(categoryId) !== '') {
                const cid = String(categoryId);
                for (const s of selects) {
                    const byId = Array.prototype.find.call(s.options, (o) => String(o.value) === cid);
                    if (byId) return { sel: s, opt: byId };
                }
            }
            const target = norm(fullPath);
            if (!target) return null;
            const targetLeaf = norm(target.split('>').pop() || '');
            const targetSq = squeeze(target);
            const leafSq = squeeze(targetLeaf);
            const passes = [
                (osq) => osq === targetSq,
                (osq) => !!leafSq && osq === leafSq,
                (osq) => !!leafSq && osq.endsWith('>' + leafSq),
            ];
            for (const match of passes) {
                for (const s of selects) {
                    const found = Array.prototype.find.call(s.options, (o) => match(squeeze(o.textContent)));
                    if (found) return { sel: s, opt: found };
                }
            }
            return null;
        }

        // GLPI 11 лениво рендерит дропдауны (select2): на заявке с категорией в селекте
        // одна опция, ajax-догрузка закрыта IDOR-токеном. Если ядро дало GLPI-id —
        // внедряем недостающую опцию сами; GLPI отправит её значение при сохранении.
        function injectOption(selects, categoryId, text) {
            const cid = String(categoryId);
            for (const s of selects) {
                const exists = Array.prototype.find.call(s.options, (o) => String(o.value) === cid);
                if (!exists) {
                    const o = document.createElement('option');
                    o.value = cid;
                    o.textContent = text;
                    s.appendChild(o);
                }
            }
        }

        function setSelectValue(sel, opt) {
            suppressNextChange = true; // это НАША подстановка/отмена, а не ручное изменение — без feedback
            sel.value = opt.value;
            sel.dispatchEvent(new Event('change', { bubbles: true }));
            sel.dispatchEvent(new Event('input', { bubbles: true }));
            // select2: без jQuery-триггера GLPI не увидит новое значение
            if (window.jQuery && window.jQuery.fn && window.jQuery.fn.select2 && window.jQuery(sel).hasClass('select2-hidden-accessible')) {
                window.jQuery(sel).val(opt.value).trigger('change');
            }
            // страховка: если native change не дошёл до слушателя, снять флаг на следующем тике
            setTimeout(() => { suppressNextChange = false; }, 0);
        }

        function applyTicketType(typeVal) {
            if (typeVal !== '1' && typeVal !== '2') return false;
            const selects = Array.prototype.slice.call(document.querySelectorAll('select[name="type"]'));
            let changed = false;
            for (const s of selects) {
                if (String(s.value) === typeVal) continue;
                const opt = Array.prototype.find.call(s.options, (o) => String(o.value) === typeVal);
                if (opt) {
                    setSelectValue(s, opt);
                    changed = true;
                }
            }
            return changed;
        }

        function applyCategory(ticketId, fullPath, mode, categoryId, ticketTypeToApply) {
            // Guard от SPA-перехода между заявками без перезагрузки: ticketId тут —
            // свежий id из URL (tid()), а fullPath/categoryId — из подсказки, которую
            // панель посчитала для ЗАЯВКИ, на которой стояла в момент расчёта. Если
            // они разошлись, значит пока панель висела, открыли другую заявку —
            // применять категорию старой заявки к новой форме нельзя.
            if (ticketId !== lastTicketId) {
                hideAll();
                return;
            }
            const typeChanged = ticketTypeToApply ? applyTicketType(ticketTypeToApply) : false;
            const applyCatSelect = () => {
                const selects = Array.prototype.slice.call(document.querySelectorAll('select[name="itilcategories_id"]'));
                let hit = findOption(selects, fullPath, categoryId);
                if (!hit && categoryId !== undefined && categoryId !== null && String(categoryId) !== '') {
                    injectOption(selects, categoryId, norm(fullPath));
                    hit = findOption(selects, fullPath, categoryId);
                }
                if (!hit) return null;
                setSelectValue(hit.sel, hit.opt);
                return hit;
            };

            const hit = applyCatSelect();
            if (!hit) {
                // реальные пункты списка — серверу для точной подгонки матчинга
                try {
                    const selects = Array.prototype.slice.call(document.querySelectorAll('select[name="itilcategories_id"]'));
                    const first = selects[0];
                    const opts = (first ? Array.prototype.slice.call(first.options) : [])
                        .filter((o) => norm(o.textContent))
                        .slice(0, 25)
                        .map((o) => norm(o.textContent).slice(0, 60));
                    sendEvent(ticketId, 'apply_fail', { wanted: norm(fullPath), options: opts });
                } catch (e) { /* не критично */ }
                // инлайн-сообщение вместо alert — не пугаем специалиста
                renderPanel({
                    status: 'msg',
                    message: 'Не нашёл пункт «' + norm((fullPath || '').split('>').pop() || '') + '» в списке категорий. '
                        + 'Выберите категорию вручную — отчёт отправлен администратору.',
                });
                return;
            }

            if (typeChanged) {
                // GLPI может перезагрузить селект категорий по AJAX при смене типа —
                // страхуем выбор категории повторной проверкой через 450 мс.
                setTimeout(() => {
                    if (tid() !== ticketId) return;
                    const cur = findSelect('itilcategories_id');
                    if (!cur || !cur.value || cur.value === '0') applyCatSelect();
                }, 450);
            }

            sendEvent(ticketId, 'applied', {
                category: norm(fullPath),
                ticket_type: ticketTypeToApply || undefined,
                mode: mode || 'suggest',
            });
            hidePanel();
            hideUndo();
        }

        function undoCategory(ticketId, prevValue, prevText) {
            const selects = Array.prototype.slice.call(document.querySelectorAll('select[name="itilcategories_id"]'));
            let sel = null, opt = null;
            for (const s of selects) {
                const found = Array.prototype.find.call(s.options, (o) => String(o.value) === String(prevValue));
                if (found) { sel = s; opt = found; break; }
            }
            if (!sel || !opt) { hideUndo(); return; }
            setSelectValue(sel, opt);
            sendEvent(ticketId, 'undo', { category: prevText });
            hideUndo();
        }

        function categoriesAgree(suggestedFull, currentText) {
            if (!suggestedFull || !currentText) return false;
            const curSq = squeeze(currentText);
            const curLeaf = norm(currentText.split('>').pop() || '');
            if (squeeze(suggestedFull) === curSq) return true;
            return !!curLeaf && squeeze(suggestedFull.split('>').pop() || '') === squeeze(curLeaf);
        }

        // ---------- пассивная обратная связь ----------
        // location берём из селекта формы; title/description сознательно НЕ парсим из DOM —
        // сервер дочитает заявку из GLPI по ticket_id.
        function readLocation() {
            const locSel = findSelect('locations_id');
            return (locSel && locSel.selectedOptions && locSel.selectedOptions[0])
                ? norm(locSel.selectedOptions[0].textContent) : '';
        }

        // пассивная правда: что специалист выбрал сам (после того как видел подсказку).
        // Слушатель — делегированный на document (capture), переживёт ре-рендер селекта GLPI.
        let feedbackWatching = false;
        function watchFeedback(ticketId) {
            if (feedbackWatching) return;
            feedbackWatching = true;
            document.addEventListener('change', (e) => {
                const sel = e.target;
                if (!sel || sel.name !== 'itilcategories_id') return;
                if (suppressNextChange) { suppressNextChange = false; return; }
                if (!suggestedShown) return; // подсказка не показывалась — коррекции нет
                const currentTid = tid() || ticketId;
                if (!currentTid) return;
                const key = 'assist_fb_' + currentTid;
                try { if (sessionStorage.getItem(key)) return; } catch (err) { /* приватный режим */ }
                const opt = sel.selectedOptions && sel.selectedOptions[0];
                const chosen = opt ? norm(opt.textContent) : '';
                if (!chosen || squeeze(chosen) === squeeze(suggestedShown)) return; // оставил подсказку — не коррекция
                try { sessionStorage.setItem(key, '1'); } catch (err) { /* приватный режим */ }
                const typeSel = findSelect('type');
                const curType = (typeSel && (typeSel.value === '1' || typeSel.value === '2')) ? String(typeSel.value) : '';
                apiFetch('POST', '/feedback', {
                    ticket_id: currentTid,
                    chosen: chosen,
                    suggested: suggestedShown, // что показывали
                    ticket_type: curType,
                    title: '',
                    location: readLocation(),
                    description: '',
                }, 10000).catch(() => {});
            }, true);
        }

        // ---------- главный поток ----------
        async function suggest(ticketId) {
            if (suggestInflight) return null; // расчёт уже идёт — НЕ штормим повторами
            suggestInflight = true;
            try {
                // сервер сам читает заявку из GLPI; расчёт может занять до 60 c — таймаут 60 c
                return await apiFetch('POST', '/categories/suggest', { ticket_id: ticketId }, 60000);
            } finally {
                suggestInflight = false;
            }
        }

        async function pollCached(ticketId, maxAttempts, intervalMs) {
            for (let i = 0; i < maxAttempts; i++) {
                await new Promise((r) => setTimeout(r, intervalMs));
                if (tid() !== ticketId) return null;
                try {
                    const c = await apiFetch('GET', '/categories/cached/' + ticketId, undefined, 5000);
                    if (c && c.found && c.category) return c;
                } catch (e) { /* продолжаем ждать фоновый расчёт */ }
            }
            return null;
        }

        async function main(ticketId, hasCat) {
            // 1) готовое из кэша поллера (быстро) — повторное открытие заявки не запускает расчёт
            let s = null;
            try {
                const c = await apiFetch('GET', '/categories/cached/' + ticketId, undefined, 10000);
                if (c && c.found && c.category) { s = c; }
            } catch (e) { /* кэша нет / недоступен — пробуем suggest */ }
            // 2) расчёт на сервере; если PHP-прокси оборвал по 5с таймауту, ядро продолжает
            // считать в фоне — дожидаемся результата лёгкими запросами /cached
            if (!s) {
                renderChip('gray', 'ИИ анализирует заявку…');
                let suggestTimedOut = false;
                try {
                    const r = await suggest(ticketId);
                    if (r) s = r;
                } catch (e) {
                    suggestTimedOut = true;
                    s = null;
                }
                if (!s && suggestTimedOut) {
                    s = await pollCached(ticketId, 15, 1500);
                }
            }

            if (s && s.found && s.category) {
                noteApiSuccess();
                lastState = s;
                lastTicketId = ticketId;
                const state = buildPanelState(s, hasCat);
                suggestedShown = s.category || '';
                // shown — один раз на заявку за сессию браузера (иначе ~4 события на заявку искажают проценты)
                const shownKey = 'glpi-assist-shown-' + ticketId;
                let shownAlready = false;
                try { shownAlready = !!sessionStorage.getItem(shownKey); } catch (err) { /* приватный режим */ }
                if (!shownAlready) {
                    try { sessionStorage.setItem(shownKey, '1'); } catch (err) { /* приватный режим */ }
                    sendEvent(ticketId, 'shown', {
                        category: s.category, confidence: s.confidence,
                        ticket_type: state.ticket_type || undefined, mode: state.mode,
                        choice_mode: state.choice_mode || undefined,
                    });
                }

                // Никогда не разворачиваем панель автоматически — только синий чип, окно по клику
                renderChip('ready');
                return;
            }

            // подсказки нет
            if (!hasCat) {
                if (s && (s.found === false || (s.found === true && !s.category))) {
                    // честный «нет предложения» от ИИ (found:false) ИЛИ LLM не нашла
                    // подходящей категории (found:true, category:'') — показываем reason
                    renderPanel({
                        status: 'msg',
                        message: 'ИИ не предложил категорию' + (s.reason ? ': ' + s.reason : '.'),
                    });
                } else if (s) {
                    renderPanel({ status: 'msg', message: 'Расчёт уже выполняется — подсказка появится через минуту.' });
                } else {
                    // обе попытки упали — считаем ошибки; после 3 подряд уходим в тихий режим
                    if (noteApiFailure()) return;
                    renderChip('gray', 'Ассистент временно недоступен');
                }
            } else {
                // у заявки есть категория, подсказки нет — молчим (пустой чип только путает)
                if (s) { hideAll(); return; }
                if (noteApiFailure()) return;
                renderChip('gray', 'Ассистент временно недоступен');
            }
        }

        // ---------- триаж критичности (v2.6.0) ----------
        // Строка «● P2 · критичность» внутри окна ассистента (над «Как решить»), подробности — по клику.
        // Только показ, в GLPI ничего не пишет. Фича «triage» есть в манифесте только при TRIAGE_UI=1.
        const TRIAGE_COLORS = { P1: '#cf222e', P2: '#e16f24', P3: '#57606a', P4: '#6e7781' };
        // Язык 1-й линии: не «P1–P4», а что делать прямо сейчас.
        const TRIAGE_LABELS = {
            P1: '🔥 P1 · Критично',
            P2: '⚡ P2 · Срочно',
            P3: '🕐 Обычная',
            P4: '🌿 Не горит',
        };
        const TRIAGE_SHORT = { P1: '🔥 Горит', P2: '⚡ Срочно', P3: '🕐 Обычная', P4: '🌿 Не горит' };
        const TRIAGE_ROUTES = {
            L1_IMMEDIATE: 'Решай сам, удалённо, прямо сейчас',
            L1_QUEUE: 'Решай сам, в порядке очереди',
            ESCALATE_L2: '➡️ Эскалация на 2-ю линию',
            DISPATCH_FIELD: '🚗 Нужен выезд инженера',
        };
        const TRIAGE_HANDOFF = { ESCALATE_L2: true, DISPATCH_FIELD: true }; // маршрут-действие — видно без клика
        let triageData = null;
        let triageTid = null;
        async function loadTriage(ticketId) {
            let t = null;
            try { t = await apiFetch('GET', '/triage/' + ticketId, undefined, 8000); } catch (e) { return; }
            if (!t || !t.found || !t.ui || !t.priority) return;
            triageData = t;
            triageTid = ticketId;
            try { fillTriageBox(); } catch (e) { console.warn('[glpi-assist] triage:', e); }
        }
        function fillTriageBox() {
            const box = panel && panel.querySelector('#assist-triage-box');
            if (!box || !triageData || triageTid !== tid()) return;
            const t = triageData;
            const quiet = t.quiet !== false;
            const color = t.waiting_client ? '#57606a' : (TRIAGE_COLORS[t.priority] || '#57606a');
            const hot = !t.waiting_client && (t.priority === 'P1' || t.priority === 'P2');
            const route = (t.route === 'ESCALATE_L2' && t.escalation_group)
                ? ('➡️ Эскалация: ' + t.escalation_group)
                : (TRIAGE_ROUTES[t.route] || '');
            const badgeText = t.waiting_client
                ? '⏳ Ждём ответа клиента'
                : (TRIAGE_LABELS[t.priority] || t.priority);
            let h = '<details style="margin-top:8px;">'
                + '<summary style="cursor:pointer;list-style:none;display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px;padding:3px 9px;'
                + 'border-radius:12px;background:#f6f8fa;border:1px solid #d0d7de;font-size:11.5px;color:' + color + ';'
                + (hot ? 'font-weight:600;' : 'font-weight:500;') + '">'
                + '<span>' + escapeHtml(badgeText) + '</span>'
                + (route && TRIAGE_HANDOFF[t.route] ? '<span style="color:#57606a;font-weight:400;">· ' + escapeHtml(route) + '</span>' : '')
                + '</summary><div style="font-size:12px;margin-top:6px;padding:6px 8px;background:#f6f8fa;border:1px solid #eaeef2;border-radius:6px;">';
            if (route && !TRIAGE_HANDOFF[t.route]) h += '<div style="margin-bottom:2px;"><b>' + escapeHtml(route) + '</b></div>';
            if (t.short_summary) h += '<div style="margin-bottom:2px;">' + escapeHtml(t.short_summary) + '</div>';
            if (t.reasoning) h += '<div style="color:#57606a;margin-bottom:4px;">Почему: ' + escapeHtml(t.reasoning) + '</div>';
            if (t.needs_clarification) h += '<div style="color:#9a6700;margin-bottom:4px;">❓ Мало данных — уточни у заявителя.</div>';
            if (quiet) h += '<div style="color:#8250df;margin-bottom:4px;">🧪 Это тест: ИИ учится оценивать срочность.</div>';
            h += '<div style="color:#57606a;margin-bottom:3px;">ИИ ошибся? На самом деле заявка:</div>'
                + '<div style="display:flex;gap:4px;flex-wrap:wrap;">'
                + ['P1', 'P2', 'P3', 'P4'].map((p) => '<button type="button" data-triage-p="' + p + '" style="cursor:pointer;flex:1;'
                    + 'white-space:nowrap;border:1px solid #d0d7de;background:#f6f8fa;border-radius:6px;padding:2px 4px;font-size:11px;">'
                    + TRIAGE_SHORT[p] + '</button>').join('')
                + '</div><div data-triage-msg style="color:#1a7f37;margin-top:3px;"></div></div></details>';
            box.innerHTML = h;
            const ticketId = triageTid;
            box.querySelectorAll('button[data-triage-p]').forEach((b) => {
                b.onclick = () => {
                    const msg = box.querySelector('[data-triage-msg]');
                    apiFetch('POST', '/triage/feedback', { ticket_id: ticketId, priority: b.getAttribute('data-triage-p') }, 10000)
                        .then(() => { msg.textContent = 'Спасибо, учтём.'; })
                        .catch(() => { msg.textContent = 'Не удалось отправить.'; });
                };
            });
            const det = box.querySelector('details');
            if (det) det.addEventListener('toggle', () => {
                if (det.open) sendEvent(ticketId, 'triage_opened', { priority: t.priority, route: t.route });
            });
            const key = 'glpi-assist-triage-shown-' + ticketId;
            let already = false;
            try { already = !!sessionStorage.getItem(key); sessionStorage.setItem(key, '1'); } catch (e) { /* приватный режим */ }
            if (!already) sendEvent(ticketId, 'triage_shown', { priority: t.priority, route: t.route });
        }
        if (featureOn('triage') && Array.isArray(manifest.features)) {
            const startTriage = () => { const id = getTicketId(); if (id) loadTriage(id); };
            if (document.body) startTriage(); else document.addEventListener('DOMContentLoaded', startTriage, { once: true });
        }

        if (!featureOn('categories')) return; // фича-флаг из манифеста (имя = реестр фич ядра)

        // скрипт может исполниться до <body> — ждём
        function whenBodyReady(fn) {
            if (document.body) { fn(); return; }
            document.addEventListener('DOMContentLoaded', fn, { once: true });
        }

        whenBodyReady(() => {
            const tid0 = getTicketId();
            if (!tid0) return;
            if (isQuiet()) {
                // Тихий режим после серии ошибок API. Раньше мост просто молчал —
                // пользователю казалось, что ассистент «пропал». Теперь показываем
                // серый чип-кнопку: клик снимает паузу и перезагружает страницу.
                renderQuietChip();
                return;
            }

            // Серый чип в тихом режиме: «🤖⏸ пауза». Клик — снять паузу и перезагрузить
        // страницу (API в паузу не дёргаем — это её смысл).
        function renderQuietChip() {
            if (!document.body) return;
            const qChip = document.getElementById('glpi-assist-chip') || document.createElement('button');
            qChip.id = 'glpi-assist-chip';
            qChip.textContent = '🤖⏸';
            styleCornerChip(qChip, true, {fontSize: '14px', dashed: true, bg: '#f6f8fa', color: '#8b949e', opacity: '.85'});
            qChip.title = 'GLPI Ассистент в паузе после ошибок связи (до '
                + new Date(parseInt(localStorage.getItem(QUIET_KEY) || '0', 10)).toLocaleTimeString()
                + '). Клик — снять паузу и проверить снова.';
            qChip.onclick = function () {
                try {
                    localStorage.removeItem(QUIET_KEY);
                    localStorage.removeItem(ERR_KEY);
                } catch (e) { /* ок */ }
                location.reload();
            };
            if (!qChip.parentElement) document.body.appendChild(qChip);
        }

        // форма заявки в GLPI может догружаться — ждём поле категории до 10 c
            (async () => {
                let sel = findSelect('itilcategories_id');
                let waited = 0;
                while (!sel && waited < 10000) {
                    await new Promise((r) => setTimeout(r, 500));
                    waited += 500;
                    sel = findSelect('itilcategories_id');
                }
                if (!sel) {
                    renderPanel({
                        status: 'msg',
                        message: 'GLPI Ассистент не нашёл поле «Категория» на этой странице. Сообщите администратору.',
                    });
                    dumpDom(tid0, 'select itilcategories_id не найден за 10 с');
                    return;
                }
                const hasCat = !!(sel.value && sel.value !== '0');
                watchFeedback(tid0);
                main(tid0, hasCat);
            })();
        });

        // tid на момент клика (на случай SPA-перехода между заявками без перезагрузки)
        function tid() { return getTicketId(); }
    }
})();
