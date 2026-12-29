<?php
/**
 * Настройка Skillassist: адрес ядра ассистента + КТО видит панель
 * (группы специалистов и/или конкретные пользователи).
 * (Настройки → Плагины → Skillassist → «Настроить».)
 *
 * UI: современный скоуп-интерфейс (светлая/тёмная тема GLPI 11 через data-glpi-theme-dark).
 * Сохранение: ajax (X-Requested-With + X-Glpi-Csrf-Token) → JSON + тост; без JS — обычный POST.
 */

if (!defined('GLPI_ROOT')) {
    die('Доступ запрещён');
}

Session::checkRight('config', UPDATE);

require_once dirname(__DIR__) . '/inc/proxy.php';

$context = 'plugin:skillassist';

/** @var DBmysql $DB */
global $DB;

if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    Session::checkCSRF($_POST); // стандартная защита GLPI 11 от CSRF на POST

    $is_ajax = (($_SERVER['HTTP_X_REQUESTED_WITH'] ?? '') === 'XMLHttpRequest');
    $action  = (string)($_POST['action'] ?? 'save_config');

    $json = function (array $payload) {
        header('Content-Type: application/json; charset=UTF-8');
        echo json_encode($payload, JSON_UNESCAPED_UNICODE);
        exit;
    };

    if ($action === 'self_update') {
        $plugin_dir = dirname(__DIR__);
        if (!is_writable($plugin_dir)) {
            $json(['ok' => false, 'error' => 'Папка плагина (' . $plugin_dir . ') недоступна для записи пользователю веб-сервера. Выполните: chown -R www-data:www-data ' . $plugin_dir]);
        }
        [$status, $ctype, $body] = skillassist_fetch('/api/v1/admin/plugin-download', 60);
        if ($status !== 200 || strlen($body) < 100 || !str_starts_with($body, "PK\x03\x04")) {
            $json(['ok' => false, 'error' => 'Не удалось скачать архив плагина с ядра (HTTP ' . $status . ').']);
        }
        if (!class_exists('ZipArchive')) {
            $json(['ok' => false, 'error' => 'Расширение PHP ZipArchive не установлено на сервере GLPI.']);
        }
        $tmp_zip = tempnam(sys_get_temp_dir(), 'skupd_') . '.zip';
        if (file_put_contents($tmp_zip, $body) === false) {
            $json(['ok' => false, 'error' => 'Не удалось сохранить временный файл архива в ' . sys_get_temp_dir()]);
        }
        $zip = new ZipArchive();
        if ($zip->open($tmp_zip) !== true) {
            @unlink($tmp_zip);
            $json(['ok' => false, 'error' => 'Не удалось открыть скачанный zip-архив.']);
        }
        $tmp_extract = sys_get_temp_dir() . '/skupd_extract_' . uniqid();
        @mkdir($tmp_extract, 0755, true);
        $zip->extractTo($tmp_extract);
        $zip->close();
        @unlink($tmp_zip);

        $source_dir = is_dir($tmp_extract . '/skillassist') ? ($tmp_extract . '/skillassist') : $tmp_extract;
        if (!file_exists($source_dir . '/setup.php') || !file_exists($source_dir . '/plugin.xml')) {
            $json(['ok' => false, 'error' => 'В архиве отсутствуют setup.php или plugin.xml.']);
        }

        $xml = (string)file_get_contents($source_dir . '/plugin.xml');
        $new_ver = '1.5.0';
        if (preg_match('#<num>([0-9.]+)</num>#', $xml, $m)) {
            $new_ver = $m[1];
        }

        $copy_recursive = function ($src, $dst) use (&$copy_recursive) {
            $dir = opendir($src);
            @mkdir($dst, 0755, true);
            while (false !== ($file = readdir($dir))) {
                if ($file === '.' || $file === '..') continue;
                if (is_dir($src . '/' . $file)) {
                    $copy_recursive($src . '/' . $file, $dst . '/' . $file);
                } else {
                    copy($src . '/' . $file, $dst . '/' . $file);
                }
            }
            closedir($dir);
        };

        try {
            $copy_recursive($source_dir, $plugin_dir);
        } catch (Throwable $e) {
            $json(['ok' => false, 'error' => 'Ошибка копирования файлов: ' . $e->getMessage()]);
        }

        try {
            $DB->update('glpi_plugins', ['version' => $new_ver], ['directory' => 'skillassist']);
        } catch (Throwable $e) {
            // продолжить
        }

        if (function_exists('opcache_reset')) {
            @opcache_reset();
        }

        $json([
            'ok'      => true,
            'version' => $new_ver,
            'message' => 'Плагин успешно обновлен до версии ' . $new_ver . '! Перезагружаю страницу...',
        ]);
    }

    $url  = trim((string)($_POST['assist_base_url'] ?? ''));
    $mode = (($_POST['access_mode'] ?? 'selected') === 'all') ? 'all' : 'selected';
    $enabled = !empty($_POST['enabled']) ? '1' : '0';

    $groups = array_values(array_unique(array_filter(array_map('intval', (array)($_POST['access_groups'] ?? [])))));
    $users  = array_values(array_unique(array_filter(array_map('intval', (array)($_POST['access_users'] ?? [])))));

    if (preg_match('#^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$#', $url) !== 1) {
        if ($is_ajax) {
            $json(['ok' => false, 'error' => 'Некорректный адрес — ожидается http://host:port']);
        }
        Session::addMessageAfterRedirect('Skillassist: некорректный адрес (ожидается http://host:port).', false, ERROR);
        Html::back('/plugins/skillassist/front/config.php');
    }

    Config::setConfigurationValues($context, [
        'assist_base_url' => rtrim($url, '/'),
        'access_mode'     => $mode,
        'access_groups'   => json_encode($groups),
        'access_users'    => json_encode($users),
        'enabled'         => $enabled,
    ]);

    if ($is_ajax) {
        $json([
            'ok'     => true,
            'enabled' => $enabled === '1',
            'mode'   => $mode,
            'groups' => count($groups),
            'users'  => count($users),
        ]);
    }
    Session::addMessageAfterRedirect('Skillassist: настройки сохранены. Панель видна выбранным после F5.');
    Html::back('/plugins/skillassist/front/config.php');
}

