"""Unit: pure segment-merging/filtering logic ported from asr_pipeline.py
(tasks/02_AUDIO_PIPELINE.md section 8). No sherpa_onnx import needed --
these functions never touch a model."""

import os

import pytest

from app.providers.sherpa_onnx_asr import (
    DiarizationTurn,
    is_garbage_text,
    merge_adjacent_same_speaker,
    merge_diarization_turns,
    models_available,
)


class TestMergeDiarizationTurns:
    def test_merges_same_speaker_turns_within_gap(self):
        turns = [DiarizationTurn(0.0, 2.0, 0), DiarizationTurn(2.3, 4.0, 0)]
        merged = merge_diarization_turns(turns, merge_gap_seconds=0.8)
        assert merged == [DiarizationTurn(0.0, 4.0, 0)]

    def test_does_not_merge_across_a_large_gap(self):
        turns = [DiarizationTurn(0.0, 2.0, 0), DiarizationTurn(5.0, 6.0, 0)]
        merged = merge_diarization_turns(turns, merge_gap_seconds=0.8)
        assert merged == turns

    def test_does_not_merge_different_speakers(self):
        turns = [DiarizationTurn(0.0, 2.0, 0), DiarizationTurn(2.1, 4.0, 1)]
        merged = merge_diarization_turns(turns, merge_gap_seconds=0.8)
        assert merged == turns

    def test_splits_turns_longer_than_the_max(self):
        turns = [DiarizationTurn(0.0, 60.0, 0)]
        split = merge_diarization_turns(turns, max_segment_seconds=28.0, merge_gap_seconds=0.8)
        assert len(split) == 3  # ceil(60/28) = 3
        assert split[0].start == 0.0
        assert split[-1].end == 60.0
        for a, b in zip(split, split[1:]):
            assert a.end == b.start
            assert a.speaker_index == b.speaker_index == 0


class TestIsGarbageText:
    def test_real_korean_speech_is_not_garbage(self):
        assert not is_garbage_text("오늘 혈압이 조금 높게 나왔습니다.", speech_seconds=2.0)

    def test_near_silence_is_garbage(self):
        assert is_garbage_text("네", speech_seconds=0.1)

    def test_punctuation_only_is_garbage(self):
        assert is_garbage_text("...", speech_seconds=1.0)

    def test_non_korean_non_latin_script_is_garbage(self):
        # The pipeline is Korean+English code-switching (see module
        # docstring), so English is legitimate; a stray CJK/Cyrillic/etc.
        # fragment is what actually signals hallucination here.
        assert is_garbage_text("这是中文文本", speech_seconds=1.0)

    def test_english_is_not_garbage_by_itself(self):
        assert not is_garbage_text("Thank you for watching", speech_seconds=1.0)

    def test_known_hallucination_phrase_is_garbage(self):
        assert is_garbage_text("이곳은 한국 공공기관입니다", speech_seconds=1.0)


class TestMergeAdjacentSameSpeaker:
    def test_merges_close_same_speaker_rows(self):
        rows = [
            {"start": 0.0, "end": 2.0, "speaker_index": 0, "text": "안녕하세요"},
            {"start": 2.5, "end": 4.0, "speaker_index": 0, "text": "오늘 혈압이 높아요"},
        ]
        merged = merge_adjacent_same_speaker(rows, gap_seconds=8.0)
        assert len(merged) == 1
        assert merged[0]["text"] == "안녕하세요 오늘 혈압이 높아요"
        assert merged[0]["end"] == 4.0

    def test_does_not_merge_different_speakers_regardless_of_gap(self):
        rows = [
            {"start": 0.0, "end": 2.0, "speaker_index": 0, "text": "안녕하세요"},
            {"start": 2.1, "end": 4.0, "speaker_index": 1, "text": "네 안녕하세요"},
        ]
        merged = merge_adjacent_same_speaker(rows, gap_seconds=8.0)
        assert len(merged) == 2

    def test_does_not_merge_across_a_long_pause(self):
        rows = [
            {"start": 0.0, "end": 2.0, "speaker_index": 0, "text": "첫 문장"},
            {"start": 20.0, "end": 22.0, "speaker_index": 0, "text": "둘째 문장"},
        ]
        merged = merge_adjacent_same_speaker(rows, gap_seconds=8.0)
        assert len(merged) == 2


