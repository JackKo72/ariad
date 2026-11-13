"""
STEP 6. 학습한 모델을 실제 녹음 전체에 적용 -> (A) 무엇이 더 잘 들리게 됐는지 정리 + (B) 녹음별 정리된 전사본

step3 는 모델을 학습하고 점수만 낸다. 이 단계는 그 모델을 실제로 써서 결과물을 만든다.

(A) 비교 리포트: "원본 Whisper vs 학습한 Whisper", 정답이 있는 조각(data/*.jsonl)마다
    - 같은 조각을 두 모델로 받아쓰고 정답과 비교 (조각마다 시간이 정확히 맞으므로 공정한 비교)
    - 원본은 틀리고 학습 모델은 맞힌 의학용어 = "더 잘 들은 것"
    - 반대로 학습 후 나빠진 조각/용어도 같이 보여줌
    - 조각마다 eval/train 표시. train 조각은 모델이 학습 때 본 것이라 좋아지는 게 당연하다.
      진짜 실력은 eval 조각 숫자로 판단한다.
    출력: out/apply/report/summary.txt, compare.tsv

※ 이 단계는 학습하지 않는다. 이미 학습된 모델을 "쓰기만" 한다.
  모델을 더 좋게 만드는 방법: (B)가 만든 초안(draft.answer.txt)을 사람이 고쳐서 raw/ 에 넣고
  run_all.sh 를 STAGE 0 부터 다시 돌린다 (데이터가 늘어난 만큼 모델이 좋아짐).

(B) 정리된 전사본: raw/ 의 녹음 전체(정답이 없는 새 녹음 포함)를 학습 모델로 받아써서
    - 같은 역할이 이어 말한 건 한 덩어리로 합치고, 시작 시간 + 역할 + 내용으로 정리
    - ARIAD 세그먼트 JSON 도 같이 저장 (역할은 제안값: 의료진 확인 필요)
    출력: out/apply/transcripts/<녹음>.txt, <녹음>.segments.json,
          <녹음>.draft.answer.txt  (고쳐서 정답지로 쓰는 초안, ARIAD answer 양식)

사용법:
  # 비교는 평가에 쓴 모델(stage2), 전사본은 전체 데이터로 학습한 최종 모델(final)
  python step6_apply_all.py --adapter out/final/best --compare_adapter out/stage2/best \
      --eval_sources 0917,er_01 --glossary glossary.tsv --vocab vocab.txt
"""
import argparse
import gc
import glob
import json
from pathlib import Path

import jiwer
import soundfile as sf
import torch

from step3_train_whisper_lora import load_glossary, norm, normalize_terms, strip_tags, terms_in
from step4_transcribe import load_asr, load_audio, transcribe

ROLE_KO = {"doctor": "의사", "patient": "환자", "guardian": "보호자", "staff": "간호사", "unknown": "미상", None: ""}
AUDIO_EXT = (".m4a", ".wav", ".mp3", ".opus", ".wma", ".flac", ".ogg", ".aac")


def free(asr):
    del asr
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def transcribe_chunks(asr, gen, rich, rows, batch=8):
    """정답 조각 wav 들을 한 번에 받아쓰기 -> 글자만 (역할 태그·시간 토큰 제거)"""
    out = []
    for i in range(0, len(rows), batch):
        wavs = [sf.read(r["audio"], dtype="float32")[0] for r in rows[i:i + batch]]
        res = asr(wavs, return_timestamps=rich, generate_kwargs=gen, batch_size=batch)
        out += [strip_tags(x["text"]).strip() for x in res]
    return out


def fmt(v):
    """표 칸 하나: 숫자면 소수 둘째 자리, nan(해당 용어 없음)이면 '-'"""
    return f"{v:>10.2f}" if v == v else f"{'-':>10}"


def cer(ref, hyp):
    r, h = norm(ref), norm(hyp)
    return jiwer.cer(r, h) if r else float("nan")


