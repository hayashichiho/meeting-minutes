import json
import wave
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PurePosixPath
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from meeting_minutes.database import transaction
from meeting_minutes.llm.generation import MinutesWriter
from meeting_minutes.llm.summarize import Budget
from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingEvent, MeetingStatus, Presenter
from meeting_minutes.pipeline import __main__ as cli
from meeting_minutes.pipeline.drafts import DraftPoster
from meeting_minutes.pipeline.jobs import JobStore, PipelineError, Stage
from meeting_minutes.pipeline.service import Pipeline
from meeting_minutes.settings import (
    ASRSettings,
    AudioSettings,
    MinutesSettings,
    Settings,
    StorageSettings,
)
from meeting_minutes.storage.archive import SFTPArchive
from meeting_minutes.storage.discovery import DiscoveryStatus, RecordingDiscovery
from meeting_minutes.storage.source import LocalRecordingSource
from meeting_minutes.storage.store import RecordingStore
from meeting_minutes.transcription.boundaries import AudioTimeline, RecordingTiming
from meeting_minutes.transcription.recognition import Recognition, Utterance
from meeting_minutes.transcription.splitting import AudioSplitter
from meeting_minutes.transcription.transcripts import TranscriptWriter

BASE = datetime(2026, 12, 29, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]
DRAFT_CHANNEL = "C444"
MESSAGE_TS = "1760000000.123456"


def event(key: str, second: int) -> MeetingEvent:
    timestamp = BASE + timedelta(seconds=second)
    return MeetingEvent(key, timestamp, timestamp)


def pcm(path: Path, frames: int, rate: int) -> None:
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, rate, frames, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * frames)


class SimulatedSFTP:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, remote: str) -> Path:
        return self.root / remote.removeprefix("/")

    def lstat(self, remote: str):
        return self.path(remote).lstat()

    def mkdir(self, remote: str, mode: int) -> None:
        self.path(remote).mkdir(mode=mode)

    def open(self, remote: str, mode: str):
        return self.path(remote).open(mode)

    def rename(self, old: str, new: str) -> None:
        target = self.path(new)
        if target.exists():
            raise FileExistsError
        self.path(old).rename(target)

    def remove(self, remote: str) -> None:
        self.path(remote).unlink()

    def rmdir(self, remote: str) -> None:
        self.path(remote).rmdir()


@pytest.fixture
def workflow(tmp_path: Path):
    meetings = MeetingStore(tmp_path / "test.sqlite3")
    recordings = RecordingStore(meetings.path)
    jobs = JobStore(meetings.path)
    work = tmp_path / "work"
    meeting_id = meetings.start("Ccontrol", event("start", 0))
    meetings.change_presenter("Ccontrol", event("a", 1), Presenter("a", "発表者A"))
    meetings.change_presenter("Ccontrol", event("b", 3), Presenter("b", "発表者B"))
    meetings.end("Ccontrol", event("end", 5))
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    original = incoming / f"{meeting_id}.m4a"
    original.write_bytes(b"simulated incoming audio")
    source = LocalRecordingSource(incoming)
    discovery = RecordingDiscovery(recordings, work, StorageSettings(1, 2, (".m4a",)))
    assert discovery.scan(source)[0].status == DiscoveryStatus.WAITING_STABLE
    staged = discovery.scan(source)[0]
    assert staged.status == DiscoveryStatus.PENDING_MEDIA_VALIDATION

    mock_media = Mock()
    mock_media.probe.return_value = AudioTimeline(0, Decimal(6), Decimal(0), Decimal(6))

    def fake_decode(_source, destination, _stream, rate):
        pcm(destination, 6 * rate, rate)
        return 6 * rate

    def fake_split(_source, destination, segment, rate):
        pcm(destination, segment.end_sample - segment.start_sample, rate)

    mock_media.decode.side_effect = fake_decode
    mock_media.split.side_effect = fake_split
    splitter = AudioSplitter(meetings, recordings, work, AudioSettings(16000, False, 5), mock_media)
    recognizer = Mock(
        identity=Mock(return_value={"backend": "test"}),
        recognize=Mock(return_value=Recognition((Utterance(0.2, 0.8, "模擬発言です．"),), "ja")),
    )
    terms = tmp_path / "vocabulary.txt"
    terms.write_text("模擬実験\n模擬指標\n", encoding="utf-8")
    asr = ASRSettings("large-v3", "cpu", "int8", 1, "ja", True, False, 50, terms)
    transcriber = TranscriptWriter(meetings, recordings, work, asr, recognizer)
    settings = Settings(ZoneInfo("Asia/Tokyo"), True, meetings.path, work, (), "large-v3")
    minutes = MinutesSettings(
        5, 0.2, 1, terms, ROOT / "config/minutes_template.md", ROOT / "config/llm_system_prompt.md"
    )
    backend = Mock()
    backend.complete.return_value = json.dumps(
        {
            "announcements": [],
            "progress": [{"text": "模擬の進捗", "source_ids": [1]}],
            "next_steps": [],
            "questions": [],
            "faculty": [],
        }
    )
    writer = MinutesWriter(
        meetings,
        settings,
        minutes,
        Budget(12000, 500, 100),
        backend,
        model="gemini-test",
        endpoint="https://example.invalid",
    )
    remote_root = tmp_path / "remote"
    (remote_root / "archive").mkdir(parents=True)
    sftp = SimulatedSFTP(remote_root)
    archive = SFTPArchive(lambda: nullcontext(sftp), PurePosixPath("/archive"))
    slack = Mock()
    slack.chat_postMessage.return_value = {"ok": True, "channel": DRAFT_CHANNEL, "ts": MESSAGE_TS}
    poster = DraftPoster(slack, DRAFT_CHANNEL)
    pipeline = Pipeline(
        meetings, recordings, jobs, work, splitter, transcriber, writer, archive, poster
    )
    return pipeline, meeting_id, staged.recording, original, backend, slack, sftp