def test_models_available_is_false_without_model_files(tmp_path):
    assert not models_available(str(tmp_path))


def test_models_available_is_true_when_all_files_present(tmp_path):
    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()
    assert models_available(str(tmp_path))


def test_transcribe_raises_asr_provider_failed_when_models_missing(tmp_path):
    from app.domain.errors import AsrProviderFailed
    from app.domain.models import AudioAsset
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    provider = SherpaOnnxASRProvider(models_dir=str(tmp_path))
    asset = AudioAsset(
        id="a", encounter_id="e", kind="original", size_bytes=1, duration_seconds=1.0,
        created_at="2026-01-01T00:00:00+00:00",
    )
    with pytest.raises(AsrProviderFailed):
        provider.transcribe(asset, "/nonexistent/audio.wav")


def test_transcribe_uses_the_given_storage_path_not_an_audio_asset_attribute(tmp_path, monkeypatch):
    """Regression: AudioAsset (app/domain/models.py) deliberately has no
    storage_path field -- it's server-internal, resolved only via
    repo.get_audio_asset_storage_path() and passed in by the caller (see
    app/routes/audio.py's _start_pipeline_run_for_asset). transcribe() must
    use the storage_path argument, not reach into audio_asset for it."""
    from pathlib import Path

    from app.domain.errors import AsrProviderFailed
    from app.domain.models import AudioAsset
    from app.providers import sherpa_onnx_asr
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()

    received: dict[str, Path] = {}

    def fake_standardize_audio(input_path: Path, output_path: Path, mode: str) -> None:
        received["input_path"] = input_path
        raise RuntimeError("stop before real model loading -- unit test boundary")

    monkeypatch.setattr(sherpa_onnx_asr, "standardize_audio", fake_standardize_audio)

    provider = SherpaOnnxASRProvider(models_dir=str(tmp_path))
    asset = AudioAsset(
        id="a", encounter_id="e", kind="original", size_bytes=1, duration_seconds=1.0,
        created_at="2026-01-01T00:00:00+00:00",
    )
    with pytest.raises(AsrProviderFailed):
        provider.transcribe(asset, "/real/uploaded/audio.wav")

    assert received["input_path"] == Path("/real/uploaded/audio.wav")


def test_ensure_models_loaded_builds_the_heavy_models_only_once(tmp_path):
    """Regression: tasks/03_SPEAKER_MERGE_AND_LATENCY.md Phase 0 found the
    diarizer and both Whisper recognizers were rebuilt from disk on every
    transcribe() call. _ensure_models_loaded() must be idempotent -- a
    second call must not reconstruct anything -- for the provider-instance
    caching in app/dependencies.py to actually deliver the latency win."""
    import sys
    from unittest.mock import MagicMock

    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()

    fake_sherpa_onnx = MagicMock()
    original_module = sys.modules.get("sherpa_onnx")
    sys.modules["sherpa_onnx"] = fake_sherpa_onnx
    try:
        provider = SherpaOnnxASRProvider(models_dir=str(tmp_path))
        provider._ensure_models_loaded()
        provider._ensure_models_loaded()
        provider._ensure_models_loaded()
    finally:
        if original_module is not None:
            sys.modules["sherpa_onnx"] = original_module
        else:
            del sys.modules["sherpa_onnx"]

    assert fake_sherpa_onnx.OfflineSpeakerDiarization.call_count == 1
    assert fake_sherpa_onnx.OfflineRecognizer.from_whisper.call_count == 1  # ko only (default ko_only mode)
    assert fake_sherpa_onnx.VadModelConfig.call_count == 1
    assert provider._diarizer is not None
    assert provider._recognizer_auto is None  # unused in ko_only, not built
    assert provider._recognizer_ko is not None
    assert provider._vad_config is not None


