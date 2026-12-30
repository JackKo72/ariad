#!/usr/bin/env bash
# 정답지 학습 루프를 명령 4개로 돌린다. 레포 맨 위 폴더(~/ariad/ariad)에서 실행한다.
# 정답지 이름: <녹음>.answer.txt 또는 <녹음>_answer.txt, 오디오는 <녹음>.m4a/.wav (이름이 정확히 같아야 함)
#
#   bash scripts/asr_finetune/asr_loop.sh draft "음성 261011_092524" [화자수]
#       draft/음성 261011_092524.m4a -> draft/음성 261011_092524_whisper.txt
#       이름 대신 파일 경로도 됨. 띄어쓰기가 있으면 따옴표로 감싼다
#       학습한 모델이 있으면 그 모델로, 없으면 원본 faster-whisper(transcribe_for_review.py)로 전사
#   bash scripts/asr_finetune/asr_loop.sh draft-all
#       draft/ 의 오디오를 한 번에 전사. 이미 _whisper.txt 가 있거나 raw/ 에 정답지가 있는 녹음은 건너뜀
#   bash scripts/asr_finetune/asr_loop.sh pending
#       draft/ 에서 아직 raw/ 에 정답지가 없는 녹음과, 각각 오디오·_original.txt(삼성)·_whisper.txt 가 있는지 표시
#   bash scripts/asr_finetune/asr_loop.sh check
#       raw/ 의 정답지 형식 검사 + 음성 정렬 (run_all.sh STAGE 0). 정답지를 넣을 때마다
#   bash scripts/asr_finetune/asr_loop.sh train
#       학습해서 원본과 점수 비교 (STAGE 1). 평가 녹음은 raw/ 녹음의 30% 를 seed 로 무작위 선택
#       (SEED=42 기본: 같은 seed·같은 raw/ 면 같은 녹음 -> 실험끼리 같은 시험지. SEED=7 처럼 바꾸면 다른 녹음)
#       EVAL_FRAC=0.3 으로 비율, EVAL_SOURCES="이름1,이름2" 로 직접 지정도 가능
#   bash scripts/asr_finetune/asr_loop.sh final
#       점수가 좋아졌을 때 전체 데이터로 최종 학습 (STAGE 3). 이후 draft 는 이 모델을 씀
#       비교 리포트의 평가 녹음은 같은 OUT 의 train 때 고른 목록을 그대로 씀
#   GPU 메모리가 8GB 안팎이면 train/final 앞에 BATCH=2 GRAD_ACCUM=4 를 붙인다
#
# 용어 목록 (glossary_HL / glossary_core 연결)
#   bash scripts/asr_finetune/asr_loop.sh terms
#       <레포>/data/glossary (없으면 ~/ariad-data/glossary) 의 glossary_HL.tsv|.csv, glossary_core.tsv + raw/ 정답지 -> asr-gold/terms/{glossary.tsv,vocab.txt}
#       경로가 다르면 HL=/경로/glossary_HL_verified1227.csv CORE=/경로/glossary_core.tsv 를 앞에 붙인다
#       terms/ 가 있으면 check/train/final/draft 가 자동으로 그 목록을 쓴다. 정답지를 늘리면 다시 만든다
#   TERMS=base ...      terms/ 가 있어도 기존 손 목록으로 학습 (용어 인식률은 terms/ 목록으로 셈 -> 같은 잣대)
#   OUT=out/exp_a ...   결과 폴더를 따로 둔다 (실험 비교용, 기본 out)
#   bash scripts/asr_finetune/asr_loop.sh bench out/exp_base out/exp_terms
#       실험 폴더들의 stage1/stage2 점수를 한 표로 비교
#
# 데이터 폴더: 기본 <레포>/data/asr-gold (draft/, raw/, speakers.tsv, eval_sources.txt)
#              다른 곳이면 ASR_GOLD=/경로 bash ... 로 지정
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
SELF="$HERE/$(basename "$0")"
REPO=$(cd "$HERE/../.." && pwd)
GOLD=${ASR_GOLD:-$REPO/data/asr-gold}
# venv 를 켜지 않고 실행해도 레포의 apps/api/.venv 파이썬을 쓰게 한다 (run_all.sh 의 python 도 이걸 씀)
if [ -z "${VIRTUAL_ENV:-}" ] && [ -x "$REPO/apps/api/.venv/bin/python" ]; then
  export PATH="$REPO/apps/api/.venv/bin:$PATH"
