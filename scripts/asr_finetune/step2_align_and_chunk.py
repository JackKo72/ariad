"""
STEP 2. (긴 녹음 + 발화 JSON)  ->  (30초 이하 wav 조각, 정답 텍스트) 학습쌍

왜 필요한가?
  Whisper는 한 번에 최대 30초만 입력받는다. 12분짜리 파일 + 전체 txt 를 그대로 넣으면 학습이 안 된다.
  그래서 "각 문장이 녹음의 몇 초~몇 초인지"를 알아내서 잘라야 한다. (= forced alignment)

어떻게 하나? (사람이 일일이 시간 찍는 대신 자동으로)
  1) 기존 Whisper(faster-whisper)로 녹음을 한 번 받아쓴다 -> 단어마다 [시작, 끝] 시간이 나온다 (틀린 글자가 있어도 OK)
  2) "사람이 쓴 정답 글자열" 과 "Whisper가 쓴 글자열" 을 글자 단위로 맞춰본다 (difflib)
     -> 일치한 글자들은 Whisper 쪽 시간을 빌려온다 -> 정답 문장마다 시작/끝 시간이 생김
  3) txt 안의 시간 앵커(------01:39, (04:47))로 구간을 나눠서 정렬하므로 엉뚱한 곳에 붙는 일이 줄어든다
  4) 연속된 문장을 25초 이내로 묶어서 wav 로 자르고, 아래 조각은 버린다
       - NOISE 가 섞인 조각  (오디오엔 말이 있는데 정답이 불확실)
       - 정답 글자 중 매칭된 비율이 낮은 문장 (정렬 실패 가능)
       - 조각 안에 정답에 없는 말이 많은 경우 (받아적지 않은 대화가 섞임)

설치:  pip install faster-whisper soundfile numpy
사용법:
  python step2_align_and_chunk.py --audio raw/0922.m4a --utts work/0922.utts.json --out data --name 0922
  (utts.json 은 step0_normalize_gold.py 가 만든 것. 옛 step1 출력도 그대로 읽힘)
결과:
  data/wavs/0922_000.wav ...            16kHz mono 조각
  data/0922.jsonl                       {"audio","text","text_rich","start","end","duration","source"}
                                        text      = 글자만 (plain target)
                                        text_rich = 역할 태그 + 시간 토큰 (rich target, 겹침/역할미상 조각은 null)
  data/0922.turns.json                  화자 구간 {speaker, expected_role, start, end} (ARIAD ref 형식, 글자 없음)
                                        -> step5_voice_register.py, ARIAD 화자분리/목소리 등록 평가에 사용
  data/0922.review.tsv                  눈/귀로 검수하기 위한 표 (시작/끝/정답/whisper결과/점수)
"""
import argparse
import bisect
import difflib
import json
import re
import subprocess
from pathlib import Path

SR = 16000
PUNCT_RE = re.compile(r"[\s\.,\?\!~·…'\"“”‘’:;\-\(\)\[\]]")


def norm(s: str) -> str:
    """정렬/채점용 정규화: 공백·문장부호 제거, 영문 소문자. (한국어는 띄어쓰기가 들쭉날쭉해서 글자 단위가 안전)"""
    return PUNCT_RE.sub("", s).lower()


# ---------------------------------------------------------------------------
# 0. 문장 단위로 쪼개기 : 한 발화가 40초씩 되는 경우가 있어서(예: 0922 의 긴 설명) 문장으로 나눔
# ---------------------------------------------------------------------------
def split_sentences(utts):
    units = []
    for ui, u in enumerate(utts):
        parts = [p.strip() for p in re.split(r"(?<=[\.\?\!])\s+", u["text"]) if p.strip()] or [u["text"]]
        for k, p in enumerate(parts):
            units.append({
                "utt": ui, "speaker": u["speaker"], "text": p,
                "anchor": u["anchor"] if k == 0 else None, "noise": u["noise"],
                # step0 통합 정답지에서 온 역할/겹침 정보 (옛 step1 출력에는 없으므로 기본값)
                "role": u.get("role", "unknown"), "overlap": u.get("overlap", "," in u["speaker"]),
            })
    return units