$cfg = Config::getConfigurationValues($context, ['assist_base_url', 'access_mode', 'access_groups', 'access_users', 'enabled']);
$current    = trim((string)($cfg['assist_base_url'] ?? ''));
$mode       = (string)($cfg['access_mode'] ?? 'selected');
$enabled    = ($cfg['enabled'] ?? '1') !== '0';
$sel_groups = json_decode((string)($cfg['access_groups'] ?? '[]'), true) ?: [];
$sel_users  = json_decode((string)($cfg['access_users'] ?? '[]'), true) ?: [];

// активные группы и пользователи для чекбокс-списков
$groups = [];
foreach ($DB->request(['FROM' => 'glpi_groups', 'ORDER' => 'completename']) as $g) {
    $groups[(int)$g['id']] = (string)(($g['completename'] ?? '') !== '' ? $g['completename'] : $g['name']);
}
$users_opt = [];
foreach ($DB->request(['FROM' => 'glpi_users', 'WHERE' => ['is_active' => 1], 'ORDER' => ['realname', 'firstname', 'name']]) as $u) {
    $label = trim((string)($u['realname'] ?? '') . ' ' . (string)($u['firstname'] ?? ''));
    $users_opt[(int)$u['id']] = [
        'name'  => $label !== '' ? $label : (string)$u['name'],
        'login' => (string)$u['name'],
    ];
}

/** «A > B > C» → [приглушённый префикс, яркая вершина] — длинные пути читаются с одного взгляда. */
$sk_split_path = function (string $full): array {
    $parts = array_values(array_filter(array_map('trim', explode('>', $full)), function ($p) {
        return $p !== '';
    }));
    $leaf = array_pop($parts);
    if ($leaf === null) {
        $leaf = $full;
    }
    return [$parts ? implode(' › ', $parts) : '', $leaf];
};

$plugin_dir  = dirname(__DIR__);
$is_writable = is_writable($plugin_dir);

Html::header('Skillassist — мост ИИ-ассистента', $_SERVER['PHP_SELF'], 'config', 'plugins');
?>
<style>
/* ─── Skillassist admin UI (скоуп #skillassist-admin; светлая + тёмная тема GLPI 11) ─── */
#skillassist-admin {
    --sk-max: 860px;
    --sk-card: #ffffff;
    --sk-border: #e3e7ee;
    --sk-text: #1c2434;
    --sk-muted: #68738a;
    --sk-accent: #4c6ef5;
    --sk-accent-strong: #3b5bdb;
    --sk-accent-weak: #edf0fe;
    --sk-ok: #188a4c;
    --sk-err: #d64545;
    --sk-hover: #f4f6fb;
    --sk-selected: #edf0fe;
    --sk-shadow: 0 1px 2px rgba(16, 24, 40, .04), 0 6px 20px -6px rgba(16, 24, 40, .08);
    max-width: var(--sk-max);
    margin: 0 auto;
    color: var(--sk-text);
    font-size: 13.5px;
    line-height: 1.5;
}
#skillassist-admin * { box-sizing: border-box; }

#skillassist-admin .sk-head { display: flex; align-items: center; gap: 14px; margin: 10px 0 18px; }
#skillassist-admin .sk-logo {
    width: 46px; height: 46px; border-radius: 12px; flex: 0 0 auto;
    display: flex; align-items: center; justify-content: center;
    background: linear-gradient(135deg, #4c6ef5, #7048e8);
    box-shadow: var(--sk-shadow);
}
#skillassist-admin .sk-head h1 { font-size: 19px; font-weight: 700; margin: 0; letter-spacing: -.01em; }
#skillassist-admin .sk-head p { margin: 2px 0 0; color: var(--sk-muted); font-size: 13px; }
#skillassist-admin .sk-badge {
    margin-left: auto; flex: 0 0 auto; font-size: 11.5px; font-weight: 600; color: var(--sk-accent);
    background: var(--sk-accent-weak); border: 1px solid #dfe3fb;
    padding: 3px 10px; border-radius: 999px; white-space: nowrap;
}

#skillassist-admin .sk-card {
    background: var(--sk-card); border: 1px solid var(--sk-border);
    border-radius: 12px; box-shadow: var(--sk-shadow); margin-bottom: 16px; overflow: hidden;
}
#skillassist-admin .sk-card-head {
    padding: 14px 18px 12px; border-bottom: 1px solid var(--sk-border);
    display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
}
#skillassist-admin .sk-card-head h2 { font-size: 14.5px; font-weight: 700; margin: 0; }
#skillassist-admin .sk-card-head .sk-hint { color: var(--sk-muted); font-size: 12.5px; }
#skillassist-admin .sk-card-body { padding: 16px 18px 18px; }

/* --- мастер-выключатель панели --- */
#skillassist-admin .sk-switch { display: flex; align-items: center; gap: 14px; }
#skillassist-admin .sk-switch .sk-toggle {
    position: relative; width: 46px; height: 26px; flex: 0 0 auto; cursor: pointer;
}
#skillassist-admin .sk-switch .sk-toggle input {
    position: absolute; opacity: 0; width: 100%; height: 100%; margin: 0; cursor: pointer; z-index: 2;
}
#skillassist-admin .sk-switch .sk-track {
    position: absolute; inset: 0; border-radius: 999px;
    background: #c9cedb; transition: background .18s;
}
#skillassist-admin .sk-switch .sk-knob {
    position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%;
    background: #fff; box-shadow: 0 1px 3px rgba(16, 24, 40, .3);
    transition: transform .18s;
}
#skillassist-admin .sk-switch .sk-toggle input:checked ~ .sk-track { background: var(--sk-accent); }
#skillassist-admin .sk-switch .sk-toggle input:checked ~ .sk-knob { transform: translateX(20px); }
#skillassist-admin .sk-switch .sk-toggle input:focus-visible ~ .sk-track { outline: 2px solid var(--sk-accent); outline-offset: 2px; }
#skillassist-admin .sk-switch-text { flex: 1 1 auto; }
#skillassist-admin .sk-switch-text .sk-status { font-weight: 700; font-size: 14px; }
#skillassist-admin .sk-switch-text .sk-status.sk-ok { color: var(--sk-ok); }
#skillassist-admin .sk-switch-text .sk-status.sk-off { color: var(--sk-err); }
#skillassist-admin .sk-switch-text .sk-sub { color: var(--sk-muted); font-size: 12.5px; margin-top: 1px; }
#skillassist-admin .sk-access.sk-master-off { opacity: .5; pointer-events: none; }

