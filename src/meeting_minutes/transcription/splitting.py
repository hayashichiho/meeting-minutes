"""Verify and publish a complete set of local presentation WAVs."""

import json
import stat
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from ..meeting_store import MeetingStore
from ..meetings import MeetingStatus
from ..settings import AudioSettings
from ..storage.source import is_file_name
from ..storage.store import Recording, RecordingStore
from .artifacts import SplitArtifacts, read_split_manifest, sha256_file, split_plan
from .boundaries import AudioError, AudioSegment, AudioTimeline, RecordingTiming, build_segments


class AudioAdapter(Protocol):
    def probe(self, source: Path) -> AudioTimeline: ...
    def decode(
        self, source: Path, destination: Path, stream_index: int, sample_rate: int
    ) -> int: ...
    def split(
        self, source: Path, destination: Path, segment: AudioSegment, sample_rate: int
    ) -> None: ...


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
            or meeting.status not in (MeetingStatus.WAITING_RECORDING, MeetingStatus.PROCESSING)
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
        plan = split_plan(recording, timing, timeline, segments, self.settings.sample_rate)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        final = self.directory / meeting_id
        with TemporaryDirectory(dir=self.directory, prefix=".split-") as directory:
            staged = final
            if not final.exists():
                staged = self._prepare(Path(directory), plan, recording, timeline, segments)
            manifest = read_split_manifest(staged)
            if manifest.get("plan") != plan:
                raise AudioError("既存の分割結果と録音・時刻・設定が一致しません．")
            artifacts = SplitArtifacts(staged, manifest, segments, self.settings.sample_rate)
            for segment in segments:
                artifacts.verify(segment)

            def publish() -> None:
                if not final.exists():
                    staged.rename(final)
                elif read_split_manifest(final) != manifest:
                    raise AudioError("既存の分割結果と今回の分割結果が一致しません．")

            self.recordings.mark_split_ready(
                recording,
                timing.start_at_utc,
                timing.source,
                float(timeline.recording_duration_sec),
                expected_revision=meeting.revision,
                publish=publish,
            )
        return final

    @staticmethod
    def _verify_recording(recording: Recording) -> None:
        try:
            info = recording.local_path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != recording.source.size_bytes
                or sha256_file(recording.local_path) != recording.sha256
            ):
                raise AudioError("ローカルコピーの内容が取得時の録音と一致しません．")
        except OSError:
            raise AudioError("取得済みのローカルコピーを読み込めません．") from None

    def _prepare(
        self,
        scratch: Path,
        plan: dict,
        recording: Recording,
        timeline: AudioTimeline,
        segments: tuple[AudioSegment, ...],
    ) -> Path:
        rate = self.settings.sample_rate
        normalized = scratch / "normalized.wav"
        frames = self.media.decode(recording.local_path, normalized, timeline.stream_index, rate)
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
            digests[segment.file_name] = sha256_file(path)
        self._verify_recording(recording)
        (pending / "manifest.json").write_text(
            json.dumps({"plan": plan, "sha256": digests}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return pending
