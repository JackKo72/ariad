"""
STEP 4. 학습된 모델로 긴 녹음 받아쓰기 (+ 정답 txt 가 있으면 CER 채점)

사용법:
  # 파인튜닝 모델
  python step4_transcribe.py --audio new.m4a --adapter out/whisper-lora/best --vocab vocab.txt
  # 비교용: 원본 모델
  python step4_transcribe.py --audio new.m4a --base openai/whisper-large-v3-turbo --vocab vocab.txt
  # 정답과 비교 채점 (step1 결과 json)
  python step4_transcribe.py --audio raw/0917.m4a --adapter out/whisper-lora/best --ref work/0917.utts.json

  # rich 모델(역할 태그 학습)이면 ARIAD 세그먼트 JSON 도 저장
  python step4_transcribe.py --audio new.m4a --adapter out/stage2/best --json new.segments.json

--vocab : 학습 없이도 효과가 있는 '용어 힌트'. Whisper 의 prompt 로 넣어서 LZP, 할돌, DTR 같은
          약어/약품명이 나올 확률을 높인다. (너무 길면 오히려 환각 -> 200자 이내 권장)
"""
import argparse
import json
import re
import subprocess

import numpy as np
import torch
from transformers import WhisperForConditionalGeneration, WhisperProcessor, pipeline

PUNCT_RE = re.compile(r"[\s\.,\?\!~·…'\"“”‘’:;\-\(\)\[\]]")


def norm(s):
    return PUNCT_RE.sub("", s).lower()


ROLE_SPLIT_RE = re.compile(r"\[(doctor|patient|guardian|staff|unknown)\]")
ROLE_NAMES = ("doctor", "patient", "guardian", "staff", "unknown")


def allow_role_tags(generation_config, tokenizer) -> list[int]:
    """Whisper 는 받아쓸 때 '[' ']' 같은 기호를 아예 못 쓰게 막아 둔다(suppress_tokens).
    rich 모델은 [doctor] 같은 역할 태그를 써야 하므로, 태그에 쓰이는 토큰만 막힘을 풀어 준다.
    (풀지 않으면 '[' 자리에 엉뚱한 글자가 나오고 'doctorctorctor...' 처럼 같은 조각을 반복한다)
    반환: 이번에 풀어 준 토큰 id 목록"""
    tag_ids = set()
    for role in ROLE_NAMES:
        for prefix in ("", " "):  # 문장 맨 앞 '[doctor]' 와 띄어쓰기 뒤 ' [doctor]' 는 토큰이 다르다
            tag_ids.update(tokenizer(f"{prefix}[{role}]", add_special_tokens=False).input_ids)
    old = list(generation_config.suppress_tokens or [])
    generation_config.suppress_tokens = [t for t in old if t not in tag_ids]
    return sorted(tag_ids & set(old))


def rich_to_segments(chunks):
    """Whisper 출력 [{timestamp:(s,e), text:'[doctor] ...'}] -> ARIAD DiarizedSegment 모양.
    - 태그가 없는 덩어리는 앞 덩어리의 역할을 이어받는다
    - 한 덩어리에 태그가 여러 개면 글자 수 비율로 시간을 나눈다
    - 역할은 '제안값'이다. ARIAD 규칙대로 의료진이 확인하기 전까지는 확정이 아니다
      speaker(A/B/C)는 화자분리(sherpa-onnx)가 채운다 -> merge_turns_with_asr_segments 로 시간 기준 결합"""
    segs, role = [], "unknown"
    for c in chunks:
        s, e = c["timestamp"]
        s = s or 0.0
        e = e if e is not None else s
        parts = ROLE_SPLIT_RE.split(c["text"])
        pieces = []
        if parts[0].strip():
            pieces.append((role, parts[0].strip()))
        for r, t in zip(parts[1::2], parts[2::2]):
            role = r
            if t.strip():
                pieces.append((r, t.strip()))
        total = sum(len(t) for _, t in pieces) or 1
        t0 = s
        for r, t in pieces:
            t1 = t0 + (e - s) * len(t) / total
            segs.append({"id": f"seg_{len(segs) + 1:03d}", "speaker": None, "role": r,
                         "role_confidence": None, "role_source": "whisper_tag",
                         "start": round(t0, 2), "end": round(t1, 2), "text": t})
            t0 = t1
    return segs