/* --- URL --- */
#skillassist-admin .sk-urlwrap { display: flex; gap: 10px; align-items: stretch; }
#skillassist-admin .sk-url {
    flex: 1 1 auto; width: 100%;
    font: 500 13.5px/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    color: var(--sk-text); background: var(--sk-card);
    border: 1.5px solid var(--sk-border); border-radius: 9px;
    padding: 10px 13px; outline: none; transition: border-color .15s, box-shadow .15s;
}
#skillassist-admin .sk-url:focus { border-color: var(--sk-accent); box-shadow: 0 0 0 3px var(--sk-accent-weak); }
#skillassist-admin .sk-url.sk-invalid { border-color: var(--sk-err); }
#skillassist-admin .sk-urlstate { flex: 0 0 auto; align-self: center; font-size: 16px; font-weight: 700; width: 20px; text-align: center; }
#skillassist-admin .sk-urlstate.sk-ok { color: var(--sk-ok); }
#skillassist-admin .sk-urlstate.sk-err { color: var(--sk-err); }
#skillassist-admin .sk-urlhint { margin-top: 7px; font-size: 12.5px; color: var(--sk-muted); }
#skillassist-admin .sk-urlhint.sk-err { color: var(--sk-err); }
#skillassist-admin .sk-urlhint.sk-ok { color: var(--sk-ok); }

/* --- сегментированный переключатель режима --- */
#skillassist-admin .sk-seg {
    display: inline-flex; background: #eef0f6; border-radius: 10px; padding: 3px; gap: 2px; margin-bottom: 4px;
}
#skillassist-admin .sk-seg label {
    position: relative; cursor: pointer; border-radius: 8px;
    padding: 7px 16px; font-size: 13px; font-weight: 600; color: var(--sk-muted);
    transition: color .15s, background .15s, box-shadow .15s; user-select: none;
    display: flex; align-items: center; gap: 7px;
}
#skillassist-admin .sk-seg label:has(input:checked) {
    background: var(--sk-card); color: var(--sk-text);
    box-shadow: 0 1px 3px rgba(16, 24, 40, .14);
}
#skillassist-admin .sk-seg input { position: absolute; opacity: 0; pointer-events: none; }
#skillassist-admin .sk-mode-note { color: var(--sk-muted); font-size: 12.5px; margin: 6px 0 0; min-height: 18px; }

/* --- вкладки --- */
#skillassist-admin .sk-tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--sk-border); margin: 14px 0 0; }
#skillassist-admin .sk-tab {
    cursor: pointer; background: none; border: none; outline: none;
    padding: 9px 14px 10px; font: inherit; font-weight: 600; font-size: 13px;
    color: var(--sk-muted); border-bottom: 2px solid transparent; margin-bottom: -1px;
    display: flex; align-items: center; gap: 8px; border-radius: 8px 8px 0 0;
}
#skillassist-admin .sk-tab:hover { color: var(--sk-text); background: var(--sk-hover); }
#skillassist-admin .sk-tab[aria-selected="true"] { color: var(--sk-accent-strong); border-bottom-color: var(--sk-accent); }
#skillassist-admin .sk-tab .sk-count {
    font-size: 11px; font-weight: 700; padding: 1px 8px; border-radius: 999px;
    background: #eef0f6; color: var(--sk-muted); min-width: 20px; text-align: center;
}
#skillassist-admin .sk-tab .sk-count.sk-active { background: var(--sk-accent-weak); color: var(--sk-accent-strong); }

#skillassist-admin .sk-panel { display: none; padding-top: 14px; }
#skillassist-admin .sk-panel.sk-active { display: block; }

/* --- поиск + массовые действия --- */
#skillassist-admin .sk-toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; flex-wrap: wrap; }
#skillassist-admin .sk-search { position: relative; flex: 1 1 240px; }
#skillassist-admin .sk-search .sk-lens {
    position: absolute; left: 11px; top: 50%; transform: translateY(-50%);
    color: var(--sk-muted); font-size: 12px; pointer-events: none;
}
#skillassist-admin .sk-search input {
    width: 100%; padding: 8px 12px 8px 33px; font: inherit; font-size: 13px;
    color: var(--sk-text); background: var(--sk-card);
    border: 1.5px solid var(--sk-border); border-radius: 9px; outline: none;
    transition: border-color .15s, box-shadow .15s;
}
#skillassist-admin .sk-search input:focus { border-color: var(--sk-accent); box-shadow: 0 0 0 3px var(--sk-accent-weak); }
#skillassist-admin .sk-mini {
    cursor: pointer; font: inherit; font-size: 12px; font-weight: 600;
    color: var(--sk-muted); background: none;
    border: 1px solid var(--sk-border); border-radius: 8px; padding: 6px 11px;
    transition: color .15s, border-color .15s, background .15s;
    white-space: nowrap;
}
#skillassist-admin .sk-mini:hover:not(:disabled) { color: var(--sk-accent-strong); border-color: var(--sk-accent); background: var(--sk-accent-weak); }
#skillassist-admin .sk-mini:disabled { opacity: .45; cursor: default; }

