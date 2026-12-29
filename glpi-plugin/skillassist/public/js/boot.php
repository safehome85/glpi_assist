<?php
/**
 * Раздаёт boot.js ТОЛЬКО допущенным пользователям.
 * Решение принимает сервер при каждой загрузке страницы GLPI:
 * пользователь вне списка (группы/пользователи из настроек плагина) не получает загрузчик моста.
 */
require_once __DIR__ . '/../../inc/proxy.php';

skillassist_guard();

$file = __DIR__ . '/boot.js';
if (!is_readable($file)) {
    skillassist_emit(500, 'text/plain; charset=utf-8', 'skillassist: boot.js not found');
    return;
}
skillassist_emit(200, 'application/javascript', (string)file_get_contents($file));
