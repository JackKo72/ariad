=====================================================================
 ARIAD 음성 -> "구조화 가능한 문맥 전사" Whisper 학습 가이드  (v2)
=====================================================================

[한 줄 요약]
  Whisper가 글자만 받아쓰는 대신, 아래처럼 "누가(역할) · 언제(시간) · 무엇을" 함께 출력하도록 학습시킨다.
     <|0.24|>[doctor] 할돌 반 앰플 주고 온단세트론 두 번<|3.10|><|3.40|>[guardian] 언제 퇴원해요?<|4.90|>
  step4가 이 출력을 ARIAD의 세그먼트 JSON {start, end, role, text}으로 바꾼다.
  이후 단계(clinical_enrichment, structure_transcript)는 ARIAD에 이미 있는 LLM 단계가 맡는다.

[확인한 범위]
  STEP0 정답지 통합      : 두 양식의 합성 예시로 실행해서 확인함
  STEP2 rich 라벨 생성   : 가짜 정렬 시간으로 실행해서 확인함 (실제 Whisper 정렬은 아직 안 돌림)
  STEP3 role CER 지표    : torch 없이 함수만 꺼내서 확인함. 학습 루프 자체는 문법 검사만 함
  STEP4 rich -> 세그먼트 : 가짜 Whisper 출력으로 확인함
  STEP6 비교/전사본 정리 : 가짜 모델(정해진 출력)로 리포트·전사본 생성까지 확인함
  확인 못 함             : 실제 GPU 학습, 그리고 Whisper tokenizer가 <|1.00|>를 토큰 하나로 읽는지
                           (HF 접속이 막힌 환경이라 못 봄. step3가 시작할 때 검사하고, 안 되면 바로 멈춤)


---------------------------------------------------------------------
 0-a. 전체 흐름: 평가 -> 최종 학습 -> 실제 적용
---------------------------------------------------------------------
 ★ 학습과 적용은 다르다
   - 학습 (step3, run_all.sh STAGE 1~3) : 녹음 + "사람이 고친 정답지" 로 모델을 바꾼다. 모델이 좋아지는 건 여기서만.
   - 적용 (step6, step4)               : 학습된 모델로 받아쓰기만 한다. 아무리 돌려도 모델은 그대로다.
     정답지 없이 모델 자신의 출력으로 다시 학습하면 모델이 자기 실수까지 배우므로, 자동 재학습은 하지 않는다.

 ★ 모델을 계속 개선하는 반복 (데이터가 쌓일수록 좋아짐)
   1) 새 녹음을 step6 로 받아쓰기 -> transcripts/<녹음>.draft.answer.txt (초안)
   2) 사람이 초안을 듣고 고친다 (틀린 글자, 역할, 의사는 이름으로)        <- 처음부터 받아적는 것보다 훨씬 빠름
   3) 고친 파일을 raw/<녹음>.answer.txt, 녹음을 raw/<녹음>.m4a 로 넣는다
   4) run_all.sh 를 STAGE 0 -> 1 -> 3 순서로 다시 돌린다 -> 새 out/final_*
   5) 새 모델로 다음 녹음을 받아쓴다 (1로 돌아감)

 STAGE 1~2 는 "어떤 설정이 좋은지 고르는" 학습이다. 실제로 학습은 하지만, 평가 녹음은 일부러 빼고
 학습해서 처음 듣는 녹음에서 얼마나 잘 듣는지 점수를 잰다.
 STAGE 3 에서 그 설정 그대로 평가 녹음까지 전부 넣어 다시 학습하고(최종 모델), 그 모델을 실제 녹음에 적용한다.

   STAGE 0  정답지 통합 + 정렬 + 학습 조각                     -> data/
   STAGE 1  1단계 학습 (평가 녹음 제외)  -> 점수, best_epoch    -> out/stage1
   STAGE 2  2단계 용어 학습 (평가 녹음 제외)                    -> out/stage2
   STAGE 3  (1) stage1/2 중 채택: 용어 인식률↑ 이고 CER 이 0.5%p 넘게 나빠지지 않으면 stage2
            (2) 최종 학습: 전체 데이터, epoch = 평가에서 찾은 best_epoch -> out/final_s1(/s2)
            (3) step6 실제 적용
                - 비교 리포트: 원본 Whisper vs 학습 모델, 정답 조각마다   -> out/apply/report/
                  (공정하게 재려고 평가 녹음을 안 본 stage 모델로 비교)
                - 정리된 전사본: raw/ 의 녹음 전부를 최종 모델로          -> out/apply/transcripts/

 out/apply/report/summary.txt 에 들어가는 것
   - 녹음별·eval/train 별 CER (원본 -> 학습), 의학용어 인식률 (원본 -> 학습)
   - 학습 후 새로 알아듣게 된 용어 / 오히려 놓치게 된 용어 (횟수)
   - 더 잘 듣게 된 조각 상위 5개, 나빠진 조각: 정답 / 원본이 들은 글자 / 학습 모델이 들은 글자
   - compare.tsv 에 조각 전체 (엑셀로 열어서 delta 열로 정렬)
 out/apply/transcripts/<녹음>.txt
   [00:12] 의사   오늘 좀 어떠세요? 열은 없고요       <- 같은 역할이 이어 말한 건 한 덩어리
   [00:15] 보호자  언제 퇴원해요
   + <녹음>.segments.json (ARIAD 세그먼트 형식, 역할은 제안값)


