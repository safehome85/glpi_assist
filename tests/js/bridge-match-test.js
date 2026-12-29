// Тест матчинга категорий + аудит bridge.js. Функции norm/squeeze извлекаются
// из прод-файла и вычисляются в ОДНОЙ области видимости (squeeze -> norm).
'use strict';
const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(
    path.join(__dirname, '..', '..', 'src', 'assist', 'bridge', 'static', 'bridge.js'),
    'utf8'
);

function grabBody(name) {
    const m = src.match(new RegExp('const ' + name + ' = \\(s\\) => (.+);'));
    if (!m) throw new Error('не найдено: ' + name);
    return m[1]; // тело стрелочной функции без финальной ';'
}
const box = new Function(
    'var norm = (s) => ' + grabBody('norm') + ';\n' +
    'var squeeze = (s) => ' + grabBody('squeeze') + ';\n' +
    'return { norm: norm, squeeze: squeeze };'
);
const { norm, squeeze } = box();

function findOption(options, fullPath) {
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
        for (const o of options) {
            if (match(squeeze(o))) return o;
        }
    }
    return null;
}

const opts = ['\u00a0Прочее', 'Сеть\u00a0>\u00a0Wi-Fi   точка доступа', 'Принтеры', 'IT > Сеть > Принтеры'];
let fails = 0;
function check(label, got, want) {
    const ok = got === want;
    if (!ok) fails++;
    console.log((ok ? 'PASS' : 'FAIL') + ' | ' + label + ' | got: ' + JSON.stringify(got));
}

check('точное совпадение (nbsp/пробелы не мешают)',
    findOption(opts, 'Сеть > Wi-Fi точка доступа'), 'Сеть\u00a0>\u00a0Wi-Fi   точка доступа');
check('совпадение листа: «Принтеры» без пути',
    findOption(opts, 'Сеть > Принтеры'), 'Принтеры');
check('приоритет: лист важнее endsWith (проход 2 раньше прохода 3)',
    findOption(opts, 'Оргтехника > Принтеры'), 'Принтеры');
check('приоритет: точное важнее листового', findOption(['Принтеры', 'Сеть > Принтеры'], 'Сеть > Принтеры'), 'Сеть > Принтеры');
check('регистр не важен', findOption(opts, 'сеть > wi-fi ТОЧКА доступа'), 'Сеть\u00a0>\u00a0Wi-Fi   точка доступа');
check('нет совпадения → null', findOption(opts, 'Кофемашина'), null);

