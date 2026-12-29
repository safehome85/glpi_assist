#!/bin/sh
# Ночные прогоны этапа 2 (одноразовый cron 03:30, после baseline этапа 1). Прод не трогает, GLPI не трогает.
# Порядок: baseline-think-2 (шум) → 2.1 resolve → 2.2 k → 2.3 corr-boost → nothink-варианты лучших.
# Правило: не стартовать новые прогоны после 08:00 местного (утром шлюз нужен проду).
cd /opt/glpi-assist || exit 1
# Защита: ждём окончания ночного прогона этапа 1 (раз в минуту, максимум до 05:00 местного)
while pgrep -f eval/silver/night_run.sh >/dev/null 2>&1; do
  if [ "$(date +%H%M)" -ge 0500 ] && [ "$(date +%H%M)" -lt 2000 ]; then
    echo "!! night_run.sh всё ещё работает в 05:00, выход $(date)"; exit 1
  fi
  sleep 60
done
if [ ! -f eval/silver/silver_v1.json ]; then
  echo "!! нет серебряного набора, выход"; exit 1
fi
RES=eval/silver/results
run() {  # run <label> [флаги silver_eval...]
  if [ "$(date +%H%M)" -ge 0800 ] && [ "$(date +%H%M)" -lt 2000 ]; then echo "== SKIP $1 (после 08:00) $(date)"; return; fi
  echo "== eval $* $(date)"
  docker run --rm --env-file .env-prod ${RULES:+-e ASSIST_RULES_PATH=$RULES} -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval \
    -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro deploy-assist-prod \
    python eval/silver_eval.py --label "$@" || echo "!! FAIL $1"
}
best() {  # best <label1> <label2> ... → метка с максимальным top1 (по trend.jsonl)
  python3 - "$@" <<'PY'
import json, sys
rows = {}
for l in open("eval/silver/results/trend.jsonl", encoding="utf-8"):
    s = json.loads(l); rows[s["label"]] = s
c = [(rows[x]["top1_pct"], x) for x in sys.argv[1:] if x in rows]
print(max(c)[1] if c else "")
PY
}
echo "== start $(date)"
run baseline-think-2
# 2.4: правила, одобренные владельцем (отдельный файл; основной не тронут)
RULES=/app/data/rules/category_rules_stage2.txt
run rules2
RULES=
run resolve-0.6 --resolve
run resolve-0.8 --resolve --resolve-share 0.8
run k6 --k 6
run k8 --k 8
run k8-diverse --k 8 --diverse
run k10-diverse --k 10 --diverse
run corr-0.2 --corr-boost 0.2
run corr-0 --corr-boost 0
# --nothink — в самом конце (приоритет при нехватке времени до 08:00)
RULES=/app/data/rules/category_rules_stage2.txt
run rules2-nothink --nothink
RULES=
# nothink для лучших вариантов каждой задачи
B=$(best resolve-0.6 resolve-0.8)
case "$B" in resolve-0.6) run resolve-0.6-nothink --resolve --nothink;; resolve-0.8) run resolve-0.8-nothink --resolve --resolve-share 0.8 --nothink;; esac
B=$(best k6 k8 k8-diverse k10-diverse)
case "$B" in k6) run k6-nothink --k 6 --nothink;; k8) run k8-nothink --k 8 --nothink;; k8-diverse) run k8-diverse-nothink --k 8 --diverse --nothink;; k10-diverse) run k10-diverse-nothink --k 10 --diverse --nothink;; esac
B=$(best baseline-think corr-0.2 corr-0)
case "$B" in corr-0.2) run corr-0.2-nothink --corr-boost 0.2 --nothink;; corr-0) run corr-0-nothink --corr-boost 0 --nothink;; esac
# для 2.4: свежий черновик правил с учётом ошибок baseline (в отдельный файл, не затирая отданный на одобрение)
RB=$(ls -t $RES/*baseline-think.json 2>/dev/null | head -1)
docker run --rm --user $(id -u):$(id -g) --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro \
  -v $PWD/data-prod:/d:ro -v $PWD/data/rules:/app/data/rules:ro -v $PWD/docs:/out deploy-assist-prod sh -c \
  "mkdir -p /tmp/db && cp /d/prod_assist.sqlite3* /tmp/db/ && ASSIST_DATA_DIR=/d python eval/mine_pair_rules.py --db /tmp/db/prod_assist.sqlite3 --results /app/$RB --out /out/rules_draft_stage2_with_baseline.md" || echo "!! FAIL mine"
docker run --rm -v $PWD/eval:/app/eval deploy-assist-prod chmod -R a+rwX /app/eval/silver
echo "== done $(date)"
