#!/usr/bin/env bash
# 전체 파이프라인.  raw/ 에  <이름>.<오디오확장자> + <이름>.txt (또는 <이름>.answer.txt)  쌍을 넣고 실행.
#
#   bash run_all.sh                                   # STAGE 0: 정답지 통합 + 정렬/조각 -> 검수
#   EVAL_SOURCES=0917,er_01 bash run_all.sh           # STAGE 0 + 의사 목소리 등록 조각(enroll/)
#   EVAL_SOURCES=0917,er_01 STAGE=1 bash run_all.sh   # 1단계(rich) + 2단계(용어)
#   EVAL_SOURCES=0917,er_01 STAGE=2 bash run_all.sh   # 2단계만 다시
#   EVAL_SOURCES=0917,er_01 STAGE=3 bash run_all.sh   # 최종: 전체 데이터로 재학습 + 녹음 전체에 적용(step6)
#   TARGET=plain ...                                  # 역할 태그 없이 글자만 학습 (비교용)
#   GLOSSARY=/경로/glossary.tsv VOCAB=/경로/vocab.txt ...   # 용어 목록을 바꿀 때 (기본: 이 폴더의 손 목록)
#   EVAL_GLOSSARY=/경로 ...                           # 용어 인식률만 이 목록으로 셈 (학습 목록이 다른 실행끼리 비교)
#   OUT=out/exp_a ...                                 # 결과 폴더 (기본 out). 실험을 나란히 돌릴 때
#   GPU 없으면: DEVICE=cpu ALIGN_MODEL=medium TRAIN_MODEL=openai/whisper-small BATCH=4 bash run_all.sh
set -euo pipefail
DEVICE=${DEVICE:-cuda}
ALIGN_MODEL=${ALIGN_MODEL:-large-v3}
TRAIN_MODEL=${TRAIN_MODEL:-openai/whisper-large-v3-turbo}
BATCH=${BATCH:-8}
GRAD_ACCUM=${GRAD_ACCUM:-1}   # GPU 메모리가 작으면 BATCH=2 GRAD_ACCUM=4 (한 번에 반영되는 양은 8과 같음)
STAGE=${STAGE:-0}
TARGET=${TARGET:-rich}
EVAL_ARG=()
[ -n "${EVAL_SOURCES:-}" ] && EVAL_ARG=(--eval_sources "$EVAL_SOURCES")
GLOSSARY=${GLOSSARY:-glossary.tsv}
VOCAB=${VOCAB:-vocab.txt}
EVAL_GLOSSARY=${EVAL_GLOSSARY:-$GLOSSARY}
OUT=${OUT:-out}
SEED=${SEED:-42}   # 같은 seed + 같은 데이터 = 같은 결과(가능한 범위에서). 다른 seed 로 다시 돌려 흔들림을 볼 수 있다
echo "=== 용어 목록: 학습 $GLOSSARY / 용어 인식률 $EVAL_GLOSSARY / 힌트 $VOCAB / 결과 $OUT / seed $SEED"
PROMPT="$(cat "$VOCAB")"