# ---------------------------------------------------------------------------
# (A) 비교 리포트
# ---------------------------------------------------------------------------
def compare(args, glossary, eval_set, out):
    rows = []
    for f in sorted(glob.glob(f"{args.data}/*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            rows += [json.loads(ln) for ln in fh if ln.strip()]
    if not rows:
        print(f"{args.data}/*.jsonl 이 없음 -> 비교 건너뜀")
        return
    print(f"(A) 비교: 조각 {len(rows)}개를 원본/학습 모델로 각각 받아쓰기")

    asr, gen, rich = load_asr(base=args.base_model, vocab=args.vocab)
    base_hyp = transcribe_chunks(asr, gen, False, rows)
    free(asr)
    asr, gen, rich = load_asr(adapter=args.compare_adapter, vocab=args.vocab)
    ft_hyp = transcribe_chunks(asr, gen, rich, rows)
    free(asr)

    # 표기 통일 후 비교 (Haldol / 할돌 같은 표기 차이를 오류로 치지 않음 - 학습 라벨과 같은 기준)
    nt = (lambda t: normalize_terms(t, glossary)) if glossary else (lambda t: t)
    recs = []
    for r, b_raw, h_raw in zip(rows, base_hyp, ft_hyp):
        ref, b, h = nt(r["text"]), nt(b_raw), nt(h_raw)
        t_ref = terms_in(ref, glossary) if glossary else set()
        t_b = terms_in(b, glossary) if glossary else set()
        t_h = terms_in(h, glossary) if glossary else set()
        recs.append({
            "source": r["source"], "split": "eval" if r["source"] in eval_set else "train",
            "start": r["start"], "end": r["end"], "ref": ref, "base": b, "ft": h,
            "base_raw": b_raw, "ft_raw": h_raw,      # 표기 통일 전, 모델이 실제로 낸 글자
            "cer_base": cer(ref, b), "cer_ft": cer(ref, h),
            "terms_fixed": sorted((t_ref - t_b) & t_h),     # 원본은 놓치고 학습 모델은 맞힘
            "terms_broken": sorted((t_ref & t_b) - t_h),    # 원본은 맞혔는데 학습 후 놓침
            "terms_ref": sorted(t_ref), "terms_ft": sorted(t_ref & t_h), "terms_base": sorted(t_ref & t_b),
        })

    rep = out / "report"
    rep.mkdir(parents=True, exist_ok=True)
    with open(rep / "compare.tsv", "w", encoding="utf-8") as f:
        f.write("split\tsource\tstart\tend\tcer_base\tcer_ft\tdelta\tterms_fixed\tterms_broken\tref\t"
                "base_raw\tft_raw\n")
        for x in sorted(recs, key=lambda x: (x["split"] != "eval", x["cer_ft"] - x["cer_base"])):
            f.write(f"{x['split']}\t{x['source']}\t{x['start']}\t{x['end']}\t{x['cer_base']:.3f}\t{x['cer_ft']:.3f}\t"
                    f"{x['cer_ft'] - x['cer_base']:+.3f}\t{','.join(x['terms_fixed'])}\t{','.join(x['terms_broken'])}\t"
                    f"{x['ref']}\t{x['base_raw']}\t{x['ft_raw']}\n")

    def corpus(xs, key):
        pairs = [(norm(x["ref"]), norm(x[key])) for x in xs if norm(x["ref"])]
        return jiwer.cer([a for a, _ in pairs], [b for _, b in pairs]) if pairs else float("nan")

    def recall(xs, key):
        need = sum(len(x["terms_ref"]) for x in xs)
        return (sum(len(x[key]) for x in xs) / need if need else float("nan")), need

    lines = [f"원본: {args.base_model}   학습: {args.compare_adapter}",
             "※ train 조각은 학습 때 본 것이라 좋아지는 게 당연함. 실력은 eval 숫자로 판단.",
             "※ CER·용어는 glossary 표기 통일 후 비교 (Haldol=할돌). 아래 예시의 원본/학습 글자는 통일 전 그대로.", ""]
    lines.append(f"{'구분':<22}{'조각':>5}{'CER 원본':>10}{'CER 학습':>10}{'용어 원본':>10}{'용어 학습':>10}")
    groups = [("eval 전체", [x for x in recs if x["split"] == "eval"]),
              ("train 전체", [x for x in recs if x["split"] == "train"])]
    groups += [(f"  {s} ({'eval' if s in eval_set else 'train'})", [x for x in recs if x["source"] == s])
               for s in sorted({x["source"] for x in recs})]
    for name, xs in groups:
        if not xs:
            continue
        rb, n = recall(xs, "terms_base")
        rf, _ = recall(xs, "terms_ft")
        lines.append(f"{name:<22}{len(xs):>5}{corpus(xs, 'base'):>10.3f}{corpus(xs, 'ft'):>10.3f}"
                     f"{fmt(rb)}{fmt(rf)}   (용어 {n}회)")

    for split in ("eval", "train"):
        xs = [x for x in recs if x["split"] == split]
        if not xs:
            continue
        fixed, broken = {}, {}
        for x in xs:
            for t in x["terms_fixed"]:
                fixed[t] = fixed.get(t, 0) + 1
            for t in x["terms_broken"]:
                broken[t] = broken.get(t, 0) + 1
        lines += ["", f"== [{split}] 학습 후 새로 알아듣게 된 용어 (원본 X -> 학습 O) =="]
        lines += [f"  {t}: {n}회" for t, n in sorted(fixed.items(), key=lambda kv: -kv[1])] or ["  (없음)"]
        lines += [f"== [{split}] 학습 후 놓치게 된 용어 (원본 O -> 학습 X) =="]
        lines += [f"  {t}: {n}회" for t, n in sorted(broken.items(), key=lambda kv: -kv[1])] or ["  (없음)"]
        better = sorted(xs, key=lambda x: x["cer_ft"] - x["cer_base"])
        improved = [x for x in better if x["cer_ft"] < x["cer_base"]]
        lines += ["", f"== [{split}] 더 잘 듣게 된 조각 {len(improved)}개 중 상위 5개 (전체는 compare.tsv) =="]
        for x in improved[:5]:
            lines += [f"  {x['source']} {x['start']:.0f}s  CER {x['cer_base']:.2f} -> {x['cer_ft']:.2f}",
                      f"    정답: {x['ref']}", f"    원본: {x['base_raw']}", f"    학습: {x['ft_raw']}"]
        if not improved:
            lines.append("  (없음)")
        worse = [x for x in reversed(better) if x["cer_ft"] > x["cer_base"]][:3]
        if worse:
            lines += [f"== [{split}] 나빠진 조각 (확인 필요) =="]
            for x in worse:
                lines += [f"  {x['source']} {x['start']:.0f}s  CER {x['cer_base']:.2f} -> {x['cer_ft']:.2f}",
                          f"    정답: {x['ref']}", f"    원본: {x['base_raw']}", f"    학습: {x['ft_raw']}"]
    (rep / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:5 + len(groups)]))
    print(f"-> {rep}/summary.txt, compare.tsv")


