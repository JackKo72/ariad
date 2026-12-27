"""Real local ASR provider: offline Whisper + pyannote diarization + Silero
VAD via sherpa-onnx (tasks/02_AUDIO_PIPELINE.md section 8, adapted from the
clinician-provided asr_pipeline.py reference script).

Model weights (~GB, Whisper large-v3 in particular) are not bundled and are
not fetched by this code -- GitHub Releases, where sherpa-onnx publishes
them, is unreachable from this development sandbox. Download them on a
machine with normal internet access and point ARIAD_SHERPA_MODELS_DIR at
the directory (see README.md for the exact layout/URLs). transcribe()
checks for the files up front and raises AsrProviderFailed with a clear
message rather than a stack trace if they're missing.

The sherpa_onnx package itself is imported lazily (inside methods, not at
module import time) so this module -- and therefore app.dependencies --
still imports fine in demo-only environments that never installed it.

Pure segment-merging/filtering logic lives in module-level functions with
no sherpa_onnx dependency, so it's unit-testable without real models or the
package installed (see apps/api/tests/test_sherpa_onnx_asr_provider.py).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import wave
from contextlib import nullcontext
from pathlib import Path
from typing import NamedTuple, Optional

from app.audio.preprocess import standardize_audio
from app.domain.errors import AsrProviderFailed
from app.domain.models import AudioAsset, DiarizedSegment
from app.observability import StageTimer

logger = logging.getLogger("ariad.audio")

DEFAULT_MODELS_DIR = "./models"

# Same hallucination denylist + heuristics as the reference script: short
# filler, punctuation-only, non-Korean-script, or known ASR hallucination
# phrases that stationary-noise/silence tends to produce.
_HALLUCINATION_PHRASES = ["이곳은 한국", "공공기관", "구독", "시청해주셔", "MBC", "KBS 뉴스"]
_NON_KOREAN_RE = re.compile(r"[Ͱ-ϿЀ-ӿ؀-ۿ぀-ヿ一-鿿]")


class DiarizationTurn(NamedTuple):
    start: float
    end: float
    speaker_index: int


def merge_diarization_turns(
    raw_turns: list[DiarizationTurn],
    *,
    max_segment_seconds: float = 28.0,
    merge_gap_seconds: float = 0.8,
) -> list[DiarizationTurn]:
    """Merges adjacent same-speaker turns separated by a short gap, then
    splits anything still longer than max_segment_seconds into roughly
    equal pieces (Whisper's practical single-pass length limit)."""
    merged: list[DiarizationTurn] = []
    for turn in raw_turns:
        if (
            merged
            and merged[-1].speaker_index == turn.speaker_index
            and turn.start - merged[-1].end < merge_gap_seconds
        ):
            merged[-1] = DiarizationTurn(merged[-1].start, turn.end, turn.speaker_index)
        else:
            merged.append(turn)

    split: list[DiarizationTurn] = []
    for turn in merged:
        duration = turn.end - turn.start
        if duration <= max_segment_seconds:
            split.append(turn)
            continue
        pieces = int(-(-duration // max_segment_seconds))  # ceil
        step = duration / pieces
        for i in range(pieces):
            piece_start = turn.start + i * step
            piece_end = min(turn.start + (i + 1) * step, turn.end)
            split.append(DiarizationTurn(piece_start, piece_end, turn.speaker_index))
    return split


def is_garbage_text(text: str, speech_seconds: float) -> bool:
    """True if `text` looks like ASR hallucination rather than real speech:
    near-silence, punctuation only, non-Korean script, or a known
    hallucination phrase."""
    cleaned = text.strip().lstrip("-").strip()
    if speech_seconds < 0.3 or len(cleaned) <= 1:
        return True
    if re.fullmatch(r"[\W_]+", cleaned):
        return True
    if _NON_KOREAN_RE.search(cleaned):
        return True
    return any(phrase in cleaned for phrase in _HALLUCINATION_PHRASES)


def merge_adjacent_same_speaker(
    rows: list[dict], *, gap_seconds: float = 8.0
) -> list[dict]:
    """Final utterance merge: adjacent same-speaker rows within gap_seconds
    become one row, so a clinician reviews natural turns instead of
    Whisper's raw (often choppy) segment boundaries."""
    merged: list[dict] = []
    for row in rows:
        text = row["text"].lstrip("-").strip()
        if merged and merged[-1]["speaker_index"] == row["speaker_index"] and (
            row["start"] - merged[-1]["end"] < gap_seconds
        ):
            merged[-1]["text"] += " " + text
            merged[-1]["end"] = row["end"]
        else:
            merged.append({**row, "text": text})
    return merged


def _speaker_label(index: int) -> str:
    return chr(ord("A") + index)


def _model_paths(models_dir: str) -> dict[str, Path]:
    root = Path(models_dir)
    whisper_dir = root / "sherpa-onnx-whisper-large-v3"
    return {
        "whisper_encoder": whisper_dir / "large-v3-encoder.int8.onnx",
        "whisper_decoder": whisper_dir / "large-v3-decoder.int8.onnx",
        "whisper_tokens": whisper_dir / "large-v3-tokens.txt",
        "segmentation": root / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx",
        "embedding": root / "emb.onnx",
        "vad": root / "silero_vad.onnx",
    }


def models_available(models_dir: str) -> bool:
    return all(path.exists() for path in _model_paths(models_dir).values())


def build_diarizer(models_dir: str, provider: str = "cpu", num_speakers: int = 0):
    """Builds one sherpa-onnx speaker-diarization instance. Extracted out of
    SherpaOnnxASRProvider._ensure_models_loaded (tasks/05_ASR_HARDWARE_SPEEDUP.md
    Path B) so app.providers.parallel_asr's diarization worker process can
    build the exact same config without duplicating it."""
    import sherpa_onnx

    paths = _model_paths(models_dir)
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(paths["segmentation"]))
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(paths["embedding"]), num_threads=2, provider=provider),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=num_speakers if num_speakers > 0 else -1,
            threshold=0.6 if num_speakers <= 0 else 0.5,
        ),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    return sherpa_onnx.OfflineSpeakerDiarization(config)


