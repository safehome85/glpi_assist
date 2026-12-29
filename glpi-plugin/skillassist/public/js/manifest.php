<?php
/** Проксирует манифест моста и переключает его в режим прокси (api через api.php). */
require_once __DIR__ . '/../../inc/proxy.php';

skillassist_guard(); // панель только для выбранных групп/специалистов

[$status, $ctype, $body] = skillassist_fetch('/bridge-manifest.json', 10);

if ($status === 200) {
    $m = json_decode($body, true);
    if (is_array($m)) {
        if (!empty($m['token'])) {
            $_SESSION['skillassist_core_token'] = (string)$m['token'];
        }
        // Все API-вызовы моста идут через наш прокси (same-origin, токен ядра внутри тела запроса
        // передаётся заголовком X-Assist-Token и проксируется как есть).
        $m['api_base']     = '/plugins/skillassist/js/api.php?p=';
        $m['api_url_mode'] = 'query';
        $m['proxy']        = true;
        $body  = json_encode($m, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $ctype = 'application/json';
    }
}

skillassist_emit($status, $ctype, $body);