def test_diagnostics_dict_captures_per_turn_ko_fallback_breakdown(tmp_path):
    """Regression for the diagnose_asr_stages.py capability: a real
    benchmark run showed asr_inference dominating total ASR latency with
    model-load caching already ruled out as the cause. This locks in that
    transcribe(..., diagnostics={}) reports per-turn duration/auto_decode_ms
    /ko_fallback/ko_decode_ms plus aggregates, using models_dir/turn models
    already warmed (bypassing real model loading) -- no real sherpa-onnx
    weights needed, and never any decoded text in the diagnostics dict.

    Pins ko_mode="auto_then_ko" explicitly: this test is specifically about
    that mode's auto-pass-then-conditional-ko-fallback behavior, which is no
    longer the default (see test_ko_mode_defaults_to_ko_only below)."""
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.domain.models import AudioAsset
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider
    from tests.audio_fixtures import make_silence_wav

    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()

    wav_path = make_silence_wav(tmp_path / "sample.wav", duration_seconds=3.0)

    provider = SherpaOnnxASRProvider(models_dir=str(tmp_path), ko_mode="auto_then_ko")
    # Pre-warm with fakes so _ensure_models_loaded()'s early-return skips
    # real model construction entirely -- only VoiceActivityDetector (built
    # fresh per turn inside speech_seconds()) needs the fake sherpa_onnx
    # module injected below.
    fake_stream = MagicMock()
    fake_stream.result.text = "안녕하세요"
    provider._diarizer = MagicMock()
    provider._diarizer.process.return_value.sort_by_start_time.return_value = [
        SimpleNamespace(start=0.0, end=2.0, speaker=0),  # 2.0s -> no ko fallback (duration >= 1.2, Korean text)
        SimpleNamespace(start=2.0, end=2.5, speaker=1),  # 0.5s -> ko fallback (duration < 1.2)
    ]
    provider._recognizer_auto = MagicMock()
    provider._recognizer_auto.create_stream.return_value = fake_stream
    provider._recognizer_ko = MagicMock()
    provider._recognizer_ko.create_stream.return_value = fake_stream
    provider._vad_config = MagicMock()

    fake_sherpa_onnx = MagicMock()
    fake_vad = MagicMock()
    fake_vad.empty.return_value = True  # speech_seconds() returns 0.0 immediately
    fake_sherpa_onnx.VoiceActivityDetector.return_value = fake_vad
    original_module = sys.modules.get("sherpa_onnx")
    sys.modules["sherpa_onnx"] = fake_sherpa_onnx
    try:
        asset = AudioAsset(
            id="a", encounter_id="e", kind="original", size_bytes=1, duration_seconds=3.0,
            created_at="2026-01-01T00:00:00+00:00",
        )
        diagnostics: dict = {}
        provider.transcribe(asset, str(wav_path), diagnostics=diagnostics)
    finally:
        if original_module is not None:
            sys.modules["sherpa_onnx"] = original_module
        else:
            del sys.modules["sherpa_onnx"]

    assert diagnostics["auto_call_count"] == 2
    assert diagnostics["ko_call_count"] == 1
    assert len(diagnostics["turns"]) == 2
    assert diagnostics["turns"][0]["ko_fallback"] is False
    assert diagnostics["turns"][0]["ko_decode_ms"] is None
    assert diagnostics["turns"][1]["ko_fallback"] is True
    assert diagnostics["turns"][1]["ko_decode_ms"] is not None
    assert diagnostics["turns"][0]["duration_seconds"] == pytest.approx(2.0, abs=0.01)
    assert diagnostics["turns"][1]["duration_seconds"] == pytest.approx(0.5, abs=0.01)
    assert "diarize_ms" in diagnostics
    assert "audio_duration_seconds" in diagnostics
    # tasks/05_ASR_HARDWARE_SPEEDUP.md item 1: VAD and post-processing used
    # to be invisible (no stage, no diagnostics field) -- must be reported
    # now, even though this fake VAD returns instantly.
    assert isinstance(diagnostics["vad_ms"], float)
    assert isinstance(diagnostics["postprocess_ms"], float)

    # No decoded text anywhere in the diagnostics dict.
    import json

    assert "안녕하세요" not in json.dumps(diagnostics, ensure_ascii=False)