def build_vad_config(models_dir: str, provider: str = "cpu"):
    """Builds one sherpa-onnx VAD config (sample_rate must still be set by
    the caller once the real audio's sample rate is known). Same extraction
    rationale as build_diarizer above."""
    import sherpa_onnx

    paths = _model_paths(models_dir)
    vad_config = sherpa_onnx.VadModelConfig()
    vad_config.silero_vad.model = str(paths["vad"])
    vad_config.silero_vad.threshold = 0.5
    vad_config.silero_vad.min_speech_duration = 0.15
    vad_config.silero_vad.min_silence_duration = 0.1
    vad_config.provider = provider
    return vad_config


def compute_speech_seconds(clip, sample_rate: int, vad_config) -> float:
    """VAD-based speech-duration estimate for one clip (used before
    is_garbage_text). Extracted so app.providers.parallel_asr can apply the
    same hallucination/silence filter to its merged (not per-turn-decoded)
    rows."""
    import sherpa_onnx

    vad = sherpa_onnx.VoiceActivityDetector(vad_config, buffer_size_in_seconds=30)
    k = 0
    while k + 512 <= len(clip):
        vad.accept_waveform(clip[k : k + 512])
        k += 512
    vad.flush()
    total = 0.0
    while not vad.empty():
        total += len(vad.front.samples) / sample_rate
        vad.pop()
    return total


