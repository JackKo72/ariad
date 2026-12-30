"""glossary_HL·glossary_core 를 학습/전사용 용어 목록으로 바꾼다.

  python build_term_lists.py --hl ~/ariad-data/glossary/glossary_HL.tsv \
      --core ~/ariad-data/glossary/glossary_core.tsv --gold raw --out_dir ../../data/asr-gold/terms

만드는 파일 (glossary 원본은 레포 밖에 두므로 결과도 레포 밖 data/ 에 쓴다)
  glossary.tsv : step3 가 표기 통일 + 용어 인식률(term recall) + 용어 조각 오버샘플링에 쓰는 목록
                 = 기존 손 목록(glossary.tsv) + HL(verified=1) 정답 표기 + 정답지에 실제로 나온 core 용어
  vocab.txt    : step2/step4 가 Whisper 에 주는 용어 힌트
                 = 기존 손 힌트(vocab.txt) + HL 의 hotword=1, verified=1 단어

지키는 규칙
  - HL 의 fix_asr 오인식 표기(asr_form)는 넣지 않는다. 변형으로 넣으면 평가 때 모델이 틀린 "기관사건" 이
    "기관삽관" 으로 바뀌어 맞은 것으로 채점된다 (점수가 가짜로 좋아짐). 오인식 교정은 전사 뒤 task 07 몫.
  - 새로 넣는 용어는 변형 없이 표준 표기만 넣는다 (표기 통일은 기존 손 목록의 '같은 소리' 변형만).
  - core 는 1,500개 가까이 되지만 녹음에 안 나오는 말은 셀 의미가 없으므로 정답지에 나온 것만 넣는다.
"""
import argparse
import csv
import io
import re
import sys
from pathlib import Path

from step0_normalize_gold import read_text_any

MIN_KO_LEN = 2   # 한 글자 한글 용어는 다른 말 안에서 너무 쉽게 잡혀서 뺀다


def read_table(path: Path) -> list[dict]:
    """HL/core 표를 읽는다. 구분자는 확장자가 아니라 머리줄로 정한다 (탭이 있으면 탭, 없으면 쉼표):
    이름이 .csv 여도 속은 탭으로 저장된 파일이 있다. Excel 이 붙인 BOM 도 처리한다.
    칸 수가 머리줄보다 많은 행은 열이 밀려 verified 같은 값이 엉뚱하게 읽히므로 쓰지 않고 줄 번호를 알린다
    (따옴표 없이 쉼표가 들어간 칸이 흔한 원인)."""
    text = read_text_any(path)
    header = text.split("\n", 1)[0]
    delim = "\t" if "\t" in header else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)   # 따옴표 안 줄바꿈도 한 칸으로 읽음
    rows, bad = [], []
    for r in reader:
        if None in r:   # 머리줄보다 칸이 많음
            bad.append(reader.line_num)
            continue
        rows.append({(k or "").strip(): (v or "").strip() for k, v in r.items()})
    if bad:
        print(f"!!! {path.name}: 칸 수가 머리줄보다 많아 건너뛴 행 {len(bad)}개 (파일 줄 번호 {bad[:10]}"
              f"{' ...' if len(bad) > 10 else ''}). 그 칸에 쉼표가 있으면 Excel 에서 다시 저장하거나 쉼표를 지우세요.")
    return rows


def known_forms(glossary_lines: list[str]) -> set[str]:
    """기존 glossary.tsv 에 이미 있는 표준 표기와 변형 (소문자)."""
    forms = set()
    for ln in glossary_lines:
        if not ln.strip() or ln.startswith("#"):
            continue
        canon, _, variants = ln.partition("\t")
        forms |= {f.strip().lower() for f in [canon, *variants.split("|")] if f.strip()}
    return forms


def hl_terms(rows: list[dict]) -> tuple[list[str], list[str]]:
    """HL(verified=1)에서 (용어 목록, 힌트 목록). 오인식 표기는 어디에도 넣지 않는다."""
    terms, hints = [], []
    for r in rows:
        if r.get("verified") != "1":
            continue
        # keep: 실제로 그렇게 말하는 은어/약어 -> 들리는 표기(asr_form)
        # fix_asr: asr_form 은 잘못 들은 것 -> 정답 표기(canonical)만
        field = r.get("asr_form") if r.get("action") == "keep" else r.get("canonical")
        # 'PO|피오' 처럼 여러 표기를 | 로 적은 칸은 각각 별도 용어로 (서로 변형으로 묶지 않음)
        forms = [f.strip() for f in (field or "").split("|") if f.strip()]
        terms += forms
        if r.get("hotword") == "1":
            hints += forms
    return terms, hints


def appears_in(term: str, gold_text_lower: str) -> bool:
    t = term.lower()
    if re.search(r"[a-z]", t):
        # 영문은 앞뒤가 영문이면 안 됨 ("CT" 가 "infection" 안에서 잡히지 않도록)
        return re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", gold_text_lower) is not None
    return len(t) >= MIN_KO_LEN and t in gold_text_lower


