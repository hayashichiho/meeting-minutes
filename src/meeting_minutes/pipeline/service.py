"""Resume one pipeline job from the last completed phase."""

from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError

from paramiko import SSHException
from slack_sdk.errors import SlackClientError

from ..database import transaction
from ..llm.client import MinutesError
from ..llm.generation import MinutesWriter
from ..llm.inputs import read_metadata
from ..meeting_store import MeetingStore
from ..meetings import MeetingStatus
from ..slack.drafts import DraftPoster, DraftPostError, DraftRejected
from ..storage.archive import SFTPArchive, hashes
from ..storage.source import is_file_name
from ..storage.store import Recording, RecordingConflict, RecordingStore
from ..transcription.artifacts import sha256_file
from ..transcription.boundaries import AudioError, RecordingTiming
from ..transcription.splitting import AudioSplitter
from ..transcription.transcripts import TranscriptWriter
from .artifacts import cleanup, collect
from .jobs import Job, JobStore, PipelineError, Stage


class Pipeline:
    def __init__(
        self,
        meetings: MeetingStore,
        recordings: RecordingStore,
        jobs: JobStore,
        work: Path,
        splitter: AudioSplitter,
        transcriber: TranscriptWriter,
        writer: MinutesWriter,
        archive: SFTPArchive,
        poster: DraftPoster | None,
    ) -> None:
        self.meetings = meetings
        self.recordings = recordings
        self.jobs = jobs
        self.work = work.resolve()
        self.splitter = splitter
        self.transcriber = transcriber
        self.writer = writer
        self.archive = archive
        self.poster = poster

    def run(
        self, meeting_id: str, timing: RecordingTiming | None = None, metadata: Path | None = None
    ) -> Job:
        if not is_file_name(meeting_id):
            raise PipelineError("会議 ID が不正です．")
        with transaction(self.jobs.lock_path, write=True):
            job = self.jobs.get(meeting_id)
            if job is not None and job.stage == Stage.DONE:
                return job
            recording = self.recordings.get(meeting_id)
            if recording is None:
                raise PipelineError("録音の取得と会議への対応付けを先に完了してください．")
            job = self._prepare(job, recording, timing, metadata)
            if (self.jobs.get_post(meeting_id) or {}).get("state") == "SENDING":
                message = "Slack 投稿の成否を確認してください．"
                self.jobs.fail(meeting_id, message, review=True)
                raise PipelineError(message)
            self.jobs.start(job)
            while job.stage != Stage.DONE:
                try:
                    self._step(job, recording)
                except (
                    OSError,
                    EOFError,
                    ValueError,
                    KeyError,
                    TypeError,
                    SQLiteError,
                    SSHException,
                    SlackClientError,
                    RuntimeError,
                    MemoryError,
                ) as error:
                    pending = (self.jobs.get_post(meeting_id) or {}).get("state") == "SENDING"
                    detail = (
                        str(error)
                        if isinstance(
                            error,
                            (
                                PipelineError,
                                RecordingConflict,
                                AudioError,
                                MinutesError,
                                DraftPostError,
                            ),
                        )
                        else "処理を完了できませんでした．接続・権限・保存先を確認してください．"
                    )
                    self.jobs.fail(meeting_id, detail, review=pending)
                    raise PipelineError(f"{job.stage}　{detail}") from None
                updated = self.jobs.get(meeting_id)
                if updated is None:
                    raise PipelineError("ジョブのチェックポイントが見つかりません．")
                job = updated
            return job

    def _prepare(
        self,
        job: Job | None,
        recording: Recording,
        timing: RecordingTiming | None,
        metadata: Path | None,
    ) -> Job:
        common = {
            "recording_sha256": recording.sha256,
            "draft_channel": self.poster.channel if self.poster else None,
            "archive_root": str(self.archive.directory),
            "work_dir": str(self.work),
        }
        if job is not None:
            if any(job.inputs[key] != value for key, value in common.items()):
                raise PipelineError("再開時の録音・作業領域・保存先・投稿先が変更されています．")
            if timing is not None and (
                not timing.confirmed_complete_and_continuous
                or timing.start_at_utc.isoformat() != job.inputs["recording_start_at"]
                or timing.source != job.inputs["offset_source"]
            ):
                raise PipelineError("記録済みの録音確認・開始時刻は再開時に変更できません．")
            if metadata is not None and str(metadata.resolve()) != job.inputs["metadata_path"]:
                raise PipelineError("再開時の会議情報ファイルが変更されています．")
            return job

        meeting = self.meetings.get_meeting(recording.meeting_id)
        if meeting is None or meeting.status != MeetingStatus.WAITING_RECORDING:
            raise PipelineError("録音待ちの終了済み会議を指定してください．")
        if timing is None or not timing.confirmed_complete_and_continuous:
            raise PipelineError("初回実行には録音開始時刻と到着・連続性の確認が必要です．")
        read_metadata(metadata)
        return self.jobs.create(
            recording.meeting_id,
            {
                **common,
                "recording_start_at": timing.start_at_utc.isoformat(),
                "offset_source": timing.source,
                "metadata_path": str(metadata.resolve()) if metadata else None,
                "metadata_sha256": sha256_file(metadata) if metadata else None,
            },
        )

    def _step(self, job: Job, recording: Recording) -> None:
        meeting_id = job.meeting_id
        if job.stage == Stage.SPLIT:
            timing = RecordingTiming(
                datetime.fromisoformat(job.inputs["recording_start_at"]),
                job.inputs["offset_source"],
                True,
            )
            self.splitter.split(meeting_id, timing)
            self.jobs.advance(job, Stage.TRANSCRIBE)
        elif job.stage == Stage.TRANSCRIBE:
            transcript = self.transcriber.transcribe(meeting_id)
            self.jobs.advance(job, Stage.GENERATE, transcript=transcript.name)
        elif job.stage == Stage.GENERATE:
            value = job.inputs["metadata_path"]
            metadata = Path(value) if value else None
            if metadata and sha256_file(metadata) != job.inputs["metadata_sha256"]:
                raise PipelineError("登録済みの会議情報ファイルが変更されています．")
            draft = self.writer.generate(meeting_id, job.results["transcript"], metadata)
            self.jobs.advance(job, Stage.STORE, draft=draft.parent.name)
        elif job.stage == Stage.STORE:
            meeting = self.meetings.get_meeting(meeting_id)
            if meeting is None:
                raise PipelineError("会議情報が見つかりません．")
            files = collect(
                self.work, meeting, recording, job.results["transcript"], job.results["draft"]
            )
            destination = self.archive.publish(meeting_id, job.results["draft"], files)
            self.jobs.advance(job, Stage.CLEANUP, archive=destination, hashes=hashes(files))
        elif job.stage == Stage.CLEANUP:
            self.archive.verify(job.results["archive"], job.results["hashes"])
            cleanup(
                self.work,
                recording,
                job.results["transcript"],
                job.results["draft"],
                job.results["hashes"],
            )
            self.jobs.advance(job, Stage.POST if self.poster else Stage.DONE)
        elif job.stage == Stage.POST:
            self._post(job)

    def _post(self, job: Job) -> None:
        if self.poster is None:
            raise PipelineError("確認用 Slack チャンネルが未設定です．")
        draft = self.archive.read_draft(job.results["archive"], job.results["hashes"]["draft.md"])
        self.jobs.begin_post(job.meeting_id, self.poster.channel)
        try:
            timestamp = self.poster.post(job.meeting_id, job.results["archive"], draft)
        except DraftRejected:
            self.jobs.resolve_post(job.meeting_id, None)
            raise
        self.jobs.resolve_post(job.meeting_id, timestamp)
