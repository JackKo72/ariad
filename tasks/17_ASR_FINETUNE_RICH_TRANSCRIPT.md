# Task 17: 실제 녹음과 의사 정답지로 Whisper를 파인튜닝해 "역할·시간이 붙은 전사"를 만든다

## Outcome

의료진이 녹음과 정답지를 한 폴더에 넣고 명령 하나로 (1) Whisper LoRA를 학습하고, (2) 원본 대비 무엇이 좋아졌는지 리포트를 보고, (3) 새 녹음을 `[시간] 역할 내용`으로 정리된 전사본과 고쳐 쓸 수 있는 정답지 초안으로 받을 수 있다.

## Read first

- `docs/AI_PIPELINE.md` (ASR → Diarization → Role assignment 단계, 3. Speaker handling)
- `apps/api/app/providers/parallel_asr.py` (`merge_turns_with_asr_segments`: ASR 세그먼트와 화자 구간을 시간으로 합치는 방식)
- `apps/api/app/domain/models.py` (`DiarizedSegment`)
- `scripts/benchmark_doctor_enrollment.py` (ENROLL_DIR / MANIFEST 형식)
- 다른 브랜치의 `scripts/answer_to_transcript.py` (answer.txt 양식 규칙. STEP0이 같은 규칙으로 읽는다)
- `scripts/asr_finetune/README.txt` (전체 사용법)

## In scope

오프라인 학습 도구. 앱 코드(`apps/api`)는 바꾸지 않는다. 위치는 `scripts/asr_finetune/`.

- STEP0 `step0_normalize_gold.py`: 두 정답지 양식(회진 rounds txt / ARIAD answer.txt)을 자동 판별해 하나의 `gold.json`으로 바꾼다
  - `이름:`으로 적힌 화자는 의사로 보고, `speakers.tsv` 등록부의 고정 코드(DR01 …)를 준다. 새 이름은 의사로 자동 등록한다
  - 역할 단어만 적힌 화자는 녹음 안에서만 쓰는 코드(DOC1, GUARD1 …)를 받는다
  - 실명은 `speakers.tsv`에만 남는다. gold.json, jsonl, RTTM, turns.json, enroll/에는 코드만 들어간다
- STEP2 `step2_align_and_chunk.py`: 정답 글자와 기존 Whisper 단어 시간으로 정렬하고, 25초 이하 학습 조각을 만든다. 조각마다 라벨 2종을 둔다
  - `text`: 글자만
  - `text_rich`: `<|t0|>[doctor] 글자<|t1|>…` (역할 태그 + Whisper 시간 토큰). 겹친 발화·역할 미상 문장은 별도 조각으로 떼고 null
  - 화자 구간 `turns.json` (ARIAD ref 형식) / RTTM / UEM
- STEP3 `step3_train_whisper_lora.py`: Whisper + LoRA 학습
  - `--target plain|rich`
  - 지표: CER, role CER(역할까지 맞아야 정답), glossary 용어 인식률
  - 2단계(용어 오버샘플링), `--final`(평가 녹음까지 포함해 best_epoch만큼 재학습)
- STEP4 `step4_transcribe.py`: 단일 녹음 전사. rich 출력은 `DiarizedSegment` 모양으로 바꾼다(`speaker=null`, `role_source="whisper_tag"`)
- STEP5 `step5_voice_register.py`: 등록 의사(DRxx)의 단독 발화로 `enroll/<코드>/*.wav`와 `manifest.json`을 만든다. 평가 녹음은 등록에 쓰지 않는다
- STEP6 `step6_apply_all.py`: 학습 모델을 실제로 적용한다
  - 비교 리포트: 원본 vs 학습 모델, 조각별 정답 비교, 새로 알아듣게 된 용어, 나빠진 조각
  - 녹음별 정리된 전사본 + `draft.answer.txt`(사람이 고치면 다음 학습의 정답지가 됨)
- `run_all.sh`: STAGE 0(데이터) → 1·2(평가 녹음을 뺀 학습) → 3(최종 학습 + 적용)

