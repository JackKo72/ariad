#!/usr/bin/env python3
"""녹음 파일 → 화자 표시 전사 TXT (Claude 프로젝트 교정용 두 번째 전사본).

기존 provider를 그대로 호출만 한다 (파이프라인 코드는 수정하지 않음):
  --engine gpu (기본): ParallelASRProvider
      ASR = faster-whisper large-v3 (CUDA), 화자분리 = sherpa-onnx (CPU), 별도 프로세스 동시 실행
  --engine cpu: SherpaOnnxASRProvider (sherpa-onnx Whisper large-v3, CPU)

출력: 오디오와 같은 폴더에 {오디오 파일명}_whisper.txt (--out으로 바꿀 수 있음)
  화자 A 00:00
  발화

사용 예:
  apps/api/.venv/bin/python scripts/transcribe_for_review.py drafts/261122_172242.m4a --speakers 2
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "apps" / "api"))


def _mmss(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m:02d}:{s:02d}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("audio", type=Path)
    parser.add_argument("--speakers", type=int, default=0, help="화자 수를 알면 지정 (0 = 자동 추정)")
    parser.add_argument("--engine", choices=["gpu", "cpu"], default="gpu")
    parser.add_argument("--models-dir", default=str(REPO_ROOT / "apps" / "api" / "models"),
                        help="sherpa-onnx 모델 폴더 (화자분리 모델은 두 엔진 모두 필요)")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    from app.domain.models import AudioAsset

    audio = args.audio.resolve()
    out = args.out or audio.with_name(f"{audio.stem}_whisper.txt")
    asset = AudioAsset(
        id="review", encounter_id="review", kind="original",
        original_filename=audio.name, size_bytes=audio.stat().st_size,
        duration_seconds=0.0, created_at="",
    )

    if args.engine == "gpu":
        from app.providers.parallel_asr import ParallelASRProvider

        provider = ParallelASRProvider(models_dir=args.models_dir, num_speakers=args.speakers)
        engine_label = "faster-whisper large-v3 (CUDA) + sherpa-onnx 화자분리"
    else:
        from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

        provider = SherpaOnnxASRProvider(models_dir=args.models_dir, num_speakers=args.speakers)
        engine_label = "sherpa-onnx Whisper large-v3 (CPU) + sherpa-onnx 화자분리"

    t0 = time.perf_counter()
    try:
        segments = provider.transcribe(asset, str(audio))
    finally:
        if hasattr(provider, "close"):
            provider.close()  # GPU 엔진의 worker 프로세스 정리
    elapsed = time.perf_counter() - t0

    lines = [
        f"[Whisper 전사본] 원본: {audio.name}",
        f"엔진: {engine_label} / 화자 수 지정: {args.speakers or '자동'} / 처리 {elapsed:.0f}초",
        "화자 A/B는 자동 군집 결과이며 의사·환자 배정 전 상태임",
        "",
    ]
    for seg in segments:
        lines += [f"화자 {seg.speaker} {_mmss(seg.start)}", seg.text, ""]
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"{len(segments)}개 발화, {elapsed:.0f}초 → {out}")
    return 0


if __name__ == "__main__":  # GPU 엔진이 spawn 방식 worker를 쓰므로 필수
    sys.exit(main())