# ---------------------------------------------------------------------------
# 0-b. 문맥 태그가 붙은 정답(rich target) 만들기
#   Whisper 가 글자만이 아니라 "누가(역할) / 언제(시간)" 까지 같이 출력하도록 가르치는 라벨.
#     <|0.00|>[doctor] 오늘 좀 어떠세요?<|2.40|><|2.80|>[patient] 다리에 힘이 없어요.<|5.10|>
#   - <|x.xx|> 는 Whisper 가 원래 갖고 있는 시간 토큰 (0.02초 단위, 조각 시작 기준, 최대 30초)
#   - [역할] 은 ARIAD role 이름 그대로 (doctor/patient/guardian/staff/unknown)
#   - 같은 화자가 이어 말하면 한 덩어리, 화자가 바뀌면 새 덩어리
#   개인 식별(DOC1 vs DOC2)은 30초 조각 안에서는 일관되게 배울 수 없으므로 역할만 넣는다.
#   "같은 사람인지"는 ARIAD 의 화자분리(sherpa-onnx)가 맡고, 시간으로 합친다.
# ---------------------------------------------------------------------------
def _ts(x):
    return f"<|{min(30.0, max(0.0, round(x / 0.02) * 0.02)):.2f}|>"


def rich_text(chunk_units, offset):
    turns = []
    for u in chunk_units:
        if turns and turns[-1]["speaker"] == u["speaker"]:
            turns[-1]["end"] = u["end"]
            turns[-1]["text"] += " " + u["text"]
        else:
            turns.append({"speaker": u["speaker"], "role": u["role"], "start": u["start"],
                          "end": u["end"], "text": u["text"]})
    out, prev = [], 0.0
    for t in turns:
        s = max(prev, t["start"] - offset)
        e = max(s + 0.02, t["end"] - offset)
        out.append(f"{_ts(s)}[{t['role']}] {t['text']}{_ts(e)}")
        prev = e
    return "".join(out)


# ---------------------------------------------------------------------------
# 1. 정렬 핵심 함수 (whisper 없이도 테스트 가능하도록 순수 파이썬)
#    hyp_words: [(word, start, end), ...]  - whisper 결과
#    units    : 문장 리스트
#    반환      : 각 unit 에 start/end/coverage 채움
# ---------------------------------------------------------------------------
def hyp_char_times(hyp_words):
    chars, times = [], []
    for w, s, e in hyp_words:
        c = norm(w)
        if not c:
            continue
        for i, ch in enumerate(c):  # 단어 안에서 글자 시간을 균등 분배
            chars.append(ch)
            times.append(s + (e - s) * (i + 0.5) / len(c))
    return "".join(chars), times


def align_section(units, hyp_words):
    hyp_str, hyp_t = hyp_char_times(hyp_words)
    ref_chunks = [norm(u["text"]) for u in units]
    ref_str = "".join(ref_chunks)
    if not ref_str or not hyp_str:
        for u in units:
            u.update(start=None, end=None, coverage=0.0)
        return []

    sm = difflib.SequenceMatcher(None, ref_str, hyp_str, autojunk=False)
    ref2hyp = {}
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            ref2hyp[a + k] = b + k

    # "정답에 없는 말" = whisper 쪽에만 있는 글자(insert) + 치환 블록에서 whisper 쪽이 더 긴 만큼
    #   (단순 오인식 '치환'은 정상으로 본다: 그건 whisper가 틀린 것이지 받아적기가 빠진 게 아님)
    #   구간 앞뒤 여유(margin)로 딸려온 옆 구간 말은 세지 않도록, 매칭된 첫~끝 글자 사이만 본다
    if not ref2hyp:
        for u in units:
            u.update(start=None, end=None, coverage=0.0)
        return []
    jmin, jmax = min(ref2hyp.values()), max(ref2hyp.values())
    extra_idx = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "insert":
            extra_idx += range(j1, j2)
        elif op == "replace" and (j2 - j1) > (i2 - i1):
            extra_idx += range(j1 + (i2 - i1), j2)
    extra_times = [hyp_t[j] for j in extra_idx if jmin <= j <= jmax]
    pos = 0
    for u, rc in zip(units, ref_chunks):
        idx = [ref2hyp[i] for i in range(pos, pos + len(rc)) if i in ref2hyp]
        u["coverage"] = len(idx) / max(1, len(rc))
        if idx:
            u["start"] = hyp_t[min(idx)] - 0.15
            u["end"] = hyp_t[max(idx)] + 0.15
        else:
            u["start"] = u["end"] = None
        pos += len(rc)
    return extra_times


