#!/bin/bash
# Единый гейт качества GLPI-ассистента: pytest + JS-аудит + php -l.
# Запуск из корня репо: bash scripts/test_all.sh
# Код возврата != 0 → коммитить нельзя. Новая фича обязана добавлять тесты
# (см. docs/TEST-PLAN.md, раздел 6).
set -uo pipefail
cd "$(dirname "$0")/.."

FAILED=0
step() { echo; echo "━━ $1"; }

step "1/3 pytest (ядро)"
if env -u PYTHONPATH .venv/bin/python -m pytest -q; then
  echo "OK: pytest"
else
  echo "FAIL: pytest"; FAILED=1
fi

step "2/3 JS-аудит моста (tests/js/bridge-match-test.js)"
if node tests/js/bridge-match-test.js; then
  echo "OK: js-audit"
else
  echo "FAIL: js-audit"; FAILED=1
fi

step "3/3 php -l (плагин, через dev-glpi-1)"
PHP_FILES=(setup.php hook.php inc/access.php inc/proxy.php
           front/config.php public/js/boot.php public/js/manifest.php public/js/api.php)
PHP_FAIL=0
for f in "${PHP_FILES[@]}"; do
  if ! docker exec dev-glpi-1 php -l "/var/www/glpi/plugins/skillassist/$f" >/dev/null 2>&1; then
    echo "FAIL: php -l $f"; PHP_FAIL=1
  fi
done
if [ "$PHP_FAIL" -eq 0 ]; then
  echo "OK: php -l (${#PHP_FILES[@]} файлов)"
else
  FAILED=1
fi

echo
if [ "$FAILED" -eq 0 ]; then
  echo "✅ ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ"
else
  echo "❌ ЕСТЬ ПРОВАЛЫ — коммитить нельзя"
fi
exit $FAILED