def core_terms_in_gold(rows: list[dict], gold_text: str) -> list[str]:
    low = gold_text.lower()
    return [r["term"] for r in rows if r.get("term") and appears_in(r["term"], low)]


def add_new(dest: list[str], seen: set[str], terms: list[str]) -> list[str]:
    """seen 에 없는 용어만 dest 에 넣고, 넣은 것을 돌려준다 (대소문자 무시, 순서 유지)."""
    added = []
    for t in terms:
        k = t.strip().lower()
        if k and k not in seen:
            seen.add(k)
            dest.append(t.strip())
            added.append(t.strip())
    return added


def build(base_glossary: str, base_vocab: str, hl_rows: list[dict], core_rows: list[dict],
          gold_text: str) -> tuple[str, str, dict]:
    """(glossary.tsv 내용, vocab.txt 내용, 개수 요약)"""
    lines = base_glossary.splitlines()
    seen = known_forms(lines)
    h_terms, h_hints = hl_terms(hl_rows)
    new_hl, new_core = [], []
    add_new(new_hl, seen, h_terms)
    add_new(new_core, seen, core_terms_in_gold(core_rows, gold_text))

    out = ["# 자동 생성 (build_term_lists.py). 직접 고치지 말고 HL/core 를 고친 뒤 다시 만든다.", *lines]
    if new_hl:
        out += ["", "# --- glossary_HL (verified=1): keep 은 들리는 표기, fix_asr 는 정답 표기만", *new_hl]
    if new_core:
        out += ["", "# --- glossary_core: raw/ 정답지에 실제로 나온 용어", *new_core]

    vocab = base_vocab.strip()
    vocab_seen = {w.strip().lower() for w in re.split(r"[,.]", vocab) if w.strip()}
    new_hints = add_new([], vocab_seen, h_hints)
    if new_hints:
        vocab = vocab.rstrip(".") + ", " + ", ".join(new_hints) + "."
    summary = {"hl": len(new_hl), "hl_verified": len(h_terms), "core": len(new_core), "core_total": len(core_rows),
               "hints": len(new_hints)}
    return "\n".join(out) + "\n", vocab + "\n", summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hl", default=None, help="glossary_HL.tsv 또는 .csv")
    ap.add_argument("--core", default=None, help="glossary_core.tsv")
    ap.add_argument("--gold", default="raw", help="정답지(*.txt) 폴더")
    ap.add_argument("--base_glossary", default="glossary.tsv")
    ap.add_argument("--base_vocab", default="vocab.txt")
    ap.add_argument("--out_dir", required=True)
    args = ap.parse_args()

    hl = Path(args.hl).expanduser() if args.hl else None
    core = Path(args.core).expanduser() if args.core else None
    hl_rows = read_table(hl) if hl and hl.exists() else []
    core_rows = read_table(core) if core and core.exists() else []
    if not hl_rows and not core_rows:
        print(f"HL({hl}), core({core}) 둘 다 없음 -> 경로를 확인하세요 (HL=..., CORE=...)", file=sys.stderr)
        return 1
    for name, p, rows in (("HL", hl, hl_rows), ("core", core, core_rows)):
        print(f"{name}: {p} ({len(rows)}행)" if rows else f"{name}: 없음 -> 건너뜀 ({p})")

    gold_files = sorted(Path(args.gold).glob("*.txt"))
    gold_text = "\n".join(read_text_any(p) for p in gold_files)
    glossary, vocab, s = build(Path(args.base_glossary).read_text(encoding="utf-8"),
                               Path(args.base_vocab).read_text(encoding="utf-8"), hl_rows, core_rows, gold_text)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "glossary.tsv").write_text(glossary, encoding="utf-8")
    (out / "vocab.txt").write_text(vocab, encoding="utf-8")
    print(f"정답지 {len(gold_files)}개 기준: HL 용어 +{s['hl']} (verified=1 이고 표기가 있는 {s['hl_verified']}개 중, "
          f"나머지는 이미 목록에 있음), core 용어 +{s['core']} (core {s['core_total']}개 중), 힌트 +{s['hints']}")
    if hl_rows and not s["hl_verified"]:
        # verified 가 1 로 읽힌 행이 없음 -> 열 이름이나 값 모양(TRUE, 1.0 등)을 확인하도록 보여 준다
        from collections import Counter
        print(f"!!! HL 에서 verified=1 행을 못 찾음. 열 이름: {list(hl_rows[0])}")
        print(f"    verified 값: {dict(Counter(r.get('verified', '(열 없음)') for r in hl_rows))}, "
              f"action 값: {dict(Counter(r.get('action', '(열 없음)') for r in hl_rows))}")
    print(f">>> {out / 'glossary.tsv'}\n>>> {out / 'vocab.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