const audits = [
    ['заголовок версии', src.startsWith('// glpi-assist bridge.js v2.7.0 (auto-served, no-cache)')],
    ["токен 'X-Assist-Token'", src.includes("'X-Assist-Token': token")],
    ['currentScript bootstrap', src.includes('document.currentScript && document.currentScript.src')],
    ['манифест рядом со скриптом', src.includes("scriptSrc.replace(/[^/]*$/, '') + 'bridge-manifest.json'")],
    ['GET cached', src.includes("'/categories/cached/' + ticketId")],
    ['POST suggest 60с', src.includes("'/categories/suggest', { ticket_id: ticketId }, 60000")],
    ['inflight-флаг suggest', src.includes('if (suggestInflight) return null')],
    ['POST feedback', src.includes("'POST', '/feedback'")],
    ['события shown/applied/apply_fail/dom_dump/undo', ['shown', 'applied', 'apply_fail', 'dom_dump', 'undo'].every(t => src.includes("'" + t + "'"))],
    ['IIFE + use strict', src.includes('(function () {') && src.includes("'use strict';")],
    ['правила матчинга в прод-коде', src.includes('osq === targetSq') && src.includes('osq === leafSq') && src.includes("osq.endsWith('>' + leafSq)")],
    ['без GM_* API', !/GM_\w+/.test(src)],
    ['без перебора хостов', !src.includes('192.0.2.10') && !src.includes('localhost:8765')],
    ['без ticketText-скрейпинга', !src.includes('ticketText') && !src.includes('_ifr')],
    ['select2 триггер', src.includes("trigger('change')")],
    ['change+input диспатч', src.includes("new Event('change', { bubbles: true })") && src.includes("new Event('input', { bubbles: true })")],
    ['gate ticket.form.php', src.includes('front\\/ticket\\.form\\.php')],
    ['v2.1: тихий режим (localStorage, 15 мин)', src.includes('assist_quiet_until') && src.includes('QUIET_MS')],
    ['v2.1: чип + чип отмены', src.includes('glpi-assist-chip') && src.includes('Вернуть как было')],
    ['панель не разворачивается автоматически, только по клику на чип', src.includes("mode === 'recheck'") && !src.includes('renderPanel(state); // главный сценарий') && src.includes("renderChip('ready')")],
    ['v2.1: никакого window.alert', !src.includes('window.alert')],
    ['v2.2: POST несёт X-Requested-With + X-Glpi-Csrf-Token (CSRF GLPI 11 ajax-путь)', src.includes("headers['X-Requested-With'] = 'XMLHttpRequest'") && src.includes("'X-Glpi-Csrf-Token'")],
    ['v2.3: B2 reasonHtml — маркер [[ticket:N]] → кликабельная ссылка', src.includes('reasonHtml') && src.includes('ticket.form.php?id=') && src.includes('[[ticket:')],
    ['v2.3: B4 leafName на чипе (готово — leaf, серо — «🤖»)', src.includes('function leafName') && src.includes("kind === 'ready'")],
    ['v2.7: version bump', src.includes('bridge.js v2.7.0')],
    ['v2.7: 3-tab layout (Заявка, Решение, БЗ)', src.includes('assist-tabs') && src.includes('assist-tab-ticket') && src.includes('assist-tab-solve') && src.includes('assist-tab-kb')],
    ['v2.7: мотивированный триаж (waiting_client, escalation_group)', src.includes('t.waiting_client') && src.includes('t.escalation_group')],
    ['v2.1: нет попапа «категория уже выбрана»', !src.includes('Категория уже выбрана')],
    ['ранний выход getTicketId() до fetch(manifestUrl)', src.indexOf('if (!getTicketId()) return;') > 0 && src.indexOf('if (!getTicketId()) return;') < src.indexOf('fetch(manifestUrl')],
    ['watchFeedback использует актуальный tid() и защищён от дублей', src.includes('if (feedbackWatching) return;') && src.includes('const currentTid = tid() || ticketId;')],
    ['поддержка типа заявки (select[name="type"], #assist-apply-type, applyTicketType)', src.includes("findSelect('type')") && src.includes('assist-apply-type') && src.includes('applyTicketType')],
    ['догрузка из /cached после 5с таймаута suggest (pollCached)', src.includes('pollCached') && src.includes('suggestTimedOut')],
    ['кнопка «💡 Как решить» и вставка черновика ответа (/categories/solve)', src.includes('assist-solve-btn') && src.includes('/categories/solve') && src.includes('insertReplyDraft')],
    ['чип и панель справа от левой колонки меню', src.includes('computeChipLeft') && src.includes('bottom:16px') && src.includes('panel.style.left')],
    ['перетаскивание чипа и сохранение позиции на специалиста (localStorage)', src.includes('makeChipDraggable') && src.includes('assist_chip_pos:') && src.includes('saveChipPos')],
    ['повторный клик по чипу сворачивает окно (toggle)', src.includes('if (panel) { hidePanel(); return; }')],
    ['негативная обратная связь 👎 (cat_dislike, solve_dislike, solve_draft_used)', src.includes('mountDislikeWidget') && src.includes('cat_dislike') && src.includes('solve_dislike') && src.includes('solve_draft_used')],
    ['поддержка источника setretail_rag и ссылок rag_docs', src.includes('setretail_rag') && src.includes('rag_docs')],
    ['поддержка источника local_kb и списка local_kb_articles', src.includes('local_kb') && src.includes('local_kb_articles')],
    ['отображение блока эскалации (res.escalation)', src.includes('res.escalation') && src.includes('эскалация')],
    ['отображение блока недостающих данных (res.missing_info)', src.includes('res.missing_info') && src.includes('Не хватает в заявке')],
    ['пометка неподтверждённой группы эскалации (unverified)', src.includes('res.escalation.unverified') && src.includes('проверьте группу')],
    ['отображение извлечённых реквизитов (res.entities)', src.includes('res.entities') && src.includes('Реквизиты:')],
    ['кнопка копирования заметки эскалации (#assist-copy-escalation)', src.includes('assist-copy-escalation') && src.includes('solve_escalation_copied')],
    ['раскрывающиеся процедуры П-NN в панели (data-proc, #assist-proc-box)', src.includes('data-proc') && src.includes('assist-proc-box')],
    ['интерактивный чек-лист диагностики (assist-step-cb, assist_steps_, assist-copy-steps-report)', src.includes('assist-step-cb') && src.includes('assist_steps_') && src.includes('assist-copy-steps-report')],
    ['быстрый поиск по БЗ в панели (#assist-kb-search, /categories/kb-search)', src.includes('assist-kb-search') && src.includes('/categories/kb-search')],
    ['индикатор полноты данных (#assist-completeness-box, /categories/completeness/)', src.includes('assist-completeness-box') && src.includes('/categories/completeness/') && src.includes('assist-req-missing')],
];
for (const [label, ok] of audits) {
    if (!ok) fails++;
    console.log((ok ? 'PASS' : 'FAIL') + ' | ' + label);
}
console.log(fails ? 'FAILED: ' + fails : 'ALL CHECKS PASSED');
process.exit(fails ? 1 : 0);
