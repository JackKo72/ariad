"""
STEP 3. Whisper + LoRA 파인튜닝

입력 : step2 가 만든 data/*.jsonl  ({"audio": wav경로, "text": 정답, "source": 파일명})
출력 : out/whisper-lora/best/  (LoRA 어댑터 + processor)

핵심 설계
  - LoRA : Whisper 본체(수억~15억 파라미터)는 얼리고, attention 에 작은 행렬(어댑터)만 학습.
           데이터가 수십 분 수준일 때 전체 파인튜닝은 금방 외워버림(과적합) -> LoRA 가 안전.
  - 평가셋 분리 : 같은 녹음의 바로 옆 문장끼리는 목소리/주제가 같아서, 무작위로 섞으면 점수가 부풀려짐.
                 그래서 녹음마다 "뒤쪽 20%" 를 평가용으로 떼어냄 (시간상 연속 구간 = 정직한 평가).
  - 지표 : CER(글자 오류율). 한국어는 띄어쓰기가 제각각이라 WER 보다 CER 이 맞음.
  - 학습 전 baseline CER 을 먼저 찍어서, 학습이 실제로 좋아졌는지 비교.

설치:
  pip install torch transformers peft accelerate soundfile librosa jiwer
사용법(예):
  python step3_train_whisper_lora.py --data "data/*.jsonl" --model openai/whisper-large-v3-turbo --out out/whisper-lora
  # GPU 가 작거나 없으면: --model openai/whisper-small --batch 4
"""
import argparse
import glob
import json
import os
import random
import re
from dataclasses import dataclass

import jiwer
import numpy as np
import soundfile as sf
import torch
from peft import LoraConfig, PeftModel, get_peft_model
from transformers import (Seq2SeqTrainer, Seq2SeqTrainingArguments, WhisperForConditionalGeneration,
                          WhisperProcessor)

from step4_transcribe import allow_role_tags

PUNCT_RE = re.compile(r"[\s\.,\?\!~·…'\"“”‘’:;\-\(\)\[\]]")


TS_TOKEN_RE = re.compile(r"<\|\d+\.\d+\|>")
ROLE_TAG_RE = re.compile(r"\[(doctor|patient|guardian|staff|unknown)\]")


def strip_tags(s):
    """rich 출력에서 시간 토큰·역할 태그를 지우고 글자만 남김 (plain CER 비교용)"""
    return ROLE_TAG_RE.sub(" ", TS_TOKEN_RE.sub(" ", s))


def norm(s):
    return PUNCT_RE.sub("", strip_tags(s)).lower()


def by_role(s):
    """'[doctor] 가나 [patient] 다라 [doctor] 마' -> {'doctor': '가나마', 'patient': '다라'}"""
    out, role = {}, "unknown"
    for piece in re.split(r"(\[(?:doctor|patient|guardian|staff|unknown)\])", TS_TOKEN_RE.sub(" ", s)):
        m = ROLE_TAG_RE.fullmatch(piece.strip())
        if m:
            role = m.group(1)
        elif norm(piece):
            out[role] = out.get(role, "") + norm(piece)
    return out


def role_cer(refs, hyps):
    """역할까지 맞아야 맞은 글자로 치는 CER. 글자는 맞아도 [patient] 를 [doctor] 로 붙이면 틀림."""
    err = tot = 0
    for r, h in zip(refs, hyps):
        rr, hh = by_role(r), by_role(h)
        for role in set(rr) | set(hh):
            a, b = rr.get(role, ""), hh.get(role, "")
            tot += len(a)
            err += len(b) if not a else round(jiwer.cer(a, b) * len(a)) if b else len(a)
    return err / tot if tot else float("nan")


# ---------------------------------------------------------------------------
# 의학용어 사전 (glossary.tsv) : 표기 통일 + 용어 인식률(term recall) 측정 + 오버샘플링에 사용
# ---------------------------------------------------------------------------
def load_glossary(path):
    """반환: [(표준표기, [표준표기, 변형1, ...]), ...]"""
    if not path:
        return []
    terms = []
    for ln in open(path, encoding="utf-8"):
        ln = ln.rstrip("\n")
        if not ln.strip() or ln.startswith("#"):
            continue
        canon, _, variants = ln.partition("\t")
        forms = [canon.strip()] + [v.strip() for v in variants.split("|") if v.strip()]
        terms.append((canon.strip(), forms))
    return terms