/* --- список чекбоксов --- */
#skillassist-admin .sk-list {
    border: 1px solid var(--sk-border); border-radius: 10px;
    max-height: 260px; overflow-y: auto; background: var(--sk-card);
    scrollbar-width: thin;
}
#skillassist-admin .sk-row {
    display: flex; align-items: center; gap: 8px;
    padding: 7px 12px; cursor: pointer; user-select: none;
    transition: background .1s;
}
#skillassist-admin .sk-row:hover { background: var(--sk-hover); }
#skillassist-admin .sk-row.sk-on { background: var(--sk-selected); }
#skillassist-admin .sk-row + .sk-row { border-top: 1px solid var(--sk-border); }
#skillassist-admin .sk-row input[type="checkbox"] {
    width: 16px; height: 16px; margin: 0; flex: 0 0 auto; cursor: pointer;
    accent-color: var(--sk-accent);
}
#skillassist-admin .sk-row .sk-path { color: var(--sk-muted); font-size: 12px; }
#skillassist-admin .sk-row .sk-leaf { font-weight: 500; }
#skillassist-admin .sk-row .sk-login {
    margin-left: auto; font-size: 11px; color: var(--sk-muted);
    background: #eef0f6; border-radius: 6px; padding: 1px 8px;
    font-family: ui-monospace, Menlo, Consolas, monospace;
}
#skillassist-admin .sk-empty { padding: 26px 12px; text-align: center; color: var(--sk-muted); font-size: 13px; display: none; }

/* --- блокировка списков в режиме «Всем» --- */
#skillassist-admin .sk-access.sk-off .sk-tabs,
#skillassist-admin .sk-access.sk-off .sk-panel { display: none !important; }
#skillassist-admin .sk-access.sk-off .sk-off-note { display: block; }
#skillassist-admin .sk-off-note { display: none; color: var(--sk-muted); font-size: 13px; padding: 10px 0 4px; }

/* --- футер с действиями --- */
#skillassist-admin .sk-footer {
    position: sticky; bottom: 12px; z-index: 5;
    display: flex; align-items: center; gap: 10px;
    background: var(--sk-card); border: 1px solid var(--sk-border);
    border-radius: 12px; box-shadow: var(--sk-shadow);
    padding: 11px 16px; margin-top: 2px;
}
#skillassist-admin .sk-dirty { color: var(--sk-muted); font-size: 12.5px; }
#skillassist-admin .sk-dirty b { color: var(--sk-accent-strong); }
#skillassist-admin .sk-actions { margin-left: auto; display: flex; gap: 8px; }
#skillassist-admin .sk-btn {
    cursor: pointer; font: inherit; font-size: 13px; font-weight: 600;
    border-radius: 9px; padding: 8px 18px; border: 1px solid var(--sk-border);
    background: var(--sk-card); color: var(--sk-text);
    transition: background .15s, box-shadow .15s, color .15s;
}
#skillassist-admin .sk-btn:hover:not(:disabled) { background: var(--sk-hover); }
#skillassist-admin .sk-btn:disabled { opacity: .55; cursor: default; }
#skillassist-admin .sk-btn-primary {
    color: #fff; background: var(--sk-accent); font-weight: 700; border-color: transparent;
    box-shadow: 0 1px 2px rgba(59, 91, 219, .3);
}
#skillassist-admin .sk-btn-primary:hover:not(:disabled) { background: var(--sk-accent-strong); }
#skillassist-admin .sk-btn-ghost { background: none; color: var(--sk-muted); display: none; border-color: transparent; }
#skillassist-admin .sk-btn-ghost:hover { color: var(--sk-text); }
#skillassist-admin.sk-dirty .sk-btn-ghost { display: inline-block; }

/* --- тост --- */
#skillassist-admin .sk-toast {
    position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%) translateY(14px);
    background: #12203c; color: #fff; font-size: 13px; font-weight: 600;
    padding: 10px 18px; border-radius: 10px; box-shadow: 0 8px 30px rgba(10, 18, 40, .35);
    opacity: 0; pointer-events: none; transition: opacity .2s, transform .2s; z-index: 100001;
    max-width: 90vw;
}
#skillassist-admin .sk-toast.sk-show { opacity: 1; transform: translateX(-50%) translateY(0); }
#skillassist-admin .sk-toast.sk-fail { background: #7f1d1d; }

/* --- тёмная тема GLPI 11 (html[data-glpi-theme-dark]) --- */
html[data-glpi-theme-dark="1"] #skillassist-admin {
    --sk-card: #2b3040;
    --sk-border: #3d4356;
    --sk-text: #e8eaf2;
    --sk-muted: #9aa2b2;
    --sk-accent: #7c8cff;
    --sk-accent-strong: #97a5ff;
    --sk-accent-weak: #333a5e;
    --sk-hover: #323850;
    --sk-selected: #333a5e;
    --sk-shadow: 0 1px 2px rgba(0, 0, 0, .3), 0 6px 20px -6px rgba(0, 0, 0, .35);
}
html[data-glpi-theme-dark="1"] #skillassist-admin .sk-seg { background: #222633; }
html[data-glpi-theme-dark="1"] #skillassist-admin .sk-tab .sk-count { background: #3d4356; }
html[data-glpi-theme-dark="1"] #skillassist-admin .sk-row .sk-login { background: #3d4356; }
html[data-glpi-theme-dark="1"] #skillassist-admin .sk-badge { border-color: #3d4356; }
</style>