fi
PY=${PY:-python}
CALLER=$PWD   # 상대 경로는 명령을 실행한 위치 기준
cd "$HERE"

# 용어 목록: asr-gold/terms/ 를 만들어 두었으면 그걸 쓴다 (사용자가 GLOSSARY/VOCAB 을 직접 주면 그대로)
# glossary 원본 위치: <레포>/data/glossary (git 에 안 올라감) 가 있으면 그곳, 없으면 ~/ariad-data/glossary
if [ -z "${GLOSSARY_DIR:-}" ]; then
  GLOSSARY_DIR=$HOME/ariad-data/glossary
  [ -d "$REPO/data/glossary" ] && GLOSSARY_DIR=$REPO/data/glossary
fi
if [ -z "${HL:-}" ]; then   # Excel 로 고친 HL 은 .csv 일 수 있다
  HL=$GLOSSARY_DIR/glossary_HL.tsv
  [ -e "$HL" ] || HL=$GLOSSARY_DIR/glossary_HL.csv
fi
CORE=${CORE:-$GLOSSARY_DIR/glossary_core.tsv}
TERMS_DIR=$GOLD/terms
if [ -s "$TERMS_DIR/glossary.tsv" ]; then
  if [ "${TERMS:-}" = base ]; then   # 비교 실험: 학습은 손 목록, 용어 인식률은 같은 terms/ 목록으로
    export GLOSSARY=${GLOSSARY:-glossary.tsv} VOCAB=${VOCAB:-vocab.txt} EVAL_GLOSSARY=${EVAL_GLOSSARY:-$TERMS_DIR/glossary.tsv}
  else
    export GLOSSARY=${GLOSSARY:-$TERMS_DIR/glossary.tsv} VOCAB=${VOCAB:-$TERMS_DIR/vocab.txt}
  fi
fi
VOCAB=${VOCAB:-vocab.txt}

# faster-whisper(CTranslate2)는 GPU에서 libcublas.so.12, libcudnn을 LD_LIBRARY_PATH로 찾는다.
# pip로 설치한 nvidia-cublas-cu12 / nvidia-cudnn-cu12 폴더를 python 실행 전에 경로에 넣는다
# (apps/api/app/providers/parallel_asr.py 의 _ensure_cuda_libs_on_path 와 같은 폴더).
cuda_libs() {
  local dirs
  dirs=$("$PY" - <<'EOF' 2>/dev/null || true
import importlib.util
out = []
for m in ("nvidia.cublas.lib", "nvidia.cudnn.lib"):
    try:
        s = importlib.util.find_spec(m)
    except Exception:
        s = None
    if s and s.submodule_search_locations:
        out += list(s.submodule_search_locations)
print(":".join(out))
EOF
)
  if [ -n "$dirs" ] && ls ${dirs//:/ } 2>/dev/null | grep -q 'libcublas.so.12'; then
    export LD_LIBRARY_PATH="$dirs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  else
    echo ">>> GPU용 libcublas.so.12를 찾지 못함. GPU에서 오류가 나면 먼저 설치하세요:"
    echo '    pip install nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"'
  fi
}
cuda_libs
# GPU 메모리 조각화로 생기는 out of memory 를 줄인다 (PyTorch 권장 설정)
export PYTORCH_CUDA_ALLOC_CONF=${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}

# run_all.sh 는 이 폴더의 raw/, speakers.tsv 를 읽으므로 데이터 폴더로 링크를 건다 (복사하지 않음)
link() {
  [ -e "$GOLD/$1" ] || { echo "없음: $GOLD/$1"; exit 1; }
  [ -L "$1" ] || [ -e "$1" ] || ln -s "$GOLD/$1" "$1"
}

need_gold() {
  compgen -G 'raw/*.txt' >/dev/null || { echo "정답지 없음: $GOLD/raw 에 <녹음>.answer.txt 와 오디오를 넣으세요" >&2; exit 1; }
}

# 평가 녹음 목록 (쉼표 구분). $1 에 OUT 을 주면 그 OUT 의 train 때 쓴 목록을 다시 쓴다 (final 용)
eval_sources() {
  if [ -n "${EVAL_SOURCES:-}" ]; then   # 직접 지정: 쉼표 앞뒤 공백만 정리 (이름 안 띄어쓰기는 살림)
    printf '%s' "$EVAL_SOURCES" | sed 's/[[:space:]]*,[[:space:]]*/,/g; s/^[[:space:]]*//; s/[[:space:]]*$//'
    return
  fi
  local r="${1:-}/stage1/best/result.json" prev=""
  if [ -n "${1:-}" ] && [ -s "$r" ]; then
    prev=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("eval_sources") or "")' "$r")
  fi
  if [ -n "$prev" ]; then
    echo "평가 녹음: $r 의 목록을 다시 씀 ($prev)" >&2
    echo "$prev"
  else
    "$PY" pick_eval.py --raw raw --frac "${EVAL_FRAC:-0.3}" --seed "${SEED:-42}"
  fi
}