---------------------------------------------------------------------
 0. 무엇을 Whisper에 학습시키고, 무엇은 시키지 않나
---------------------------------------------------------------------
 Whisper에 학습시키는 것 (오디오를 들어야만 알 수 있는 것)
   - 글자        : 병동 소음, 말투, 약어, 의학용어
   - 역할 태그   : [doctor] [patient] [guardian] [staff]  <- 목소리 + 말 내용으로 추정
   - 시간        : 덩어리마다 시작/끝 (Whisper가 원래 가진 시간 토큰 사용)
   - 화자 전환   : 태그가 바뀌거나 새 시간 덩어리가 시작되는 지점

 Whisper에 학습시키지 않는 것
   - "같은 사람인가"(의사1과 의사2 구분)
       -> 30초 조각 안에서는 일관되게 배울 수 없다. ARIAD의 화자분리(sherpa-onnx)가 A/B/C로 묶고,
          시간이 겹치는 정도로 합친다 (ARIAD parallel_asr.merge_turns_with_asr_segments와 같은 방식).
   - 약물/증상/계획 같은 임상 구조
       -> 2~3시간 녹음에는 구조 예시가 너무 적고, ARIAD 규칙상 모든 사실에 source_segment_id 근거가
          필요하다. 이건 전사 텍스트를 입력으로 받는 LLM 단계(structure_transcript, clinical_enrichment)가
          맡는다. Whisper는 그 LLM이 쓰기 좋은 입력(역할·시간이 붙은 원문)을 만드는 데까지 맡는다.

 역할 태그는 "제안값"이다. ARIAD 규칙(CLAUDE.md: 불확실한 화자 역할은 검토 필요)에 따라
 step4 출력은 role_source="whisper_tag"로 남기고, 의료진이 확인한 뒤에 확정한다.


---------------------------------------------------------------------
 1. 정답지에 꼭 들어가야 하는 것
