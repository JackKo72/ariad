"""
STEP 5. 의사별 목소리 등록용 조각 만들기 (voice register)

정답지에 "이몽룡:" 처럼 이름으로 적힌 사람은 STEP0 에서 고정 코드(DR01 ...)를 받는다.
STEP2 가 정렬한 화자 구간(data/<녹음>.turns.json)에서 그 의사가 "혼자 말한" 구간을 잘라
ARIAD 목소리 등록 평가(scripts/benchmark_doctor_enrollment.py)가 읽는 폴더 구조로 저장한다.

  enroll/DR01/0917_0123.4.wav     의사별 3~5개, 각 10~30초, 16kHz mono
  enroll/DR02/...
  enroll/manifest.json            평가 녹음 목록 (ARIAD MANIFEST 형식)
  enroll/summary.tsv              의사별 조각 수/총 길이 (실명 없음)

규칙
  - 평가용 녹음(--eval_sources)에서는 등록 조각을 자르지 않는다.
    같은 녹음으로 등록하고 평가하면 점수가 부풀려진다. 평가 녹음은 manifest.json 에만 들어간다.
  - 구간 앞뒤를 0.3초씩 잘라낸다 (정렬 경계 오차로 옆 사람 목소리가 섞이는 것 방지)
  - 10초 넘는 단독 구간이 모자라면, 같은 녹음의 짧은 단독 구간(2초 이상)을 이어 붙여 10초 이상으로 만든다
  - 녹음이 여러 개면 서로 다른 녹음에서 고르게 뽑는다 (마이크/날짜가 다른 조각이 등록에 유리)

ARIAD 에서 쓰는 법:
  MANIFEST=enroll/manifest.json ENROLL_DIR=enroll apps/api/.venv/bin/python scripts/benchmark_doctor_enrollment.py

사용법:
  python step5_voice_register.py --data data --out enroll --eval_sources 0917,er_01
"""
import argparse
import json
from pathlib import Path

SR = 16000


def load_registered_codes(speakers_tsv):
    """speakers.tsv 의 3번째 칸(고정코드) 중 의사 코드. 실명은 읽기만 하고 어디에도 쓰지 않는다."""
    codes = set()
    p = Path(speakers_tsv)
    if p.exists():
        for ln in p.read_text(encoding="utf-8").splitlines():
            cols = [c.strip() for c in ln.split("\t")]
            if ln.startswith("#") or len(cols) < 3 or not cols[2]:
                continue
            if cols[1] in ("의사", "doctor", "교수", "전공의"):
                codes.add(cols[2])
    return codes


def solo_turns(turns, code, trim):
    """그 의사의 구간을 앞뒤 trim 초씩 줄여서 반환. 다른 화자 구간과 겹치는 부분은 버린다."""
    others = [t for t in turns if t["speaker"] != code]
    out = []
    for t in turns:
        if t["speaker"] != code:
            continue
        s, e = t["start"] + trim, t["end"] - trim
        for o in others:                    # 다른 사람 구간과 겹치면 겹친 쪽을 잘라냄
            if o["start"] < e and o["end"] > s:
                if o["start"] <= s:
                    s = o["end"] + trim
                else:
                    e = o["start"] - trim
        if e - s > 0:
            out.append((s, e))
    return out