# raw/ 에 이 녹음의 정답지가 있나 (이름이 정확히 같아야 함)
has_gold() {
  [ -e "$GOLD/raw/$1.answer.txt" ] || [ -e "$GOLD/raw/${1}_answer.txt" ] || [ -e "$GOLD/raw/$1.txt" ]
}

# transcribe_for_review.py 가 쓰는 sherpa-onnx 모델(apps/api/models, README 참고)이 다 있나
sherpa_models_ok() {
  (cd "$REPO/apps/api" && "$PY" -c "import sys; from app.providers.sherpa_onnx_asr import models_available as ok; sys.exit(0 if ok('$REPO/apps/api/models') else 1)") 2>/dev/null
}

# 오디오 1개 -> <같은 폴더>/<이름>_whisper.txt
# step4 는 전사 본문을 화면에도 찍으므로 버린다 (본문은 파일에만 남기고, 터미널·tee 로그에는 남기지 않음)
transcribe_one() {
  local audio=$1 name=$2 spk_n=${3:-}
  local out
  out="$(dirname "$audio")/${name}_whisper.txt"
  if [ -s out/current_model.txt ]; then
    model=$(cat out/current_model.txt)
    echo "=== 학습한 모델($model)로 전사: $name"
    "$PY" step4_transcribe.py --audio "$audio" --adapter "$model" --vocab "$VOCAB" --out "$out" >/dev/null || return 1
  elif ! sherpa_models_ok; then
    # apps/api/models(sherpa-onnx 화자분리 모델)를 안 받은 PC: 학습에 쓰는 원본 Whisper 로 전사 (화자 구분 없음)
    echo "=== 학습한 모델 없음, apps/api/models 도 없음 -> 원본 Whisper(openai/whisper-large-v3-turbo)로 전사: $name"
    "$PY" step4_transcribe.py --audio "$audio" --base openai/whisper-large-v3-turbo --vocab "$VOCAB" --out "$out" >/dev/null || return 1
  else
    echo "=== 학습한 모델이 아직 없음 -> 원본 faster-whisper로 전사: $name"
    spk=()
    [ -n "$spk_n" ] && spk=(--speakers "$spk_n")
    (cd "$REPO" && "$PY" scripts/transcribe_for_review.py "$audio" --out "$out" ${spk[@]+"${spk[@]}"}) || return 1
  fi
  echo ">>> $out"
}