---------------------------------------------------------------------
 양식은 두 가지 다 그대로 읽는다(아래 2절). 양식보다 "내용"이 중요하다.

 항목                  필수?   왜 필요한가                                   없으면
 ──────────────────────────────────────────────────────────────────────────────────────
 실제로 말한 그대로의 글자  필수    Whisper 글자 학습의 정답                       학습 불가
 줄마다 화자 표시         필수    역할 태그 학습, 화자분리 RTTM                    rich 학습에서 빠짐
 화자 -> 역할 대응        필수    [doctor]/[guardian] 태그 생성                   unknown -> rich에서 빠짐
   (역할 단어로 쓰거나, "이름:"으로 쓰면 자동으로 의사. 아래 "이름 규칙" 참고)
 시간 표시 (mm:ss)       강력권장  1~2분마다 하나. 긴 녹음 정렬의 기준점           정렬이 틀어질 위험 큼
 불확실 구간 표시         권장    noise/NOISE 줄은 학습에서 자동 제외             틀린 정답을 학습함
 겹친 발화 표시           권장    "이름1, 이름2:" -> overlap. 역할 학습에서 제외    역할 라벨 오염
 받아적기 끝 표시          권장    "이후 사용 안함" 뒤는 버림                       뒤쪽 정렬 실패
 주석은 괄호 안에          선택    Onda(Ondansetron) -> 괄호는 지우고 notes에 보관  괄호 글자를 말한 걸로 학습
 두 녹음을 이어 붙였으면    해당시  "-- ... 첫녹음 6분 1초" -> 이후 시간에 더함       뒤 녹음 시간이 전부 틀림

 이름 규칙 (목소리 등록용)
   - "이몽룡:", "홍길동 (04:47):" 처럼 사람 이름으로 적은 화자는 모두 의사로 본다.
   - 이름마다 고정 코드를 준다: speakers.tsv 순서대로 DR01, DR02, ...
     -> 어느 녹음에서 나와도 같은 코드. 나중에 목소리 등록(STEP5)에서 의사별 목소리를 모으는 기준이 된다.
   - 등록부(speakers.tsv)에 없는 이름이 나오면 의사로 보고 다음 번호(DR07 ...)로 자동 추가하고 경고를 낸다.
     의사가 아닌 사람(간호사 등)이면 speakers.tsv에서 역할만 고치면 된다. 코드는 바꾸지 않는다.
   - "의사:", "의사 2:"처럼 역할 단어만 쓴 화자는 누구인지 모르므로 그 녹음 안에서만 쓰는 코드(DOC1, DOC2)를
     받고, 목소리 등록에는 쓰지 않는다. 누구인지 알면 이름으로 적는 게 좋다.
   - 실명은 speakers.tsv에만 남는다. gold.json, jsonl, RTTM, enroll/ 폴더에는 코드만 들어간다.

 지켜야 할 받아적기 규칙
   - 들린 그대로 적는다 ("떠 봐봐", "할돌"). 표준어나 정식 약품명으로 고쳐 쓰지 않는다.
     정식명을 남기고 싶으면 괄호 주석으로: 할돌(haloperidol)
   - 같은 용어는 항상 같은 표기로 쓴다. 헷갈리면 glossary.tsv 기준으로 (블락/블록 혼용 X)
   - 안 들리면 지어내지 말고 noise로 표시한다.


---------------------------------------------------------------------
 2. 정답지 양식 통합 (STEP0)