def plan_clips(spans, min_sec, max_sec, min_piece):
    """긴 구간은 그대로(최대 max_sec), 짧은 구간은 이어 붙여 min_sec 이상으로. 반환: [[(s,e),...], ...]"""
    clips, buf, buf_len = [], [], 0.0
    for s, e in sorted(spans, key=lambda x: x[1] - x[0], reverse=True):
        d = e - s
        if d >= min_sec:
            clips.append([(s, min(e, s + max_sec))])
        elif d >= min_piece:
            buf.append((s, e))
            buf_len += d
            if buf_len >= min_sec:
                clips.append(sorted(buf))
                buf, buf_len = [], 0.0
    return clips


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data", help="step2 결과 폴더 (*.turns.json, *.audio.txt)")
    ap.add_argument("--speakers", default="speakers.tsv")
    ap.add_argument("--out", default="enroll")
    ap.add_argument("--eval_sources", default="", help="평가 녹음 이름들, 쉼표구분. 여기서는 등록 조각을 자르지 않음")
    ap.add_argument("--per_doctor", type=int, default=5)
    ap.add_argument("--min_sec", type=float, default=10.0)
    ap.add_argument("--max_sec", type=float, default=30.0)
    ap.add_argument("--min_piece", type=float, default=2.0, help="이어 붙일 짧은 구간의 최소 길이")
    ap.add_argument("--trim", type=float, default=0.3)
    args = ap.parse_args()

    from step2_align_and_chunk import load_audio
    import numpy as np
    import soundfile as sf

    data, out = Path(args.data), Path(args.out)
    eval_set = {x for x in args.eval_sources.split(",") if x}
    registered = load_registered_codes(args.speakers)
    recs = {}
    for f in sorted(data.glob("*.turns.json")):
        name = f.name[: -len(".turns.json")]
        audio_txt = data / f"{name}.audio.txt"
        if audio_txt.exists():
            recs[name] = (json.loads(f.read_text(encoding="utf-8"))["segments"], audio_txt.read_text().strip(), f)
    if not recs:
        raise SystemExit(f"{data}/*.turns.json 이 없음. step2 를 먼저 돌리세요.")

    # 1) 의사별, 녹음별 후보 조각
    cand = {}   # code -> {rec: [clip, ...]}
    for name, (turns, _, _) in recs.items():
        if name in eval_set:
            continue
        for code in sorted({t["speaker"] for t in turns if t["speaker"] in registered}):
            clips = plan_clips(solo_turns(turns, code, args.trim), args.min_sec, args.max_sec, args.min_piece)
            if clips:
                cand.setdefault(code, {})[name] = clips

    # 2) 녹음을 돌아가며 하나씩 뽑기 (다양한 녹음에서 고르게)
    chosen = {}
    for code, by_rec in cand.items():
        picks, k = [], 0
        while len(picks) < args.per_doctor and any(k < len(v) for v in by_rec.values()):
            for name, clips in sorted(by_rec.items()):
                if k < len(clips) and len(picks) < args.per_doctor:
                    picks.append((name, clips[k]))
            k += 1
        chosen[code] = picks

    # 3) 잘라서 저장
    cache = {}
    summary = []
    for code, picks in sorted(chosen.items()):
        d = out / code
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("*.wav"):
            old.unlink()          # 다시 돌릴 때 예전 조각이 섞이지 않게
        total = 0.0
        for name, pieces in picks:
            if name not in cache:
                cache[name] = load_audio(recs[name][1])
            audio = cache[name]
            gap = np.zeros(int(0.2 * SR), dtype=np.float32)
            parts = []
            for s, e in pieces:
                parts += [audio[int(s * SR): int(e * SR)], gap]
            wav = np.concatenate(parts[:-1])
            sf.write(d / f"{name}_{pieces[0][0]:07.1f}.wav", wav, SR)
            total += len(wav) / SR
        summary.append((code, len(picks), total, len({n for n, _ in picks})))

    # 4) 평가 manifest (ARIAD benchmark_doctor_enrollment.py 형식). doctor = 그 녹음에서 가장 오래 말한 등록 의사
    manifest = []
    for name in sorted(eval_set & set(recs)):
        turns, audio_path, ref_path = recs[name]
        talk = {}
        for t in turns:
            if t["speaker"] in registered:
                talk[t["speaker"]] = talk.get(t["speaker"], 0) + t["end"] - t["start"]
        if talk:
            doctor = max(talk, key=talk.get)
            manifest.append({"id": name, "doctor": doctor, "audio": audio_path, "ref": str(ref_path.resolve())})
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    with open(out / "summary.tsv", "w", encoding="utf-8") as f:
        f.write("code\tclips\tseconds\trecordings\n")
        for code, n, sec, nrec in summary:
            f.write(f"{code}\t{n}\t{sec:.1f}\t{nrec}\n")
    for code, n, sec, nrec in summary:
        flag = "" if n >= 3 else "   <- 3개 미만: 등록이 불안정할 수 있음 (녹음을 더 넣거나 직접 녹음 권장)"
        print(f"{code}: 조각 {n}개, {sec:.0f}초, 녹음 {nrec}개{flag}")
    missing = sorted(registered - set(chosen))
    if missing:
        print(f"조각이 없는 등록 의사: {', '.join(missing)} (학습용 녹음에 단독 발화가 없음)")
    for m in manifest:
        if m["doctor"] not in chosen:
            print(f"  주의: 평가 녹음 {m['id']} 의 의사 {m['doctor']} 는 등록 조각이 없어 ARIAD 평가에서 SKIP 됨")
    print(f"평가 manifest: {len(manifest)}건 -> {out}/manifest.json")


if __name__ == "__main__":
    main()
