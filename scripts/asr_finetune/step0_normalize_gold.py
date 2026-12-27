"""
STEP 0. 여러 양식의 정답지(txt)  ->  하나의 통합 정답지(gold.json)  +  STEP2 입력(utts.json)

지금 정답지가 두 가지 양식으로 섞여 있다. 둘 다 읽어서 같은 모양으로 맞춘다.

  [rounds] 회진 녹음 양식 (step1_parse_transcript.py 가 읽던 것)
      홍길동: OOO님 안녕하세요          <- 화자 = 사람 이름
      ------01:39                          <- 시간 앵커 (구분선)
      이몽룡 (04:47): 네                   <- 이름 + (시간)
      NOISE: ...                           <- 불확실 구간
      Onda(Ondansetron)                    <- 괄호 = 주석 (실제로 말한 게 아님)
      이후 사용 안함                         <- 여기서 끝

  [answer] ARIAD 케이스 양식 (ARIAD scripts/answer_to_transcript.py 가 읽던 것)
      의사: 오늘 좀 어떠세요? (00:12)       <- 화자 = 역할 단어, (mm:ss) 는 줄 어디에 있어도 시간
      의사 2 / 간호사 2 / 발화자 1          <- 번호 붙은 역할, 이름 모르는 화자
      보호자분                               <- 줄 전체가 이것뿐이면 화자 헤더
      noise ...                              <- 이 진료와 무관한 배경 대화
      -- 여기서부터 두번째 녹음, 첫녹음 6분 1초   <- 주석. "N분 M초" 가 있으면 이후 시간에 더함

출력 1: work/<이름>.gold.json   (통합 정답지. 이름은 남기지 않고 DOC1 같은 코드만 남김)
  {
    "schema": "ariad-asr-gold/1", "recording": "0917", "source_format": "rounds",
    "speakers": {"DOC1": "doctor", "GUARD1": "guardian"},
    "segments": [
      {"id": "seg_001", "speaker": "DOC1", "role": "doctor", "text": "실제로 말한 그대로",
       "approx_start": 99.0, "noise": false, "overlap": false, "notes": ["Ondansetron"]}
    ],
    "warnings": ["line 12: ..."]
  }
출력 2: work/<이름>.utts.json   (STEP2 가 읽는 모양: speaker/role/text/anchor/noise/overlap)
출력 3: (선택 --write_txt) 통합 양식 txt. 앞으로 새로 받아적을 때 이 양식을 쓰면 된다.

사용법:
  python step0_normalize_gold.py raw/0917.txt --speakers speakers.tsv
  python step0_normalize_gold.py raw/er_01.answer.txt --format answer --name er_01
"""
import argparse
import json
import re
import sys
from pathlib import Path

# ARIAD 의 역할 이름(DiarizedSegment.role / answer_to_transcript expected_role)과 같게 맞춘다
ROLE_WORDS = {  # 정답지에 쓰는 한국어 역할 단어 -> (코드 접두어, ARIAD role)
    "의사": ("DOC", "doctor"), "교수": ("DOC", "doctor"), "전공의": ("DOC", "doctor"),
    "간호사": ("STAFF", "staff"),
    "보호자": ("GUARD", "guardian"), "간병인": ("GUARD", "guardian"),
    "환자": ("PT", "patient"),
    "발화자": ("SPK", "unknown"),
}
ROLE_PREFIX = {"doctor": "DOC", "staff": "STAFF", "guardian": "GUARD", "patient": "PT", "unknown": "SPK"}
ROLES = set(ROLE_PREFIX)

TS_RE = re.compile(r"\(\s*(\d{1,2}):(\d{2})\s*\)")         # (04:47)
OFFSET_RE = re.compile(r"(\d+)\s*분\s*(\d+)\s*초")
ANNOT_RE = re.compile(r"\(([^)]*)\)")                       # 시간이 아닌 괄호 = 주석


def read_text_any(path):
    """정답지·화자 등록부를 인코딩에 상관없이 읽는다.
    메모장/Excel '유니코드' 저장(UTF-16), BOM 붙은 UTF-8, 한글 Windows 기본(CP949)을 모두 받는다."""
    raw = Path(path).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        print(f"  note: {Path(path).name} 은 UTF-8이 아니어서 CP949(한글 Windows)로 읽음", file=sys.stderr)
        return raw.decode("cp949")