case "${1:-}" in
  draft)
    arg=${2:?녹음 이름이나 파일 경로를 주세요 (예: draft "음성 261011_092524")}
    p=$arg; [ "${p#/}" = "$p" ] && p="$CALLER/$p"
    if [ -f "$p" ]; then                         # 파일 경로를 준 경우
      audio=$(cd "$(dirname "$p")" && pwd)/$(basename "$p")
      name=$(basename "$arg"); name=${name%.*}
    else                                         # 이름만 준 경우: draft/ 에서 찾는다
      name=$arg
      audio=$(ls "$GOLD/draft/$name".* 2>/dev/null | grep -v '\.txt$' | head -1 || true)
      [ -n "$audio" ] || { echo "오디오 없음: $GOLD/draft/$name.*"; exit 1; }
    fi
    transcribe_one "$audio" "$name" "${3:-}"
    ;;
  draft-all)
    done_n=0; skip_n=0; fail=()
    shopt -s nullglob nocaseglob
    for audio in "$GOLD"/draft/*.{m4a,wav,mp3,aac,flac,ogg}; do
      name=$(basename "$audio"); name=${name%.*}
      if [ -s "$GOLD/draft/${name}_whisper.txt" ]; then
        echo "--- 건너뜀(이미 전사함): $name"; skip_n=$((skip_n + 1)); continue
      fi
      if has_gold "$name"; then
        echo "--- 건너뜀(정답지 있음): $name"; skip_n=$((skip_n + 1)); continue
      fi
      if transcribe_one "$audio" "$name"; then done_n=$((done_n + 1)); else fail+=("$name"); fi
    done
    shopt -u nullglob nocaseglob
    echo "=== 전사 ${done_n}개, 건너뜀 ${skip_n}개, 실패 ${#fail[@]}개"
    for n in "${fail[@]+"${fail[@]}"}"; do echo "    실패: $n"; done
    [ ${#fail[@]} -eq 0 ]
    ;;
  pending)
    declare -A seen=()
    shopt -s nullglob
    for f in "$GOLD"/draft/*; do
      n=$(basename "$f")
      n=$(printf '%s' "$n" | sed -E 's/(_original|_whisper|_claude)\.txt$//; s/\.(answer\.txt|hl_candidates\.tsv)$//; s/\.(m4a|wav|mp3|aac|flac|ogg)$//I')
      seen[$n]=1
    done
    shopt -u nullglob
    left=0
    while IFS= read -r n; do
      [ -n "$n" ] || continue
      has_gold "$n" && continue
      a=X
      for e in m4a wav mp3 aac flac ogg M4A WAV MP3 AAC FLAC OGG; do [ -e "$GOLD/draft/$n.$e" ] && a=O; done
      o=X; [ -e "$GOLD/draft/${n}_original.txt" ] && o=O
      w=X; [ -e "$GOLD/draft/${n}_whisper.txt" ] && w=O
      echo "정답지 없음: $n   (오디오 $a, 삼성 original $o, whisper $w)"
      left=$((left + 1))
    done < <(printf '%s\n' "${!seen[@]}" | sort)
    echo "=== 남은 녹음 ${left}개 (whisper X 는 draft-all 로 전사)"
    ;;
  terms)
    "$PY" build_term_lists.py --hl "$HL" --core "$CORE" --gold "$GOLD/raw" --out_dir "$TERMS_DIR"
    ;;
  bench)
    shift
    [ $# -gt 0 ] || set -- out/exp_base out/exp_terms
    "$PY" bench_runs.py "$@"
    ;;
  check)
    link raw; link speakers.tsv; need_gold
    STAGE=0 bash run_all.sh
    ;;
  train)
    link raw; link speakers.tsv; need_gold
    ev=$(eval_sources)
    EVAL_SOURCES=$ev STAGE=1 bash run_all.sh
    ;;
  final)
    link raw; link speakers.tsv; need_gold
    ev=$(eval_sources "${OUT:-out}")
    EVAL_SOURCES=$ev STAGE=3 bash run_all.sh
    ;;
  *)
    sed -n 2,16p "$SELF"; exit 1
    ;;
esac
