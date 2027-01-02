import json
import math
import shutil
import sqlite3
import struct
import subprocess
import wave
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingEvent, Presenter
from meeting_minutes.settings import AudioSettings
from meeting_minutes.storage.source import SourceFile
from meeting_minutes.storage.store import Recording, RecordingConflict, RecordingStore
from meeting_minutes.transcription import __main__ as cli
from meeting_minutes.transcription.boundaries import (
    AudioError,
    AudioTimeline,
    RecordingTiming,
    build_segments,
)
from meeting_minutes.transcription.media import FFmpeg, wave_frames
from meeting_minutes.transcription.splitting import AudioSplitter

START = datetime(2026, 12, 29, 4, tzinfo=UTC)
RATE = 16000
SETTINGS = AudioSettings(RATE, False, 20)
TIMELINE = AudioTimeline(0, Decimal(7), Decimal(0), Decimal(7))
TOOLS = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg and ffprobe"
)


def event(key: str, seconds: float) -> MeetingEvent:
    at = START + timedelta(seconds=seconds)
    return MeetingEvent(key, at, at)


@pytest.fixture
def meeting_data(tmp_path: Path) -> tuple[MeetingStore, RecordingStore, str]:
    meetings = MeetingStore(tmp_path / "meetings.sqlite3")
    meeting_id = meetings.start("local", event("start", 0))
    meetings.change_presenter("local", event("a", 1.25), Presenter("a", "発表者A"))
    meetings.change_presenter("local", event("b", 3.25), Presenter("b", "発表者B"))
    meetings.end("local", event("end", 5.25))
    return meetings, RecordingStore(meetings.path), meeting_id


def register(store: RecordingStore, meeting_id: str, path: Path) -> Recording:
    data = path.read_bytes()
    return store.record(
        Recording(
            meeting_id,
            SourceFile(f"/test/{path.name}", len(data), 0),
            sha256(data).hexdigest(),
            path,
        ),
        None,
    )


def write_media(directory: Path, suffix: str, *, video_only: bool = False) -> Path:
    source = directory / f"recording.{suffix}"
    if video_only:
        args = ["-f", "lavfi", "-i", "color=size=32x32:rate=4", "-t", "6", "-c:v", "mpeg4"]
    else:
        wav = directory / "synth.wav"
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            for frequency in (220, 440, 880):
                samples = [
                    int(6000 * math.sin(2 * math.pi * frequency * index / RATE))
                    for index in range(2 * RATE)
                ]
                stream.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        args = ["-i", str(wav)]
        if suffix == "mp4":
            args += ["-f", "lavfi", "-i", "color=size=32x32:rate=4", "-shortest", "-c:v", "mpeg4"]
        args += ["-c:a", "aac"]
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", *args, str(source)],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return source


def test_positive_offset_and_prelude(meeting_data) -> None:
    meetings, _, meeting_id = meeting_data
    meeting = meetings.get_meeting(meeting_id)
    timing = RecordingTiming.from_input(
        meeting, recording_start=None, offset_seconds="0.25", confirmed=True
    )
    assert timing.start_at_utc == START + timedelta(seconds=0.25)
    prelude, first, second = build_segments(meeting, timing, TIMELINE, RATE, include_prelude=True)
    assert prelude.presenter_id is None
    assert (prelude.start_sec, prelude.end_sec) == (Decimal(0), Decimal(1))
    assert (first.start_sample, first.end_sample) == (RATE, 3 * RATE)
    assert (second.start_sample, second.end_sample) == (3 * RATE, 5 * RATE)


def test_mp4_audio_offset_and_non_aligned_boundary_are_preserved(meeting_data) -> None:
    meetings, _, meeting_id = meeting_data
    timing = RecordingTiming(START, "manual_absolute", True)
    timeline = AudioTimeline(1, Decimal(7), Decimal("0.250001"), Decimal(6))
    first, second = build_segments(
        meetings.get_meeting(meeting_id), timing, timeline, RATE, include_prelude=False
    )
    assert first.start_sec == Decimal("1.25")
    assert first.start_sample == RATE
    assert first.end_sample == second.start_sample == 3 * RATE


@pytest.mark.parametrize("recording_start", [None, "2026-12-29T13:00:00"])
def test_recording_start_requires_explicit_aware_time(meeting_data, recording_start) -> None:
    meetings, _, meeting_id = meeting_data
    with pytest.raises(AudioError):
        RecordingTiming.from_input(
            meetings.get_meeting(meeting_id),
            recording_start=recording_start,
            offset_seconds=None,
            confirmed=True,
        )