def clean_text(t):
    """주석 괄호는 notes 로 빼고 본문에서 지운다. 남는 건 '실제로 말한 것'만."""
    notes = [n.strip() for n in ANNOT_RE.findall(t) if n.strip()]
    t = ANNOT_RE.sub("", t)
    t = re.sub(r"\.{2,}", " ", t)
    return re.sub(r"\s+", " ", t).strip(), notes


# ---------------------------------------------------------------------------
# 화자 등록부 speakers.tsv :  이름<TAB>역할<TAB>고정코드
#   이몽룡	의사	DR01
#   홍길동	의사	DR02
# 규칙
#   - 정답지에서 "이름:" 으로 적힌 사람은 기본적으로 의사다 (NAME_DEFAULT_ROLE)
#     -> 등록부에 없는 이름이 나오면 의사로 보고 다음 번호(DR03 ...)로 자동 등록한다
#   - 이름이 붙은 사람은 녹음이 달라도 항상 같은 코드 -> 나중에 목소리 등록(voice register)에 사용
#     (step5_voice_register.py 가 enroll/DR01/*.wav 로 모음)
#   - 역할 단어("의사", "의사 2", "보호자")만 적힌 화자는 녹음 안에서만 유효한 코드(DOC1, GUARD1)
#     -> 누구인지 모르므로 목소리 등록에는 쓰지 않는다
#   - 의사가 아닌 사람의 이름(예: 간호사)은 등록부에서 역할을 직접 바꾸면 된다
# ---------------------------------------------------------------------------
NAME_DEFAULT_ROLE = "doctor"
NAMED_PREFIX = {"doctor": "DR", "staff": "ST", "guardian": "GD", "patient": "PA", "unknown": "SP"}
NAME_RE = re.compile(r"[가-힣]{2,4}")    # 사람 이름으로 볼 수 있는 라벨 (역할 단어는 제외하고 판단)


class SpeakerRegistry:
    """speakers.tsv 를 읽고, 새 이름이 나오면 고정 코드를 붙여 파일 끝에 추가한다."""

    def __init__(self, path):
        self.path = Path(path) if path else None
        self.people = {}      # 이름 -> (역할, 코드)
        self.added = []
        if self.path and self.path.exists():
            for ln in read_text_any(self.path).splitlines():
                if not ln.strip() or ln.startswith("#"):
                    continue
                cols = [c.strip() for c in ln.split("\t")]
                name, role = cols[0], (cols[1] if len(cols) > 1 and cols[1] else NAME_DEFAULT_ROLE)
                role = ROLE_WORDS[role][1] if role in ROLE_WORDS else role
                if role not in ROLES:
                    raise SystemExit(f"speakers.tsv: '{name}' 의 역할 '{role}' 을 모름. "
                                     f"가능: {sorted(ROLES)} 또는 {sorted(ROLE_WORDS)}")
                code = cols[2] if len(cols) > 2 and cols[2] else None
                self.people[name] = [role, code]
            for name, rc in self.people.items():   # 코드 칸이 비어 있으면 채움
                if rc[1] is None:
                    rc[1] = self._next_code(rc[0])
                    self.added.append(name)

    def _next_code(self, role):
        prefix = NAMED_PREFIX[role]
        used = [int(c[len(prefix):]) for _, c in self.people.values()
                if c and c.startswith(prefix) and c[len(prefix):].isdigit()]
        return f"{prefix}{max(used, default=0) + 1:02d}"

    def knows(self, name):
        return name in self.people

    def lookup(self, name):
        """등록된 이름이면 (코드, 역할). 처음 보는 이름이면 의사로 등록하고 반환."""
        if name not in self.people:
            self.people[name] = [NAME_DEFAULT_ROLE, None]
            self.people[name][1] = self._next_code(NAME_DEFAULT_ROLE)
            self.added.append(name)
        role, code = self.people[name]
        return code, role

    def save(self):
        if not self.path or not self.added:
            return
        header = ("# 이름<TAB>역할<TAB>고정코드.  '이름:' 으로 적힌 사람은 기본 의사.\n"
                  "# 코드는 목소리 등록(enroll/<코드>/)과 모든 녹음에서 공통으로 쓰이므로 바꾸지 말 것.\n"
                  "# 이 파일에만 실명이 있다. 외부에 공유하지 말 것.\n")
        ko = {"doctor": "의사", "staff": "간호사", "guardian": "보호자", "patient": "환자", "unknown": "unknown"}
        rows = [f"{n}\t{ko[r]}\t{c}" for n, (r, c) in self.people.items()]
        self.path.write_text(header + "\n".join(rows) + "\n", encoding="utf-8")


