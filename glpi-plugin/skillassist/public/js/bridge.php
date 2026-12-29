<?php
/** Проксирует bridge.js ядра ассистента в страницы GLPI (same-origin, без mixed content). */
require_once __DIR__ . '/../../inc/proxy.php';

skillassist_guard(); // панель только для выбранных групп/специалистов

[$status, $ctype, $body] = skillassist_fetch('/bridge.js', 10);
skillassist_emit($status, $ctype !== 'application/octet-stream' ? $ctype : 'application/javascript', $body);
