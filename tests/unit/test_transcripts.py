import json
import wave
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingEvent, Presenter
from meeting_minutes.settings import ASRSettings
from meeting_minutes.storage.source import SourceFile
from meeting_minutes.storage.store import Recording, RecordingStore
from meeting_minutes.transcription import transcribe as cli
from meeting_minutes.transcription.artifacts import sha256_file, split_plan
from meeting_minutes.transcription.boundaries import (
    AudioError,
    AudioTimeline,
    RecordingTiming,
    build_segments,
)
from meeting_minutes.transcription.recognition import (
    GPUOutOfMemory,
    InferenceMode,
    Recognition,
    Utterance,
)
from meeting_minutes.transcription.transcripts import TranscriptWriter, _exclusive

BASE = datetime(2026, 12, 29, tzinfo=UTC)
NORMAL = Recognition((Utterance(0.25, 0.75, "  発言の原文  "),), "ja")


def event(key: str, second: int) -> MeetingEvent:
    at = BASE + timedelta(seconds=second)
    return MeetingEvent(key, at, at)


@pytest.fixture
def context(tmp_path: Path):
    meetings = MeetingStore(tmp_path / "meetings.sqlite3")
    store = RecordingStore(meetings.path)
    meeting_id = meetings.start("control", event("start", 0))
    meetings.change_presenter("control", event("first", 3), Presenter("x", "発表者A"))
    meetings.change_presenter("control", event("second", 5), Presenter("y", "発表者B"))
    meetings.end("control", event("end", 7))
    timing = RecordingTiming(BASE, "manual_absolute", True)
    timeline = AudioTimeline(0, Decimal(8), Decimal(0), Decimal(8))
    rate = 16000
    segments = build_segments(
        meetings.get_meeting(meeting_id), timing, timeline, rate, include_prelude=False
    )
    source = tmp_path / "source.m4a"
    source.write_bytes(b"simulated phase 3 input")
    recording = store.record(
        Recording(
            meeting_id,
            SourceFile("/test/source.m4a", source.stat().st_size, 0),
            sha256_file(source),
            source,
        ),
        None,
    )
    work = tmp_path / "work"
    split = work / "segments" / meeting_id
    split.mkdir(parents=True)
    hashes = {}
    for segment in segments:
        destination = split / segment.file_name
        with wave.open(str(destination), "wb") as wav:
            wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x00\x00" * (segment.end_sample - segment.start_sample))
        hashes[destination.name] = sha256_file(destination)
    (split / "manifest.json").write_text(
        json.dumps(
            {"plan": split_plan(recording, timing, timeline, segments, rate), "sha256": hashes}
        )
    )
    store.mark_split_ready(recording, BASE, timing.source, 8.0)
    vocabulary = tmp_path / "terms.txt"
    vocabulary.write_text("# comment\n用語\n\n用語\nWhisper\n", encoding="utf-8")
    settings = ASRSettings("large-v3", "cuda", "float16", 4, "auto", True, False, 100, vocabulary)
    return meetings, store, meeting_id, work, settings


def backend_mock() -> Mock:
    return Mock(
        identity=Mock(return_value={"model.bin": "fake-model"}), recognize=Mock(return_value=NORMAL)
    )


def test_transcribes_verified_audio_and_preserves_times_and_text(context) -> None:
    meetings, store, meeting_id, work, settings = context
    backend = backend_mock()
    writer = TranscriptWriter(meetings, store, work, settings, backend)

    output = writer.transcribe(meeting_id)

    manifest = json.loads((output / "manifest.json").read_text())
    assert [item["directory"] for item in manifest["segments"]] == ["001", "002"]
    assert backend.recognize.call_count == 2
    assert backend.recognize.call_args.args[2] == ("用語", "Whisper")
    first = json.loads((output / "001/transcript.json").read_text())
    second = json.loads((output / "002/transcript.json").read_text())
    assert first["presenter_id"] == "x"
    assert second["presenter_id"] == "y"
    assert first["segments"] == [
        {
            "start_sec": 0.25,
            "end_sec": 0.75,
            "recording_start_sec": 3.25,
            "recording_end_sec": 3.75,
            "text": "  発言の原文  ",
        }
    ]
    assert "speaker" not in first["segments"][0]
    assert second["segments"][0]["recording_end_sec"] == 5.75
    assert (output / "001/transcript.txt").read_text() == "  発言の原文  \n"

    assert writer.transcribe(meeting_id) == output
    assert backend.recognize.call_count == 2
    settings.vocabulary_path.write_text("別の用語\n", encoding="utf-8")
    assert writer.transcribe(meeting_id) != output
    assert backend.recognize.call_count == 4
    assert (output / "manifest.json").is_file()