def align_all(units, hyp_words, margin=2.5):
    """앵커가 있는 곳을 경계로 구간을 나눠 구간별로 정렬."""
    bounds = [i for i, u in enumerate(units) if u["anchor"] is not None]
    if not bounds or bounds[0] != 0:
        bounds = [0] + bounds
    bounds.append(len(units))
    def anchor_of(i):
        return units[i]["anchor"] if i < len(units) and units[i]["anchor"] is not None else None

    unmatched_times = []
    for bi in range(len(bounds) - 1):
        a, b = bounds[bi], bounds[bi + 1]
        t0 = anchor_of(a)
        t1 = anchor_of(b)
        lo = (t0 - margin) if t0 is not None else -1e9
        hi = (t1 + margin) if t1 is not None else 1e9
        words = [w for w in hyp_words if w[2] >= lo and w[1] <= hi]
        unmatched_times += align_section(units[a:b], words)
    unmatched_times.sort()
    return unmatched_times


# ---------------------------------------------------------------------------
# 2. 25초 이하 조각으로 묶기
# ---------------------------------------------------------------------------
def rich_eligible(u):
    """역할 태그 학습에 쓸 수 있는 문장인가: 겹치지 않고, 역할이 확실해야 함"""
    return not u.get("overlap") and u.get("role", "unknown") not in ("unknown", "background")


def make_chunks(units, unmatched_times, max_sec=25.0, min_sec=1.0, max_gap=3.0,
                min_cov=0.6, max_extra_ratio=0.35):
    def is_good(u):
        return (not u["noise"]) and u["start"] is not None and u["coverage"] >= min_cov and u["end"] > u["start"]

    chunks, cur = [], []

    def flush():
        if not cur:
            return
        s, e = cur[0]["start"], cur[-1]["end"]
        text = " ".join(x["text"] for x in cur)
        ref_len = len(norm(text))
        # 조각 시간 안에서 정답과 매칭 안 된 whisper 글자 수 = 받아적지 않은 말
        extra = bisect.bisect_right(unmatched_times, e) - bisect.bisect_left(unmatched_times, s)
        chunks.append({
            "start": round(max(0.0, s), 2), "end": round(e, 2), "text": text,
            "coverage": round(sum(x["coverage"] for x in cur) / len(cur), 3),
            "extra_ratio": round(extra / max(1, ref_len), 3),
            "units": list(cur),   # rich target 만들 때 문장별 화자/시간이 필요
            # 겹친 발화·역할 미상이 섞이면 '역할 태그' 학습에는 쓰지 않는다 (글자 학습에는 씀)
            "rich_ok": all(rich_eligible(x) for x in cur),
        })
        cur.clear()

    prev_end = None
    for u in units:
        if not is_good(u):
            flush()               # NOISE/정렬실패 문장은 조각 경계로 쓰고 버림
            prev_end = None
            continue
        # 시간 역전(정렬 오류) 방지
        if prev_end is not None and u["start"] < prev_end - 0.5:
            flush()
        if cur and (u["end"] - cur[0]["start"] > max_sec or u["start"] - prev_end > max_gap):
            flush()
        # 역할 태그로 쓸 수 있는 문장 / 없는 문장(겹침·역할미상)은 다른 조각으로 나눈다
        #  -> 미상 문장 하나 때문에 25초 조각 전체가 rich 학습에서 빠지는 일을 막음
        if cur and rich_eligible(u) != rich_eligible(cur[-1]):
            flush()
        cur.append(u)
        prev_end = u["end"]
    flush()

    kept = [c for c in chunks
            if min_sec <= c["end"] - c["start"] <= 30.0 and c["extra_ratio"] <= max_extra_ratio]
    return kept, chunks


