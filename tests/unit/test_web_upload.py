from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingError, MeetingEvent
from meeting_minutes.pipeline.watch import ConfirmedRecordings
from meeting_minutes.storage.archive import LocalArchive, hashes
from meeting_minutes.storage.store import RecordingConflict
from meeting_minutes.transcription.boundaries import RecordingTiming
from meeting_minutes.web.uploads import RecordingUploads

START = datetime(2026, 12, 28, 4, tzinfo=UTC)


@pytest.fixture
def uploads(tmp_path: Path) -> tuple[RecordingUploads, dict[str, list[str]]]:
    meetings = MeetingStore(tmp_path / "meetings.sqlite3")
    meeting_id = meetings.start("web", MeetingEvent("start", START, START))
    end = START + timedelta(hours=1)
    meetings.end("web", MeetingEvent("end", end, end))
    meeting = meetings.get_meeting(meeting_id)
    assert meeting is not None
    query = {
        "id": [meeting_id],
        "revision": [str(meeting.revision)],
        "extension": [".mp4"],
    }
    return RecordingUploads(meetings, tmp_path, 1024), query


def test_finished_meeting_accepts_upload_before_timing_is_confirmed(uploads) -> None:
    service, query = uploads
    initially = service.meetings_index()
    assert len(initially) == 1
    assert initially[0]["id"] == query["id"][0]
    assert initially[0]["available"]
    sample = b"simulated MP4 data"
    meeting = service.receive(BytesIO(sample), len(sample), query)
    recording = service.recordings.get(meeting.id)
    assert recording is not None
    assert recording.local_path.read_bytes() == sample
    assert recording.source.path.startswith("web-upload/")
    uploaded = service.meetings_index()[0]
    assert uploaded["received"]
    assert not uploaded["available"]
    assert not uploaded["confirmed"]
    waiting = ConfirmedRecordings(service.meetings.path)
    assert waiting.uploaded_pending() == []
    waiting.queue(
        meeting.id, RecordingTiming(START - timedelta(minutes=1), "manual_absolute", True)
    )
    assert waiting.uploaded_pending() == [meeting.id]
    timing = waiting.claim(meeting.id)
    assert timing is not None
    assert timing.start_at_utc == START - timedelta(minutes=1)
    assert timing.confirmed_complete_and_continuous
    assert waiting.uploaded_pending() == []
    waiting.recover_unstarted_uploads()
    assert waiting.uploaded_pending() == [meeting.id]


def test_interrupted_upload_leaves_no_recording_or_queue_entry(uploads) -> None:
    service, query = uploads
    with pytest.raises(MeetingError, match="中断"):
        service.receive(BytesIO(b"partial"), 50, query)
    assert service.recordings.get(query["id"][0]) is None
    assert ConfirmedRecordings(service.meetings.path).uploaded_pending() == []
    assert list(service.directory.iterdir()) == []


def test_conflicting_upload_keeps_first_recording(uploads) -> None:
    service, query = uploads
    first = b"version 1"
    service.receive(BytesIO(first), len(first), query)
    service.receive(BytesIO(first), len(first), query)
    with pytest.raises(RecordingConflict, match="異なるファイル"):
        service.receive(BytesIO(b"version 2"), len(first), query)
    assert [path.read_bytes() for path in service.directory.iterdir()] == [first]


def test_local_archive_preserves_versions_without_gabor(tmp_path: Path) -> None:
    archive = LocalArchive(tmp_path)
    original = {"draft.md": b"original", "transcripts/001.txt": b"transcript"}
    location = archive.publish("meeting", "first", original)
    archive.verify(location, hashes(original))
    assert archive.read_draft(location, hashes(original)["draft.md"]) == "original"
    with pytest.raises(OSError, match="SHA-256"):
        archive.publish("meeting", "first", {"draft.md": b"replacement"})
    revision = archive.publish("meeting", "second", {"draft.md": b"edited"})
    assert revision != location
    assert archive.read_draft(location, hashes(original)["draft.md"]) == "original"