def test_invalid_ko_mode_raises_value_error():
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    with pytest.raises(ValueError):
        SherpaOnnxASRProvider(ko_mode="not_a_real_mode")


def test_ko_mode_defaults_to_ko_only(monkeypatch):
    """Real hardware measurement (make diagnose-asr + make
    compare-asr-accuracy on sample_consultation.wav) confirmed ko_only beats
    auto_then_ko on both RTF (~2x faster) and accuracy (auto_then_ko's
    auto-pass mis-detected the language and produced fully garbled,
    non-Korean hallucinated text) -- see the _KO_MODES comment on
    SherpaOnnxASRProvider. ko_only is therefore now the default;
    auto_then_ko remains selectable via ARIAD_ASR_KO_MODE for reference."""
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    monkeypatch.delenv("ARIAD_ASR_KO_MODE", raising=False)
    default_provider = SherpaOnnxASRProvider()
    assert default_provider._ko_mode == "ko_only"

    monkeypatch.setenv("ARIAD_ASR_KO_MODE", "auto_then_ko")
    env_provider = SherpaOnnxASRProvider()
    assert env_provider._ko_mode == "auto_then_ko"

    explicit_provider = SherpaOnnxASRProvider(ko_mode="auto_then_ko")
    assert explicit_provider._ko_mode == "auto_then_ko"


def test_invalid_provider_raises_value_error():
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    with pytest.raises(ValueError):
        SherpaOnnxASRProvider(provider="tpu")


def test_provider_defaults_to_cpu_and_can_be_overridden(monkeypatch):
    """tasks/05_ASR_HARDWARE_SPEEDUP.md: opt-in onnxruntime execution
    provider flag, mirroring num_threads/ko_mode. Default unchanged (cpu)
    -- whether "cuda" actually accelerates anything on a given machine is
    for scripts/compare_asr_engines.py to measure, not assumed here."""
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    monkeypatch.delenv("ARIAD_SHERPA_PROVIDER", raising=False)
    default_provider = SherpaOnnxASRProvider()
    assert default_provider._provider == "cpu"

    monkeypatch.setenv("ARIAD_SHERPA_PROVIDER", "cuda")
    env_provider = SherpaOnnxASRProvider()
    assert env_provider._provider == "cuda"

    explicit_provider = SherpaOnnxASRProvider(provider="coreml")
    assert explicit_provider._provider == "coreml"


def test_provider_is_threaded_into_recognizer_vad_and_embedding_config(tmp_path):
    """Regression: a provider flag that's accepted by __init__ but never
    actually passed to from_whisper()/VadModelConfig/
    SpeakerEmbeddingExtractorConfig would silently no-op on a real GPU
    machine -- this pins that it reaches all three."""
    import sys
    from unittest.mock import MagicMock

    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()

    fake_sherpa_onnx = MagicMock()
    fake_vad_config = MagicMock()
    fake_sherpa_onnx.VadModelConfig.return_value = fake_vad_config
    original_module = sys.modules.get("sherpa_onnx")
    sys.modules["sherpa_onnx"] = fake_sherpa_onnx
    try:
        provider = SherpaOnnxASRProvider(models_dir=str(tmp_path), provider="cuda")
        provider._ensure_models_loaded()
    finally:
        if original_module is not None:
            sys.modules["sherpa_onnx"] = original_module
        else:
            del sys.modules["sherpa_onnx"]

    for call in fake_sherpa_onnx.OfflineRecognizer.from_whisper.call_args_list:
        assert call.kwargs["provider"] == "cuda"
    embedding_call = fake_sherpa_onnx.SpeakerEmbeddingExtractorConfig.call_args
    assert embedding_call.kwargs["provider"] == "cuda"
    assert fake_vad_config.provider == "cuda"


