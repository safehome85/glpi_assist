#!/bin/sh
# Вторая ночь этапа 2 (одноразовый cron 03:30 2026-12-04): комбинация и повторы. Прод и GLPI не трогает.
# combo = --k 10 --diverse --corr-boost 0 (с рассуждением и --nothink), затем повторы corr-0-r2, k10-diverse-r2.
# rules2 и resolve не гоняем. После 08:00 новые прогоны не стартуют.
cd /opt/glpi-assist || exit 1
if [ ! -f eval/silver/silver_v1.json ]; then echo "!! нет серебряного набора, выход"; exit 1; fi
run() {  # run <label> [флаги silver_eval...]
  if [ "$(date +%H%M)" -ge 0800 ] && [ "$(date +%H%M)" -lt 2000 ]; then echo "== SKIP $1 (после 08:00) $(date)"; return; fi
  echo "== eval $* $(date)"
  docker run --rm --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval \
    -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro deploy-assist-prod \
    python eval/silver_eval.py --label "$@" || echo "!! FAIL $1"
}
echo "== start $(date)"
run combo --k 10 --diverse --corr-boost 0
run combo-nothink --k 10 --diverse --corr-boost 0 --nothink
run corr-0-r2 --corr-boost 0
run k10-diverse-r2 --k 10 --diverse
# черновик отчёта (числа и попарные таблицы) — текст и вердикты дописываются вручную
docker run --rm --user $(id -u):$(id -g) -v $PWD/eval:/app/eval:ro -v $PWD/docs:/out deploy-assist-prod \
  python /app/eval/make_stage2_report.py --out /out/ACCURACY_STAGE2_REPORT_auto.md || echo "!! FAIL report"
docker run --rm -v $PWD/eval:/app/eval deploy-assist-prod chmod -R a+rwX /app/eval/silver
echo "== done $(date)"
