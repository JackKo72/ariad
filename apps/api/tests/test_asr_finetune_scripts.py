"""tasks/17_ASR_FINETUNE_RICH_TRANSCRIPT.md: pure-function tests for the
scripts/asr_finetune pipeline (answer-sheet unification, doctor-name
registry, rich target labels, voice-register clip planning, draft answer
round trip). Synthetic text only (CLAUDE.md) -- no audio, no torch, no
Whisper weights; the training/inference loops themselves are exercised
locally on a GPU, not in CI."""

import ast
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
FINETUNE_DIR = REPO_ROOT / "scripts" / "asr_finetune"
sys.path.insert(0, str(FINETUNE_DIR))

import step0_normalize_gold as step0  # noqa: E402
import step2_align_and_chunk as step2  # noqa: E402
import step5_voice_register as step5  # noqa: E402

ROUNDS = """------00:05
홍길동: 안녕하세요 열 나요?
환자: 아니요 괜찮아요.
이몽룡 할돌 반 앰플 주고 Onda(Ondansetron) 두 번.
임꺽정 (01:10): 네 알겠습니다.
NOISE: 웅성웅성
홍길동, 환자 (02:00): 네네
보호자: 언제 퇴원해요?
이후 사용 안함
홍길동: 버려져야 함
"""

ANSWER = """-- 첫 녹음
이몽룡: 오늘 좀 어떠세요? (00:03)
보호자분
어제부터 말이 어눌해요.
의사 2: CT 찍어볼게요 (00:40)
noise 옆 침대 대화
-- 여기서부터 두번째 녹음, 첫녹음 6분 1초
환자: 머리 아파요 (00:10)
"""


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "speakers.tsv"
    path.write_text("홍길동\t의사\tDR01\n이몽룡\t의사\n", encoding="utf-8")
    return step0.SpeakerRegistry(path), path


