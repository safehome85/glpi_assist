<?php
/** Проксирует API ядра ассистента: /plugins/skillassist/js/api.php?p=<путь под /api/v1/>.
 * Только GET/POST; путь ограничен строгим шаблоном; токен ядра проксируется как есть. */
require_once __DIR__ . '/../../inc/proxy.php';

skillassist_guard(); // панель только для выбранных групп/специалистов

if ($_SERVER['REQUEST_METHOD'] !== 'GET' && $_SERVER['REQUEST_METHOD'] !== 'POST') {
    skillassist_emit(405, 'application/json; charset=utf-8',
        json_encode(['error' => 'method not allowed'], JSON_UNESCAPED_UNICODE));
    return;
}

$p = (string)($_GET['p'] ?? '');
// Путь под /api/v1/ + разрешён query (проксируем как есть): 'categories/queue?limit=50'
if (preg_match('#^[A-Za-z0-9_\-/%?=&.]{1,300}$#', $p) !== 1 || str_contains($p, '..')) {
    skillassist_emit(400, 'application/json; charset=utf-8',
        json_encode(['error' => 'bad path'], JSON_UNESCAPED_UNICODE));
    return;
}

// suggest может считать LLM до 60с — снимаем лимит выполнения и держим длинный curl-таймаут
set_time_limit(120);

$token = $_SERVER['HTTP_X_ASSIST_TOKEN'] ?? '';
if ($token === '' && !empty($_SESSION['skillassist_core_token'])) {
    $token = (string)$_SESSION['skillassist_core_token'];
}
$headers = $token !== '' ? ['X-Assist-Token: ' . $token] : [];

$method = $_SERVER['REQUEST_METHOD'];
$raw    = $method === 'POST' ? (string)file_get_contents('php://input') : null;
if ($method === 'POST') {
    // curl без явного Content-Type шлёт application/x-www-form-urlencoded —
    // тогда FastAPI на ядре видит строку вместо JSON-объекта (422).
    $headers[] = 'Content-Type: application/json';
}

[$status, $ctype, $body] = skillassist_fetch('/api/v1/' . $p, 75, [], $method, $raw, $headers);
skillassist_emit($status, $ctype, $body);