def test_resume_skips_completed_segment_and_handles_no_utterances(context) -> None:
    meetings, store, meeting_id, work, settings = context
    backend = backend_mock()
    backend.recognize.side_effect = [NORMAL, AudioError("simulate failure")]
    writer = TranscriptWriter(meetings, store, work, settings, backend)
    with pytest.raises(AudioError, match="simulate failure"):
        writer.transcribe(meeting_id)
    (output,) = (work / "transcripts" / meeting_id).iterdir()
    assert (output / "001/transcript.json").exists()
    assert not (output / "manifest.json").exists()

    backend.recognize.side_effect = [Recognition((), None)]
    assert writer.transcribe(meeting_id) == output
    assert backend.recognize.call_args.args[0].name == "002.wav"
    second = json.loads((output / "002/transcript.json").read_text())
    assert second["detected_language"] is None and second["segments"] == []
    assert (output / "002/transcript.txt").read_text() == ""

    (output / "002/transcript.txt").write_text("tampered", encoding="utf-8")
    backend.recognize.reset_mock()
    with pytest.raises(AudioError, match="一致しません"):
        writer.transcribe(meeting_id)
    backend.recognize.assert_not_called()


@pytest.mark.parametrize("allow_cpu", [True, False])
def test_gpu_retries_are_bounded_and_cpu_fallback_is_opt_in(context, allow_cpu: bool) -> None:
    meetings, store, meeting_id, work, settings = context
    settings = replace(settings, allow_cpu_fallback=allow_cpu)
    backend = backend_mock()
    backend.recognize.side_effect = [GPUOutOfMemory() for _ in range(3)] + [NORMAL, NORMAL]
    report = Mock()
    writer = TranscriptWriter(meetings, store, work, settings, backend, report)
    if allow_cpu:
        output = writer.transcribe(meeting_id)
        info = json.loads((output / "001/transcript.json").read_text())
        assert (info["device"], info["compute_type"]) == ("cpu", "int8")
    else:
        with pytest.raises(GPUOutOfMemory):
            writer.transcribe(meeting_id)
    modes = [call.args[1] for call in backend.recognize.call_args_list]
    expected = [InferenceMode("cuda", "float16", batch) for batch in (4, 2, 1)]
    if allow_cpu:
        expected += [InferenceMode("cpu", "int8", 1)] * 2
    assert modes == expected


def test_gpu_worker_slot_is_exclusive(context) -> None:
    meetings, store, meeting_id, work, settings = context
    backend = backend_mock()
    writer = TranscriptWriter(meetings, store, work, settings, backend)
    with _exclusive(work / ".asr-gpu.sqlite3"), pytest.raises(AudioError, match="別の文字起こし"):
        writer.transcribe(meeting_id)
    backend.recognize.assert_not_called()


def test_rejects_modified_wav_before_starting_backend(context) -> None:
    meetings, store, meeting_id, work, settings = context
    path = work / "segments" / meeting_id / "002.wav"
    path.write_bytes(path.read_bytes()[:-1])
    backend = backend_mock()
    with pytest.raises(AudioError, match="整合性"):
        TranscriptWriter(meetings, store, work, settings, backend).transcribe(meeting_id)
    backend.identity.assert_not_called()
    backend.recognize.assert_not_called()


def test_rejects_uncommitted_split_before_inference(context) -> None:
    meetings, store, meeting_id, work, settings = context
    store.get_split_ready = Mock(return_value=None)
    backend = backend_mock()
    with pytest.raises(AudioError, match="分割結果が確定済み"):
        TranscriptWriter(meetings, store, work, settings, backend).transcribe(meeting_id)
    backend.recognize.assert_not_called()


def test_adjusts_only_small_model_end_rounding(context) -> None:
    meetings, store, meeting_id, work, settings = context
    backend = backend_mock()
    backend.recognize.return_value = Recognition((Utterance(1.0, 2.01, "末尾"),), "ja")
    writer = TranscriptWriter(meetings, store, work, settings, backend)
    output = writer.transcribe(meeting_id)
    result = json.loads((output / "001/transcript.json").read_text())["segments"][0]
    assert result["end_sec"] == 2.0 and result["recording_end_sec"] == 5.0
    assert result["asr_end_sec"] == 2.01

    settings.vocabulary_path.write_text("新語", encoding="utf-8")
    backend.recognize.return_value = Recognition((Utterance(1.0, 2.10, "範囲外"),), "ja")
    with pytest.raises(AudioError, match="発言順序"):
        writer.transcribe(meeting_id)


def test_command_uses_verified_split_and_local_model_argument(
    context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, meeting_id, work, settings = context
    config = tmp_path / "config"
    config.mkdir()
    (config / "presenters.csv").write_text("presenter_id,display_name,slack_user_id\n")
    (config / "settings.toml").write_text(
        '[app]\ntimezone="Asia/Tokyo"\ndry_run=true\ndatabase_path="meetings.sqlite3"\nwork_dir="work"\n'
        '[transcription]\nmodel="large-v3"\ndevice="cpu"\ncompute_type="int8"\n'
        'batch_size=4\nlanguage="auto"\nvad_filter=true\nallow_cpu_fallback=false\nmax_gpu_workers=1\n'
        '[files]\npresenters="config/presenters.csv"\nvocabulary="terms.txt"\n'
    )
    factory = Mock(return_value=backend_mock())
    monkeypatch.setattr(cli, "FasterWhisper", factory)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["transcribe", meeting_id, "--model-dir", "local-model"])

    cli.main()

    assert factory.call_args.args[0].vocabulary_path == settings.vocabulary_path
    assert factory.call_args.args[1] == Path("local-model")
    assert len(list((work / "transcripts" / meeting_id).glob("*/manifest.json"))) == 1
