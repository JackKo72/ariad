# Task 07: 로컬 의학용어 glossary를 ASR 후처리 후보 탐지와 (선택적) hotword에 연결

## Outcome

`ARIAD_GLOSSARY_DIR`에 glossary 폴더를 두면 다음이 가능해진다.
- `make compare-asr-accuracy` 결과에 "glossary 용어와 비슷한데 표기가 다른 구간" 후보가 `needs_review`로 표시된다.
- faster-whisper 엔진에 신경학 우선 hotword를 넣어 켠 경우와 끈 경우의 CER를 비교할 수 있다.

## Read first

- `docs/AI_PIPELINE.md` (ASR 단계 주 실패 원인: 의학용어)
- `docs/TESTING_AND_EVALS.md` (CER 우선, 합성 데이터만)
- `tasks/06_ASR_OUTPUT_VERIFICATION.md` 선택지 B (사전 기반 약명 후보: 원문을 덮어쓰지 않는 원칙)
- `apps/api/app/pipeline/medication_candidates.py`, `apps/api/app/providers/parallel_asr.py`
- glossary 형식: 저장소 밖 `~/ariad-data/glossary/README.md`

## 배경

- glossary는 교과서 색인(Harrison, 신경학 4판)에서 추출했다. 저작권 때문에 저장소 밖에 둔다.
- 사용하는 파일:
  - `glossary_core.tsv`: 1,403개
  - `hotwords_ranked.tsv`: 신경학 우선 순위. tier 1 신경학 한국어, tier 2 신경학 영어, tier 3 기타 신경학, tier 4 Harrison 주요 주제
- 저장소에는 형식만 맞춘 **합성 fixture glossary**(용어 10~20개)만 둔다.

## In scope

1. `app/pipeline/glossary.py`
   - `parse_glossary_tsv(text: str) -> Glossary`: 순수 함수. `needs_review=1` 행은 제외한다.
   - `load_glossary(dir: Path) -> Glossary | None`: 파일을 읽는 경계 함수. 폴더나 파일이 없으면 None을 돌려준다(기능 꺼짐).
   - `select_hotwords(glossary, max_chars: int) -> list[str]`: `hotword_rank` 순서로 글자 예산 안에서 자른다. Whisper 프롬프트 제한(약 224 토큰)을 넘지 않게 한다.
2. 후보 탐지: 기존 `find_medication_candidates(text, dictionary=...)`에 glossary 용어를 주입해 재사용한다. 새 매칭 알고리즘은 만들지 않는다. 사전이 15개에서 1,400개로 커지므로, 속도가 문제되면 길이 차이로 먼저 걸러내는 처리만 추가한다.
3. `ARIAD_GLOSSARY_DIR` 환경변수: `dependencies.py`에서 읽는다. 설정하지 않으면 지금과 똑같이 동작한다.
4. `scripts/compare_asr_accuracy.py`에 "Glossary term candidates (needs_review)" 섹션을 추가한다. 후보만 보여주고 아무것도 고치지 않는다.
5. faster-whisper hotword
   - `ARIAD_ASR_HOTWORDS=off|on`, **기본값 off**.
   - on이면 `select_hotwords()` 결과를 `model.transcribe(..., hotwords=...)`에 넘긴다.
   - transcribe 인자를 만드는 부분은 순수 함수로 빼서 테스트한다.

## Out of scope

- 전사 텍스트 자동 치환. 후보는 검토 대상일 뿐이다(CLAUDE.md: 입력에 없는 진단·약물 생성 금지).
- sherpa-onnx Whisper 경로의 hotword. 이 API에는 Whisper용 hotword 기능이 없다.
- clinical enrichment, UI에 후보를 보여주는 일. tasks/06에서도 UI가 없다는 제한을 이미 기록했다.
- 영어↔한국어 용어 연결(예: Headache↔두통).
- 실제 교과서 glossary 파일을 저장소에 커밋하는 일.

## Data/API contract

- 입력: glossary TSV. 열은 `term, lang, core, hotword_tier, hotword_rank, needs_review, ...`
- `Glossary`: `terms: tuple[str, ...]`(core이면서 검수 완료), `hotwords_ranked: tuple[str, ...]`
- 후보 출력은 `MedicationNameCandidate`와 같은 형식이다(구간, 제안 용어, 유사도, 토큰 위치).
- 오류 처리
  - 파일이 없으면 기능을 끄고 시작 시 경고를 한 번 남긴다. 로그에는 경로만 남기고 용어 내용은 남기지 않는다.
  - 형식 오류는 `GLOSSARY_INVALID` error code로 알린다.

## Acceptance criteria

- `ARIAD_GLOSSARY_DIR`를 설정하지 않으면 기존 테스트가 모두 그대로 통과한다(mock 모드 기본 유지).
- glossary와 정확히 일치하는 구간은 후보가 되지 않는다. 비슷한 구간만 후보가 된다.
- 어떤 경로에서도 전사 원문이 바뀌지 않는다.
- `needs_review=1`인 용어는 후보 사전에도 hotword에도 들어가지 않는다.
- hotword는 기본 off이고, on이어도 글자 예산을 넘지 않는다.
- hotword on/off 비교에서 **말하지 않은 용어가 전사에 나타나는지**(프롬프트로 인한 환각)를 따로 보고한다.

## Tests

- Unit
  - `parse_glossary_tsv`: 정상, `needs_review` 제외, 열 누락 시 오류
  - `select_hotwords`: 순위 순서, 예산 자르기, 빈 glossary
  - glossary 사전으로 후보 탐지
  - transcribe 인자 빌더: on/off
- Integration: 환경변수가 없으면 기존 흐름이 그대로인지 확인한다.
- Eval
  - 합성 신경학 대화 fixture에서 hotword on/off별 CER, 용어 exact match, 말하지 않은 용어 출현 수를 잰다.
  - 이 컨테이너에는 GPU와 모델이 없어 실측은 사용자 하드웨어에서 한다.

## 남은 위험

- hotword 프롬프트는 Whisper가 말하지 않은 용어를 쓰게 만들 수 있다. 실측 전까지 기본 off로 둔다.
- 색인 쪽수 참조가 많다고 진료 대화에 자주 나온다는 뜻은 아니다. 순위는 실제 사용으로 조정해야 한다.
- OCR 오류 중 두 번 모두 같은 글자로 틀린 것은 검수 전까지 core에 남아 있을 수 있다.