def test_end_to_end_and_repeat(workflow) -> None:
    pipeline, meeting_id, recording, original, backend, slack, sftp = workflow
    result = pipeline.run(meeting_id, RecordingTiming(BASE, "manual_absolute", True))
    assert result.stage is Stage.DONE
    assert pipeline.meetings.get_meeting(meeting_id).status is MeetingStatus.DRAFT_POSTED
    assert pipeline.recordings.get_split_ready(meeting_id) is None
    assert pipeline.jobs.get_post(meeting_id) == {
        "channel_id": DRAFT_CHANNEL,
        "message_ts": MESSAGE_TS,
        "state": "POSTED",
    }
    assert not recording.local_path.exists()
    assert original.exists()
    assert not (pipeline.work / "segments" / meeting_id).exists()
    destination = sftp.path(result.results["archive"])
    assert (destination / "draft.md").read_text().startswith("AI生成・未確認")
    assert (destination / "transcripts" / "001.txt").read_text() == "模擬発言です．\n"
    assert (destination / "parts" / "002-001.json").is_file()
    metadata = json.loads((destination / "metadata.json").read_text())
    assert metadata["recording"]["sha256"] == recording.sha256
    assert slack.chat_postMessage.call_args.kwargs["channel"] == DRAFT_CHANNEL
    assert "AI生成・未確認" in slack.chat_postMessage.call_args.kwargs["text"]
    assert pipeline.run(meeting_id) == result
    slack.chat_postMessage.assert_called_once()
    assert backend.complete.call_count == 2


def test_saved_archive_is_checked_before_local_cleanup_and_resume(workflow) -> None:
    pipeline, meeting_id, recording, _, backend, slack, _ = workflow
    verify = pipeline.archive.verify
    pipeline.archive.verify = Mock(side_effect=OSError("simulated verification interruption"))
    with pytest.raises(PipelineError, match="CLEANUP"):
        pipeline.run(meeting_id, RecordingTiming(BASE, "manual_absolute", True))
    job = pipeline.jobs.get(meeting_id)
    assert job.stage is Stage.CLEANUP
    assert recording.local_path.exists()
    assert (pipeline.work / "segments" / meeting_id).is_dir()
    slack.chat_postMessage.assert_not_called()

    pipeline.archive.verify = verify
    assert pipeline.run(meeting_id).stage is Stage.DONE
    assert not recording.local_path.exists()
    assert backend.complete.call_count == 2
    slack.chat_postMessage.assert_called_once()


