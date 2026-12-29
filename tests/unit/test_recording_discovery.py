import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingEvent, MeetingStatus
from meeting_minutes.settings import StorageSettings
from meeting_minutes.storage.discovery import DiscoveryStatus, RecordingDiscovery
from meeting_minutes.storage.source import LocalRecordingSource
from meeting_minutes.storage.store import RecordingConflict, RecordingStore

BASE = datetime(2026, 12, 29, tzinfo=UTC)
SETTINGS = StorageSettings(1, 2, (".m4a", ".mp4"))


def event(key: str, minute: int) -> MeetingEvent:
    timestamp = BASE + timedelta(minutes=minute)
    return MeetingEvent(key, timestamp, timestamp)


@pytest.fixture
def repository(tmp_path: Path) -> tuple[MeetingStore, RecordingStore]:
    meetings = MeetingStore(tmp_path / "test.sqlite3")
    return meetings, RecordingStore(meetings.path)


def end_meeting(meetings: MeetingStore, minute: int = 0) -> str:
    meeting_id = meetings.start("C", event(f"start{minute}", minute))
    meetings.end("C", event(f"end{minute}", minute + 1))
    return meeting_id


@pytest.fixture
def incoming(tmp_path: Path) -> Path:
    directory = tmp_path / "incoming"
    directory.mkdir()
    return directory


def test_stages_only_stable_recording_for_ended_meeting(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    meeting_id = meetings.start("C", event("start", 0))
    source = LocalRecordingSource(incoming)
    monitor = RecordingDiscovery(store, tmp_path / "work", SETTINGS)
    candidate = incoming / f"{meeting_id}.M4A.part"
    candidate.write_bytes(b"before rename")
    assert monitor.scan(source) == []

    candidate = candidate.rename(candidate.with_suffix(""))
    assert monitor.scan(source) == []
    candidate.write_bytes(b"copy has grown")
    meetings.end("C", event("end", 1))

    assert monitor.scan(source)[0].status is DiscoveryStatus.WAITING_STABLE
    result = monitor.scan(source)[0]
    assert result.status is DiscoveryStatus.PENDING_MEDIA_VALIDATION
    staged = result.recording
    assert staged is not None
    assert staged.local_path.read_bytes() == candidate.read_bytes() == b"copy has grown"
    assert staged.sha256 == sha256(b"copy has grown").hexdigest()
    assert meetings.get_meeting(meeting_id).status == MeetingStatus.WAITING_RECORDING
    assert monitor.scan(source)[0] == result
    assert (
        RecordingDiscovery(RecordingStore(store.path), tmp_path / "work", SETTINGS).scan(source)[0]
        == result
    )
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT status, duration_sec FROM recordings").fetchall() == [
            ("PENDING_MEDIA_VALIDATION", None)
        ]


def test_explicit_assignment_resolves_multiple_candidates(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    meeting_id = end_meeting(meetings)
    first = incoming / f"{meeting_id}.m4a"
    second = incoming / f"{meeting_id}.mp4"
    first.write_bytes(b"one candidate")
    second.write_bytes(b"second candidate")
    source = LocalRecordingSource(incoming)
    monitor = RecordingDiscovery(store, tmp_path / "work", SETTINGS)

    assert monitor.scan(source)[0].status is DiscoveryStatus.NEEDS_REVIEW
    assert store.get(meeting_id) is None
    with pytest.raises(RecordingConflict, match="ファイル名"):
        monitor.assign(meeting_id, "../other.m4a")
    monitor.assign(meeting_id, second.name)
    with pytest.raises(RecordingConflict, match="別の会議"):
        monitor.assign(end_meeting(meetings, 10), second.name)
    result = monitor.scan(source)[0]
    assert result.recording.local_path.read_bytes() == b"second candidate"


def test_similar_file_name_requires_explicit_assignment(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    meeting_id = end_meeting(meetings)
    source = LocalRecordingSource(incoming)
    monitor = RecordingDiscovery(store, tmp_path / "work", SETTINGS)
    candidate = incoming / f"zoom_{meeting_id}.m4a"
    candidate.write_bytes(b"audio fixture")
    assert monitor.scan(source)[0].status is DiscoveryStatus.WAITING_FILE
    monitor.assign(meeting_id, candidate.name)
    assert monitor.scan(source)[0].status is DiscoveryStatus.PENDING_MEDIA_VALIDATION


def test_replacement_and_duplicate_content_require_review(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    first_meeting = end_meeting(meetings, 0)
    second_meeting = end_meeting(meetings, 10)
    first = incoming / f"{first_meeting}.m4a"
    second = incoming / f"{second_meeting}.m4a"
    first.write_bytes(b"same bytes for both")
    second.write_bytes(first.read_bytes())
    monitor = RecordingDiscovery(store, tmp_path / "work", SETTINGS)
    source = LocalRecordingSource(incoming)
    monitor.scan(source)

    original, duplicate = monitor.scan(source)
    assert original.status is DiscoveryStatus.PENDING_MEDIA_VALIDATION
    assert duplicate.status is DiscoveryStatus.NEEDS_REVIEW
    assert store.get(second_meeting) is None

    first.write_bytes(b"different recording")
    assert monitor.scan(source)[0].status is DiscoveryStatus.NEEDS_REVIEW
    assert store.get(first_meeting) == original.recording
    assert original.recording.local_path.read_bytes() == b"same bytes for both"
    assert len(list(monitor.directory.iterdir())) == 1


def test_changing_source_is_retried_after_new_stable_observations(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    meeting_id = end_meeting(meetings)
    candidate = incoming / f"{meeting_id}.m4a"
    candidate.write_bytes(b"first version")

    class ChangingSource(LocalRecordingSource):
        @contextmanager
        def open_file(self, name: str):
            with super().open_file(name) as file:
                yield file
            candidate.write_bytes(b"changed during transfer")

    monitor = RecordingDiscovery(store, tmp_path / "work", SETTINGS)
    changing = ChangingSource(incoming)
    monitor.scan(changing)
    assert monitor.scan(changing)[0].status is DiscoveryStatus.WAITING_STABLE
    assert store.get(meeting_id) is None
    assert list(monitor.directory.iterdir()) == []

    source = LocalRecordingSource(incoming)
    assert monitor.scan(source)[0].status is DiscoveryStatus.WAITING_STABLE
    assert monitor.scan(source)[0].status is DiscoveryStatus.PENDING_MEDIA_VALIDATION


def test_restart_requires_fresh_observations_for_unstaged_recording(
    repository: tuple[MeetingStore, RecordingStore], incoming: Path, tmp_path: Path
) -> None:
    meetings, store = repository
    meeting_id = end_meeting(meetings)
    (incoming / f"{meeting_id}.mp4").write_bytes(b"appearance")
    source = LocalRecordingSource(incoming)
    for _ in range(2):
        restarted = RecordingDiscovery(store, tmp_path / "work", SETTINGS)
        assert restarted.scan(source)[0].status is DiscoveryStatus.WAITING_STABLE
    assert restarted.scan(source)[0].status is DiscoveryStatus.PENDING_MEDIA_VALIDATION