if [ "$STAGE" -le 0 ]; then
  for txt in raw/*.txt; do
    # 0917.txt / er_01.answer.txt / "0917 김영은 회진_answer.txt" -> 0917 / er_01 / "0917 김영은 회진"
    name=$(basename "$txt"); name=${name%.txt}; name=${name%.answer}; name=${name%_answer}
    audio=$(ls raw/"$name".* 2>/dev/null | grep -v '\.txt$' | head -1 || true)
    if [ -z "$audio" ]; then echo ">>> [$name] 같은 이름의 오디오가 없어 건너뜀 (raw/$name.m4a 등)"; continue; fi
    echo "=== [$name] STEP0 정답지 통합 (양식 자동 판별, 이름 -> 익명 코드)"
    python step0_normalize_gold.py "$txt" --name "$name" --speakers speakers.tsv --out work --write_txt
    echo "=== [$name] STEP2 정렬 + 조각내기 + 화자라벨(RTTM) + rich 라벨"
    python step2_align_and_chunk.py --audio "$audio" --utts "work/$name.utts.json" \
        --out data --name "$name" --model "$ALIGN_MODEL" --device "$DEVICE" --prompt "$PROMPT"
  done
  if [ -n "${EVAL_SOURCES:-}" ]; then
    echo "=== STEP5 의사별 목소리 등록 조각 (평가 녹음 제외) -> enroll/"
    python step5_voice_register.py --data data --speakers speakers.tsv --out enroll --eval_sources "$EVAL_SOURCES"
  else
    echo ">>> 목소리 등록 조각(STEP5)은 EVAL_SOURCES 를 지정해야 만듭니다 (평가 녹음을 등록에서 빼야 하므로)."
  fi
  echo ">>> work/*.gold.json 의 warnings, speakers.tsv 에 새로 추가된 이름, data/*.review.tsv 를 검수한 뒤 STAGE=1 로 다시 실행하세요."
  exit 0
fi

if [ "$STAGE" -le 2 ]; then
if [ "$STAGE" -le 1 ]; then
  echo "=== STEP3 / 1단계: 일반 적응 + 역할 태그/시간 (target=$TARGET)"
  python step3_train_whisper_lora.py --data "data/*.jsonl" --model "$TRAIN_MODEL" --batch "$BATCH" --grad_accum "$GRAD_ACCUM" --seed "$SEED" \
      --target "$TARGET" --glossary "$GLOSSARY" --eval_glossary "$EVAL_GLOSSARY" --lora_r 32 --lr 1e-4 --epochs 5 \
      ${EVAL_ARG[@]+"${EVAL_ARG[@]}"} --out "$OUT/stage1"
fi

echo "=== STEP3 / 2단계: 의학용어 강화 (1단계 어댑터에서 이어서, 용어 조각 3배, 낮은 lr)"
python step3_train_whisper_lora.py --data "data/*.jsonl" --model "$TRAIN_MODEL" --batch "$BATCH" --grad_accum "$GRAD_ACCUM" --seed "$SEED" \
    --target "$TARGET" --glossary "$GLOSSARY" --eval_glossary "$EVAL_GLOSSARY" --init_adapter "$OUT/stage1/best" --term_oversample 3 \
    --lr 3e-5 --epochs 2 ${EVAL_ARG[@]+"${EVAL_ARG[@]}"} --out "$OUT/stage2"

echo "=== 결과 비교"
for s in stage1 stage2; do echo "[$s]"; cat "$OUT/$s/best/result.json"; echo; done
# STAGE 1·2 는 점수 비교까지만. 최종 학습은 결과를 보고 STAGE=3 (asr_loop.sh final) 으로 따로 돌린다.
echo ">>> 점수가 좋아졌으면 최종 학습: STAGE=3 (asr_loop.sh final${OUT:+, 같은 OUT=$OUT})"
exit 0
fi

# ---------------------------------------------------------------------------
# STAGE 3: 최종 모델 + 실제 적용
#   1) stage1/stage2 중 채택할 쪽을 숫자로 고름 (용어 인식률이 오르고 CER 이 0.5%p 넘게 나빠지지 않거나,
#      용어는 같거나 낫고 CER 이 더 좋으면 stage2). 고른 쪽도 원본보다 CER 이 나쁘면 중단
#   2) 그 레시피(epoch = 평가에서 찾은 best_epoch)로 평가 녹음까지 전부 넣어 다시 학습 -> out/final
#   3) step6: 원본 vs 학습 모델 비교 리포트(평가 모델 기준) + 녹음 전체 정리된 전사본(final 기준)
# ---------------------------------------------------------------------------
read -r PICK E1 E2 < <(OUT="$OUT" python - <<'PY'
import json, os
o = os.environ["OUT"]
r1 = json.load(open(f"{o}/stage1/best/result.json"))
try:
    r2 = json.load(open(f"{o}/stage2/best/result.json"))
except FileNotFoundError:
    r2 = None
pick = "stage1"
if r2:
    t1, t2 = r1.get("finetuned_term_recall") or 0, r2.get("finetuned_term_recall") or 0
    # stage2 채택: 용어가 더 잘 들리고 CER 이 0.5%p 넘게 나빠지지 않거나,
    #              용어는 같거나 낫고 CER 이 더 좋을 때
    if (t2 > t1 and r2["finetuned_cer"] <= r1["finetuned_cer"] + 0.005) \
            or (t2 >= t1 and r2["finetuned_cer"] < r1["finetuned_cer"]):
        pick = "stage2"
# 학습 모델이 원본보다 못 받아쓰면 최종 학습·적용을 하지 않는다 (망가진 모델이 draft 에 쓰이지 않게)
best = r2 if pick == "stage2" else r1
if best["finetuned_cer"] > r1["baseline_cer"]:
    pick = "none"
print(pick, r1.get("best_epoch", 5), (r2 or {}).get("best_epoch", 2))
PY
)
echo "=== 채택: $PICK  (stage1 best_epoch=$E1, stage2 best_epoch=$E2)"
if [ "$PICK" = "none" ]; then
  echo "!!! 학습한 모델의 CER 이 원본보다 나쁨 -> 최종 학습·적용을 건너뜀. out/current_model.txt 도 바꾸지 않음."
  echo "    $OUT/stage1/best/result.json 의 baseline_cer / finetuned_cer 를 확인하세요."
  exit 1
fi
echo "=== STEP3 / 최종 학습: 평가 녹음까지 전부 사용"
python step3_train_whisper_lora.py --final --data "data/*.jsonl" --model "$TRAIN_MODEL" --batch "$BATCH" --grad_accum "$GRAD_ACCUM" --seed "$SEED" \
    --target "$TARGET" --glossary "$GLOSSARY" --lora_r 32 --lr 1e-4 --epochs "$E1" --out "$OUT/final_s1"
FINAL=$OUT/final_s1/best
if [ "$PICK" = "stage2" ]; then
  python step3_train_whisper_lora.py --final --data "data/*.jsonl" --model "$TRAIN_MODEL" --batch "$BATCH" --grad_accum "$GRAD_ACCUM" --seed "$SEED" \
      --target "$TARGET" --glossary "$GLOSSARY" --init_adapter "$OUT/final_s1/best" --term_oversample 3 \
      --lr 3e-5 --epochs "$E2" --out "$OUT/final_s2"
  FINAL=$OUT/final_s2/best
fi
mkdir -p out && echo "$FINAL" > out/current_model.txt   # asr_loop.sh draft 가 이 모델로 전사한다 (OUT 과 상관없이 out/ 에 기록)
echo "=== STEP6 실제 적용: 비교 리포트($PICK) + 녹음 전체 전사본($FINAL)"
python step6_apply_all.py --adapter "$FINAL" --compare_adapter "$OUT/$PICK/best" \
    --eval_sources "${EVAL_SOURCES:-}" --glossary "$EVAL_GLOSSARY" --vocab "$VOCAB" --out "$OUT/apply"
echo ">>> $OUT/apply/report/summary.txt (무엇이 좋아졌나), $OUT/apply/transcripts/ (정리된 전사본)"
