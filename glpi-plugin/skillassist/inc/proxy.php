<?php
/**
 * Общий код прокси GLPI → ядро ассистента.
 *
 * Правила безопасности:
 * - цель только ОДНА: базовый URL из конфига плагина (assist_base_url), путь к нему
 *   дописывается жестко заданными константами (никаких произвольных адресов — нет SSRF);
 * - API проксируется только под /api/v1/*;
 * - заголовок авторизации X-Assist-Token проксируется как есть (проверка на ядре);
 * - доступ к этим скриптам ограничен GLPI (по умолчанию только аутентифицированные),
 *   плюс gate по списку доступа плагина (inc/access.php → skillassist_guard()).
 */

require_once __DIR__ . '/access.php';

/** Базовый URL ядра ассистента из конфига плагина (scheme://host[:port]). */
function skillassist_base_url(): ?string
{
    $cfg = Config::getConfigurationValues('plugin:skillassist', ['assist_base_url']);
    $url = trim((string)($cfg['assist_base_url'] ?? ''));
    if (preg_match('#^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$#', $url) !== 1) {
        return null;
    }
    return rtrim($url, '/');
}

/**
 * Выполняет запрос к ядру ассистента.
 *
 * @return array{0:int,1:string,2:string} [status, content_type, body]
 */
function skillassist_fetch(string $upstream_path, int $timeout, array $query = [], string $method = 'GET', ?string $raw_body = null, array $extra_headers = []): array
{
    $base = skillassist_base_url();
    if ($base === null) {
        return [503, 'application/json; charset=utf-8',
            json_encode(['error' => 'skillassist: не настроен адрес ассистента (Настройки → Плагины → Skillassist)'], JSON_UNESCAPED_UNICODE)];
    }

    $url = $base . $upstream_path;
    if ($query !== []) {
        $url .= (str_contains($upstream_path, '?') ? '&' : '?') . http_build_query($query);
    }

    $headers = ['Accept: */*'];
    $has_token = false;
    foreach ($extra_headers as $h) {
        if (is_string($h) && (str_starts_with(strtolower($h), 'x-assist-token:')
                || str_starts_with(strtolower($h), 'content-type:'))) {
            // проксируем токен ассистента и Content-Type тела (JSON на ядре),
            // свои cookie/заголовки не светим
            $headers[] = $h;
            if (str_starts_with(strtolower($h), 'x-assist-token:')) {
                $has_token = true;
            }
        }
    }
    if (!$has_token && !empty($_SESSION['skillassist_core_token'])) {
        $headers[] = 'X-Assist-Token: ' . (string)$_SESSION['skillassist_core_token'];
    }

    // Идентичность GLPI-пользователя для ядра (телеметрия/отчёты по специалистам).
    $uid = (int)(Session::getLoginUserID() ?: 0);
    if ($uid > 0) {
        $headers[] = 'X-GLPI-User-Id: ' . $uid;
        $login = (string)(($_SESSION['glpiname'] ?? '') ?: Session::getLoginUserID(true));
        $login = preg_replace('/[^\x20-\x7e]/', '', (string)$login);
        if ($login !== '' && $login !== '0') {
            $headers[] = 'X-GLPI-User-Login: ' . $login;
        }
    }

    $ch = curl_init($url);
    curl_setopt_array($ch, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT        => $timeout,
        CURLOPT_CONNECTTIMEOUT => 5,
        CURLOPT_CUSTOMREQUEST  => $method,
        CURLOPT_HTTPHEADER     => $headers,
        CURLOPT_FOLLOWLOCATION => true,
        CURLOPT_MAXREDIRS      => 2,
    ]);
    if ($raw_body !== null) {
        curl_setopt($ch, CURLOPT_POSTFIELDS, $raw_body);
    }
    $resp   = curl_exec($ch);
    $errno  = curl_errno($ch);
    $errmsg = curl_error($ch);
    $status = (int)curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
    $ctype  = (string)curl_getinfo($ch, CURLINFO_CONTENT_TYPE);
    curl_close($ch);

    if ($errno !== 0 || $resp === false) {
        return [502, 'application/json; charset=utf-8',
            json_encode(['error' => 'skillassist: ассистент недоступен', 'detail' => $errmsg], JSON_UNESCAPED_UNICODE)];
    }
    return [$status, ($ctype !== '' ? $ctype : 'application/octet-stream'), (string)$resp];
}

/** Отдаёт ответ апстрима браузеру (статус, content-type, no-cache). */
function skillassist_emit(int $status, string $ctype, string $body): void
{
    header('Content-Type: ' . $ctype, true);
    header('Cache-Control: no-cache', true);
    if ($status !== 200 && $status !== 206) {
        header($_SERVER['SERVER_PROTOCOL'] . ' ' . $status, true, $status);
    }
    echo $body;
}