class SherpaOnnxASRProvider:
    """See app.providers.asr_base.ASRProvider. Constructed only when
    ARIAD_MODE=provider (app.dependencies); still checks model files itself
    since "configured" and "models actually present" are different things.

    tasks/03_SPEAKER_MERGE_AND_LATENCY.md Phase 0 found the diarizer and
    both Whisper recognizers were being rebuilt from disk on every single
    transcribe() call, since app.dependencies constructed a fresh provider
    per request. dependencies.py now caches one instance for the process
    lifetime, so the models are lazily loaded once here (see
    _ensure_models_loaded) and reused across requests. A lock guards the
    lazy build since FastAPI's sync routes run in a threadpool and two
    requests could race on the very first call; concurrent *decoding* on an
    already-warm instance is not separately guarded (see known limitation
    in the Phase 1 report -- this is a single-clinician local tool, not a
    concurrent multi-user service)."""

    #: tasks/03_SPEAKER_MERGE_AND_LATENCY.md Phase 1 follow-up. Real
    #: hardware measurement on sample_consultation.wav (`make diagnose-asr`
    #: + `make compare-asr-accuracy`, both ko_modes on the same file) showed
    #: "auto_then_ko" is strictly worse on both axes it was meant to trade
    #: off: ~2x slower (RTF 2.64-2.69x vs 1.27-1.35x) AND less accurate --
    #: its auto-language pass mis-detected the spoken language and decoded
    #: fully garbled Latin-phonetic hallucination for every turn (0/4
    #: clinical-anchor checks passed, e.g. "리시노프릴" decoded as
    #: "Chiorapiacrisino"), while its own non-Korean-script fallback
    #: heuristic (_NON_KOREAN_RE) never fired because Latin-script gibberish
    #: doesn't match it (that regex is deliberately scoped to catch known
    #: hallucination scripts/phrases, not romanized nonsense -- see
    #: is_garbage_text's "Thank you for watching" test case -- so it is left
    #: alone here rather than widened speculatively). "ko_only" (default
    #: below) skips the auto pass entirely and always decodes once with the
    #: Korean-forced recognizer: half the decode time, and legible Korean
    #: text (1/4 anchor checks passed; the rest were genuine ASR recognition
    #: misses, e.g. "오 밀리그램" -> "오오 밀크 레", not mode-selection
    #: failures). "auto_then_ko" stays selectable via ARIAD_ASR_KO_MODE for
    #: reference/multi-language scenarios, but is no longer recommended for
    #: this Korean-only clinical use case.
    _KO_MODES = ("auto_then_ko", "ko_only")

    #: tasks/05_ASR_HARDWARE_SPEEDUP.md: sherpa-onnx 1.13.8's from_whisper()/
    #: VadModelConfig/SpeakerEmbeddingExtractorConfig all accept an
    #: onnxruntime execution provider string ("cpu" | "cuda" | "coreml").
    #: Opt-in only via ARIAD_SHERPA_PROVIDER, default unchanged ("cpu") --
    #: whether "cuda" actually accelerates anything (vs. erroring, or
    #: silently falling back to CPU inside onnxruntime) depends entirely on
    #: whether the installed sherpa-onnx-core wheel was built with CUDA
    #: execution provider support, which the standard PyPI wheel typically
    #: is not -- see scripts/detect_asr_hardware.py, which checks this
    #: without needing real audio, and scripts/compare_asr_engines.py, which
    #: verifies actual GPU utilization during a real decode rather than
    #: trusting that model construction merely succeeded.
    _PROVIDERS = ("cpu", "cuda", "coreml")

    def __init__(
        self,
        models_dir: str | None = None,
        num_speakers: int = 0,
        num_threads: int | None = None,
        ko_mode: str | None = None,
        provider: str | None = None,
    ):
        self._models_dir = models_dir or os.environ.get("ARIAD_SHERPA_MODELS_DIR", DEFAULT_MODELS_DIR)
        self._num_speakers = num_speakers
        # Configurable so a user can test whether thread oversubscription
        # (os.cpu_count() on a machine where that overcounts usable cores)
        # is itself contributing to slow decode, without editing code.
        self._num_threads = num_threads or int(os.environ.get("ARIAD_SHERPA_NUM_THREADS", "0")) or (
            os.cpu_count() or 2
        )
        self._ko_mode = ko_mode or os.environ.get("ARIAD_ASR_KO_MODE", "ko_only")
        if self._ko_mode not in self._KO_MODES:
            raise ValueError(f"ko_mode must be one of {self._KO_MODES}, got {self._ko_mode!r}")
        self._provider = provider or os.environ.get("ARIAD_SHERPA_PROVIDER", "cpu")
        if self._provider not in self._PROVIDERS:
            raise ValueError(f"provider must be one of {self._PROVIDERS}, got {self._provider!r}")
        self._load_lock = threading.Lock()
        self._diarizer = None
        self._recognizer_auto = None
        self._recognizer_ko = None
        self._vad_config = None

    def transcribe(
        self,
        audio_asset: AudioAsset,
        storage_path: str,
        stage_timer: Optional[StageTimer] = None,
        diagnostics: Optional[dict] = None,
    ) -> list[DiarizedSegment]:
        """`diagnostics`, when passed an empty dict, is populated in place
        with per-turn diarize/auto-decode/ko-fallback timing (see
        scripts/diagnose_asr_stages.py) -- counts and durations only, never
        decoded text or audio. Independent of logging configuration
        (unlike the logger.info below, which a plain script never sees
        without its own logging.basicConfig)."""
        if not models_available(self._models_dir):
            raise AsrProviderFailed(
                f"모델 파일을 찾을 수 없습니다 ({self._models_dir}). README의 모델 다운로드 안내를 확인하세요."
            )

        try:
            return self._transcribe(audio_asset, storage_path, stage_timer, diagnostics)
        except AsrProviderFailed:
            raise
        except Exception as exc:  # pragma: no cover - real-model path, not exercised in CI
            # Traceback only ever names code locations/attribute names, never
            # audio/transcript content (docs/DEBUGGING.md allowed fields) --
            # safe to log in full so a real-model failure is diagnosable
            # instead of collapsing to a bare exception class name.
            logger.exception("sherpa-onnx ASR failed for audio_asset_id=%s", audio_asset.id)
            raise AsrProviderFailed(type(exc).__name__) from exc

    def _ensure_models_loaded(self) -> None:
        """Builds the diarizer + both Whisper recognizers + VAD config once
        and caches them as instance attributes. Safe to call on every
        request: a no-op after the first successful call."""
        if self._diarizer is not None:
            return
        with self._load_lock:
            if self._diarizer is not None:  # lost the race, another thread already loaded
                return
            import sherpa_onnx

            paths = _model_paths(self._models_dir)
            diarizer = build_diarizer(self._models_dir, self._provider, self._num_speakers)

            def new_recognizer(language: str) -> "sherpa_onnx.OfflineRecognizer":
                return sherpa_onnx.OfflineRecognizer.from_whisper(
                    encoder=str(paths["whisper_encoder"]),
                    decoder=str(paths["whisper_decoder"]),
                    tokens=str(paths["whisper_tokens"]),
                    num_threads=self._num_threads,
                    language=language,
                    task="transcribe",
                    provider=self._provider,
                )

            # ko_only never touches the auto recognizer; building it anyway
            # doubles RAM (two large-v3 copies) and OOMs an 8 GB machine.
            recognizer_auto = new_recognizer("") if self._ko_mode == "auto_then_ko" else None
            recognizer_ko = new_recognizer("ko")

            vad_config = build_vad_config(self._models_dir, self._provider)

            self._diarizer = diarizer
            self._recognizer_auto = recognizer_auto
            self._recognizer_ko = recognizer_ko
            self._vad_config = vad_config

    def _transcribe(
        self,
        audio_asset: AudioAsset,
        storage_path: str,
        stage_timer: Optional[StageTimer],
        diagnostics: Optional[dict] = None,
    ) -> list[DiarizedSegment]:
        import numpy as np

        # Reuse the same standardization Phase B already validated instead
        # of a second bespoke ffmpeg invocation.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "16k.wav"
            # tasks/03_SPEAKER_MERGE_AND_LATENCY.md Phase 0 flagged this as
            # duplicate work when the caller already preprocessed the file
            # (routes/audio.py:preprocess_audio also runs standardize_audio)
            # -- kept as-is for now (mode="none" is cheap: resample+remux,
            # no filter graph) but named separately from the route-level
            # `preprocess` stage so the benchmark can show whether it's
            # actually worth removing.
            with (
                stage_timer.stage("asr_preprocess", provider="ffmpeg")
                if stage_timer
                else nullcontext()
            ):
                standardize_audio(Path(storage_path), wav_path, "none")
            with wave.open(str(wav_path)) as w:
                sample_rate = w.getframerate()
                frames = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

            with (
                stage_timer.stage("asr_model_load", provider="sherpa_onnx")
                if stage_timer
                else nullcontext()
            ) as meta:
                already_warm = self._diarizer is not None
                self._ensure_models_loaded()
                if meta is not None:
                    meta["cache_hit"] = already_warm
            self._vad_config.sample_rate = sample_rate

            def speech_seconds(clip: "np.ndarray") -> float:
                return compute_speech_seconds(clip, sample_rate, self._vad_config)

            with (
                stage_timer.stage("asr_inference", provider="sherpa_onnx")
                if stage_timer
                else nullcontext()
            ) as meta:
                # Diarization inference lives inside this stage (not
                # asr_model_load) -- it's compute against already-loaded
                # models, same as the decode loop below.
                diarize_start = time.perf_counter()
                raw_turns = [
                    DiarizationTurn(s.start, s.end, int(s.speaker))
                    for s in self._diarizer.process(frames).sort_by_start_time()
                ]
                diarize_ms = (time.perf_counter() - diarize_start) * 1000
                turns = merge_diarization_turns(raw_turns)

                # tasks/03_SPEAKER_MERGE_AND_LATENCY.md Phase 1 diagnostic:
                # real benchmark data showed asr_inference dominating total
                # latency (RTF ~2.6x on a 59.5s sample) with model loading
                # already ruled out by asr_model_load's own numbers. This
                # measures whether the ko-fallback decode (every short/
                # non-Korean-looking turn gets decoded TWICE) is a
                # meaningful share of that, before deciding whether it's
                # worth removing/gating further -- counts and durations
                # only, never the decoded text itself.
                auto_decode_ms = 0.0
                ko_decode_ms = 0.0
                ko_fallback_count = 0
                vad_ms = 0.0
                turn_diagnostics: list[dict] = []

                rows = []
                for i, turn in enumerate(turns):
                    turn_duration = turn.end - turn.start
                    clip = frames[int(turn.start * sample_rate) : int(turn.end * sample_rate)]
                    vad_start = time.perf_counter()
                    sv = speech_seconds(clip)
                    vad_ms += (time.perf_counter() - vad_start) * 1000

                    if self._ko_mode == "ko_only":
                        # Candidate fix A/B'd against "auto_then_ko" via
                        # ARIAD_ASR_KO_MODE -- skips the auto-language pass
                        # entirely and always decodes once with the
                        # Korean-forced recognizer.
                        turn_auto_ms = 0.0
                        stream_ko = self._recognizer_ko.create_stream()
                        stream_ko.accept_waveform(sample_rate, clip)
                        decode_start = time.perf_counter()
                        self._recognizer_ko.decode_stream(stream_ko)
                        turn_ko_ms: Optional[float] = (time.perf_counter() - decode_start) * 1000
                        ko_decode_ms += turn_ko_ms
                        ko_fired = True
                        ko_fallback_count += 1
                        text = stream_ko.result.text.strip()
                    else:
                        stream = self._recognizer_auto.create_stream()
                        stream.accept_waveform(sample_rate, clip)
                        decode_start = time.perf_counter()
                        self._recognizer_auto.decode_stream(stream)
                        turn_auto_ms = (time.perf_counter() - decode_start) * 1000
                        auto_decode_ms += turn_auto_ms
                        text = stream.result.text.strip()

                        turn_ko_ms = None
                        ko_fired = _NON_KOREAN_RE.search(text) or turn_duration < 1.2
                        if ko_fired:
                            ko_fallback_count += 1
                            stream_ko = self._recognizer_ko.create_stream()
                            stream_ko.accept_waveform(sample_rate, clip)
                            decode_start = time.perf_counter()
                            self._recognizer_ko.decode_stream(stream_ko)
                            turn_ko_ms = (time.perf_counter() - decode_start) * 1000
                            ko_decode_ms += turn_ko_ms
                            text = stream_ko.result.text.strip()

                    if diagnostics is not None:
                        turn_diagnostics.append(
                            {
                                "index": i,
                                "duration_seconds": round(turn_duration, 3),
                                "auto_decode_ms": round(turn_auto_ms, 1),
                                "ko_fallback": bool(ko_fired),
                                "ko_decode_ms": round(turn_ko_ms, 1) if turn_ko_ms is not None else None,
                            }
                        )

                    if is_garbage_text(text, sv):
                        continue
                    rows.append(
                        {"start": turn.start, "end": turn.end, "speaker_index": turn.speaker_index, "text": text}
                    )
                if meta is not None:
                    meta["audio_duration_seconds"] = len(frames) / sample_rate
                logger.info(
                    "asr_inference breakdown: turns=%d diarize_ms=%.1f vad_ms=%.1f "
                    "auto_decode_ms=%.1f ko_fallback_count=%d ko_decode_ms=%.1f",
                    len(turns),
                    diarize_ms,
                    vad_ms,
                    auto_decode_ms,
                    ko_fallback_count,
                    ko_decode_ms,
                )
                if diagnostics is not None:
                    diagnostics["audio_duration_seconds"] = len(frames) / sample_rate
                    diagnostics["diarize_ms"] = round(diarize_ms, 1)
                    diagnostics["vad_ms"] = round(vad_ms, 1)
                    diagnostics["turns"] = turn_diagnostics
                    diagnostics["auto_call_count"] = len(turns)
                    diagnostics["auto_total_ms"] = round(auto_decode_ms, 1)
                    diagnostics["auto_total_input_seconds"] = round(
                        sum(t["duration_seconds"] for t in turn_diagnostics), 3
                    )
                    diagnostics["ko_call_count"] = ko_fallback_count
                    diagnostics["ko_total_ms"] = round(ko_decode_ms, 1)
                    diagnostics["ko_total_input_seconds"] = round(
                        sum(t["duration_seconds"] for t in turn_diagnostics if t["ko_fallback"]), 3
                    )

            # tasks/05_ASR_HARDWARE_SPEEDUP.md item 1: previously untimed --
            # lived after asr_inference's own stage context closed, so its
            # cost (usually small, but real on very long/chatty recordings)
            # was invisible to both stage_runs and the diagnostics dict.
            with (
                stage_timer.stage("asr_postprocess", provider="none")
                if stage_timer
                else nullcontext()
            ):
                postprocess_start = time.perf_counter()
                merged_rows = merge_adjacent_same_speaker(rows)
                postprocess_ms = (time.perf_counter() - postprocess_start) * 1000
            if diagnostics is not None:
                diagnostics["postprocess_ms"] = round(postprocess_ms, 1)
        return [
            DiarizedSegment(
                id=f"seg_{i + 1:03d}",
                speaker=_speaker_label(row["speaker_index"]),
                role="unknown",
                role_confidence=None,
                start=row["start"],
                end=row["end"],
                text=row["text"],
            )
            for i, row in enumerate(merged_rows)
        ]
