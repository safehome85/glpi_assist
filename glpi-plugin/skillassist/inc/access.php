<?php
/**
 * Доступ к Skillassist: кому показывать панель.
 *
 * Режим задаётся админом на front/config.php:
 *  - 'selected' (по умолчанию): только выбранные пользователи и/или участники выбранных групп;
 *  - 'all': всем аутентифицированным пользователям GLPI.
 *
 * Проверка выполняется на сервере при КАЖДОЙ отдаче (boot.php и все прокси):
 * пользователь вне списка не получает даже загрузчик моста — панель у него не существует.
 * Группы: прямое членство (Group_User). Рекурсивные подгруппы не учитываются.
 */

if (!function_exists('skillassist_access_cfg')) {

    /** [режим, id групп, id пользователей] из конфига плагина. */
    function skillassist_access_cfg(): array
    {
        $cfg = Config::getConfigurationValues('plugin:skillassist', ['access_mode', 'access_groups', 'access_users']);
        $mode = (($cfg['access_mode'] ?? 'selected') === 'all') ? 'all' : 'selected';

        $groups = json_decode((string)($cfg['access_groups'] ?? '[]'), true);
        $users  = json_decode((string)($cfg['access_users'] ?? '[]'), true);

        return [
            $mode,
            array_map('intval', is_array($groups) ? $groups : []),
            array_map('intval', is_array($users) ? $users : []),
        ];
    }

    /**
     * Мастер-выключатель панели (аварийное отключение при конфликте/поломке).
     * '0' = панель выключена ДЛЯ ВСЕХ, независимо от режима и списков доступа.
     */
    function skillassist_enabled(): bool
    {
        $cfg = Config::getConfigurationValues('plugin:skillassist', ['enabled']);
        return ($cfg['enabled'] ?? '1') !== '0';
    }

    /**
     * Расширяет выбранные группы на все их подгруппы (рекурсивно вниз):
     * выбор родителя («ИТ») включает участников детей («ИТ → 1 линия»).
     * Читаем дерево glpi_groups (groups_id = родитель) одним запросом.
     */
    function skillassist_expand_groups(array $selected): array
    {
        static $expanded = null;
        if ($expanded !== null) {
            return $expanded;
        }
        $selected = array_values(array_unique(array_map('intval', $selected)));
        if (!$selected) {
            $expanded = [];
            return $expanded;
        }
        $children = [];
        try {
            global $DB;
            foreach ($DB->request(['FROM' => 'glpi_groups', 'FIELDS' => ['id', 'groups_id']]) as $g) {
                $pid = (int)($g['groups_id'] ?? 0);
                if ($pid > 0) {
                    $children[$pid][] = (int)$g['id'];
                }
            }
        } catch (Throwable $e) {
            $expanded = $selected; // дерево недоступно — работаем по прямому членству
            return $expanded;
        }
        $out = [];
        $stack = $selected;
        while ($stack) {
            $g = (int)array_pop($stack);
            if (isset($out[$g])) {
                continue;
            }
            $out[$g] = true;
            foreach ($children[$g] ?? [] as $c) {
                $stack[] = $c;
            }
        }
        $expanded = array_map('intval', array_keys($out));
        return $expanded;
    }

    /** Текущий пользователь допущен к панели? */
    function skillassist_user_allowed(): bool
    {
        if (!skillassist_enabled()) {
            return false; // мастер-выключатель: панель выключена для всех
        }
        $uid = Session::getLoginUserID();
        if (!$uid) {
            return false; // не аутентифицирован (страница логина, cron, CLI)
        }
        $uid = (int)$uid;

        [$mode, $groups, $users] = skillassist_access_cfg();
        if ($mode === 'all') {
            return true;
        }
        $groups = skillassist_expand_groups($groups); // родитель включает подгруппы
        if (in_array($uid, $users, true)) {
            return true;
        }
        if ($groups !== []) {
            foreach (Group_User::getUserGroups($uid) as $g) {
                if (isset($g['id']) && in_array((int)$g['id'], $groups, true)) {
                    return true;
                }
            }
        }
        return false;
    }

    /** Gate публичных скриптов плагина: выключено или не допущен — 403 и стоп. */
    function skillassist_guard(): void
    {
        if (!skillassist_enabled()) {
            http_response_code(403);
            header('Content-Type: text/plain; charset=utf-8');
            exit('skillassist: панель отключена администратором (Настройки → Плагины → Skillassist)');
        }
        if (!skillassist_user_allowed()) {
            http_response_code(403);
            header('Content-Type: text/plain; charset=utf-8');
            exit('skillassist: пользователь не включён в список доступа (Настройки → Плагины → Skillassist)');
        }
    }
}