def test_upload_failure_leaves_recording_and_retries_only_storage(workflow) -> None:
    pipeline, meeting_id, recording, _, backend, slack, sftp = workflow
    rename = sftp.rename
    sftp.rename = Mock(side_effect=OSError("network failed"))
    with pytest.raises(PipelineError, match="STORE"):
        pipeline.run(meeting_id, RecordingTiming(BASE, "manual_absolute", True))
    assert pipeline.jobs.get(meeting_id).stage is Stage.STORE
    assert recording.local_path.exists()
    slack.chat_postMessage.assert_not_called()

    sftp.rename = rename
    assert pipeline.run(meeting_id).stage is Stage.DONE
    assert backend.complete.call_count == 2
    assert not recording.local_path.exists()


@pytest.mark.parametrize("operator_found_message", [True, False])
def test_timeout_is_never_reposted_without_operator_resolution(
    workflow, operator_found_message
) -> None:
    pipeline, meeting_id, recording, _, _, slack, _ = workflow
    slack.chat_postMessage.side_effect = TimeoutError("response lost")
    with pytest.raises(PipelineError, match="POST"):
        pipeline.run(meeting_id, RecordingTiming(BASE, "manual_absolute", True))
    assert pipeline.meetings.get_meeting(meeting_id).status is MeetingStatus.NEEDS_REVIEW
    assert pipeline.jobs.get(meeting_id).stage is Stage.POST
    assert not recording.local_path.exists()
    with pytest.raises(PipelineError, match="投稿の成否"):
        pipeline.run(meeting_id)
    slack.chat_postMessage.assert_called_once()

    with transaction(pipeline.jobs.lock_path, write=True):
        pipeline.jobs.resolve_post(meeting_id, MESSAGE_TS if operator_found_message else None)
    slack.chat_postMessage.side_effect = None
    assert pipeline.run(meeting_id).stage is Stage.DONE
    assert slack.chat_postMessage.call_count == (1 if operator_found_message else 2)
    assert pipeline.meetings.get_meeting(meeting_id).status is MeetingStatus.DRAFT_POSTED


def test_known_unconfirmed_timing_never_starts_jobs(workflow) -> None:
    pipeline, meeting_id, _, _, backend, slack, _ = workflow
    with pytest.raises(PipelineError, match="到着・連続性"):
        pipeline.run(meeting_id)
    assert pipeline.jobs.get(meeting_id) is None
    backend.complete.assert_not_called()
    slack.chat_postMessage.assert_not_called()


def test_draft_archive_can_complete_with_slack_disabled(workflow) -> None:
    pipeline, meeting_id, recording, _, _, slack, _ = workflow
    pipeline.poster = None
    assert (
        pipeline.run(meeting_id, RecordingTiming(BASE, "manual_absolute", True)).stage is Stage.DONE
    )
    assert pipeline.meetings.get_meeting(meeting_id).status is MeetingStatus.STORED
    assert not recording.local_path.exists()
    slack.chat_postMessage.assert_not_called()


def test_job_does_not_overwrite_existing_remote_archive(tmp_path: Path) -> None:
    (tmp_path / "archive").mkdir()
    sftp = SimulatedSFTP(tmp_path)
    archive = SFTPArchive(lambda: nullcontext(sftp), PurePosixPath("/archive"))
    location = archive.publish("test", "revision", {"draft.md": b"original"})
    assert archive.publish("test", "revision", {"draft.md": b"original"}) == location
    with pytest.raises(OSError, match="SHA-256"):
        archive.publish("test", "revision", {"draft.md": b"replacement"})
    assert sftp.path(location + "/draft.md").read_bytes() == b"original"


def test_draft_poster_never_splits_long_messages() -> None:
    client = Mock()
    client.chat_postMessage.return_value = {"ok": True, "channel": DRAFT_CHANNEL, "ts": MESSAGE_TS}
    assert DraftPoster(client, DRAFT_CHANNEL).post("id", "/archive/id", "内容" * 4000) == MESSAGE_TS
    kwargs = client.chat_postMessage.call_args.kwargs
    assert len(kwargs["text"]) <= 4000
    assert "抜粋" in kwargs["text"]
    assert kwargs["unfurl_links"] is False and kwargs["mrkdwn"] is False
    client.chat_postMessage.assert_called_once()


def test_cli_requires_connect_flag_for_run(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Mock()
    monkeypatch.setattr(cli, "load_settings", settings)
    monkeypatch.setattr("sys.argv", ["pipeline", "run", "example"])
    with pytest.raises(SystemExit):
        cli.main()
    settings.assert_not_called()
