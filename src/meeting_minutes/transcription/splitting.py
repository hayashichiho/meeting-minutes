"""Verify and publish a complete set of local presentation WAVs."""

import json
import stat
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from ..meeting_store import MeetingStore
from ..meetings import MeetingStatus
from ..settings import AudioSettings
from ..storage.source import is_file_name
from ..storage.store import Recording, RecordingStore
from .boundaries import AudioError, AudioSegment, AudioTimeline, RecordingTiming, build_segments
from .media import wave_frames


class AudioAdapter(Protocol):
    def probe(self, source: Path) -> AudioTimeline: ...
    def decode(
        self, source: Path, destination: Path, stream_index: int, sample_rate: int
    ) -> int: ...
    def split(
        self, source: Path, destination: Path, segment: AudioSegment, sample_rate: int
    ) -> None: ...


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


class AudioSplitter:
    def __init__(
        self,
        meetings: MeetingStore,
        recordings: RecordingStore,
        work_dir: Path,
        settings: AudioSettings,
        media: AudioAdapter,
    ) -> None:
        self.meetings = meetings
        self.recordings = recordings
        self.directory = work_dir.resolve() / "segments"
        self.settings = settings
        self.media = media

    def split(self, meeting_id: str, timing: RecordingTiming) -> Path:
        if not timing.confirmed_complete_and_continuous:
            raise AudioError("録音が完全に到着し，一時停止や分割がないことを確認してください．")
        meeting = self.meetings.get_meeting(meeting_id)
        if (
            meeting is None
            or meeting.status != MeetingStatus.WAITING_RECORDING
            or not is_file_name(meeting_id)
        ):
            raise AudioError("録音待ちの会議を指定してください．")
        if meeting.recording_start_at_utc is not None and (
            meeting.recording_start_at_utc != timing.start_at_utc
            or meeting.offset_source != timing.source
        ):
            raise AudioError("この会議には異なる録音開始時刻または指定方法が記録済みです．")

        recording = self.recordings.get(meeting_id)
        if recording is None:
            raise AudioError("会議に対応付けられた取得済みの録音がありません．")
        self._verify_recording(recording)
        timeline = self.media.probe(recording.local_path)
        segments = build_segments(
            meeting,
            timing,
            timeline,
            self.settings.sample_rate,
            include_prelude=self.settings.include_prelude,
        )
        plan = self._plan(recording, timing, timeline, segments)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        final = self.directory / meeting_id
        if not final.exists():
            self._publish(final, plan, recording, timeline, segments)
        self._check_output(final, plan, segments)
        self.recordings.mark_split_ready(
            recording, timing.start_at_utc, timing.source, float(timeline.recording_duration_sec)
        )
        return final

    @staticmethod
    def _verify_recording(recording: Recording) -> None:
        try:
            info = recording.local_path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != recording.source.size_bytes
                or _sha256(recording.local_path) != recording.sha256
            ):
                raise AudioError("ローカルコピーの内容が取得時の録音と一致しません．")
        except OSError:
            raise AudioError("取得済みのローカルコピーを読み込めません．") from None

    def _plan(
        self,
        recording: Recording,
        timing: RecordingTiming,
        timeline: AudioTimeline,
        segments: tuple[AudioSegment, ...],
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
            "sample_rate": self.settings.sample_rate,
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

    def _publish(
        self,
        final: Path,
        plan: dict,
        recording: Recording,
        timeline: AudioTimeline,
        segments: tuple[AudioSegment, ...],
    ) -> None:
        rate = self.settings.sample_rate
        with TemporaryDirectory(dir=self.directory, prefix=".split-") as directory:
            scratch = Path(directory)
            normalized = scratch / "normalized.wav"
            frames = self.media.decode(
                recording.local_path, normalized, timeline.stream_index, rate
            )
            if (Decimal(frames) + 1) / rate < timeline.audio_duration_sec or any(
                segment.end_sample > frames for segment in segments
            ):
                raise AudioError("読み出した音声の長さが録音情報または分割境界と一致しません．")

            pending = scratch / "segments"
            pending.mkdir()
            digests = {}
            for segment in segments:
                path = pending / segment.file_name
                self.media.split(normalized, path, segment, rate)
                digests[segment.file_name] = _sha256(path)
            self._verify_recording(recording)
            (pending / "manifest.json").write_text(
                json.dumps({"plan": plan, "sha256": digests}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            # A sibling invocation can publish first. Its files are verified before use.
            if final.exists():
                return
            try:
                pending.rename(final)
            except OSError:
                if not final.exists():
                    raise

    def _check_output(self, final: Path, plan: dict, segments: tuple[AudioSegment, ...]) -> None:
        try:
            manifest = final / "manifest.json"
            if final.is_symlink() or not stat.S_ISREG(manifest.lstat().st_mode):
                raise AudioError("分割結果の保存先が正しくありません．")
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if data["plan"] != plan:
                raise AudioError("既存の分割結果と録音・時刻・設定が一致しません．")
            for segment in segments:
                path = final / segment.file_name
                if (
                    not stat.S_ISREG(path.lstat().st_mode)
                    or _sha256(path) != data["sha256"][segment.file_name]
                    or wave_frames(path, self.settings.sample_rate)
                    != segment.end_sample - segment.start_sample
                ):
                    raise AudioError("既存の分割結果の整合性を確認できません．")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, AudioError):
                raise
            raise AudioError("分割結果を読み込めません．") from None