class SpeakerCoder:
    """원래 라벨 -> 코드.  이름 -> 등록부 고정코드(DR01),  역할단어 -> 녹음 내 코드(DOC1, GUARD1)."""

    def __init__(self, registry):
        self.registry, self.codes, self.count, self.warnings = registry, {}, {}, []

    def code(self, label, lineno=None):
        label = re.sub(r"\s+", "", label)
        label = re.sub(r"^([가-힣]+)1$", r"\1", label)     # "의사 1" == "의사" (ARIAD 규칙과 동일)
        if label in self.codes:
            return self.codes[label][:2]
        m = re.fullmatch(r"([가-힣]+?)(\d*)", label)
        if m and m.group(1) in ROLE_WORDS and not self.registry.knows(label):
            role = ROLE_WORDS[m.group(1)][1]
            prefix = ROLE_PREFIX[role]
            self.count[prefix] = self.count.get(prefix, 0) + 1
            self.codes[label] = (f"{prefix}{self.count[prefix]}", role, False)
        elif self.registry.knows(label) or NAME_RE.fullmatch(label):
            new = not self.registry.knows(label)
            code, role = self.registry.lookup(label)
            if new:
                self.warnings.append(f"{'line ' + str(lineno) + ': ' if lineno else ''}새 이름 -> {role} {code} 로 "
                                     f"speakers.tsv 에 등록함 (의사가 아니면 역할을 고칠 것)")
            self.codes[label] = (code, role, True)
        else:
            self.count["SPK"] = self.count.get("SPK", 0) + 1
            self.codes[label] = (f"SPK{self.count['SPK']}", "unknown", False)
            self.warnings.append(f"{'line ' + str(lineno) + ': ' if lineno else ''}화자 '{label}' 의 역할을 모름 -> unknown")
        return self.codes[label][:2]

    def table(self):
        return {c: r for c, r, _ in self.codes.values()}

    def registered(self):
        """목소리 등록 대상(이름이 있는 사람)의 코드 목록. 실명은 넣지 않는다."""
        return sorted(c for c, _, named in self.codes.values() if named)


# ---------------------------------------------------------------------------
# [rounds] 양식: 기존 step1 파서를 그대로 쓰고, 이름 -> 코드/역할만 덧붙인다
# ---------------------------------------------------------------------------
def parse_rounds(text, coder):
    import tempfile
    from step1_parse_transcript import parse
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as f:
        f.write(text)
    utts = parse(f.name, extra_names=list(coder.registry.people))
    Path(f.name).unlink()

    segs = []
    for u in utts:
        spk = u["speaker"]
        if u["noise"] or spk == "NOISE":
            code, role = "BG", "background"
        else:
            names = spk.split(",")
            code, role = coder.code(names[0])
            for other in names[1:]:
                coder.code(other)
        segs.append({"speaker": code, "role": role, "text": u["text"], "approx_start": u["anchor"],
                     "noise": bool(u["noise"]), "overlap": "," in spk, "notes": []})
    return segs


# ---------------------------------------------------------------------------
# [answer] 양식: ARIAD scripts/answer_to_transcript.py 와 같은 규칙
# ---------------------------------------------------------------------------
def parse_answer(text, coder):
    words = "|".join(list(ROLE_WORDS) + ["noise"])
    role_re = re.compile(rf"^({words})(?:\s*(\d+))?(?![분님\d])(\s*[:：]\s*|\s+|)(.*)$", re.IGNORECASE)
    header_re = re.compile(rf"({words})\s*(\d*)\s*[분님]\s*[:：]?", re.IGNORECASE)
    # "이몽룡: ..." 처럼 이름으로 적은 화자. 콜론이 있어야 화자로 본다 (본문 단어와 헷갈리지 않게)
    name_re = re.compile(r"^([가-힣]{2,4})\s*[:：]\s*(.*)$")
    segs, speaker, offset, approx = [], None, 0.0, None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if re.search(r"이후\s*사용\s*안\s*함", line):
            break
        if line.startswith("--"):
            if m := OFFSET_RE.search(line):
                offset = int(m.group(1)) * 60 + int(m.group(2))
            continue
        if m := TS_RE.search(line):
            approx = offset + int(m.group(1)) * 60 + int(m.group(2))
            line = TS_RE.sub("", line).strip()
        if m := header_re.fullmatch(line):
            speaker = (m.group(1).lower(), m.group(2) or "")
            continue
        nm = name_re.match(line)
        if nm and not re.match(rf"^({words})(\d*|[분님])$", nm.group(1)):
            speaker = ("name", nm.group(1))
            line = nm.group(2).strip()
            if not line:
                continue
        elif m := role_re.match(line):
            speaker = (m.group(1).lower(), m.group(2) or "")
            rest = m.group(4).strip()
            if ":" not in m.group(3) and "：" not in m.group(3) and rest:
                coder.warnings.append(f"line {lineno}: '{m.group(1)}' 뒤에 콜론이 없어 화자 전환으로 읽음 -> 확인")
            line = rest
            if not line:
                continue
        if speaker is None:
            coder.warnings.append(f"line {lineno}: 화자 라벨 전의 텍스트 -> 건너뜀")
            continue
        word, num = speaker
        text_, notes = clean_text(line)
        if word == "noise":
            segs.append({"speaker": "BG", "role": "background", "text": text_, "approx_start": approx,
                         "noise": True, "overlap": False, "notes": notes})
        else:
            code, role = coder.code(num if word == "name" else f"{word}{num}", lineno)
            segs.append({"speaker": code, "role": role, "text": text_, "approx_start": approx,
                         "noise": False, "overlap": False, "notes": notes})
        approx = None   # 시간은 그 줄(=다음 발화)에만 붙인다. 이후 줄은 정렬이 채움
    return segs