@pytest.mark.parametrize("offset", ["NaN", "0.0000001", "1E99", "999999999999999999999999999"])
def test_invalid_offsets_are_refused(meeting_data, offset: str) -> None:
    meetings, _, meeting_id = meeting_data
    with pytest.raises(AudioError, match="開始時刻の差"):
        RecordingTiming.from_input(
            meetings.get_meeting(meeting_id),
            recording_start=None,
            offset_seconds=offset,
            confirmed=True,
        )


def test_boundaries_outside_audio_stop_before_decoding(meeting_data, tmp_path: Path) -> None:
    meetings, store, meeting_id = meeting_data
    path = tmp_path / "input.m4a"
    path.write_bytes(b"probe adapter fixture")
    register(store, meeting_id, path)
    media = Mock()
    media.probe.return_value = AudioTimeline(0, Decimal(8), Decimal(0), Decimal(5))
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, media)
    with pytest.raises(AudioError, match="音声範囲"):
        splitter.split(meeting_id, RecordingTiming(START, "manual_absolute", True))
    media.decode.assert_not_called()
    with pytest.raises(AudioError, match="音声範囲"):
        splitter.split(
            meeting_id, RecordingTiming(START + timedelta(seconds=2), "manual_absolute", True)
        )
    assert store.waiting_meeting_ids() == (meeting_id,)
    assert not (tmp_path / "segments").exists()


def test_confirmation_and_checksum_are_required_before_media_access(
    meeting_data, tmp_path: Path
) -> None:
    meetings, store, meeting_id = meeting_data
    path = tmp_path / "input.m4a"
    path.write_bytes(b"first")
    register(store, meeting_id, path)
    path.write_bytes(b"other")
    media = Mock()
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, media)
    with pytest.raises(AudioError, match="完全に到着"):
        splitter.split(meeting_id, RecordingTiming(START, "manual_absolute", False))
    with pytest.raises(AudioError, match="取得時"):
        splitter.split(meeting_id, RecordingTiming(START, "manual_absolute", True))
    media.probe.assert_not_called()


@TOOLS
@pytest.mark.parametrize("suffix", ["m4a", "mp4"])
def test_real_ffmpeg_split_recovers_and_preserves_results(
    meeting_data, tmp_path: Path, suffix: str
) -> None:
    meetings, store, meeting_id = meeting_data
    source = write_media(tmp_path, suffix)
    recording = register(store, meeting_id, source)
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, FFmpeg(20))
    timing = RecordingTiming.from_input(
        meetings.get_meeting(meeting_id),
        recording_start="2026-12-29T13:00:00+09:00",
        offset_seconds=None,
        confirmed=True,
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "mark_split_ready", Mock(side_effect=sqlite3.OperationalError))
        with pytest.raises(sqlite3.OperationalError):
            splitter.split(meeting_id, timing)
    assert store.waiting_meeting_ids() == (meeting_id,)

    output = splitter.split(meeting_id, timing)
    plan = json.loads((output / "manifest.json").read_text())["plan"]
    assert plan["recording_sha256"] == recording.sha256
    assert plan["recording_start_at_utc"] == START.isoformat()
    assert [entry["recording_start_sec"] for entry in plan["segments"]] == ["1.25", "3.25"]
    assert sorted(path.name for path in output.iterdir()) == ["001.wav", "002.wav", "manifest.json"]
    assert wave_frames(output / "001.wav", RATE) == 2 * RATE
    assert wave_frames(output / "002.wav", RATE) == 2 * RATE
    # Sample a short window wholly inside the first tone of each presentation.
    for name, expected_crossings in (("001.wav", 44), ("002.wav", 88)):
        with wave.open(str(output / name), "rb") as wav:
            wav.setpos(1600)
            samples = struct.unpack("<1600h", wav.readframes(1600))
        crossings = sum((left < 0) != (right < 0) for left, right in pairwise(samples))
        assert crossings == pytest.approx(expected_crossings, abs=2)
    stored_meeting = MeetingStore(meetings.path).get_meeting(meeting_id)
    assert stored_meeting.recording_start_at_utc == START
    assert stored_meeting.offset_source == "manual_absolute"
    assert store.waiting_meeting_ids() == ()
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT status, duration_sec FROM recordings").fetchone() == (
            "SPLIT_READY",
            float(plan["recording_duration_sec"]),
        )
    assert float(plan["audio_duration_sec"]) == pytest.approx(6, abs=0.08)

    original_output = (output / "001.wav").read_bytes()
    assert splitter.split(meeting_id, timing) == output
    with pytest.raises(AudioError, match="異なる録音開始"):
        splitter.split(
            meeting_id, RecordingTiming(START + timedelta(seconds=1), "manual_absolute", True)
        )
    assert (output / "001.wav").read_bytes() == original_output
    assert sha256(source.read_bytes()).hexdigest() == recording.sha256
    (output / "001.wav").write_bytes(original_output[:-1])
    with pytest.raises(AudioError, match="整合性"):
        splitter.split(meeting_id, timing)


