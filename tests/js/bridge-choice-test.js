// Этап 4: режим выбора в bridge.js — выбор режима и тело события choice.
'use strict';
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const src = fs.readFileSync(
    path.join(__dirname, '..', '..', 'src', 'assist', 'bridge', 'static', 'bridge.js'), 'utf8');

const a = src.indexOf('function choiceOptions(');
const b = src.indexOf('// end choicePayload');
assert(a > 0 && b > a, 'не найдены choiceOptions/choicePayload');
const { choiceOptions, choicePayload } = new Function(
    src.slice(a, b) + '\nreturn { choiceOptions, choicePayload };')();

const ch = [
    { category: 'Касса > Не работает', category_id: 11 },
    { category: 'Принтеры > Не печатает', category_id: 22 },
    { category: 'Сеть > Нет связи', category_id: 33 },
];
const base = { mode: 'suggest', choice_mode: true, choices: ch, confidence: 0.62 };
let n = 0;
function t(name, fn) { fn(); n++; console.log('ok -', name); }

t('режим выбора: suggest + choice_mode + >=2 вариантов', () => {
    assert.strictEqual(choiceOptions(base).length, 3);
});
t('не choice_mode — обычная панель', () => {
    assert.strictEqual(choiceOptions(Object.assign({}, base, { choice_mode: false })).length, 0);
});
t('recheck (категория уже есть) — выбор не показываем', () => {
    assert.strictEqual(choiceOptions(Object.assign({}, base, { mode: 'recheck' })).length, 0);
});
t('нет choices — пусто, без исключений', () => {
    assert.strictEqual(choiceOptions({ mode: 'suggest', choice_mode: true }).length, 0);
    assert.strictEqual(choiceOptions(null).length, 0);
});
t('событие choice: клик по второму варианту', () => {
    const p = choicePayload(base, 1);
    assert.deepStrictEqual(p.options, ch.map((c) => c.category));
    assert.strictEqual(p.chosen_index, 1);
    assert.strictEqual(p.chosen, 'Принтеры > Не печатает');
    assert.strictEqual(p.confidence, 0.62);
    assert.strictEqual(p.mode, 'suggest');
});
t('событие choice: «другое» → chosen_index -1, chosen пусто', () => {
    const p = choicePayload(base, -1);
    assert.strictEqual(p.chosen_index, -1);
    assert.strictEqual(p.chosen, '');
    assert.strictEqual(p.options.length, 3);
});
t('индекс вне диапазона → как «другое»', () => {
    assert.strictEqual(choicePayload(base, 7).chosen_index, -1);
});
t('исходник: версия 2.6.1, кнопки data-choice, «другое», shown с choice_mode', () => {
    assert(/bridge\.js v2\.6\.1/.test(src));
    assert(src.includes('data-choice'));
    assert(src.includes('ИИ не уверен. Что это?'));
    assert(src.includes("sendEvent(tid(), 'choice'"));
    assert(/choice_mode: state\.choice_mode/.test(src));
});
console.log(n + ' passed');