## Out of scope

- `ParallelASRProvider`가 학습한 어댑터를 쓰도록 연결하는 일 (CTranslate2 변환, 설정 플래그). 다음 task로 한다
- Whisper 역할 태그와 sherpa-onnx 화자 구간을 합쳐 역할을 제안하는 앱 로직
- 모델 자신의 출력으로 자동 재학습하는 것 (자기 실수를 학습하므로 하지 않는다. 사람이 고친 정답지로만 학습한다)
- 임상 구조(약물/계획) 추출을 Whisper에 학습시키는 것 (LLM 단계의 일이다)
- 실제 녹음·정답지·실명을 repo에 넣는 것

## User flow

1. 의료진이 `raw/<녹음>.m4a` + `raw/<녹음>.txt`(또는 `.answer.txt`)를 넣고, `speakers.example.tsv`를 `speakers.tsv`로 복사해 의사 이름을 등록한다
2. `bash run_all.sh` → STEP0 경고와 `data/*.review.tsv`(정렬 검수표)를 확인한다
3. `EVAL_SOURCES=a,b STAGE=1 bash run_all.sh` → stage1/stage2를 학습하고 점수를 낸다
4. `EVAL_SOURCES=a,b STAGE=3 bash run_all.sh` → 최종 모델 학습, `out/apply/report/summary.txt`, `out/apply/transcripts/`
5. 새 녹음은 `step6_apply_all.py --audio_dir <폴더> --skip_compare`로 받아쓰고, `draft.answer.txt`를 고쳐 `raw/`에 넣은 뒤 1로 돌아간다

## Data/API contract

- `gold.json`: `{schema: "ariad-asr-gold/1", recording, source_format, speakers: {code: role}, registered_speakers: [code], segments: [{id, speaker, role, text, approx_start, noise, overlap, notes}], warnings}`
- role 값은 ARIAD와 같다: `doctor | patient | guardian | staff | unknown | background`
- `data/<녹음>.jsonl` 행: `{audio, text, text_rich|null, start, end, duration, source}`
- `data/<녹음>.turns.json`: `{segments: [{id, speaker, expected_role, start, end}]}` (`turns_from_fixture` 호환, 글자 없음)
- `<녹음>.segments.json`: `{segments: [{id, speaker: null, role, role_confidence: null, role_source: "whisper_tag", start, end, text}]}`
- 학습 결과 `out/<stage>/best/`: LoRA 어댑터, `base_model.txt`, `target.txt`, `result.json` (`best_epoch`, CER, role CER, term recall)

## Acceptance criteria

- 두 양식의 정답지가 같은 gold.json 구조로 변환된다
- 같은 의사 이름은 어느 녹음에서도 같은 DR 코드를 받는다. 새 이름은 의사로 등록되고 경고가 나온다
- gold.json(warnings 포함)·jsonl·turns.json·enroll/ 어디에도 실명이 없다
- 역할 미상 문장 하나 때문에 다른 문장이 rich 학습에서 빠지지 않는다
- 평가 녹음은 STAGE 1·2 학습과 STEP5 등록 조각에 들어가지 않는다
- 비교 리포트는 eval/train을 구분하고, 표기 통일 전 모델 출력을 그대로 보여 준다
- step6 초안(draft.answer.txt)은 STEP0으로 다시 읽힌다(왕복)
- 역할은 제안값으로만 남는다(`role_source`). 의료진 확인 전에는 확정이 아니다 (CLAUDE.md)

## Tests

- Unit: `apps/api/tests/test_asr_finetune_scripts.py` (합성 텍스트만. 양식 판별·이름 규칙·실명 미노출·rich 라벨·RTTM 제외 규칙·role CER·세그먼트 변환·초안 왕복·등록 조각 계획)
- Integration: 없음. torch/Whisper 가중치가 필요한 학습·추론 루프는 CI가 아니라 로컬 GPU에서 확인한다
- E2E: 없음
- AI eval: STEP3 `result.json`(eval 녹음 CER / role CER / term recall), STEP6 `summary.txt`