def _load_functions(path: Path, names: set[str], assigns: set[str] = frozenset()) -> dict:
    """Pull pure functions out of a module whose top level imports torch."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in names)
            or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in assigns)]
    ns = {"re": re}
    exec(compile(ast.Module(body, []), str(path), "exec"), ns)
    return ns


def test_rounds_format_names_are_doctors_with_stable_codes(registry):
    reg, path = registry
    gold = step0.to_gold(ROUNDS, "auto", "r01", reg)
    reg.save()
    assert gold["source_format"] == "rounds"
    by_text = {s["text"]: s for s in gold["segments"]}
    assert by_text["안녕하세요 열 나요?"]["speaker"] == "DR01"
    # registered name without a colon is still a speaker; empty code column gets filled
    assert by_text["할돌 반 앰플 주고 Onda 두 번."]["speaker"] == "DR02"
    # unknown name -> doctor, next fixed code, written back to the registry
    assert by_text["네 알겠습니다."]["role"] == "doctor"
    assert by_text["네 알겠습니다."]["speaker"] == "DR03"
    assert "임꺽정\t의사\tDR03" in path.read_text(encoding="utf-8")
    assert by_text["네네"]["overlap"] is True
    assert by_text["웅성웅성"]["noise"] is True
    assert "버려져야 함" not in by_text
    assert gold["registered_speakers"] == ["DR01", "DR02", "DR03"]


def test_answer_format_roles_names_offsets(registry):
    reg, _ = registry
    gold = step0.to_gold(ANSWER, "auto", "er_01", reg)
    assert gold["source_format"] == "answer"
    segs = gold["segments"]
    assert [s["speaker"] for s in segs] == ["DR02", "GUARD1", "DOC1", "BG", "PT1"]
    assert segs[0]["approx_start"] == 3
    assert segs[-1]["approx_start"] == 6 * 60 + 1 + 10   # "첫녹음 6분 1초" offset
    assert segs[3]["noise"] is True


def test_gold_never_contains_real_names(registry):
    reg, _ = registry
    text = repr(step0.to_gold(ROUNDS, "auto", "r01", reg)) + repr(step0.to_gold(ANSWER, "auto", "e", reg))
    for name in ("홍길동", "이몽룡", "임꺽정"):
        assert name not in text


def test_role_word_one_equals_bare_role(registry):
    reg, _ = registry
    coder = step0.SpeakerCoder(reg)
    assert coder.code("의사") == coder.code("의사 1")
    assert coder.code("의사 2")[0] != coder.code("의사")[0]


def _aligned_units(utts):
    units = step2.split_sentences(utts)
    t = 1.0
    for u in units:
        d = 0.2 * len(u["text"])
        u.update(start=t, end=t + d, coverage=1.0)
        t += d + 0.4
    return units


def test_rich_target_and_unknown_speaker_isolated(registry):
    reg, _ = registry
    gold = step0.to_gold("의사: 오늘 좀 어떠세요?\n보호자: 어제부터요.\n발화자 1: 저기요\n의사: 네", "answer", "x", reg)
    units = _aligned_units(step0.gold_to_utts(gold))
    _, chunks = step2.make_chunks(units, [], max_sec=25)
    assert [c["rich_ok"] for c in chunks] == [True, False, True]
    rich = step2.rich_text(chunks[0]["units"], chunks[0]["start"] - 0.25)
    assert re.fullmatch(r"<\|\d+\.\d\d\|>\[doctor\] 오늘 좀 어떠세요\?<\|\d+\.\d\d\|>"
                        r"<\|\d+\.\d\d\|>\[guardian\] 어제부터요\.<\|\d+\.\d\d\|>", rich)


def test_rttm_turns_exclude_overlap_and_noise(registry, tmp_path):
    reg, _ = registry
    units = _aligned_units(step0.gold_to_utts(step0.to_gold(ROUNDS, "rounds", "r01", reg)))
    step2.write_speaker_files(units, "r01", tmp_path)
    import json
    turns = json.loads((tmp_path / "r01.turns.json").read_text(encoding="utf-8"))["segments"]
    assert {t["speaker"] for t in turns} == {"DR01", "PT1", "DR02", "DR03", "GUARD1"}
    assert all(t["speaker"] != "BG" for t in turns)


def test_role_cer_counts_wrong_role_as_error():
    ns = _load_functions(FINETUNE_DIR / "step3_train_whisper_lora.py",
                         {"strip_tags", "norm", "by_role", "role_cer"}, {"PUNCT_RE", "TS_TOKEN_RE", "ROLE_TAG_RE"})
    jiwer = pytest.importorskip("jiwer")
    ns["jiwer"] = jiwer
    ref = "[doctor] 오늘 좀 어떠세요? [guardian] 어제부터 말이 어눌해요."
    assert ns["role_cer"]([ref], [ref]) == 0
    swapped = "[guardian] 오늘 좀 어떠세요? [doctor] 어제부터 말이 어눌해요."
    assert ns["role_cer"]([ref], [swapped]) > 0.9
    assert ns["norm"]("<|0.00|>[doctor] 오늘 좀<|1.20|>") == "오늘좀"


def test_rich_output_to_ariad_segments():
    ns = _load_functions(FINETUNE_DIR / "step4_transcribe.py", {"rich_to_segments"}, {"ROLE_SPLIT_RE"})
    segs = ns["rich_to_segments"]([
        {"timestamp": (0.0, 2.4), "text": "[doctor] 오늘 좀 어떠세요?"},
        {"timestamp": (2.8, 5.0), "text": " 어제부터요 [guardian] 말이 어눌해요"},
    ])
    assert [s["role"] for s in segs] == ["doctor", "doctor", "guardian"]
    assert all(s["role_source"] == "whisper_tag" and s["speaker"] is None for s in segs)
    assert segs[1]["end"] == segs[2]["start"]


def test_role_tag_tokens_are_released_from_whisper_suppress_list():
    """Whisper suppresses '[' and ']' by default; a rich model must be able to emit [doctor]."""
    ns = _load_functions(FINETUNE_DIR / "step4_transcribe.py", {"allow_role_tags"}, {"ROLE_NAMES"})
    vocab = {"[": 58, "]": 60, " [": 685}

    class FakeTokenizer:  # '[doctor]' -> '[' 'doctor' ']' ; ' [doctor]' -> ' [' 'doctor' ']'
        def __call__(self, text, add_special_tokens=False):
            pieces = re.findall(r" ?\[|\]|[a-z]+", text)
            return type("Enc", (), {"input_ids": [vocab.setdefault(p, 1000 + len(vocab)) for p in pieces]})()

    class Cfg:
        suppress_tokens = [1, 58, 60, 90, 685]

    cfg = Cfg()
    assert ns["allow_role_tags"](cfg, FakeTokenizer()) == [58, 60, 685]
    assert cfg.suppress_tokens == [1, 90]  # 다른 기호는 그대로 막아 둠
    cfg.suppress_tokens = None
    assert ns["allow_role_tags"](cfg, FakeTokenizer()) == [] and cfg.suppress_tokens == []


def test_draft_answer_round_trips_into_gold(registry):
    ns = _load_functions(FINETUNE_DIR / "step6_apply_all.py", {"mmss", "draft_answer"}, {"DRAFT_ROLE"})
    draft = ns["draft_answer"]([{"role": "doctor", "start": 3.2, "text": "오늘 좀 어떠세요?"},
                                {"role": "guardian", "start": 65, "text": "언제 퇴원해요"},
                                {"role": None, "start": 70, "text": "네네"}])
    reg, _ = registry
    gold = step0.to_gold(draft, "auto", "d", reg)
    assert [(s["role"], s["approx_start"]) for s in gold["segments"]] == \
        [("doctor", 3), ("guardian", 65), ("unknown", 70)]


def test_voice_register_trims_and_merges_short_turns():
    turns = [{"speaker": "DR01", "start": 0, "end": 14}, {"speaker": "PT1", "start": 14.2, "end": 18},
             {"speaker": "DR01", "start": 18.3, "end": 23}, {"speaker": "DR01", "start": 30, "end": 37}]
    spans = step5.solo_turns(turns, "DR01", trim=0.3)
    assert spans[0] == (0.3, 13.7)
    clips = step5.plan_clips(spans, min_sec=10, max_sec=30, min_piece=2)
    assert len(clips) == 2
    assert clips[0] == [(0.3, 13.7)]
    assert sum(e - s for s, e in clips[1]) >= 10


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "utf-8", "cp949"])
def test_read_text_any_accepts_common_korean_windows_encodings(tmp_path, encoding):
    """메모장/Excel에서 저장한 정답지(UTF-16, BOM UTF-8, CP949)도 STEP0이 읽는다."""
    text = "의사: 오늘 어떠세요? (00:15)\n환자: 손이 떨려요.\n"
    path = tmp_path / "sample_answer.txt"
    path.write_bytes(text.encode(encoding))
    assert step0.read_text_any(path) == text


HEADER_ANSWER = """이몽룡 (00:07)
9월 9일 얼마 안 됐네?