---------------------------------------------------------------------
 지금 있는 두 양식

   [rounds] 회진 녹음 txt             |  [answer] ARIAD 케이스 answer.txt
   ──────────────────────────────── | ────────────────────────────────────
   홍길동: 안녕하세요                  |  의사: 안녕하세요 (00:03)
   ------01:39        (시간 = 구분선)  |  (mm:ss)는 줄 어디에 있어도 시간
   이몽룡 (04:47): 네                 |  의사 2: CT 찍어볼게요
   NOISE: ...                         |  noise 옆 침대 대화
   이몽룡, 환자: 네네  (겹침)          |  보호자분          (줄 전체 = 화자 헤더)
   이름 = 화자 -> speakers.tsv 필요     |  발화자 1: 이름 모르는 화자 (unknown)
                                      |  -- 주석, "첫녹음 6분 1초" = 시간 보정

 step0_normalize_gold.py가 양식을 자동 판별해서 하나의 gold.json으로 만든다.
   - 이름은 남기지 않는다. 홍길동 -> DR02 (고정), 보호자 -> GUARD1 (녹음 내) 처럼 코드로 바꾼다.
     (이름 <-> 코드 대응은 speakers.tsv 한 곳에만 둔다)
   - answer 양식에서도 "이몽룡: ..." 처럼 이름 + 콜론으로 쓰면 읽는다 (콜론이 있어야 화자로 봄)
   - 역할 이름은 ARIAD와 같다: doctor / patient / guardian / staff / unknown / background
   - "의사"와 "의사 1"은 같은 사람으로 본다 (ARIAD answer_to_transcript와 같은 규칙)
   - 줄 번호가 붙은 경고를 출력한다: 역할을 모르는 이름, 콜론 없는 화자 전환, 시간 표시 부족 등

 통합 정답지 (work/<이름>.gold.json)
   {"schema": "ariad-asr-gold/1", "recording": "0917", "source_format": "rounds",
    "speakers": {"DR02": "doctor", "GUARD1": "guardian"},
    "registered_speakers": ["DR02"],          <- 이름이 있던 사람 = 목소리 등록 대상
    "segments": [{"id": "seg_001", "speaker": "DOC1", "role": "doctor",
                  "text": "할돌 반 앰플 주고 Onda 두 번", "approx_start": 99.0,
                  "noise": false, "overlap": false, "notes": ["Ondansetron"]}, ...],
    "warnings": [...]}

 앞으로 새로 받아적을 때 권장 양식 (--write_txt로 생성되는 work/<이름>.unified.txt와 같은 모양)
   DR01 (00:03): 오늘 좀 어떠세요?
   GUARD1: 어제부터 말이 어눌해요.
   DR02 (00:40): CT 찍어볼게요
   DR01+겹침: 네네
   noise: 옆 침대 대화
   ※ 이 양식이 아니어도 된다. ARIAD answer 양식("의사:", "보호자:")으로 계속 써도 같은 결과가 나온다.
     answer 양식이 더 자연스러우면 그걸로 통일하는 걸 추천한다 (ARIAD 평가 스크립트와 같은 입력).


---------------------------------------------------------------------
 3. STEP별로 하는 일
