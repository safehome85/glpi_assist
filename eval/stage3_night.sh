#!/bin/sh
# Ночные прогоны этапа 3 (ансамбль, одноразовый cron 03:30). Прод и GLPI не трогает; к шлюзу — только вызовы моделей.
# Все прогоны с настройками прода: --k 10 --diverse. После 08:00 новые не стартуют (SKIP в лог).
# Одновременных вызовов не больше ~4 «тяжёлых» (GLM с рассуждением): --workers подобран под состав прогона.
cd /opt/glpi-assist || exit 1
if [ ! -f eval/silver/silver_v1.json ]; then echo "!! нет серебряного набора, выход"; exit 1; fi
run() {  # run <label> [флаги silver_eval...]
  if [ "$(date +%H%M)" -ge 0800 ] && [ "$(date +%H%M)" -lt 2000 ]; then echo "== SKIP $1 (после 08:00) $(date)"; return; fi
  echo "== eval $* $(date)"
  docker run --rm --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval \
    -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro deploy-assist-prod \
    python eval/silver_eval.py --k 10 --diverse --label "$@" || echo "!! FAIL $1"
}
echo "== start $(date)"
run ens-glm-think     --ensemble 2 --sampler glm_think   --workers 2   # 3 вызова с рассуждением
run ens-deepseek-2    --ensemble 2 --sampler deepseek    --workers 4   # GLM + 2×DeepSeek
run ens-glm-nothink   --ensemble 2 --sampler glm_nothink --workers 3   # GLM(рассуждение) + 2 быстрые выборки GLM
run ens-deepseek-1    --ensemble 1 --sampler deepseek    --workers 4   # GLM + 1×DeepSeek
run base-k10-3                                                         # точка отсчёта, третий прогон (шум)
run ens-nothink-all   --nothink --ensemble 2 --sampler glm_nothink --workers 2   # как повёл бы себя интерактив
# сводка (числа, калибровка, попарно, примеры) — вердиты и текст пишутся вручную
docker run --rm --user $(id -u):$(id -g) -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro -v $PWD/docs:/out deploy-assist-prod \
  python /app/eval/make_stage3_report.py --out /out/ACCURACY_STAGE3_REPORT_auto.md || echo "!! FAIL report"
docker run --rm -v $PWD/eval:/app/eval deploy-assist-prod chmod -R a+rwX /app/eval/silver
echo "== done $(date)"