# ---------------------------------------------------------------------------
# (B) 녹음별 정리된 전사본
# ---------------------------------------------------------------------------
def organize(segs, gap=1.5):
    """같은 역할이 끊김 없이 이어 말한 세그먼트는 한 덩어리로 합친다."""
    turns = []
    for s in segs:
        if turns and s["role"] and turns[-1]["role"] == s["role"] and s["start"] - turns[-1]["end"] < gap:
            turns[-1]["end"] = s["end"]
            turns[-1]["text"] += " " + s["text"]
            turns[-1]["seg_ids"].append(s["id"])
        else:
            turns.append({"role": s["role"], "start": s["start"], "end": s["end"], "text": s["text"],
                          "seg_ids": [s["id"]]})
    return turns


def mmss(t):
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


DRAFT_ROLE = {"doctor": "의사", "patient": "환자", "guardian": "보호자", "staff": "간호사"}


def draft_answer(turns):
    """정리된 덩어리 -> ARIAD answer 양식 초안. 사람이 고치면 그대로 다음 학습의 정답지가 된다.
    - 덩어리마다 (mm:ss) 를 붙인다 -> step2 정렬의 기준점이 되어 긴 녹음도 정확히 맞춰짐
    - 역할을 모르면 '발화자 1' (고칠 때 의사 이름이나 역할로 바꾼다)"""
    lines = ["-- 모델이 만든 초안. 틀린 글자·역할을 고친 뒤 raw/<녹음>.answer.txt 로 넣으면 다음 학습에 쓰인다.",
             "-- 의사는 '의사:' 대신 이름으로 바꾸면 목소리 등록에도 쓰인다 (예: 김OO:)."]
    for t in turns:
        who = DRAFT_ROLE.get(t["role"], "발화자 1")
        lines.append(f"{who}: {t['text']} ({mmss(t['start'])})")
    return "\n".join(lines) + "\n"


