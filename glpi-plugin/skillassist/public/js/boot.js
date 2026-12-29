// glpi-assist boot.js — тонкий загрузчик (статический, в плагине, не меняется).
// Задача: подключить наш bridge.php (same-origin прокси ядра ассистента)
// и указать мосту, где лежит манифест (режим прокси плагина).
(function () {
    'use strict';
    if (window.__glpiSkillassistBooted) return;
    window.__glpiSkillassistBooted = true;

    var src = (document.currentScript && document.currentScript.src) || '';
    if (!src) {
        console.warn('[skillassist] не удалось определить URL boot.js — мост не подключён');
        return;
    }
    var dir = src.replace(/[^/]*$/, '');

    // Явные адреса для bridge.js (он в этом режиме не вычисляет их из своего src)
    window.__GLPI_ASSIST = { manifestUrl: dir + 'manifest.php' };

    var s = document.createElement('script');
    s.src = dir + 'bridge.php';
    s.async = true;
    (document.head || document.documentElement).appendChild(s);
})();
