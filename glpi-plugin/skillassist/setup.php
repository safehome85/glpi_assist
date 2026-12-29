<?php
/**
 * Skillassist — мост GLPI ⇆ ядро ИИ-ассистента (~/glpi-assist, FastAPI).
 *
 * Плагин БЕЗ бизнес-логики: только загрузка нашего bridge.js на все страницы
 * и same-origin прокси манифеста/API к ядру ассистента. Обновления логики
 * выкатываются на сервере ассистента; этот плагин после установки не меняется.
 *
 * GLPI 11: web-скрипты плагина лежат в /public (URL без /public),
 * доступ к PHP по умолчанию — только аутентифицированным пользователям.
 */

use Glpi\Plugin\Hooks;

if (!defined('PLUGIN_SKILLOSSIST_VERSION')) {
    define('PLUGIN_SKILLOSSIST_VERSION', '1.5.0');
}
if (!defined('PLUGIN_SKILLOSSIST_MIN_GLPI_VERSION')) {
    define('PLUGIN_SKILLOSSIST_MIN_GLPI_VERSION', '11.0');
}
if (!defined('PLUGIN_SKILLOSSIST_MAX_GLPI_VERSION')) {
    define('PLUGIN_SKILLOSSIST_MAX_GLPI_VERSION', '11.99');
}

/** Версия/требования (GLPI 11 читает также plugin.xml; это для совместимости). */
function plugin_version_skillassist(): array
{
    return [
        'name'    => 'Skillassist',
        'version' => PLUGIN_SKILLOSSIST_VERSION,
        'author'  => 'Mikhail Yuriev',
        'license' => 'GPL v2+',
        'requirements' => [
            'glpi' => ['min' => PLUGIN_SKILLOSSIST_MIN_GLPI_VERSION, 'max' => PLUGIN_SKILLOSSIST_MAX_GLPI_VERSION],
            'php'  => ['min' => '8.2'],
        ],
    ];
}

function plugin_init_skillassist(): void
{
    global $PLUGIN_HOOKS;

    // Наш загрузчик на ВСЕ страницы GLPI: boot.php сам решает (на сервере), отдавать ли JS
    // этому пользователю — панель включается только для выбранных групп/специалистов.
    $PLUGIN_HOOKS[Hooks::ADD_JAVASCRIPT]['skillassist'] = 'js/boot.php';

    // Страница настройки (адрес ядра ассистента) — только тем, кто управляет конфигом.
    if (class_exists('Session') && Session::haveRight('config', READ)) {
        $PLUGIN_HOOKS[Hooks::CONFIG_PAGE]['skillassist'] = 'front/config.php';
    }
}

function plugin_skillassist_check_prerequisites(): bool
{
    return version_compare(GLPI_VERSION, PLUGIN_SKILLOSSIST_MIN_GLPI_VERSION, '>=')
        && version_compare(GLPI_VERSION, PLUGIN_SKILLOSSIST_MAX_GLPI_VERSION, '<=');
}

function plugin_skillassist_check_config(): bool
{
    return true;
}
