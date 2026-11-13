"""
STEP 1. 사람이 받아적은 txt  ->  발화(utterance) 단위 JSON

입력 txt에 섞여 있는 것들을 분리한다.
  - 화자 라벨      : "홍길동:", "이몽룡 (04:47):", "보호자(05:23)", "이몽룡, 환자 (10:04)", "이몽룡 10월까지?"
  - 시간 앵커      : "------01:39", "------------------ 00:53", "(04:47)"   -> 정렬할 때 기준점으로 사용
  - 잡음 표시      : "NOISE: ...", "noise"                               -> 학습에서 제외할 구간
  - 주석 괄호      : "Onda(Ondansetran)", "(tocilizumab)"                -> 실제로 말한 게 아니므로 제거
  - 종료 표시      : "이후 사용 안함"                                      -> 이 뒤로는 버림

출력: [{"speaker", "text", "anchor"(초 or null), "noise"(bool)}, ...]

사용법:
  python step1_parse_transcript.py raw/0922.txt work/0922.utts.json
"""
import json
import re
import sys
from pathlib import Path

TIME = r"(\d{1,2}):(\d{2})"
# "------01:39" / "------------------ 00:53" / "-------------------"(시간 없음)
SEP_RE = re.compile(r"^-{3,}\s*(?:" + TIME + r")?\s*(.*)$")
# "이몽룡 (04:47):"  "보호자(05:23)"  "이몽룡, 환자 (10:04)"  "홍길동: 텍스트"  "간병인:텍스트"
LABEL_RE = re.compile(
    r"^(?P<spk>[가-힣A-Za-z0-9]{1,6}(?:\s*,\s*[가-힣A-Za-z0-9]{1,6})*)"
    r"\s*(?:\(\s*" + TIME + r"\s*\))?\s*:?\s*(?P<rest>.*)$"
)
NOISE_RE = re.compile(r"^\s*noise\b\s*:?\s*(?P<rest>.*)$", re.IGNORECASE)
STOP_RE = re.compile(r"이후\s*사용\s*안\s*함")
ROLE_WORDS = {"간호사", "보호자", "환자", "간병인", "의사", "의사2", "의사1", "교수"}


def to_sec(m, s):
    return int(m) * 60 + int(s)


def clean_text(t: str) -> str:
    t = re.sub(r"\([^)]*\)", "", t)          # 주석 괄호 제거: Onda(Ondansetran) -> Onda
    t = re.sub(r"\.{2,}", " ", t)            # "..", "..." -> 공백
    t = re.sub(r"\s+", " ", t).strip()
    return t


def parse(path: str, extra_names=()):
    lines = Path(path).read_text(encoding="utf-8").splitlines()

    # 1차 패스: "이름:" 형태로 확실하게 나온 화자 이름을 수집
    #   -> 나중에 "이몽룡 10월까지?" 처럼 콜론 없이 쓴 라벨을 잡는 데 사용
    #   extra_names: speakers.tsv 에 등록된 이름 (이 녹음에서 콜론 없이만 나와도 화자로 인식)
    known = set(ROLE_WORDS) | set(extra_names)
    for ln in lines:
        m = re.match(r"^([가-힣A-Za-z0-9]{2,6})\s*(?:\(\s*\d{1,2}:\d{2}\s*\))?\s*:", ln.strip())
        if m:
            known.add(m.group(1))

    utts, pending_anchor, cur_spk = [], None, None

    def add(spk, text, anchor, noise=False):
        nonlocal pending_anchor
        text = clean_text(text)
        if not text and not noise:
            # 텍스트 없는 라벨 줄("이몽룡 (05:32)")이면 앵커만 다음 발화로 넘긴다
            if anchor is not None:
                pending_anchor = anchor
            return
        if anchor is None:
            anchor, pending_anchor = pending_anchor, None
        else:
            pending_anchor = None
        utts.append({"speaker": spk, "text": text, "anchor": anchor, "noise": noise})

    for raw in lines:
        ln = raw.strip()
        if not ln:
            continue
        if STOP_RE.search(ln):
            break

        # (a) 구분선 + 시간 앵커
        m = SEP_RE.match(ln)
        if m:
            if m.group(1):
                pending_anchor = to_sec(m.group(1), m.group(2))
            continue

        # (b) NOISE 줄 : 내용이 불확실 -> noise=True 로 표시(정렬엔 쓰고 학습엔 안 씀)
        m = NOISE_RE.match(ln)
        if m:
            add("NOISE", m.group("rest"), None, noise=True)
            continue

        # (c) 화자 라벨
        m = LABEL_RE.match(ln)
        if m:
            spks = [s.strip() for s in m.group("spk").split(",")]
            has_colon = ":" in ln[: m.start("rest")] or ln[: m.start("rest")].rstrip().endswith(":")
            has_time = m.group(2) is not None
            label_ok = all(s in known for s in spks) and (
                has_colon or has_time or ln[len(m.group("spk")):].startswith((" ", "\t")) or m.group("rest") == ""
            )
            if label_ok:
                cur_spk = ",".join(spks)
                anchor = to_sec(m.group(2), m.group(3)) if has_time else None
                add(cur_spk, m.group("rest"), anchor)
                continue

        # (d) 라벨 없는 줄 = 앞 화자의 이어지는 말
        add(cur_spk or "UNK", ln, None)

    return utts


if __name__ == "__main__":
    src, dst = sys.argv[1], sys.argv[2]
    utts = parse(src)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_text(json.dumps(utts, ensure_ascii=False, indent=1), encoding="utf-8")
    n_noise = sum(u["noise"] for u in utts)
    n_anchor = sum(u["anchor"] is not None for u in utts)
    print(f"{src}: {len(utts)} utterances, {n_anchor} anchors, {n_noise} noise -> {dst}")
