#!/usr/bin/env bash
# Проверка эффекта оптимизации 2026-12 на проде (читает лог и SQLite, ничего не меняет).
# Время в логе — UTC (контейнер), поэтому окно считается в UTC.
# Запуск: bash scripts/check_prod_perf.sh [часов, по умолчанию 24]
H=${1:-24}
LOG=$(dirname "$0")/../logs-prod/assist_prod.log
SINCE=$(date -u -d "-${H} hours" '+%Y-%m-%d %H:%M')
echo "== прод, за последние ${H} ч (с ${SINCE}) =="
awk -v s="$SINCE" '$1" "$2 >= s' "$LOG" > /tmp/prod_perf_window.log
echo "поллер: успешных расчётов:      $(grep -c 'poller: #.* ->' /tmp/prod_perf_window.log)"
echo "поллер: needs_review:           $(grep -c 'needs_review (попытка' /tmp/prod_perf_window.log)"
echo "поллер: заявок с 3 попытками:   $(grep -c 'попытка 3/3' /tmp/prod_perf_window.log)"
echo "поллер: заявок с >3 попыток:    $(grep -oE 'poller: #[0-9]+ needs_review \(попытка [4-9]' /tmp/prod_perf_window.log | wc -l)  (ожидается 0, если текст не менялся)"
echo "LLM ok / ошибок:                $(grep -c 'LLM ok' /tmp/prod_perf_window.log) / $(grep -cE 'LLM (network error|HTTP)' /tmp/prod_perf_window.log)"
echo "LLM задержка p50/p90/max (с):"
grep -oE 'LLM ok [0-9.]+s' /tmp/prod_perf_window.log | grep -oE '[0-9.]+' | sort -n | awk '{a[NR]=$1} END{if(NR) printf "  %s / %s / %s (n=%d)\n", a[int(NR*0.5)+1], a[int(NR*0.9)+1], a[NR], NR}'
echo "ERROR в логе:                   $(grep -c ' ERROR ' /tmp/prod_perf_window.log)"
echo
echo "Главное: доля подсказок из кэша поллера (ожидается ≫ 0,2%, было 8 из 4098):"
echo "  смотреть events 'predicted' vs число 'poller: ... ->' — см. docs/PERF_TODO_2026-12.md, T1"
