"""Shared representation and integrity checks for a completed audio split."""

import json
import stat
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
from pathlib import Path

from ..meetings import Meeting
from ..storage.store import Recording
from .boundaries import AudioError, AudioSegment, AudioTimeline, RecordingTiming, build_segments
from .media import wave_frames


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def read_json(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise AudioError("成果物のファイル形式が正しくありません．")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AudioError("成果物のJSON形式が正しくありません．")
    return value


def split_plan(
    recording: Recording,
    timing: RecordingTiming,
    timeline: AudioTimeline,
    segments: tuple[AudioSegment, ...],
    sample_rate: int,
) -> dict:
    return {
        "version": 1,
        "meeting_id": recording.meeting_id,
        "recording_sha256": recording.sha256,
        "recording_start_at_utc": timing.start_at_utc.isoformat(),
        "offset_source": timing.source,
        "recording_duration_sec": str(timeline.recording_duration_sec),
        "audio_stream_index": timeline.stream_index,
        "audio_start_sec": str(timeline.audio_start_sec),
        "audio_duration_sec": str(timeline.audio_duration_sec),
        "sample_rate": sample_rate,
        "segments": [
            {
                "ordinal": segment.ordinal,
                "presenter_id": segment.presenter_id,
                "presenter_name": segment.presenter_name,
                "recording_start_sec": str(segment.start_sec),
                "recording_end_sec": str(segment.end_sec),
                "audio_start_sample": segment.start_sample,
                "audio_end_sample": segment.end_sample,
                "file_name": segment.file_name,
            }
            for segment in segments
        ],
    }


@dataclass(frozen=True)
class SplitArtifacts:
    directory: Path
    manifest: dict
    segments: tuple[AudioSegment, ...]
    sample_rate: int

    def verify(self, segment: AudioSegment) -> Path:
        path = self.directory / segment.file_name
        try:
            if (
                not stat.S_ISREG(path.lstat().st_mode)
                or sha256_file(path) != self.manifest["sha256"][segment.file_name]
                or wave_frames(path, self.sample_rate) != segment.end_sample - segment.start_sample
            ):
                raise AudioError("既存の分割結果の整合性を確認できません．")
        except (OSError, KeyError, TypeError):
            raise AudioError("分割結果を読み込めません．") from None
        return path


def read_split_manifest(directory: Path) -> dict:
    try:
        if directory.is_symlink():
            raise AudioError("分割結果の保存先が正しくありません．")
        return read_json(directory / "manifest.json")
    except AudioError:
        raise
    except (OSError, ValueError):
        raise AudioError("分割結果を読み込めません．") from None


def load_split(directory: Path, meeting: Meeting, recording: Recording) -> SplitArtifacts:
    if meeting.recording_start_at_utc is None or meeting.offset_source is None:
        raise AudioError("照合に必要な録音開始時刻が保存されていません．")
    manifest = read_split_manifest(directory)
    try:
        plan = manifest["plan"]
        rate = plan["sample_rate"]
        timeline = AudioTimeline(
            plan["audio_stream_index"],
            Decimal(plan["recording_duration_sec"]),
            Decimal(plan["audio_start_sec"]),
            Decimal(plan["audio_duration_sec"]),
        )
        if (
            type(rate) is not int
            or rate < 1
            or type(timeline.stream_index) is not int
            or timeline.stream_index < 0
            or not all(
                value.is_finite()
                for value in (
                    timeline.recording_duration_sec,
                    timeline.audio_start_sec,
                    timeline.audio_duration_sec,
                )
            )
            or not 0 <= timeline.audio_start_sec < timeline.recording_duration_sec
            or timeline.audio_duration_sec <= 0
        ):
            raise ValueError
        timing = RecordingTiming(meeting.recording_start_at_utc, meeting.offset_source, True)
        segments = build_segments(
            meeting,
            timing,
            timeline,
            rate,
            include_prelude=plan["segments"][0]["ordinal"] == 0,
        )
        if split_plan(recording, timing, timeline, segments, rate) != plan:
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError, InvalidOperation):
        raise AudioError("分割結果が会議・録音・発表時刻と一致しません．") from None
    return SplitArtifacts(directory, manifest, segments, rate)
