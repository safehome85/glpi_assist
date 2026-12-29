<?php
/**
 * C1: очередь «входящие без категории».
 *
 * Только чтение: список заявок без категории + готовые предсказания ядра.
 * Клик открывает заявку — панель разворачивается сама (категория пустая),
 * категорию ставит человек. GLPI из этой страницы НЕ пишется.
 */
require(__DIR__ . '/../../../inc/includes.php'); // noVFI: путь фиксирован
require_once(__DIR__ . '/../inc/access.php');

Session::checkLoginUser();

if (!skillassist_enabled() || !skillassist_user_allowed()) {
    Html::displayErrorAndDie(__('Доступ запрещен'), true);
}

Html::header('Ассистент: очередь без категории', $_SERVER['PHP_SELF'], 'helpdesk', 'ticket');
?>
<div id="skillassist-queue" style="max-width:980px;margin:0 auto;padding:16px;">
    <h1 style="font-size:20px;margin:8px 0 4px;">Очередь: заявки без категории</h1>
    <div style="color:#57606a;font-size:13px;margin-bottom:14px;">
        Открытые заявки за 7 дней без категории. Предсказание видно сразу —
        клик открывает заявку, панель подскажет детали. Категорию подтверждает специалист.
    </div>
    <div id="skq_status" style="color:#57606a;font-size:13px;">Загружаю…</div>
    <table id="skq_table" style="display:none;width:100%;border-collapse:collapse;font-size:13.5px;">
        <thead>
        <tr style="text-align:left;border-bottom:2px solid #d0d7de;">
            <th style="padding:8px 6px;">№</th>
            <th style="padding:8px 6px;">Тема</th>
            <th style="padding:8px 6px;">Поступила</th>
            <th style="padding:8px 6px;">ИИ предлагает</th>
            <th style="padding:8px 6px;"></th>
        </tr>
        </thead>
        <tbody id="skq_rows"></tbody>
    </table>
</div>
<script>
(function () {
    var status = document.getElementById('skq_status');
    var rows = document.getElementById('skq_rows');
    var table = document.getElementById('skq_status').nextElementSibling;
    function esc(s) { return String(s || '').replace(/[&<>"]/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
    function leaf(cat) { var p = String(cat || '').split('>'); return p[p.length - 1].trim(); }

    fetch('/plugins/skillassist/js/manifest.php', {credentials: 'same-origin', cache: 'no-store'})
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (m) {
            return fetch(m.api_base + encodeURIComponent('categories/queue?limit=100'), {
                credentials: 'same-origin',
                headers: {'X-Assist-Token': m.token || '', 'X-Requested-With': 'XMLHttpRequest'}
            });
        })
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (data) {
            var items = data && data.items || [];
            if (!items.length) {
                status.textContent = '✓ Очередь пуста — все заявки за 7 дней категоризированы.';
                return;
            }
            status.textContent = 'Заявок без категории: ' + items.length;
            var html = '';
            items.forEach(function (it) {
                var pred = it.predicted
                    ? esc(it.predicted) + ' <span style="color:#57606a;">(' + Math.round((it.confidence || 0) * 100) + '%)</span>'
                    : '<span style="color:#9a6700;">считается — зайдите позже</span>';
                html += '<tr style="border-bottom:1px solid #eaeef2;">'
                    + '<td style="padding:8px 6px;">#' + it.id + '</td>'
                    + '<td style="padding:8px 6px;">' + esc(it.title) + '</td>'
                    + '<td style="padding:8px 6px;color:#57606a;">' + esc(it.date) + '</td>'
                    + '<td style="padding:8px 6px;">' + pred + '</td>'
                    + '<td style="padding:8px 6px;"><a href="/front/ticket.form.php?id=' + it.id
                    + '" target="_blank" rel="noopener" style="color:#1f6feb;">открыть →</a></td>'
                    + '</tr>';
            });
            rows.innerHTML = html;
        })
        .catch(function (e) {
            status.textContent = '✕ Очередь недоступна: ядро не отвечает (' + (e && e.message || 'ошибка') + ')';
            status.style.color = '#cf222e';
        });
})();
</script>
<?php
Html::footer();
