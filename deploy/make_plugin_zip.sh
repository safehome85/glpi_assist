#!/bin/bash
# Собирает zip плагина для передачи админам GLPI: deploy/skillassist-<ver>.zip
set -euo pipefail
cd "$(dirname "$0")/../glpi-plugin"
VER=$(grep -oE '<num>[0-9.]+' skillassist/plugin.xml | head -1 | cut -d'>' -f2)
OUT="../deploy/skillassist-${VER}.zip"
LATEST="../deploy/skillassist-latest.zip"
rm -f "$OUT" "$LATEST"
zip -qr "$OUT" skillassist -x '*.DS_Store' -x '*__MACOSX*'
cp -f "$OUT" "$LATEST"
echo "OK: $OUT"
echo "OK: $LATEST"
unzip -l "$OUT" | tail -3