홍길동 (00:09)
네.

이몽룡 (00:10)
오늘이 며칠이더라?
CSF 태핑 했고

보호자: 언제 퇴원해요?
그래요 (00:30)
"""

HEADER_SAMSUNG = """홍길동 의사: 00:01
오른손이 떨려요?

환자: 00:07
네 3월부터요

환자00:28
가만히 있으면 떨려요

김철수 의사 00:40
MRI 찍을게요
"""


def test_header_line_then_text_is_read_as_one_utterance(registry):
    """'이름 (mm:ss)' 줄 다음 줄에 발화가 오는 양식: 앞부분을 버리지 않는다."""
    reg, _ = registry
    gold = step0.to_gold(HEADER_ANSWER, "auto", "h", reg)
    segs = [(s["speaker"], s["text"], s["approx_start"]) for s in gold["segments"]]
    assert segs[0] == ("DR02", "9월 9일 얼마 안 됐네?", 7)
    assert segs[1] == ("DR01", "네.", 9)
    assert segs[2][1] == "오늘이 며칠이더라? CSF 태핑 했고" and segs[2][2] == 10
    assert segs[3][0].startswith("GUARD")
    # 등록되지 않은 짧은 본문 + 시간은 새 화자로 만들지 않는다
    assert all("그래요" not in c for c in reg.people)
    assert not [w for w in gold["warnings"] if "화자 라벨 전" in w and "line 1:" in w]


def test_samsung_style_name_role_time_headers(registry):
    """'이름 의사: 00:01' / '환자00:28' 줄: 이름은 등록 코드, 숫자가 이름에 붙지 않는다."""
    reg, _ = registry
    gold = step0.to_gold(HEADER_SAMSUNG, "auto", "s", reg)
    segs = [(s["speaker"], s["role"], s["text"], s["approx_start"]) for s in gold["segments"]]
    assert segs[0] == ("DR01", "doctor", "오른손이 떨려요?", 1)
    assert segs[1][1:] == ("patient", "네 3월부터요", 7)
    assert segs[2][1:] == ("patient", "가만히 있으면 떨려요", 28)
    assert segs[3][1] == "doctor" and segs[3][3] == 40      # 새 이름 + 역할 단어
    assert not [w for w in gold["warnings"] if "역할을 모름" in w]


# --- glossary_HL / glossary_core -> 학습·전사용 용어 목록 (build_term_lists.py, bench_runs.py) ---
import build_term_lists as btl  # noqa: E402
import bench_runs  # noqa: E402

HL_ROWS = [  # 합성 예시
    {"asr_form": "기관사건", "canonical": "기관삽관", "action": "fix_asr", "hotword": "1", "verified": "1"},
    {"asr_form": "엘튜브", "canonical": "L-tube", "action": "keep", "hotword": "1", "verified": "1"},
    {"asr_form": "바이탈", "canonical": "vital sign", "action": "keep", "hotword": "0", "verified": "1"},
    {"asr_form": "노티", "canonical": "notify", "action": "keep", "hotword": "1", "verified": "0"},
]
CORE_ROWS = [{"term": t} for t in ("Delirium", "CT", "Amyloidosis", "섬망", "관", "infection")]
GOLD = "홍길동: 기관삽관 바로 해야 돼요. Delirium 이고 섬망 있어요. 엘튜브 낀 거. Infection 은 아니고 관 빼요."
BASE_GLOSSARY = "# 주석\n할돌\tHaldol\nCT\t씨티\n"
BASE_VOCAB = "신경과 회진. 할돌, CT."


def _build():
    return btl.build(BASE_GLOSSARY, BASE_VOCAB, HL_ROWS, CORE_ROWS, GOLD)


def test_term_lists_never_include_misrecognised_forms():
    glossary, vocab, _ = _build()
    assert "기관사건" not in glossary and "기관사건" not in vocab  # 오인식은 정답 표기로만
    assert "기관삽관" in glossary.splitlines() and "기관삽관" in vocab
    assert "엘튜브" in glossary.splitlines() and "L-tube" not in glossary  # keep 은 들리는 표기
    assert "노티" not in glossary  # verified=0 은 제외


def test_term_lists_core_only_when_in_gold_and_no_new_variants():
    glossary, _, summary = _build()
    lines = glossary.splitlines()
    assert "Delirium" in lines and "섬망" in lines and "infection" in lines
    assert "Amyloidosis" not in lines  # 정답지에 없음
    assert "관" not in lines  # 한 글자 한글은 제외
    assert lines.count("CT") == 0  # 기존 손 목록에 이미 있음 (CT\t씨티 줄은 그대로)
    assert "CT\t씨티" in lines and "할돌\tHaldol" in lines
    added = lines[lines.index(BASE_GLOSSARY.splitlines()[-1]) + 1:]
    assert all("\t" not in ln for ln in added)  # 새 용어에는 변형(바꿔치기)을 붙이지 않음
    assert summary == {"hl": 3, "hl_verified": 3, "core": 3, "core_total": 6, "hints": 2}


def test_term_lists_hints_only_hotwords_without_duplicates():
    _, vocab, _ = _build()
    assert vocab.strip() == "신경과 회진. 할돌, CT, 기관삽관, 엘튜브."
    assert "바이탈" not in vocab  # hotword=0


def test_term_lists_output_loads_in_step3(tmp_path):
    ns = _load_functions(FINETUNE_DIR / "step3_train_whisper_lora.py", {"load_glossary"}, set())
    glossary, _, _ = _build()
    p = tmp_path / "glossary.tsv"
    p.write_text(glossary, encoding="utf-8")
    terms = dict(ns["load_glossary"](str(p)))
    assert terms["할돌"] == ["할돌", "Haldol"] and terms["기관삽관"] == ["기관삽관"]


def test_read_table_handles_excel_csv_with_bom(tmp_path):
    p = tmp_path / "glossary_HL_verified.csv"
    p.write_bytes("\ufeffasr_form,canonical,action,hotword,verified\n엘튜브,L-tube,keep,1,1\n".encode("utf-8"))
    assert btl.read_table(p) == [{"asr_form": "엘튜브", "canonical": "L-tube", "action": "keep",
                                  "hotword": "1", "verified": "1"}]


def test_read_table_detects_tabs_inside_a_csv_named_file(tmp_path):
    p = tmp_path / "glossary_HL.csv"   # 이름은 .csv, 속은 탭
    p.write_text("asr_form\tcanonical\tmeaning\taction\thotword\tverified\n"
                 "PO|피오\tPO\tper os, 경구\tkeep\t1\t1\n", encoding="utf-8")
    rows = btl.read_table(p)
    assert rows[0]["meaning"] == "per os, 경구" and rows[0]["verified"] == "1"
    terms, hints = btl.hl_terms(rows)
    assert terms == ["PO", "피오"] and hints == ["PO", "피오"]   # | 로 적은 표기는 각각 용어로


def test_read_table_skips_rows_shifted_by_stray_commas(tmp_path, capsys):
    p = tmp_path / "glossary_HL.csv"
    p.write_text("asr_form,canonical,action,hotword,verified\n"
                 "엘튜브,L-tube,keep,1,1\n"
                 "콧줄,비위관, 코로 넣는 관,keep,1,1\n"        # 쉼표가 따옴표 없이 들어가 칸이 밀림
                 '바이탈,"vital, sign",keep,0,1\n', encoding="utf-8")  # 따옴표 안 쉼표는 정상
    rows = btl.read_table(p)
    assert [r["asr_form"] for r in rows] == ["엘튜브", "바이탈"] and rows[1]["canonical"] == "vital, sign"
    assert "건너뛴 행 1개" in capsys.readouterr().out


def test_bench_table_warns_when_term_lists_differ(tmp_path):
    import json
    for run, ev in (("a", "terms/glossary.tsv"), ("b", "glossary.tsv")):
        d = tmp_path / run / "stage1" / "best"
        d.mkdir(parents=True)
        d.joinpath("result.json").write_text(json.dumps(
            {"baseline_cer": 0.26, "finetuned_cer": 0.2, "term_count": 40, "glossary": "x", "eval_glossary": ev}))
    out = bench_runs.table([str(tmp_path / "a"), str(tmp_path / "b")])
    assert "0.2000" in out and "result.json 없음" in out and "!!!" in out
    assert "평가 녹음: None" in out   # eval_sources 기록이 없는 옛 결과도 표는 나옴
    out_same = bench_runs.table([str(tmp_path / "a")])
    assert "!!!" not in out_same


# --- 평가 녹음 무작위 선택 (pick_eval.py) ---
import pick_eval  # noqa: E402


def test_pick_eval_is_reproducible_by_seed_and_keeps_training_data(tmp_path):
    names = [f"rec{i:02d}" for i in range(13)]
    a = pick_eval.pick(names, 0.3, 42)
    assert a == pick_eval.pick(list(reversed(names)), 0.3, 42)   # 같은 seed -> 같은 녹음 (입력 순서 무관)
    assert len(a) == 4 and a == sorted(a) and set(a) <= set(names)  # 13 x 0.3 = 3.9 -> 4
    assert any(pick_eval.pick(names, 0.3, s) != a for s in range(1, 6))  # seed 를 바꾸면 달라짐
    assert pick_eval.pick(["x", "y"], 0.9, 1) in (["x"], ["y"])   # 학습용 최소 1개 남김
    with pytest.raises(ValueError):
        pick_eval.pick(["only"], 0.3, 42)


def test_pick_eval_names_follow_run_all_rules(tmp_path):
    for f in ("0917 회진_answer.txt", "0917 회진.m4a", "er_01.answer.txt", "er_01.WAV",
              "plain.txt", "plain.m4a", "no_audio.answer.txt", "[x]rec.txt", "[x]rec.m4a"):
        (tmp_path / f).write_text("x", encoding="utf-8")
    assert pick_eval.recording_names(tmp_path) == ["0917 회진", "[x]rec", "er_01", "plain"]
