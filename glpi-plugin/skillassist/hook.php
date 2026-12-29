<?php
/**
 * Установка/удаление skillassist: адрес ядра ассистента + список доступа панели.
 */

function plugin_skillassist_install(): bool
{
    $keys = ['assist_base_url', 'access_mode', 'access_groups', 'access_users', 'enabled'];
    $existing = Config::getConfigurationValues('plugin:skillassist', $keys);

    // Не-разрушающая установка: значения админа (URL и список доступа) не перетираем,
    // добавляем только отсутствующие ключи (важно для повторных установок/обновлений).
    $values = [];
    if (!isset($existing['assist_base_url']) || $existing['assist_base_url'] === '') {
        $values['assist_base_url'] = 'http://192.0.2.10:8777';
    }
    if (!isset($existing['enabled'])) {
        // мастер-выключатель панели: по умолчанию включена
        $values['enabled'] = '1';
    }
    if (!isset($existing['access_mode'])) {
        // по умолчанию панель никому не видна, пока админ не выберет группы/специалистов
        $values['access_mode'] = 'selected';
    }
    if (!isset($existing['access_groups'])) {
        $values['access_groups'] = '[]';
    }
    if (!isset($existing['access_users'])) {
        $values['access_users'] = '[]';
    }
    if ($values !== []) {
        Config::setConfigurationValues('plugin:skillassist', $values);
    }
    return true;
}

function plugin_skillassist_uninstall(): bool
{
    Config::deleteConfigurationValues('plugin:skillassist', [
        'assist_base_url', 'access_mode', 'access_groups', 'access_users', 'enabled',
    ]);
    return true;
}

function plugin_skillassist_upgrade(string $from_version): bool
{
    // Плагин не хранит схем; конфиг админа сохраняется (install() не-разрушающий).
    return true;
}