def test_num_threads_defaults_to_cpu_count_and_can_be_overridden(monkeypatch):
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider

    monkeypatch.delenv("ARIAD_SHERPA_NUM_THREADS", raising=False)
    default_provider = SherpaOnnxASRProvider()
    assert default_provider._num_threads == (os.cpu_count() or 2)

    monkeypatch.setenv("ARIAD_SHERPA_NUM_THREADS", "3")
    env_provider = SherpaOnnxASRProvider()
    assert env_provider._num_threads == 3

    explicit_provider = SherpaOnnxASRProvider(num_threads=7)
    assert explicit_provider._num_threads == 7


def test_ko_only_mode_skips_the_auto_pass_and_always_uses_ko(tmp_path):
    """ko_only (the default -- see test_ko_mode_defaults_to_ko_only below,
    and the _KO_MODES comment on SherpaOnnxASRProvider for the real
    measurement that made it the default): every turn must be decoded
    exactly once via recognizer_ko, never recognizer_auto, regardless of
    turn duration or text. "auto_then_ko" stays available via
    ARIAD_ASR_KO_MODE for reference (see the other ko_mode test above)."""
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.domain.models import AudioAsset
    from app.providers.sherpa_onnx_asr import SherpaOnnxASRProvider
    from tests.audio_fixtures import make_silence_wav

    (tmp_path / "sherpa-onnx-whisper-large-v3").mkdir()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-encoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-decoder.int8.onnx").touch()
    (tmp_path / "sherpa-onnx-whisper-large-v3" / "large-v3-tokens.txt").touch()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0").mkdir()
    (tmp_path / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx").touch()
    (tmp_path / "emb.onnx").touch()
    (tmp_path / "silero_vad.onnx").touch()

    wav_path = make_silence_wav(tmp_path / "sample.wav", duration_seconds=3.0)

    provider = SherpaOnnxASRProvider(models_dir=str(tmp_path), ko_mode="ko_only")
    fake_stream = MagicMock()
    fake_stream.result.text = "안녕하세요"
    provider._diarizer = MagicMock()
    # Both turns are >=1.2s and Korean-looking -- under "auto_then_ko" this
    # would never trigger ko fallback for either; under "ko_only" both must
    # still go straight to recognizer_ko.
    provider._diarizer.process.return_value.sort_by_start_time.return_value = [
        SimpleNamespace(start=0.0, end=2.0, speaker=0),
        SimpleNamespace(start=2.0, end=3.0, speaker=1),
    ]
    provider._recognizer_auto = MagicMock()
    provider._recognizer_auto.create_stream.return_value = fake_stream
    provider._recognizer_ko = MagicMock()
    provider._recognizer_ko.create_stream.return_value = fake_stream
    provider._vad_config = MagicMock()

    fake_sherpa_onnx = MagicMock()
    fake_vad = MagicMock()
    fake_vad.empty.return_value = True
    fake_sherpa_onnx.VoiceActivityDetector.return_value = fake_vad
    original_module = sys.modules.get("sherpa_onnx")
    sys.modules["sherpa_onnx"] = fake_sherpa_onnx
    try:
        asset = AudioAsset(
            id="a", encounter_id="e", kind="original", size_bytes=1, duration_seconds=3.0,
            created_at="2026-01-01T00:00:00+00:00",
        )
        diagnostics: dict = {}
        provider.transcribe(asset, str(wav_path), diagnostics=diagnostics)
    finally:
        if original_module is not None:
            sys.modules["sherpa_onnx"] = original_module
        else:
            del sys.modules["sherpa_onnx"]

    assert provider._recognizer_auto.create_stream.call_count == 0
    assert provider._recognizer_ko.create_stream.call_count == 2
    assert diagnostics["auto_call_count"] == 2  # turn count, not auto-recognizer calls
    assert diagnostics["auto_total_ms"] == 0.0
    assert diagnostics["ko_call_count"] == 2
    assert all(t["ko_fallback"] is True for t in diagnostics["turns"])
    assert all(t["auto_decode_ms"] == 0.0 for t in diagnostics["turns"])
