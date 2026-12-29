import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from meeting_minutes.settings import ASRSettings
from meeting_minutes.transcription import whisper
from meeting_minutes.transcription.boundaries import AudioError
from meeting_minutes.transcription.recognition import GPUOutOfMemory, InferenceMode


@pytest.fixture
def local_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("config.json", "model.bin", "tokenizer.json"):
        (tmp_path / name).write_bytes(b"fake")
    model = Mock()
    model.hf_tokenizer.encode.side_effect = lambda value, **_: SimpleNamespace(ids=value.split())
    pipeline = Mock()
    module = SimpleNamespace(
        WhisperModel=Mock(return_value=model),
        BatchedInferencePipeline=Mock(return_value=pipeline),
        download_model=Mock(return_value=str(tmp_path)),
    )
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    monkeypatch.setattr(
        whisper, "version", lambda name: "1.2.1" if name == "faster-whisper" else "4.6.0"
    )
    settings = ASRSettings(
        "large-v3", "cuda", "float16", 4, "auto", True, False, 1, tmp_path / "terms.txt"
    )
    return settings, module, model, pipeline


def test_model_is_local_reused_and_transcribe_uses_original_wav_timing(
    local_model, tmp_path: Path
) -> None:
    settings, module, _, pipeline = local_model
    adapter = whisper.FasterWhisper(settings)
    assert "model.bin" in adapter.identity()
    module.download_model.assert_called_once_with("large-v3", local_files_only=True)
    utterance = SimpleNamespace(start=12.4, end=12.8, text="原文")
    pipeline.transcribe.side_effect = [
        (iter([utterance]), SimpleNamespace(language="ja")),
        (iter([utterance]), SimpleNamespace(language="ja")),
    ]
    mode = InferenceMode("cuda", "float16", 4)
    for _ in range(2):
        result = adapter.recognize(tmp_path / "source.wav", mode, ("STFT", "longer term"))
        assert result.utterances[0].start == 12.4 and result.language == "ja"
    module.WhisperModel.assert_called_once_with(
        str(tmp_path), device="cuda", compute_type="float16", num_workers=1, local_files_only=True
    )
    assert pipeline.transcribe.call_args.kwargs == {
        "batch_size": 4,
        "language": None,
        "task": "transcribe",
        "vad_filter": True,
        "initial_prompt": "STFT",
    }


def test_lazy_inference_oom_does_not_return_partial_recognition(
    local_model, tmp_path: Path
) -> None:
    settings, _, _, pipeline = local_model
    adapter = whisper.FasterWhisper(settings, tmp_path)
    adapter.identity()

    def partial():
        yield SimpleNamespace(start=0, end=1, text="partial")
        raise RuntimeError("CUDA failed with error out of memory")

    pipeline.transcribe.return_value = (partial(), SimpleNamespace(language="ja"))
    with pytest.raises(GPUOutOfMemory) as exc:
        adapter.recognize(tmp_path / "source.wav", InferenceMode("cuda", "float16", 4), ())
    assert exc.value.during_load is False


def test_missing_tokenizer_stops_before_loading_model(local_model, tmp_path: Path) -> None:
    settings, module, _, _ = local_model
    (tmp_path / "tokenizer.json").unlink()
    adapter = whisper.FasterWhisper(settings, tmp_path)
    with pytest.raises(AudioError, match="tokenizer.json"):
        adapter.identity()
    module.WhisperModel.assert_not_called()
    module.download_model.assert_not_called()


def test_old_version_is_refused_before_using_cached_model(
    local_model, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, module, _, _ = local_model
    monkeypatch.setattr(whisper, "version", lambda _: "1.1.0")
    with pytest.raises(AudioError, match="1.2.1"):
        whisper.FasterWhisper(settings).identity()
    module.download_model.assert_not_called()


def test_vad_disabled_uses_sequential_inference(local_model, tmp_path: Path) -> None:
    settings, module, model, _ = local_model
    adapter = whisper.FasterWhisper(replace(settings, vad_filter=False), tmp_path)
    adapter.identity()
    model.transcribe.return_value = (iter(()), SimpleNamespace(language="ja"))
    out = adapter.recognize(tmp_path / "source.wav", InferenceMode("cuda", "float16", 1), ())
    assert out.utterances == () and out.language is None
    assert model.transcribe.call_args.kwargs["vad_filter"] is False
    module.BatchedInferencePipeline.assert_not_called()