def _term_pattern(form):
    f = re.escape(norm(form))
    # 영문 약어는 앞뒤가 영문이면 안 됨 ("CT" 가 "infection" 안에서 잡히지 않도록)
    return re.compile(rf"(?<![a-z]){f}(?![a-z])") if re.search(r"[a-z]", norm(form)) else re.compile(f)


def normalize_terms(text, glossary):
    """라벨의 표기 변형을 표준표기로 통일 (Haldol -> 할돌). 같은 소리의 다른 표기만 바꾼다."""
    for canon, forms in glossary:
        for v in sorted(forms[1:], key=len, reverse=True):
            text = re.sub(rf"(?<![A-Za-z]){re.escape(v)}(?![A-Za-z])", canon, text)
    return text


def terms_in(text, glossary):
    n = norm(text)
    return {canon for canon, forms in glossary if any(_term_pattern(f).search(n) for f in forms)}


# ---------------------------------------------------------------------------
# 데이터
# ---------------------------------------------------------------------------
def load_rows(pattern, eval_ratio, eval_sources=None):
    rows = []
    for f in sorted(glob.glob(pattern)):
        with open(f, encoding="utf-8") as fh:
            rows += [json.loads(ln) for ln in fh if ln.strip()]
    if eval_sources:
        # 권장(데이터 1시간 이상): 녹음 파일 통째로 평가용 -> 처음 보는 날/환자에 대한 정직한 점수
        ev = set(eval_sources)
        missing = ev - {r["source"] for r in rows}
        assert not missing, f"eval_sources 에 없는 이름: {missing}"
        return [r for r in rows if r["source"] not in ev], [r for r in rows if r["source"] in ev]
    by_src = {}
    for r in rows:
        by_src.setdefault(r["source"], []).append(r)
    train, evals = [], []
    for src, rs in by_src.items():
        rs.sort(key=lambda r: r["start"])
        n_eval = max(1, int(len(rs) * eval_ratio))
        train += rs[:-n_eval]
        evals += rs[-n_eval:]
    return train, evals


class WavDataset(torch.utils.data.Dataset):
    def __init__(self, rows, processor, augment=False, glossary=None, field="text"):
        self.rows, self.p, self.augment, self.glossary = rows, processor, augment, glossary or []
        self.field = field   # "text"(plain) 또는 "text_rich"(역할 태그 + 시간 토큰)

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        r = self.rows[i]
        wav, sr = sf.read(r["audio"], dtype="float32")
        assert sr == 16000, f"{r['audio']} 는 16kHz 여야 함 (step2 가 16kHz 로 저장)"
        if self.augment:
            # 아주 가벼운 증강: 볼륨 변화 + 약한 잡음 (병동 소음 환경 흉내). 데이터 적을 때 과적합 완화
            wav = wav * random.uniform(0.6, 1.4)
            wav = wav + np.random.randn(len(wav)).astype(np.float32) * random.uniform(0, 0.004)
        feats = self.p.feature_extractor(wav, sampling_rate=16000).input_features[0]
        text = r[self.field]
        text = normalize_terms(text, self.glossary) if self.glossary else text
        # plain: <|sot|><|ko|><|transcribe|><|notimestamps|> 글자 <|eot|>
        # rich : <|sot|><|ko|><|transcribe|> <|0.00|>[doctor] 글자<|2.40|> ... <|eot|>
        labels = self.p.tokenizer(text).input_ids  # <|startoftranscript|><|ko|><|transcribe|><|notimestamps|> ... <|eot|>
        return {"input_features": feats, "labels": labels}


@dataclass
class Collator:
    processor: WhisperProcessor
    decoder_start_token_id: int

    def __call__(self, feats):
        x = self.processor.feature_extractor.pad([{"input_features": f["input_features"]} for f in feats],
                                                 return_tensors="pt")
        y = self.processor.tokenizer.pad([{"input_ids": f["labels"]} for f in feats], return_tensors="pt")
        labels = y["input_ids"].masked_fill(y.attention_mask.ne(1), -100)  # 패딩은 loss 에서 제외
        # 모델이 decoder_start_token 을 스스로 앞에 붙이므로, 라벨 맨 앞에 있으면 제거
        if (labels[:, 0] == self.decoder_start_token_id).all():
            labels = labels[:, 1:]
        x["labels"] = labels
        return x