<div id="skillassist-admin" data-version="<?= htmlescape(defined('PLUGIN_SKILLOSSIST_VERSION') ? PLUGIN_SKILLOSSIST_VERSION : '') ?>">
    <div class="sk-head">
        <div class="sk-logo" aria-hidden="true">
            <svg width="26" height="26" viewBox="0 0 24 24" fill="none">
                <path d="M12 3l7.5 3.6v4.2c0 4.6-3.1 8.9-7.5 10.2-4.4-1.3-7.5-5.6-7.5-10.2V6.6L12 3z" fill="#fff" fill-opacity=".92"/>
                <path d="M9 11.8l2.2 2.2 4.4-4.6" stroke="#4c6ef5" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
            </svg>
        </div>
        <div>
            <h1>GLPI Ассистент</h1>
            <p>ИИ-подсказки категорий заявок. Изменения применяются после F5 в GLPI.</p>
        </div>
        <span class="sk-badge">плагин v<?= htmlescape(defined('PLUGIN_SKILLOSSIST_VERSION') ? PLUGIN_SKILLOSSIST_VERSION : '') ?></span>
    </div>

    <form method="post" action="/plugins/skillassist/front/config.php" id="skillassist_config_form">
        <input type="hidden" name="_glpi_csrf_token" value="<?= htmlescape(Session::getNewCSRFToken()) ?>">

        <div class="sk-card">
            <div class="sk-card-body">
                <div class="sk-switch">
                    <span class="sk-toggle">
                        <input type="checkbox" name="enabled" id="sk_enabled" value="1"<?= $enabled ? ' checked' : '' ?>>
                        <span class="sk-track" aria-hidden="true"></span>
                        <span class="sk-knob" aria-hidden="true"></span>
                    </span>
                    <div class="sk-switch-text">
                        <div class="sk-status<?= $enabled ? ' sk-ok' : ' sk-off' ?>" id="sk_enabled_status"><?= $enabled ? 'Панель включена' : 'Панель отключена' ?></div>
                        <div class="sk-sub" id="sk_enabled_sub">Аварийный выключатель: если панель мешает работе или конфликтует с чем-то — выключите её здесь, у всех специалистов она исчезнет после F5. Настройки при этом сохраняются.</div>
                    </div>
                </div>
            </div>
        </div>

        <div class="sk-card">
            <div class="sk-card-head">
                <h2>Сервер ассистента</h2>
                <span class="sk-hint">ядро подсказок; обновляется независимо от плагина</span>
            </div>
            <div class="sk-card-body">
                <div class="sk-urlwrap">
                    <input class="sk-url" type="text" name="assist_base_url" id="sk_url" autocomplete="off" spellcheck="false"
                           value="<?= htmlescape($current) ?>" placeholder="http://192.0.2.10:8777">
                    <span class="sk-urlstate" id="sk_url_state" aria-hidden="true"></span>
                </div>
                <div class="sk-urlhint" id="sk_url_hint">Внутренний адрес ядра (http://host:port). При переезде сервера меняется только здесь — файлы плагина не трогаются.</div>
                <div style="margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
                    <button type="button" class="sk-btn" id="sk_check">Проверить соединение</button>
                    <span id="sk_check_out" style="font-size:12.5px;color:var(--sk-muted);"></span>
                </div>
            </div>
        </div>

        <div class="sk-card">
            <div class="sk-card-head">
                <h2>Кому показывать панель</h2>
                <span class="sk-hint">по умолчанию панель никому не видна</span>
            </div>
            <div class="sk-card-body">
                <div class="sk-seg" role="radiogroup" aria-label="Режим доступа">
                    <label>
                        <input type="radio" name="access_mode" value="selected"<?= $mode !== 'all' ? ' checked' : '' ?>>
                        Выбранным
                    </label>
                    <label>
                        <input type="radio" name="access_mode" value="all"<?= $mode === 'all' ? ' checked' : '' ?>>
                        Всем пользователям GLPI
                    </label>
                </div>
                <p class="sk-mode-note" id="sk_mode_note"></p>

                <div class="sk-access<?= $mode === 'all' ? ' sk-off' : '' ?>" id="sk_access">
                    <div class="sk-tabs" role="tablist" aria-label="Списки доступа">
                        <button type="button" class="sk-tab" role="tab" data-tab="groups" aria-selected="true">
                            Группы <span class="sk-count" id="sk_gcount">0</span>
                        </button>
                        <button type="button" class="sk-tab" role="tab" data-tab="users" aria-selected="false">
                            Пользователи <span class="sk-count" id="sk_ucount">0</span>
                        </button>
                    </div>

                    <div class="sk-panel sk-active" data-panel="groups" role="tabpanel" aria-label="Группы">
                        <div class="sk-toolbar">
                            <div class="sk-search">
                                <span class="sk-lens">🔍</span>
                                <input type="text" class="sk_search" data-list="groups" placeholder="Поиск группы…" autocomplete="off">
                            </div>
                            <button type="button" class="sk-mini sk-bulk-on" data-list="groups">Отметить все</button>
                            <button type="button" class="sk-mini sk-bulk-off" data-list="groups">Снять все</button>
                        </div>
                        <div class="sk-list" data-box="groups">
                            <?php foreach ($groups as $gid => $gname):
                                [$prefix, $leaf] = $sk_split_path($gname); ?>
                                <label class="sk-row<?= in_array($gid, $sel_groups, true) ? ' sk-on' : '' ?>">
                                    <input type="checkbox" name="access_groups[]" value="<?= (int)$gid ?>"<?= in_array($gid, $sel_groups, true) ? ' checked' : '' ?>>
                                    <?php if ($prefix !== ''): ?><span class="sk-path"><?= htmlescape($prefix) ?> ›</span><?php endif; ?>
                                    <span class="sk-leaf"><?= htmlescape($leaf) ?></span>
                                </label>
                            <?php endforeach; ?>
                        </div>
                        <div class="sk-empty" data-empty="groups">Ничего не найдено</div>
                        <p class="sk-mode-note" style="margin-top:8px;">Участники отмеченных групп видят панель — включая все их подгруппы.</p>
                    </div>

                    <div class="sk-panel" data-panel="users" role="tabpanel" aria-label="Пользователи">
                        <div class="sk-toolbar">
                            <div class="sk-search">
                                <span class="sk-lens">🔍</span>
                                <input type="text" class="sk_search" data-list="users" placeholder="Поиск по имени или логину…" autocomplete="off">
                            </div>
                            <button type="button" class="sk-mini sk-bulk-on" data-list="users">Отметить все</button>
                            <button type="button" class="sk-mini sk-bulk-off" data-list="users">Снять все</button>
                        </div>
                        <div class="sk-list" data-box="users">
                            <?php foreach ($users_opt as $uid => $u): ?>
                                <label class="sk-row<?= in_array($uid, $sel_users, true) ? ' sk-on' : '' ?>">
                                    <input type="checkbox" name="access_users[]" value="<?= (int)$uid ?>"<?= in_array($uid, $sel_users, true) ? ' checked' : '' ?>>
                                    <span class="sk-leaf"><?= htmlescape($u['name']) ?></span>
                                    <span class="sk-login"><?= htmlescape($u['login']) ?></span>
                                </label>
                            <?php endforeach; ?>
                        </div>
                        <div class="sk-empty" data-empty="users">Ничего не найдено</div>
                        <p class="sk-mode-note" style="margin-top:8px;">Отмеченные пользователи видят панель независимо от групп.</p>
                    </div>

                    <p class="sk-off-note">Панель будет видна всем пользователям GLPI, независимо от списков ниже.</p>
                </div>
            </div>
        </div>

        <div class="sk-footer">
            <span class="sk-dirty" id="sk_dirty_note"></span>
            <span class="sk-actions">
                <button type="button" class="sk-btn sk-btn-ghost" id="sk_revert">Сбросить</button>
                <button type="submit" class="sk-btn sk-btn-primary" id="sk_save">Сохранить</button>
            </span>
        </div>
    </form>

    <div class="sk-card" style="margin-top:20px;">
        <div class="sk-card-head">
            <h2>Обновление плагина</h2>
            <span class="sk-hint">автономная установка релизов с ядра ассистента</span>
        </div>
        <div class="sk-card-body">
            <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:12px;">
                <div>
                    <div><strong>Установленная версия:</strong> v<?= htmlescape(defined('PLUGIN_SKILLOSSIST_VERSION') ? PLUGIN_SKILLOSSIST_VERSION : '1.5.0') ?></div>
                    <div style="font-size:12.5px;color:var(--sk-muted);margin-top:4px;">
                        Каталог плагина: <code><?= htmlescape($plugin_dir) ?></code>
                        <?php if ($is_writable): ?>
                            <span style="color:var(--sk-ok, #188a4c);font-weight:600;margin-left:6px;">✓ доступен для записи</span>
                        <?php else: ?>
                            <span style="color:var(--sk-err, #d64545);font-weight:600;margin-left:6px;">✕ только чтение</span>
                        <?php endif; ?>
                    </div>
                </div>
                <div style="display:flex;gap:8px;align-items:center;">
                    <button type="button" class="sk-btn" id="sk_check_update">Проверить обновления</button>
                    <button type="button" class="sk-btn sk-btn-primary" id="sk_do_update" style="display:none;">Обновить плагин</button>
                </div>
            </div>
            <?php if (!$is_writable): ?>
                <div style="padding:10px 14px;background:#fff8db;border:1px solid #ffec99;border-radius:8px;font-size:12.5px;color:#7c5e10;margin-bottom:12px;">
                    <strong>Внимание:</strong> папка плагина недоступна для записи пользователю веб-сервера. Чтобы включить обновление плагина в 1 клик без root-администратора, выполните на сервере GLPI команду:
                    <br><code style="background:rgba(0,0,0,0.06);padding:3px 6px;border-radius:4px;display:inline-block;margin-top:6px;font-size:12px;">chown -R www-data:www-data <?= htmlescape($plugin_dir) ?></code>
                </div>
            <?php endif; ?>
            <div id="sk_update_out" style="font-size:12.5px;color:var(--sk-muted);line-height:1.4;"></div>
        </div>
    </div>

    <div class="sk-toast" id="sk_toast" role="status" aria-live="polite"></div>
</div>

<script>
(function () {
    'use strict';
    var root = document.getElementById('skillassist-admin');
    var form = document.getElementById('skillassist_config_form');
    if (!root || !form) return;
    var $$ = function (sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); };
    var URL_RE = /^https?:\/\/[A-Za-z0-9.\-]+(:\d{1,5})?$/;

    /* ---------- URL: живая валидация ---------- */
    var urlInput = root.querySelector('input[name="assist_base_url"]');
    var urlState = root.querySelector('#sk_url_state');
    var urlHint = root.querySelector('#sk_url_hint');
    function validateUrl() {
        var v = urlInput.value.trim();
        var ok = URL_RE.test(v);
        urlInput.classList.toggle('sk-invalid', v !== '' && !ok);
        urlState.textContent = v === '' ? '' : (ok ? '✓' : '✕');
        urlState.className = 'sk-urlstate ' + (ok ? 'sk-ok' : 'sk-err');
        if (v === '') {
            urlHint.textContent = 'Внутренний адрес ядра (http://host:port). При переезде сервера меняется только здесь — файлы плагина не трогаются.';
            urlHint.className = 'sk-urlhint';
        } else if (ok) {
            urlHint.textContent = 'Адрес корректный.';
            urlHint.className = 'sk-urlhint sk-ok';
        } else {
            urlHint.textContent = 'Ожидается адрес вида http://host:port';
            urlHint.className = 'sk-urlhint sk-err';
        }
        return ok && v !== '';
    }
    urlInput.addEventListener('input', validateUrl);
    validateUrl();

    /* ---------- режим доступа ---------- */
    var access = root.querySelector('#sk_access');
    var modeNote = root.querySelector('#sk_mode_note');
    var enabledInput = root.querySelector('#sk_enabled');
    var enabledStatus = root.querySelector('#sk_enabled_status');
    function syncEnabled() {
        var on = enabledInput.checked;
        enabledStatus.textContent = on ? 'Панель включена' : 'Панель отключена';
        enabledStatus.className = 'sk-status ' + (on ? 'sk-ok' : 'sk-off');
        access.classList.toggle('sk-master-off', !on);
        modeNote.textContent = !on
            ? 'Панель полностью выключена — режим и списки доступа сохранены, но не действуют.'
            : (root.querySelector('input[name="access_mode"]:checked').value === 'all'
                ? 'Панель будет видна всем пользователям GLPI.'
                : 'Панель видна только отмеченным группам (включая подгруппы) и пользователям.');
    }
    enabledInput.addEventListener('change', function () { syncEnabled(); syncDirty(); });
    function syncMode() {
        syncEnabled();
        if (enabledInput.checked) {
            modeNote.textContent = root.querySelector('input[name="access_mode"]:checked').value === 'all'
                ? 'Панель будет видна всем пользователям GLPI.'
                : 'Панель видна только отмеченным группам (включая подгруппы) и пользователям.';
        }
    }
    $$('input[name="access_mode"]').forEach(function (r) { r.addEventListener('change', syncMode); });
    syncMode();

    /* ---------- вкладки ---------- */
    $$('.sk-tab').forEach(function (tab) {
        tab.addEventListener('click', function () {
            $$('.sk-tab').forEach(function (t) { t.setAttribute('aria-selected', t === tab ? 'true' : 'false'); });
            $$('.sk-panel').forEach(function (p) {
                p.classList.toggle('sk-active', p.dataset.panel === tab.dataset.tab);
            });
        });
    });

    /* ---------- чекбоксы: счётчики, поиск, массовые действия ---------- */
    function rowsOf(list) {
        var name = list === 'groups' ? 'access_groups[]' : 'access_users[]';
        return $$('.sk-row').filter(function (r) { return r.querySelector('input').name === name; });
    }
    function syncCounts() {
        var g = rowsOf('groups').filter(function (r) { return r.querySelector('input').checked; }).length;
        var u = rowsOf('users').filter(function (r) { return r.querySelector('input').checked; }).length;
        var gc = root.querySelector('#sk_gcount');
        var uc = root.querySelector('#sk_ucount');
        gc.textContent = g; uc.textContent = u;
        gc.classList.toggle('sk-active', g > 0);
        uc.classList.toggle('sk-active', u > 0);
    }
    $$('.sk-row input[type="checkbox"]').forEach(function (cb) {
        cb.addEventListener('change', function () {
            cb.closest('.sk-row').classList.toggle('sk-on', cb.checked);
            syncCounts(); syncDirty();
        });
    });

    function filterList(list) {
        var inp = root.querySelector('.sk_search[data-list="' + list + '"]');
        var q = inp.value.toLowerCase().trim();
        var visible = 0, uncheckedVisible = 0;
        rowsOf(list).forEach(function (row) {
            var hit = q === '' || row.textContent.toLowerCase().indexOf(q) !== -1;
            row.style.display = hit ? '' : 'none';
            if (hit) { visible++; if (!row.querySelector('input').checked) uncheckedVisible++; }
        });
        root.querySelector('.sk-empty[data-empty="' + list + '"]').style.display = visible ? 'none' : 'block';
        var bulk = root.querySelector('.sk-bulk-on[data-list="' + list + '"]');
        bulk.disabled = visible === 0 || uncheckedVisible === 0;
        bulk.textContent = q === '' ? 'Отметить все' : ('Отметить найденные (' + uncheckedVisible + ')');
    }
    $$('.sk_search').forEach(function (inp) {
        inp.addEventListener('input', function () { filterList(inp.dataset.list); });
    });
    $$('.sk-bulk-on').forEach(function (btn) {
        btn.addEventListener('click', function () {
            rowsOf(btn.dataset.list).forEach(function (row) {
                if (row.style.display !== 'none' && !row.querySelector('input').checked) {
                    row.querySelector('input').checked = true;
                    row.classList.add('sk-on');
                }
            });
            syncCounts(); syncDirty(); filterList(btn.dataset.list);
        });
    });
    $$('.sk-bulk-off').forEach(function (btn) {
        btn.addEventListener('click', function () {
            rowsOf(btn.dataset.list).forEach(function (row) {
                row.querySelector('input').checked = false;
                row.classList.remove('sk-on');
            });
            syncCounts(); syncDirty(); filterList(btn.dataset.list);
        });
    });
    syncCounts();
    $$('.sk_search').forEach(function (inp) { filterList(inp.dataset.list); });

    /* ---------- несохранённые изменения ---------- */
    function snapshot() { return new URLSearchParams(new FormData(form)).toString(); }
    var baseline = snapshot();
    function syncDirty() {
        var dirty = snapshot() !== baseline;
        root.classList.toggle('sk-dirty', dirty);
        root.querySelector('#sk_dirty_note').innerHTML = dirty ? '<b>●</b> Есть несохранённые изменения' : '';
    }
    form.addEventListener('input', syncDirty);
    form.addEventListener('change', syncDirty);
    window.addEventListener('beforeunload', function (e) {
        if (root.classList.contains('sk-dirty')) { e.preventDefault(); e.returnValue = ''; }
    });
    root.querySelector('#sk_revert').addEventListener('click', function () { window.location.reload(); });

    /* ---------- сохранение: ajax → JSON → тост ---------- */
    var toast = root.querySelector('#sk_toast');
    var toastTimer = null;
    function showToast(text, fail) {
        toast.textContent = text;
        toast.classList.toggle('sk-fail', !!fail);
        toast.classList.add('sk-show');
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(function () { toast.classList.remove('sk-show'); }, 3200);
    }
    var saveBtn = root.querySelector('#sk_save');
    form.addEventListener('submit', function (e) {
        e.preventDefault();
        if (!validateUrl()) { showToast('Исправьте адрес сервера', true); return; }
        var meta = document.querySelector('meta[property="glpi:csrf_token"]');
        var orig = saveBtn.textContent;
        saveBtn.disabled = true;
        saveBtn.textContent = 'Сохранение…';
        fetch(form.getAttribute('action'), {
            method: 'POST',
            body: new URLSearchParams(new FormData(form)),
            credentials: 'same-origin',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-Glpi-Csrf-Token': meta ? meta.content : ''
            }
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (data && data.ok) {
                baseline = snapshot();
                syncDirty();
                showToast('Настройки сохранены — панель обновится у специалистов после F5');
            } else {
                showToast((data && data.error) || 'Не удалось сохранить', true);
            }
        }).catch(function () {
            showToast('Ошибка сети — настройки не сохранены', true);
        }).finally(function () {
            saveBtn.disabled = false;
            saveBtn.textContent = orig;
        });
    });

    /* ---------- B1: кнопка «Проверить соединение» ---------- */
    var checkBtn = root.querySelector('#sk_check');
    var checkOut = root.querySelector('#sk_check_out');
    if (checkBtn && checkOut) {
        checkBtn.addEventListener('click', function () {
            checkBtn.disabled = true;
            checkOut.textContent = 'Проверяю…';
            checkOut.style.color = 'var(--sk-muted)';
            // токен ядра отдаёт manifest.php (тот же guard), запрос идёт через прокси api.php
            fetch('/plugins/skillassist/js/manifest.php', {credentials: 'same-origin', cache: 'no-store'})
                .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
                .then(function (m) {
                    return fetch(m.api_base + encodeURIComponent('admin/status'), {
                        credentials: 'same-origin',
                        headers: {'X-Assist-Token': m.token || '', 'X-Requested-With': 'XMLHttpRequest'}
                    }).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); });
                })
                .then(function (s) {
                    if (s && s.llm_ok) {
                        checkOut.textContent = '✓ ядро ' + s.version + ' · LLM ' + s.llm_host + ' (' + s.llm_ms + ' мс) · категорий ' + s.taxonomy_count + ' · пул ' + s.pool_size;
                        checkOut.style.color = 'var(--sk-ok, #1a7f37)';
                    } else if (s && s.llm_ok === false) {
                        checkOut.textContent = '⚠ ядро ' + s.version + ' отвечает, но LLM недоступен: ' + (s.llm_error || 'нет данных');
                        checkOut.style.color = '#9a6700';
                    } else {
                        checkOut.textContent = '⚠ ядро отвечает, но LLM не настроен';
                        checkOut.style.color = '#9a6700';
                    }
                })
                .catch(function (e) {
                    checkOut.textContent = '✕ ядро недоступно (' + (e && e.message || 'ошибка') + ') — проверьте адрес и что сервис запущен';
                    checkOut.style.color = 'var(--sk-err)';
                }).finally(function () { checkBtn.disabled = false; });
        });
    }

    /* ---------- Автообновление плагина ---------- */
    var checkUpdBtn = root.querySelector('#sk_check_update');
    var doUpdBtn = root.querySelector('#sk_do_update');
    var updOut = root.querySelector('#sk_update_out');
    var curVer = <?= json_encode((string)(defined('PLUGIN_SKILLOSSIST_VERSION') ? PLUGIN_SKILLOSSIST_VERSION : '1.5.0')) ?>;
    var targetVer = null;

    if (checkUpdBtn && updOut) {
        checkUpdBtn.addEventListener('click', function () {
            checkUpdBtn.disabled = true;
            updOut.textContent = 'Проверяю наличие обновлений на ядре…';
            updOut.style.color = 'var(--sk-muted)';
            if (doUpdBtn) doUpdBtn.style.display = 'none';

            fetch('/plugins/skillassist/js/manifest.php', {credentials: 'same-origin', cache: 'no-store'})
                .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
                .then(function (m) {
                    return fetch(m.api_base + encodeURIComponent('admin/plugin-info'), {
                        credentials: 'same-origin',
                        headers: {'X-Assist-Token': m.token || '', 'X-Requested-With': 'XMLHttpRequest'}
                    }).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); });
                })
                .then(function (info) {
                    if (!info || !info.has_package) {
                        updOut.textContent = 'Пакет обновления не найден на ядре ассистента.';
                        updOut.style.color = 'var(--sk-muted)';
                        return;
                    }
                    targetVer = info.version;
                    if (targetVer !== curVer) {
                        updOut.textContent = 'Доступна новая версия: v' + targetVer + ' (текущая: v' + curVer + ').';
                        updOut.style.color = 'var(--sk-accent-strong)';
                        if (doUpdBtn) {
                            doUpdBtn.style.display = 'inline-block';
                            doUpdBtn.textContent = 'Обновить до v' + targetVer;
                        }
                    } else {
                        updOut.textContent = 'У вас установлена актуальная версия (v' + curVer + '). Обновление не требуется.';
                        updOut.style.color = 'var(--sk-ok, #188a4c)';
                        if (doUpdBtn) {
                            doUpdBtn.style.display = 'inline-block';
                            doUpdBtn.textContent = 'Переустановить v' + curVer;
                        }
                    }
                })
                .catch(function (e) {
                    updOut.textContent = '✕ Ошибка при проверке обновлений: ' + (e && e.message || 'нет связи с ядром');
                    updOut.style.color = 'var(--sk-err)';
                })
                .finally(function () { checkUpdBtn.disabled = false; });
        });
    }

    if (doUpdBtn && updOut) {
        doUpdBtn.addEventListener('click', function () {
            if (!confirm('Вы уверены, что хотите обновить плагин' + (targetVer ? ' до v' + targetVer : '') + '? Файлы плагина будут перезаписаны.')) {
                return;
            }
            doUpdBtn.disabled = true;
            if (checkUpdBtn) checkUpdBtn.disabled = true;
            updOut.textContent = 'Загрузка и установка обновления… Пожалуйста, подождите.';
            updOut.style.color = 'var(--sk-muted)';

            var csrfInput = form.querySelector('input[name="_glpi_csrf_token"]');
            var csrfVal = csrfInput ? csrfInput.value : '';
            var metaCsrf = document.querySelector('meta[property="glpi:csrf_token"]');
            var metaVal = metaCsrf ? metaCsrf.content : '';

            var params = new URLSearchParams();
            params.append('action', 'self_update');
            params.append('_glpi_csrf_token', csrfVal || metaVal);

            fetch(form.getAttribute('action') || '/plugins/skillassist/front/config.php', {
                method: 'POST',
                body: params,
                credentials: 'same-origin',
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-Glpi-Csrf-Token': metaVal || csrfVal
                }
            })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.ok) {
                    updOut.textContent = '✓ ' + (res.message || 'Плагин успешно обновлен! Перезагрузка...');
                    updOut.style.color = 'var(--sk-ok, #188a4c)';
                    setTimeout(function () { window.location.reload(); }, 1500);
                } else {
                    updOut.textContent = '✕ ' + ((res && res.error) || 'Не удалось обновить плагин.');
                    updOut.style.color = 'var(--sk-err)';
                    doUpdBtn.disabled = false;
                    if (checkUpdBtn) checkUpdBtn.disabled = false;
                }
            })
            .catch(function (e) {
                updOut.textContent = '✕ Ошибка при установке обновления: ' + (e && e.message || 'сетевая ошибка');
                updOut.style.color = 'var(--sk-err)';
                doUpdBtn.disabled = false;
                if (checkUpdBtn) checkUpdBtn.disabled = false;
            });
        });
    }
})();
</script>
<?php
Html::footer();