def load_audio(path, sr=16000):
    out = subprocess.run(["ffmpeg", "-nostdin", "-i", path, "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.float32).copy()


def load_asr(adapter=None, base=None, vocab=None):
    """모델 로드. 반환: (asr pipeline, generate 인자, rich 여부).  step6 도 이 함수를 그대로 쓴다."""
    import os
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    rich = False
    if adapter:
        from peft import PeftModel
        tfile = f"{adapter}/target.txt"
        rich = os.path.exists(tfile) and open(tfile).read().strip() == "rich"
        base_name = open(f"{adapter}/base_model.txt").read().strip()
        processor = WhisperProcessor.from_pretrained(adapter)
        model = WhisperForConditionalGeneration.from_pretrained(base_name, torch_dtype=dtype)
        model = PeftModel.from_pretrained(model, adapter).merge_and_unload()  # 어댑터를 본체에 합침 -> 속도 동일
    else:
        base_name = base or "openai/whisper-large-v3-turbo"
        processor = WhisperProcessor.from_pretrained(base_name, language="korean", task="transcribe")
        model = WhisperForConditionalGeneration.from_pretrained(base_name, torch_dtype=dtype)
    model.to(device).eval()

    if rich:
        print(f"역할 태그 토큰 suppress 해제: {allow_role_tags(model.generation_config, processor.tokenizer)}")
    gen = {"language": "korean", "task": "transcribe"}
    if vocab:
        terms = open(vocab, encoding="utf-8").read().strip()
        ids = list(processor.get_prompt_ids(terms))
        # Whisper 힌트는 최대 (448/2 - 1)=223 토큰. 넘으면 오류가 나므로 앞쪽(<|startofprev|>)은 두고 뒤쪽만 남긴다
        limit = model.config.max_target_positions // 2 - 1
        if len(ids) > limit:
            print(f"용어 힌트가 {len(ids)}토큰이라 뒤쪽 {limit}토큰만 씀 (vocab.txt 를 줄이세요)")
            ids = ids[:1] + ids[-(limit - 1):]
        gen["prompt_ids"] = torch.tensor(ids).to(device)
    asr = pipeline("automatic-speech-recognition", model=model, tokenizer=processor.tokenizer,
                   feature_extractor=processor.feature_extractor, device=device, torch_dtype=dtype,
                   chunk_length_s=30, batch_size=8)
    return asr, gen, rich


def transcribe(asr, gen, rich, audio):
    """긴 녹음 1개 -> 세그먼트 리스트 [{start, end, role, text}]. plain 모델이면 role=None."""
    res = asr(audio, return_timestamps=True, generate_kwargs=gen)
    if rich:
        return rich_to_segments(res["chunks"]), res["text"]
    segs = [{"id": f"seg_{i + 1:03d}", "speaker": None, "role": None,
             "start": round(c["timestamp"][0] or 0.0, 2),
             "end": round(c["timestamp"][1] if c["timestamp"][1] is not None else (c["timestamp"][0] or 0.0), 2),
             "text": c["text"].strip()} for i, c in enumerate(res["chunks"]) if c["text"].strip()]
    return segs, res["text"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--adapter", default=None, help="step3 결과 폴더 (out/whisper-lora/best)")
    ap.add_argument("--base", default=None, help="adapter 없이 원본 모델만 쓸 때")
    ap.add_argument("--vocab", default=None)
    ap.add_argument("--ref", default=None, help="정답 utts.json / gold.json (채점용)")
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", default=None, help="ARIAD 세그먼트 JSON 저장 경로")
    args = ap.parse_args()

    asr, gen, rich = load_asr(args.adapter, args.base, args.vocab)
    segs, full_text = transcribe(asr, gen, rich, load_audio(args.audio))
    text_out = "\n".join(f"[{x['start']:7.1f} - {x['end']:7.1f}] " + (f"({x['role']}) " if x["role"] else "") + x["text"]
                         for x in segs)
    print(text_out)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text_out + "\n")
    if args.json:
        open(args.json, "w", encoding="utf-8").write(json.dumps({"segments": segs}, ensure_ascii=False, indent=1))

    if args.ref:
        import jiwer
        utts = json.load(open(args.ref, encoding="utf-8"))
        utts = utts["segments"] if isinstance(utts, dict) else utts   # gold.json 도 받음
        ref = norm(" ".join(u["text"] for u in utts if not u["noise"]))
        hyp = norm(ROLE_SPLIT_RE.sub(" ", full_text))
        # 주의: 정답 txt 가 녹음 일부만 다루면(예: '이후 사용 안함') 그 뒤 hyp 때문에 CER 이 나빠 보임
        print(f"\nCER (전체 파일 기준, 참고용) = {jiwer.cer(ref, hyp):.4f}")


if __name__ == "__main__":
    main()