def transcripts(args, out):
    files = sorted(p for p in Path(args.audio_dir).iterdir() if p.suffix.lower() in AUDIO_EXT)
    if not files:
        print(f"{args.audio_dir} 에 녹음이 없음 -> 전사본 건너뜀")
        return
    print(f"(B) 전사본: 녹음 {len(files)}개를 {args.adapter} 로 받아쓰기")
    asr, gen, rich = load_asr(adapter=args.adapter, vocab=args.vocab)
    d = out / "transcripts"
    d.mkdir(parents=True, exist_ok=True)
    for p in files:
        name = p.name.split(".")[0]
        segs, _ = transcribe(asr, gen, rich, load_audio(str(p)))
        turns = organize(segs)
        head = [f"# {name}   모델: {args.adapter}",
                "# 역할은 모델이 제안한 값이다. 의료진이 확인하기 전까지 확정이 아니다." if rich else
                "# plain 모델: 역할 없음 (화자분리 결과와 합쳐야 역할이 붙음)", ""]
        body = [f"[{mmss(t['start'])}] {ROLE_KO.get(t['role'], t['role']):<4} {t['text']}" if rich else
                f"[{mmss(t['start'])}] {t['text']}" for t in turns]
        (d / f"{name}.txt").write_text("\n".join(head + body) + "\n", encoding="utf-8")
        (d / f"{name}.draft.answer.txt").write_text(draft_answer(turns), encoding="utf-8")
        (d / f"{name}.segments.json").write_text(
            json.dumps({"recording": name, "model": args.adapter, "segments": segs}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        roles = {}
        for t in turns:
            roles[t["role"]] = roles.get(t["role"], 0) + 1
        print(f"  {name}: 세그먼트 {len(segs)}개 -> 덩어리 {len(turns)}개 {roles if rich else ''}")
    free(asr)
    print(f"-> {d}/")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--adapter", required=True, help="전사본에 쓸 모델 (보통 out/final/best)")
    ap.add_argument("--compare_adapter", default=None, help="비교 리포트에 쓸 모델 (보통 out/stage2/best). 기본=--adapter")
    ap.add_argument("--base_model", default=None, help="비교 기준 원본 모델. 기본=adapter 의 base_model.txt")
    ap.add_argument("--data", default="data")
    ap.add_argument("--audio_dir", default="raw")
    ap.add_argument("--eval_sources", default="")
    ap.add_argument("--glossary", default="glossary.tsv")
    ap.add_argument("--vocab", default=None, help="두 모델 모두 같은 용어 힌트를 넣어 공정하게 비교")
    ap.add_argument("--out", default="out/apply")
    ap.add_argument("--skip_compare", action="store_true")
    ap.add_argument("--skip_transcripts", action="store_true")
    args = ap.parse_args()

    args.compare_adapter = args.compare_adapter or args.adapter
    args.base_model = args.base_model or open(f"{args.compare_adapter}/base_model.txt").read().strip()
    eval_set = {x for x in args.eval_sources.split(",") if x}
    glossary = load_glossary(args.glossary) if args.glossary and Path(args.glossary).exists() else []
    if eval_set and args.compare_adapter == args.adapter and Path(f"{args.adapter}/result.json").exists() \
            and json.load(open(f"{args.adapter}/result.json")).get("final"):
        print("주의: 비교 모델이 final(평가 녹음까지 학습한 모델)이라 eval 숫자도 부풀려진다. "
              "--compare_adapter out/stage2/best 를 쓰세요.")
    out = Path(args.out)
    if not args.skip_compare:
        compare(args, glossary, eval_set, out)
    if not args.skip_transcripts:
        transcripts(args, out)


if __name__ == "__main__":
    main()