# ---------------------------------------------------------------------------
# 2-b. 화자분리(diarization) 학습/평가용 라벨 내보내기
#   RTTM : "SPEAKER <파일> 1 <시작> <길이> <NA> <NA> <화자> <NA> <NA>"  (pyannote 표준 포맷)
#   UEM  : 채점할 구간. 정렬이 확실한 곳만 넣고, NOISE·정렬실패 구간은 빼서
#          "라벨이 없는 곳"을 "말이 없는 곳"으로 잘못 학습하지 않게 한다.
# ---------------------------------------------------------------------------
def speaker_segments(units, min_cov=0.6, uem_gap=2.0):
    good = [u for u in units
            if not u["noise"] and u["start"] is not None and u["coverage"] >= min_cov
            and u["end"] > u["start"] and u["speaker"] not in ("UNK", "NOISE", "BG")
            and "," not in u["speaker"] and not u.get("overlap")]
    good.sort(key=lambda u: u["start"])

    # 같은 화자의 연속 문장은 하나의 발화 구간(turn)으로 합침
    segs = []
    for u in good:
        if segs and segs[-1]["speaker"] == u["speaker"] and u["start"] - segs[-1]["end"] < 0.5:
            segs[-1]["end"] = max(segs[-1]["end"], u["end"])
        else:
            segs.append({"speaker": u["speaker"], "role": u.get("role", "unknown"),
                         "start": u["start"], "end": u["end"]})

    # UEM: 확실한 구간끼리 2초 이내로 붙어 있으면 하나의 채점 구간으로
    uem = []
    for s in segs:
        if uem and s["start"] - uem[-1][1] <= uem_gap:
            uem[-1][1] = max(uem[-1][1], s["end"])
        else:
            uem.append([s["start"], s["end"]])
    return segs, uem