# ---------------------------------------------------------------------------
# 이름(시간) 줄 + 다음 줄 발화 양식 (삼성 녹음 앱 전사와 같은 모양)
#   마효일 (00:07)          고동균 의사: 00:01        환자:00:28
#   9월 9일 얼마 안 됐네?    안녕하세요                 아파요
# -> "마효일 (00:07): 9월 9일 얼마 안 됐네?" 처럼 한 줄로 합쳐서 기존 파서가 읽게 한다.
# ---------------------------------------------------------------------------
HEADER_RE = re.compile(r"^(?P<label>[가-힣]+(?:\s*\d+)?(?:\s+[가-힣]+(?:\s*\d+)?)?)\s*[:：]?\s*"
                       r"\(?\s*(?<!\d)(?P<m>\d{1,2}):(?P<s>\d{2})\s*\)?\s*[:：]?$")
INLINE_LABEL_RE = re.compile(r"^[가-힣]{1,6}\d*\s*(?:\(\s*\d{1,2}:\d{2}\s*\))?\s*[:：]")
ROLE_TOKEN_RE = re.compile(rf"^({'|'.join(ROLE_WORDS)})\s*\d*$")


def header_label(label, registry):
    """이름 줄의 라벨 -> 화자 라벨. 등록된 이름, 역할 단어, '이름 + 역할 단어'만 인정한다
    ('그래요 (00:30)' 같은 짧은 본문을 새 화자로 잘못 만들지 않게)."""
    tokens = label.split()
    for t in tokens:
        if registry.knows(t):
            return t
    if len(tokens) == 1 and ROLE_TOKEN_RE.match(tokens[0]):
        return tokens[0]
    if len(tokens) == 2 and NAME_RE.fullmatch(tokens[0]) and ROLE_TOKEN_RE.match(tokens[1]):
        return tokens[0]
    return None


def merge_header_lines(text, registry):
    lines, out, i = text.splitlines(), [], 0
    while i < len(lines):
        m = HEADER_RE.match(lines[i].strip())
        label = header_label(m.group("label"), registry) if m else None
        if not label:
            out.append(lines[i])
            i += 1
            continue
        body, i = [], i + 1
        while i < len(lines):            # 빈 줄이나 다음 화자 줄이 나올 때까지가 이 사람의 발화
            ln = lines[i].strip()
            nxt = HEADER_RE.match(ln)
            if (not ln or ln.startswith("--") or INLINE_LABEL_RE.match(ln)
                    or (nxt and header_label(nxt.group("label"), registry))):
                break
            body.append(ln)
            i += 1
        out.append(f"{label} ({int(m.group('m')):02d}:{m.group('s')}): {' '.join(body)}".rstrip())
    return "\n".join(out)


