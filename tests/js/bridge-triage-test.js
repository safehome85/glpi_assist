// v2.6.0: критичность внутри окна ассистента — рендер блока #assist-triage-box (заглушки DOM).
'use strict';
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const src = fs.readFileSync(
    path.join(__dirname, '..', '..', 'src', 'assist', 'bridge', 'static', 'bridge.js'), 'utf8');

const a = src.indexOf('const TRIAGE_COLORS');
const b = src.indexOf("if (featureOn('triage')");
assert(a > 0 && b > a, 'не найден блок триажа');

function setup(apiAnswer, currentTid) {
    const box = { innerHTML: '', querySelectorAll: () => [], querySelector: () => null };
    const env = { panel: { querySelector: (sel) => (sel === '#assist-triage-box' ? box : null) }, events: [] };
    const factory = new Function('env', 'apiFetch', 'escapeHtml', 'tid', 'sendEvent', 'sessionStorage',
        'let panel = env.panel;\n' + src.slice(a, b) + '\nreturn { loadTriage, fillTriageBox };');
    const store = {};
    const api = factory(env, async () => apiAnswer,
        (s) => String(s).replace(/</g, '&lt;'), () => currentTid,
        (id, type) => env.events.push(type),
        { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; } });
    return { api, box, env };
}

const T = { found: true, ui: true, quiet: true, ticket_id: 5, priority: 'P2', route: 'ESCALATE_L2',
    reasoning: 'r<b>', short_summary: 'кассы', needs_clarification: true };
let n = 0;
async function t(name, fn) { await fn(); n++; console.log('ok -', name); }

(async () => {
    await t('P2 + эскалация: простой текст и «передай на 2-ю линию» видны без клика', async () => {
        const { api, box, env } = setup(T, 5);
        await api.loadTriage(5);
        const summary = box.innerHTML.split('</summary>')[0];
        assert(summary.includes('Срочно — возьми в работу') && summary.includes('Сразу передай на 2-ю линию'));
        assert(summary.includes('подсказка ИИ (тест)') && !summary.includes('P2'));
        assert(box.innerHTML.includes('r&lt;b>') && box.innerHTML.includes('❓'));
        assert(box.innerHTML.includes('data-triage-p="P1"') && box.innerHTML.includes('🔥 Горит'));
        assert(env.events.includes('triage_shown'));
    });
    await t('P1: «Бросай всё»', async () => {
        const { api, box } = setup(Object.assign({}, T, { priority: 'P1', route: 'DISPATCH_FIELD' }), 5);
        await api.loadTriage(5);
        const summary = box.innerHTML.split('</summary>')[0];
        assert(summary.includes('Бросай всё') && summary.includes('выезд'));
    });
    await t('P4 в очереди 1-й линии: маршрут только внутри, без пометки теста при quiet=false', async () => {
        const { api, box } = setup(Object.assign({}, T, { priority: 'P4', route: 'L1_QUEUE', quiet: false }), 5);
        await api.loadTriage(5);
        const [summary, body] = box.innerHTML.split('</summary>');
        assert(summary.includes('Не горит') && !summary.includes('Решай сам') && body.includes('Решай сам, в порядке очереди'));
        assert(!box.innerHTML.includes('(тест)') && !box.innerHTML.includes('Это тест'));
    });
    await t('ui=false или нет оценки — блок пустой', async () => {
        for (const ans of [Object.assign({}, T, { ui: false }), { found: false, ui: true }]) {
            const { api, box } = setup(ans, 5);
            await api.loadTriage(5);
            assert.strictEqual(box.innerHTML, '');
        }
    });
    await t('ушли на другую заявку — чужую оценку не показываем', async () => {
        const { api, box } = setup(T, 6);
        await api.loadTriage(5);
        assert.strictEqual(box.innerHTML, '');
    });
    console.log(n + ' passed');
})().catch((e) => { console.error('FAIL', e); process.exit(1); });