def write_speaker_files(units, name, out: Path):
    segs, uem = speaker_segments(units)
    with open(out / f"{name}.rttm", "w", encoding="utf-8") as f:
        for s in segs:
            f.write(f"SPEAKER {name} 1 {max(0, s['start']):.2f} {s['end'] - s['start']:.2f} "
                    f"<NA> <NA> {s['speaker']} <NA> <NA>\n")
    with open(out / f"{name}.uem", "w", encoding="utf-8") as f:
        for a, b in uem:
            f.write(f"{name} 1 {max(0, a):.2f} {b:.2f}\n")
    # ARIAD 평가 스크립트(benchmark_doctor_enrollment.py, diarization DER)의 ref 형식과 같은 모양.
    # 글자는 넣지 않고 시간·화자·역할만 -> step5_voice_register.py 가 의사별 목소리 조각을 여기서 자름
    ref = [{"id": f"turn_{i + 1:03d}", "speaker": s["speaker"], "expected_role": s["role"],
            "start": round(max(0.0, s["start"]), 2), "end": round(s["end"], 2)} for i, s in enumerate(segs)]
    (out / f"{name}.turns.json").write_text(json.dumps({"segments": ref}, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    return segs, uem


# ---------------------------------------------------------------------------
# 3. 오디오 I/O + whisper
# ---------------------------------------------------------------------------
def load_audio(path):
    import numpy as np
    out = subprocess.run(["ffmpeg", "-nostdin", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.float32)


def whisper_words(audio_path, model_size, device, prompt, cache):
    if cache.exists():
        return [tuple(x) for x in json.loads(cache.read_text())]
    from faster_whisper import WhisperModel
    compute = "float16" if device == "cuda" else "int8"
    model = WhisperModel(model_size, device=device, compute_type=compute)
    segs, _ = model.transcribe(str(audio_path), language="ko", word_timestamps=True,
                               initial_prompt=prompt, vad_filter=False, condition_on_previous_text=False)
    words = [(w.word, w.start, w.end) for s in segs for w in (s.words or [])]
    cache.write_text(json.dumps(words, ensure_ascii=False))
    return words


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--utts", required=True)
    ap.add_argument("--out", default="data")
    ap.add_argument("--name", required=True)
    ap.add_argument("--model", default="large-v3", help="정렬용 whisper. 정확할수록 정렬이 잘 됨")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    ap.add_argument("--prompt", default=None, help="의학용어 힌트 (vocab.txt 내용 등)")
    ap.add_argument("--max_sec", type=float, default=25.0)
    ap.add_argument("--margin", type=float, default=2.5, help="txt 시간앵커 주변 허용 오차(초)")
    args = ap.parse_args()

    import soundfile as sf

    out = Path(args.out)
    (out / "wavs").mkdir(parents=True, exist_ok=True)
    utts = json.loads(Path(args.utts).read_text(encoding="utf-8"))
    units = split_sentences(utts)

    hyp = whisper_words(args.audio, args.model, args.device, args.prompt, out / f"{args.name}.whisper_words.json")
    unmatched = align_all(units, hyp, margin=args.margin)
    kept, all_chunks = make_chunks(units, unmatched, max_sec=args.max_sec)

    audio = load_audio(args.audio)
    pad = 0.25
    with open(out / f"{args.name}.jsonl", "w", encoding="utf-8") as fj:
        for i, c in enumerate(kept):
            s = max(0, int((c["start"] - pad) * SR))
            e = min(len(audio), int((c["end"] + pad) * SR))
            wav = out / "wavs" / f"{args.name}_{i:03d}.wav"
            sf.write(wav, audio[s:e], SR)
            fj.write(json.dumps({"audio": str(wav), "text": c["text"],
                                 "text_rich": rich_text(c["units"], s / SR) if c["rich_ok"] else None,
                                 "start": c["start"], "end": c["end"],
                                 "duration": round((e - s) / SR, 2), "source": args.name}, ensure_ascii=False) + "\n")

    # 검수용 표: 버려진 조각도 같이 보여줌
    def hyp_by_time(s, e):
        return "".join(w for w, ws, we in hyp if ws >= s - 0.3 and we <= e + 0.3).strip()
    with open(out / f"{args.name}.review.tsv", "w", encoding="utf-8") as ft:
        ft.write("kept\trich_ok\tstart\tend\tcoverage\textra_ratio\treference\twhisper\n")
        kept_ids = {id(c) for c in kept}
        for c in all_chunks:
            ft.write(f"{'Y' if id(c) in kept_ids else 'N'}\t{'Y' if c['rich_ok'] else 'N'}\t{c['start']}\t{c['end']}\t{c['coverage']}\t"
                     f"{c['extra_ratio']}\t{c['text']}\t{hyp_by_time(c['start'], c['end'])}\n")

    segs, uem = write_speaker_files(units, args.name, out)
    (out / f"{args.name}.audio.txt").write_text(str(Path(args.audio).resolve()), encoding="utf-8")  # step5 용

    tot = sum(c["end"] - c["start"] for c in kept)
    print(f"[{args.name}] units={len(units)} chunks={len(all_chunks)} kept={len(kept)} "
          f"kept_audio={tot/60:.1f}min -> {out}/{args.name}.jsonl")
    print(f"[{args.name}] speaker turns={len(segs)} speakers={sorted({s['speaker'] for s in segs})} "
          f"uem={sum(b - a for a, b in uem)/60:.1f}min -> {out}/{args.name}.rttm, .uem")


if __name__ == "__main__":
    main()