def detect_format(text):
    """줄 머리가 역할 단어면 answer, 구분선(------)이나 이름 라벨이 많으면 rounds."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    role_hits = sum(bool(re.match(r"^(의사|보호자|환자|간호사|발화자|noise)\s*\d*\s*[:：]?", ln, re.I)) for ln in lines)
    rounds_hits = sum(bool(re.match(r"^-{3,}", ln)) or bool(re.match(r"^NOISE\s*:", ln)) for ln in lines)
    name_hits = sum(bool(re.match(r"^[가-힣]{3}\s*(\(\d{1,2}:\d{2}\))?\s*:", ln)) and
                    not re.match(r"^(의사|보호자|간호사|간병인|발화자)", ln) for ln in lines)
    return "rounds" if (rounds_hits + name_hits) > role_hits else "answer"


def to_gold(text, fmt, name, registry):
    fmt = detect_format(text) if fmt == "auto" else fmt
    text = merge_header_lines(text, registry)   # 양식 판별은 원문 그대로 한 뒤에 합친다
    coder = SpeakerCoder(registry)
    segs = parse_rounds(text, coder) if fmt == "rounds" else parse_answer(text, coder)
    segs = [s for s in segs if s["text"] or s["noise"]]
    for i, s in enumerate(segs, 1):
        s["id"] = f"seg_{i:03d}"
    n_anchor = sum(s["approx_start"] is not None for s in segs)
    if n_anchor < 2:
        coder.warnings.append("시간 표시가 거의 없음: 1~2분마다 (mm:ss) 를 넣으면 정렬이 훨씬 정확해짐")
    return {
        "schema": "ariad-asr-gold/1", "recording": name, "source_format": fmt,
        "speakers": coder.table(),
        # 이름이 적혀 있던 사람 = 녹음이 달라도 같은 코드 -> 목소리 등록 대상 (실명은 speakers.tsv 에만)
        "registered_speakers": coder.registered(),
        "segments": [{k: s[k] for k in ("id", "speaker", "role", "text", "approx_start", "noise", "overlap", "notes")}
                     for s in segs],
        "warnings": coder.warnings,
    }


def gold_to_utts(gold):
    """STEP2 입력 모양. anchor = approx_start."""
    return [{"speaker": s["speaker"], "role": s["role"], "text": s["text"], "anchor": s["approx_start"],
             "noise": s["noise"], "overlap": s["overlap"]} for s in gold["segments"]]


def gold_to_txt(gold):
    """통합 양식 txt (앞으로 받아적을 때 쓸 양식). 코드 = 화자, (mm:ss) = 시간, noise: = 제외 구간."""
    out = ["# ARIAD 통합 정답지 양식. 화자코드: 역할 = " +
           ", ".join(f"{c}={r}" for c, r in gold["speakers"].items())]
    for s in gold["segments"]:
        ts = f" ({int(s['approx_start']) // 60:02d}:{int(s['approx_start']) % 60:02d})" if s["approx_start"] is not None else ""
        head = "noise" if s["noise"] else s["speaker"] + ("+겹침" if s["overlap"] else "")
        out.append(f"{head}{ts}: {s['text']}")
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("txt")
    ap.add_argument("--format", default="auto", choices=["auto", "rounds", "answer"])
    ap.add_argument("--name", default=None, help="녹음 이름 (기본: 파일명에서 첫 '.' 앞)")
    ap.add_argument("--speakers", default="speakers.tsv",
                    help="화자 등록부: 이름<TAB>역할<TAB>고정코드. 새 이름은 의사로 자동 추가됨")
    ap.add_argument("--out", default="work")
    ap.add_argument("--write_txt", action="store_true", help="통합 양식 txt 도 같이 저장")
    args = ap.parse_args()

    src = Path(args.txt)
    name = args.name or src.name.split(".")[0]
    registry = SpeakerRegistry(args.speakers)
    gold = to_gold(read_text_any(src), args.format, name, registry)
    registry.save()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.gold.json").write_text(json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / f"{name}.utts.json").write_text(json.dumps(gold_to_utts(gold), ensure_ascii=False, indent=1),
                                          encoding="utf-8")
    if args.write_txt:
        (out / f"{name}.unified.txt").write_text(gold_to_txt(gold), encoding="utf-8")

    segs = gold["segments"]
    roles = {}
    for s in segs:
        roles[s["role"]] = roles.get(s["role"], 0) + 1
    print(f"[{name}] format={gold['source_format']} segments={len(segs)} roles={roles} "
          f"anchors={sum(s['approx_start'] is not None for s in segs)} -> {out}/{name}.gold.json")
    if gold["registered_speakers"]:
        print(f"[{name}] 목소리 등록 대상: {', '.join(gold['registered_speakers'])}")
    for w in gold["warnings"]:
        print("  warning:", w, file=sys.stderr)
    # 새로 등록된 실명은 gold.json(warnings)에 남기지 않고 이 콘솔에만 보여 준다
    for n in registry.added:
        print(f"  speakers.tsv 에 추가됨: {n} -> {registry.people[n][1]} ({registry.people[n][0]})", file=sys.stderr)


if __name__ == "__main__":
    main()