@TOOLS
@pytest.mark.parametrize("video_only", [False, True])
def test_invalid_inputs_leave_no_split_results(
    meeting_data, tmp_path: Path, video_only: bool
) -> None:
    meetings, store, meeting_id = meeting_data
    if video_only:
        source = write_media(tmp_path, "mp4", video_only=True)
    else:
        source = tmp_path / "recording.m4a"
        source.write_bytes(b"broken simulated container")
    register(store, meeting_id, source)
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, FFmpeg(20))
    with pytest.raises(AudioError):
        splitter.split(meeting_id, RecordingTiming(START, "manual_absolute", True))
    assert store.waiting_meeting_ids() == (meeting_id,)
    assert not (tmp_path / "segments").exists()


@TOOLS
def test_failed_segment_leaves_no_published_files(meeting_data, tmp_path: Path) -> None:
    meetings, store, meeting_id = meeting_data
    register(store, meeting_id, write_media(tmp_path, "m4a"))
    media = FFmpeg(20)
    real_split = media.split

    def split(source, destination, segment, rate):
        if segment.ordinal == 2:
            raise AudioError("simulated split failure")
        real_split(source, destination, segment, rate)

    media.split = split
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, media)
    with pytest.raises(AudioError, match="simulated split failure"):
        splitter.split(meeting_id, RecordingTiming(START, "manual_absolute", True))
    assert store.waiting_meeting_ids() == (meeting_id,)
    assert list((tmp_path / "segments").iterdir()) == []


@TOOLS
def test_timeline_edit_during_split_keeps_stale_files_unpublished(
    meeting_data, tmp_path: Path
) -> None:
    meetings, store, meeting_id = meeting_data
    register(store, meeting_id, write_media(tmp_path, "m4a"))
    media = FFmpeg(20)
    real_split = media.split

    def split(source, destination, segment, rate):
        if segment.ordinal == 1:
            meetings.correct_end(
                "local",
                event("edit-end", 7),
                START + timedelta(seconds=6),
                expected_meeting_id=meeting_id,
            )
        real_split(source, destination, segment, rate)

    media.split = split
    splitter = AudioSplitter(meetings, store, tmp_path, SETTINGS, media)
    timing = RecordingTiming(START, "manual_absolute", True)
    with pytest.raises(RecordingConflict, match="分割中に会議の内容"):
        splitter.split(meeting_id, timing)
    assert store.waiting_meeting_ids() == (meeting_id,)
    assert not (tmp_path / "segments" / meeting_id).exists()

    media.split = real_split
    assert splitter.split(meeting_id, timing).is_dir()


def test_cli_requires_confirmation_before_loading_config(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Mock()
    monkeypatch.setattr(cli, "load_settings", settings)
    monkeypatch.setattr("sys.argv", ["transcription", "example", "--offset-seconds", "0"])
    with pytest.raises(SystemExit):
        cli.main()
    settings.assert_not_called()


@TOOLS
def test_cli_splits_registered_recording(
    meeting_data, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meetings, store, meeting_id = meeting_data
    register(store, meeting_id, write_media(tmp_path, "m4a"))
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.toml").write_text(
        '\n[app]\ntimezone = "Asia/Tokyo"\ndry_run = true\n'
        'database_path = "meetings.sqlite3"\nwork_dir = "work"\n'
        '\n[transcription]\nmodel = "large-v3"\nsample_rate = 16000\n'
        '\n[files]\npresenters = "config/presenters.csv"\n',
        encoding="utf-8",
    )
    (config / "presenters.csv").write_text(
        "presenter_id,display_name,slack_user_id\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        [
            "transcription",
            meeting_id,
            "--offset-seconds",
            "0",
            "--confirm-recording",
        ],
    )

    cli.main()

    assert (tmp_path / "work" / "segments" / meeting_id / "manifest.json").is_file()
    assert meetings.get_meeting(meeting_id).offset_source == "manual_offset"