---------------------------------------------------------------------
 [STEP0] step0_normalize_gold.py — 정답지 통합
   raw/<이름>.txt  ->  work/<이름>.gold.json + work/<이름>.utts.json (STEP2 입력)
   (1) 양식 판별: 줄 머리가 역할 단어면 answer, 구분선(------)이나 이름 라벨이 많으면 rounds
   (2) rounds는 기존 step1 파서를 그대로 쓰고, answer는 ARIAD answer_to_transcript 규칙으로 읽음
   (3) 화자 -> 코드/역할 부여, 겹침·noise 표시, 괄호 주석은 notes로

 [STEP2] step2_align_and_chunk.py — 정렬 + 조각 + 라벨 2종
   (1) 기존 Whisper로 단어별 시간을 얻고, 정답 글자와 맞춰 문장별 시작/끝 시간을 계산 (기존과 동일)
   (2) 25초 이하로 묶어서 wav로 저장. 아래는 버림: noise / 정렬 실패 / 받아적지 않은 말이 섞인 조각 (기존과 동일)
   (3) [신규] 역할 태그로 쓸 수 있는 문장(역할 확실, 겹침 없음)과 없는 문장은 다른 조각으로 나눔
       -> 미상 문장 하나 때문에 조각 전체가 rich 학습에서 빠지는 일을 막음
   (4) [신규] 조각마다 라벨 두 개를 jsonl에 저장
         text      : 글자만                                (plain target)
         text_rich : <|시작|>[역할] 글자<|끝|> ...           (rich target, 못 쓰는 조각은 null)
       같은 화자가 이어 말하면 한 덩어리, 화자가 바뀌면 새 덩어리. 시간은 조각 시작 기준, 0.02초 단위
   (5) 화자분리용 RTTM/UEM + turns.json (이름 대신 DR01 같은 코드로 저장됨)
       turns.json은 ARIAD 평가 스크립트의 ref 형식 {speaker, expected_role, start, end} (글자 없음)
   >>> review.tsv에서 kept=Y 조각 10~20개를 직접 들어볼 것. rich_ok 열도 추가됨

 [STEP3] step3_train_whisper_lora.py — 학습
   --target plain : 기존과 동일 (글자만)
   --target rich  : [신규]
     (1) tokenizer를 시간 예측 모드로 바꿈 (<|notimestamps|>를 빼고 시간 토큰을 정답에 포함)
     (2) text_rich가 있는 조각만 사용
     (3) 생성할 때도 return_timestamps=True
     (4) 지표 2개: cer      = 태그·시간을 지우고 글자만 비교 (plain과 같은 기준이라 서로 비교 가능)
                   role_cer = 역할별로 글자를 모아서 비교. 글자가 맞아도 역할이 틀리면 오답
     (5) out/<stage>/best/target.txt에 "rich"를 기록 -> step4가 이걸 보고 출력 해석 방식을 정함
   나머지(LoRA, 평가셋 분리, glossary 표기 통일, 용어 오버샘플링, best epoch 선택)는 기존과 동일

 [STEP5] step5_voice_register.py — 의사별 목소리 등록 조각   [신규]
   data/*.turns.json  ->  enroll/DR01/*.wav, enroll/manifest.json, enroll/summary.tsv
   (1) 등록 의사(DRxx)가 혼자 말한 구간만 고른다. 앞뒤 0.3초를 잘라 옆 사람 목소리가 섞이지 않게 함
   (2) 10초 이상 구간은 그대로(최대 30초), 짧은 구간(2초 이상)은 같은 녹음 안에서 이어 붙여 10초 이상으로
   (3) 의사마다 최대 5개, 여러 녹음에서 고르게 뽑음
   (4) 평가 녹음(EVAL_SOURCES)에서는 자르지 않는다 -> 같은 녹음으로 등록하고 평가하면 점수가 부풀려짐
   (5) 평가 녹음은 manifest.json에 넣는다. doctor = 그 녹음에서 가장 오래 말한 등록 의사
   ARIAD에서 바로 쓰기:
     MANIFEST=<경로>/enroll/manifest.json ENROLL_DIR=<경로>/enroll \
       apps/api/.venv/bin/python scripts/benchmark_doctor_enrollment.py
   조각이 3개 미만인 의사는 경고가 나온다. 그 의사는 녹음을 더 넣거나, ARIAD 권장대로
   실제 진료실 마이크로 혼자 말하는 10~30초 클립을 3~5개 따로 녹음해 enroll/DRxx/에 넣으면 된다.

 [STEP6] step6_apply_all.py — 실제 적용 (비교 리포트 + 정리된 전사본)   [신규]
   (A) data/*.jsonl 의 정답 조각을 원본 모델과 학습 모델로 각각 받아써서 정답과 비교
       - 같은 vocab 프롬프트를 두 모델에 똑같이 넣는다 (학습 효과만 보이게)
       - glossary 표기 통일 후 채점하되, 예시에는 모델이 실제로 낸 글자를 그대로 보여 줌
       - 조각마다 eval/train 표시. train 조각 개선은 학습 때 본 것이라 참고만
   (B) raw/ 의 모든 녹음(정답 없는 새 녹음 포함)을 최종 모델로 받아써서
       같은 역할이 1.5초 안에 이어 말한 세그먼트를 합치고 [시간] 역할 내용 으로 정리
   단독 실행:
     python step6_apply_all.py --adapter out/final_s2/best --compare_adapter out/stage2/best \
         --eval_sources 0917,er_01 --vocab vocab.txt
   새 녹음만 정리: raw/ 대신 --audio_dir 새녹음폴더 --skip_compare

 [STEP3 --final] 최종 학습   [신규]
   평가 녹음까지 전부 학습에 넣고, 평가 없이 --epochs 만큼만 학습한다.
   epoch 수는 앞선 평가 실행의 result.json "best_epoch"(평가 CER 이 가장 낮았던 epoch)을 쓴다.
   이 모델은 점수를 잴 데이터가 남지 않는다 -> 성능 숫자는 stage1/2 의 result.json 과 step6 리포트를 본다.

 [STEP4] step4_transcribe.py — 새 녹음 1개 전사 (step6 이 쓰는 load_asr / transcribe 함수가 여기 있음)
   rich 모델이면 출력을 ARIAD 세그먼트로 바꿔서 --json에 저장
     {"segments": [{"id","speaker": null,"role","role_confidence": null,"role_source": "whisper_tag",
                    "start","end","text"}]}
   - 태그 없는 덩어리는 앞 역할을 이어받음. 한 덩어리에 태그가 여러 개면 글자 수 비율로 시간을 나눔
   - speaker(A/B/C)는 비워 둠 -> ARIAD 화자분리 결과와 시간으로 합칠 때 채움


---------------------------------------------------------------------
 4. 학습 순서 (2~3시간 데이터 기준)
---------------------------------------------------------------------
 Phase 0. 데이터 준비 + 기준점  ──  학습 없음
   1) 녹음과 정답지를 전부 raw/에 넣는다. 오디오는 <이름>.m4a/.wav/.opus 등, 정답지는 <이름>.txt 또는 <이름>.answer.txt
   2) cp speakers.example.tsv speakers.tsv 후 의사 이름을 등록 (정답지에 새 이름이 나오면 의사로 자동 추가됨)
   3) bash run_all.sh  ->  STEP0 경고 확인 -> review.tsv 검수
   4) 평가용 녹음을 정한다: 전체의 15~20%, 녹음 파일 통째로. 날짜·환자·의사·양식이 섞이게.
      끝까지 학습에 넣지 않는다.

 Phase 1. 일반 적응 + 문맥(역할·시간)  ──  LoRA, target=rich
   목표: 병동 음향, 말투, 화자 전환, 역할 태그
   설정: large-v3-turbo + LoRA r=32, lr 1e-4, epoch 5
   명령: EVAL_SOURCES=<평가1>,<평가2> STAGE=1 bash run_all.sh
   판단:
     - cer        : baseline보다 상대적으로 10~30% 줄면 정상
     - role_cer   : cer과의 차이가 "역할을 틀려서 생긴 오류"다. 차이가 작을수록 좋음
                    (baseline은 태그를 모르므로 role_cer이 매우 높게 나오는 게 정상)
     - 비교 실행 권장: TARGET=plain STAGE=1 로 한 번 더 돌려서 cer을 비교한다.
       rich의 cer이 plain보다 확실히 나쁘면, 태그가 글자 학습을 방해하는 것이다.
       그때는 plain으로 1단계를 하고, 2단계부터 rich로 이어서 학습한다 (--init_adapter).

 Phase 2. 의학용어 강화  ──  1단계 어댑터에서 이어서
   설정: 용어가 들어간 조각 3배, lr 3e-5, epoch 2, 나머지 조각도 그대로 섞음(잊지 않게)
   준비: glossary.tsv를 실제 데이터에 나온 용어로 채운다
   판단: term_recall이 오르고 cer·role_cer이 나빠지지 않을 때만 stage2를 채택

 Phase 3. 학습 없이 덧붙이는 것 (언제든)
   - vocab.txt 프롬프트 (step4 --vocab), glossary 기반 오탈자 교정
   - 화자분리: ARIAD의 sherpa-onnx 결과와 Whisper 역할 태그를 시간으로 합친다.
     화자 클러스터(A/B/C)마다 그 안에 들어온 Whisper 태그로 다수결 -> 역할 제안 + 일치 비율을 confidence로.
     data/*.rttm은 화자분리 DER 평가에 그대로 쓸 수 있다.

 데이터가 적을 때 현실적인 기대치
   - 역할 태그: 의사(질문·지시) vs 환자/보호자(증상 호소)처럼 말 내용으로 구분되는 경우는 잘 배운다.
     환자와 보호자처럼 둘 다 증상을 말하는 경우는 자주 헷갈린다 -> 의료진 확인 단계가 꼭 필요하다.
   - 짧은 대답("네", "아니요")은 역할이 거의 랜덤이다. 화자분리 클러스터 다수결로 보정하는 게 맞다.


---------------------------------------------------------------------
 5. ARIAD에 붙이는 방법
---------------------------------------------------------------------
   녹음 ─┬─ Whisper(LoRA, rich) ──> [{start,end,role(제안),text}]  ─┐
         └─ sherpa-onnx 화자분리 ─> [{start,end,speaker A/B/C}]     ─┴─> 시간 겹침으로 합치기
                                                                         -> DiarizedSegment{speaker, role, start, end, text}
                                                                         -> 의료진 역할 확인 (PATCH /speaker-roles)
                                                                         -> clinical_enrichment / structure_transcript (LLM)
   - 연결 지점: apps/api/app/providers/parallel_asr.py의 ASR 워커(faster-whisper)
     학습한 어댑터를 쓰려면 merge 후 CTranslate2로 변환해야 faster-whisper에서 읽힌다:
       (1) step4처럼 PeftModel.merge_and_unload() 후 save_pretrained("merged")
       (2) ct2-transformers-converter --model merged --output_dir merged-ct2 --quantization float16
   - 태그 해석 코드(step4의 rich_to_segments)는 ARIAD 쪽에 옮기면 된다. 원하면 ARIAD task로 만들어 줄 수 있다.


---------------------------------------------------------------------
 6. 실행 명령 요약
---------------------------------------------------------------------
 pip install -r requirements.txt          (PyTorch는 GPU에 맞는 버전을 먼저 설치)

 bash run_all.sh                                         # STAGE 0: 정답지 통합 + 정렬 -> 검수
 EVAL_SOURCES=0917,er_01 bash run_all.sh                 # STAGE 0 + 목소리 등록 조각(enroll/)
 EVAL_SOURCES=0917,er_01 STAGE=1 bash run_all.sh         # 1단계(rich) + 2단계
 EVAL_SOURCES=0917,er_01 STAGE=3 bash run_all.sh         # 최종 학습 + 비교 리포트 + 녹음 전체 정리
 TARGET=plain EVAL_SOURCES=0917,er_01 STAGE=1 bash run_all.sh   # 비교용 plain

 python step4_transcribe.py --audio 새녹음.m4a --adapter out/stage2/best --vocab vocab.txt \
        --out 결과.txt --json 결과.segments.json

 정답지 하나만 변환해 보기:
 python step0_normalize_gold.py raw/0917.txt --speakers speakers.tsv --write_txt

 하드웨어: large-v3-turbo + LoRA는 VRAM 16GB 이상 권장 (batch 8).
           8~12GB면 BATCH=4 (+ step3 --grad_accum 4), 그보다 작으면 openai/whisper-small 또는 medium.


---------------------------------------------------------------------
 7. 자주 하는 실수 / 개인정보
---------------------------------------------------------------------
 - 평가 녹음이 학습에 섞임 -> 점수가 실제보다 훨씬 좋게 나옴
 - 정렬 검수를 건너뜀 -> 어긋난 조각을 학습해서 오히려 나빠짐
 - "참고:", "결론:"처럼 이름이 아닌 단어 뒤에 콜론을 쓰면 이름으로 읽혀 의사로 등록될 수 있음
   -> STEP0의 "새 이름" 경고와 speakers.tsv를 확인하고, 잘못 들어간 줄은 지울 것
 - 2단계를 용어 조각만으로 학습 -> 일반 문장 정확도가 떨어짐
 - epoch을 너무 많이 줌 -> 학습 문장을 외워서 엉뚱한 곳에 출력(환각)

 개인정보: gold.json에서 화자 이름은 코드로 바뀌지만, 대화 본문에 나오는 환자 이름("OOO님")은 그대로 남는다.
 학습된 모델이 그 이름을 외워서 출력할 수 있다. 데이터, 어댑터, 학습 로그(REF/HYP 출력 포함),
 speakers.tsv, enroll/(의사 목소리 원음)는 병원 내부에만 두고 외부 허브에 올리지 않는다.
 ARIAD repo에 커밋할 때도 raw/, work/, data/, out/, speakers.tsv는 제외한다 (ARIAD는 apps/api/data/를 gitignore함).