def save_adapter(model, processor, best_dir, args):
    model.save_pretrained(best_dir)        # LoRA 어댑터만 저장 (수십 MB)
    processor.save_pretrained(best_dir)
    with open(f"{best_dir}/base_model.txt", "w") as f:
        f.write(args.model)
    with open(f"{best_dir}/target.txt", "w") as f:
        f.write(args.target)   # step4/step6 가 rich 출력 해석 여부를 여기서 읽음


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/*.jsonl")
    ap.add_argument("--model", default="openai/whisper-large-v3-turbo")
    ap.add_argument("--out", default="out/whisper-lora")
    ap.add_argument("--eval_ratio", type=float, default=0.2)
    ap.add_argument("--eval_sources", default=None, help="평가용 녹음 이름들, 쉼표구분 (예: 0917,1003). 지정하면 eval_ratio 무시")
    ap.add_argument("--epochs", type=float, default=8)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--grad_accum", type=int, default=1)
    ap.add_argument("--lora_r", type=int, default=16)
    ap.add_argument("--no_augment", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    # --- 단계적 학습 옵션 ---
    ap.add_argument("--target", default="plain", choices=["plain", "rich"],
                    help="plain=글자만, rich=역할 태그+시간 토큰까지 출력하도록 학습")
    ap.add_argument("--glossary", default=None, help="glossary.tsv: 표기 통일 + term recall 측정")
    ap.add_argument("--eval_glossary", default=None,
                    help="term recall 을 셀 때만 쓸 목록 (기본=--glossary). 학습 목록이 다른 실행끼리 같은 잣대로 비교할 때")
    ap.add_argument("--final", action="store_true",
                    help="최종 모델: 평가 녹음까지 전부 학습에 넣고, 평가 없이 --epochs 만큼만 학습 "
                         "(epochs 는 앞선 평가 실행의 best_epoch 을 그대로 씀)")
    ap.add_argument("--init_adapter", default=None, help="1단계 결과(out/stage1/best)에서 이어서 학습 = 2단계")
    ap.add_argument("--term_oversample", type=int, default=1,
                    help="의학용어가 들어간 조각을 N배로 반복 (2단계에서 2~3 권장, 1=끔)")
    args = ap.parse_args()

    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    # seed 가 같아도 GPU 는 덧셈 순서가 매번 조금씩 달라 결과가 흔들린다. 가능한 연산은 결정적으로 돌린다.
    # (결정적 구현이 없는 연산은 경고만 하고 그대로 돈다 -> 완전히 같지는 않을 수 있음. 학습은 약간 느려짐)
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    torch.use_deterministic_algorithms(True, warn_only=True)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    use_cuda = torch.cuda.is_available()
    bf16 = use_cuda and torch.cuda.is_bf16_supported()
    fp16 = use_cuda and not bf16

    # 1) processor : 한국어 전사 모드로 고정
    processor = WhisperProcessor.from_pretrained(args.model, language="korean", task="transcribe")
    rich = args.target == "rich"
    if rich:
        # <|notimestamps|> 를 빼고 시간 토큰을 예측하는 모드. "<|1.00|>" 가 토큰 하나로 읽히는지 먼저 확인
        processor.tokenizer.set_prefix_tokens(language="korean", task="transcribe", predict_timestamps=True)
        ids = processor.tokenizer("<|1.00|>", add_special_tokens=False).input_ids
        assert len(ids) == 1, ("이 tokenizer 는 시간 토큰을 한 토큰으로 읽지 못함 -> transformers 를 최신으로 "
                               "올리거나 --target plain 사용")

    # 2) 데이터
    glossary = load_glossary(args.glossary)
    eval_glossary = load_glossary(args.eval_glossary) if args.eval_glossary else glossary
    train_rows, eval_rows = load_rows(args.data, args.eval_ratio,
                                     args.eval_sources.split(",") if args.eval_sources else None)
    if args.final:
        # 평가 실행에서 설정(epoch, lr)을 정했으니, 이제 평가 녹음도 학습에 넣어 데이터를 최대한 쓴다.
        # 이 모델은 점수를 잴 데이터가 없다 -> 점수는 앞선 stage 의 result.json 을 기준으로 삼는다.
        train_rows, eval_rows = train_rows + eval_rows, []
    if rich:
        n0 = len(train_rows) + len(eval_rows)
        train_rows = [r for r in train_rows if r.get("text_rich")]
        eval_rows = [r for r in eval_rows if r.get("text_rich")]
        print(f"rich target: 겹침/역할미상 조각 제외 {n0} -> {len(train_rows) + len(eval_rows)}")
    print(f"train={len(train_rows)} ({sum(r['duration'] for r in train_rows)/60:.1f}min)  "
          f"eval={len(eval_rows)} ({sum(r['duration'] for r in eval_rows)/60:.1f}min)")

    # 2단계: 의학용어가 들어간 조각을 N배 반복. 나머지 일반 조각도 그대로 남겨서(replay)
    #        1단계에서 배운 일반 정확도를 잊지 않게 한다.
    if glossary and args.term_oversample > 1:
        term_rows = [r for r in train_rows if terms_in(r["text"], glossary)]
        train_rows = train_rows + term_rows * (args.term_oversample - 1)
        print(f"term oversample x{args.term_oversample}: 용어 포함 조각 {len(term_rows)}개 -> train={len(train_rows)}")

    field = "text_rich" if rich else "text"
    train_ds = WavDataset(train_rows, processor, augment=not args.no_augment, glossary=glossary, field=field)
    eval_ds = WavDataset(eval_rows, processor, augment=False, glossary=glossary, field=field)

    # 3) 모델 + LoRA
    # 학습은 float32 가중치로 한다 (fp16/bf16 은 Trainer 가 계산할 때만 씀).
    # transformers 5.x 는 기본이 dtype="auto"(모델 설정의 float16)라서 명시하지 않으면
    # 입력(float32)과 가중치(Half)가 어긋난다. torch_dtype 은 4.x 이름이고 5.x 에서도 받는다.
    model = WhisperForConditionalGeneration.from_pretrained(args.model, torch_dtype=torch.float32)
    model.generation_config.language = "korean"
    model.generation_config.task = "transcribe"
    model.generation_config.forced_decoder_ids = None
    model.generation_config.return_timestamps = rich
    if rich:
        # 학습 중 평가(generate)에서도 [doctor] 태그를 쓸 수 있게
        print(f"역할 태그 토큰 suppress 해제: {allow_role_tags(model.generation_config, processor.tokenizer)}")
    model.config.forced_decoder_ids = None
    model.config.use_cache = False

    if args.init_adapter:
        # 2단계: 1단계 어댑터를 불러와서 계속 학습 (새 어댑터를 만들지 않음)
        model = PeftModel.from_pretrained(model, args.init_adapter, is_trainable=True)
    else:
        lora = LoraConfig(r=args.lora_r, lora_alpha=args.lora_r * 2, lora_dropout=0.05, bias="none",
                          target_modules=["q_proj", "k_proj", "v_proj", "out_proj"])
        model = get_peft_model(model, lora)
    model.print_trainable_parameters()   # 보통 전체의 1% 안팎만 학습됨

    # 4) 평가 지표 (CER)
    def compute_metrics(pred):
        pred_ids = pred.predictions
        label_ids = pred.label_ids.copy()
        label_ids[label_ids == -100] = processor.tokenizer.pad_token_id
        hyp = processor.batch_decode(pred_ids, skip_special_tokens=True)
        ref = processor.batch_decode(label_ids, skip_special_tokens=True)
        pairs = [(norm(r), norm(h)) for r, h in zip(ref, hyp) if norm(r)]
        cer = jiwer.cer([r for r, _ in pairs], [h for _, h in pairs])
        for r, h in list(zip(ref, hyp))[:3]:
            print(f"  REF: {r}\n  HYP: {h}")
        out = {"cer": cer}                    # 글자만 비교 (태그/시간 제거 후)
        if rich:
            out["role_cer"] = role_cer(ref, hyp)  # 역할까지 맞아야 정답
        if eval_glossary:
            # term recall = 정답에 나온 의학용어 중, 모델 출력에도 나온 비율
            need = hit = 0
            for r, h in zip(ref, hyp):
                t_ref = terms_in(r, eval_glossary)
                need += len(t_ref)
                hit += len(t_ref & terms_in(h, eval_glossary))
            out["term_recall"] = hit / need if need else float("nan")
            out["term_count"] = need
        return out

    # transformers 5.x 에서 warmup_ratio 가 없어지고 warmup_steps 에 0~1 소수(비율)를 넣게 바뀜. 4.x 는 warmup_ratio.
    import dataclasses
    has_ratio = "warmup_ratio" in {f.name for f in dataclasses.fields(Seq2SeqTrainingArguments)}
    warmup = {"warmup_ratio": 0.1} if has_ratio else {"warmup_steps": 0.1}
    targs = Seq2SeqTrainingArguments(
        output_dir=args.out,
        **warmup,
        per_device_train_batch_size=args.batch,
        per_device_eval_batch_size=args.batch,
        gradient_accumulation_steps=args.grad_accum,
        # 층마다 입력만 남기고 역전파 때 다시 계산 -> 8GB GPU 에서도 학습 가능 (대신 30% 정도 느려짐).
        # use_reentrant=False: 본체를 얼린 LoRA 학습에서 기울기가 끊기지 않게 하는 권장 설정
        gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        learning_rate=args.lr,
        num_train_epochs=args.epochs,
        lr_scheduler_type="linear",
        weight_decay=0.01,
        bf16=bf16, fp16=fp16,
        eval_strategy="no" if args.final else "epoch",
        save_strategy="no" if args.final else "epoch",
        save_total_limit=2,
        load_best_model_at_end=not args.final,   # 평가 CER 이 가장 낮은 epoch 으로 되돌림 -> 과적합 방지
        metric_for_best_model="cer",
        greater_is_better=False,
        predict_with_generate=True,
        generation_max_length=225,
        logging_steps=5,
        remove_unused_columns=False,
        label_names=["labels"],
        dataloader_num_workers=2,
        report_to="none",
        seed=args.seed,
    )
    trainer = Seq2SeqTrainer(
        model=model, args=targs, train_dataset=train_ds, eval_dataset=None if args.final else eval_ds,
        data_collator=Collator(processor, model.config.decoder_start_token_id),
        compute_metrics=compute_metrics,
    )

    best_dir = f"{args.out}/best"
    if args.final:
        print(f"\n=== 최종 학습: 전체 {len(train_rows)}개 조각, {args.epochs} epoch, 평가 없음 ===")
        trainer.train()
        save_adapter(model, processor, best_dir, args)
        json.dump({"final": True, "target": args.target, "epochs": args.epochs, "train": len(train_rows)},
                  open(f"{best_dir}/result.json", "w"), indent=1)
        print(f"saved -> {best_dir}")
        return

    print("\n=== 학습 전 baseline ===")
    base = trainer.evaluate()
    print(f"baseline CER = {base['eval_cer']:.4f}")

    trainer.train()

    print("\n=== 학습 후 (best epoch) ===")
    final = trainer.evaluate()
    print(f"baseline CER = {base['eval_cer']:.4f}  ->  fine-tuned CER = {final['eval_cer']:.4f}")
    if rich:
        print(f"role CER     = {base.get('eval_role_cer', float('nan')):.4f}  ->  {final['eval_role_cer']:.4f}"
              "   (baseline 은 태그를 모르므로 높게 나오는 게 정상)")
    if eval_glossary:
        print(f"term recall  = {base.get('eval_term_recall', float('nan')):.3f}  ->  "
              f"{final.get('eval_term_recall', float('nan')):.3f}   (용어 {final.get('eval_term_count', 0)}회)")

    save_adapter(model, processor, best_dir, args)
    # 평가 CER 이 가장 낮았던 epoch -> 최종 학습(--final)의 epoch 수로 그대로 쓴다
    evals = [(h["eval_cer"], h["epoch"]) for h in trainer.state.log_history if "eval_cer" in h and h.get("epoch")]
    best_epoch = max(1, round(min(evals)[1])) if evals else args.epochs
    print(f"best epoch = {best_epoch}")
    json.dump({"best_epoch": best_epoch, "baseline_cer": base["eval_cer"], "finetuned_cer": final["eval_cer"],
               "baseline_term_recall": base.get("eval_term_recall"), "finetuned_term_recall": final.get("eval_term_recall"),
               "baseline_role_cer": base.get("eval_role_cer"), "finetuned_role_cer": final.get("eval_role_cer"),
               "term_count": final.get("eval_term_count"), "glossary": args.glossary,
               "seed": args.seed, "eval_sources": args.eval_sources,
               "eval_glossary": args.eval_glossary or args.glossary,
               "target": args.target, "train": len(train_rows), "eval": len(eval_rows)}, open(f"{best_dir}/result.json", "w"), indent=1)
    print(f"saved -> {best_dir}")


if __name__ == "__main__":
    main()
