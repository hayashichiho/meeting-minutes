from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingError, MeetingEvent
from meeting_minutes.pipeline.deliveries import Deliveries
from meeting_minutes.pipeline.drafts import DraftPostError, DraftRejected
from meeting_minutes.pipeline.jobs import JobStore, Stage
from meeting_minutes.pipeline.watch import ConfirmedRecordings
from meeting_minutes.storage.archive import hashes
from meeting_minutes.transcription.boundaries import RecordingTiming
from meeting_minutes.web.drafts import DraftReview

NOW = datetime(2027, 1, 2, 4, tzinfo=UTC)


def test_edited_draft_has_its_own_archive_and_one_slack_post(tmp_path: Path) -> None:
    path = tmp_path / "meetings.sqlite3"
    meetings = MeetingStore(path)
    meeting_id = meetings.start("web", MeetingEvent("start", NOW, NOW))
    jobs = JobStore(path)
    generated = {"draft.md": "生成版".encode()}
    original_location = f"/archive/{meeting_id}/generated"
    job = jobs.create(meeting_id, {})
    jobs.advance(
        job, Stage.CLEANUP, draft="generated", archive=original_location, hashes=hashes(generated)
    )

    archives = {original_location: generated}

    def publish(meeting: str, revision: str, files: dict) -> str:
        location = f"/archive/{meeting}/{revision}"
        archives[location] = files
        return location

    def read(location: str, expected: str) -> str:
        assert hashes(archives[location])["draft.md"] == expected
        return archives[location]["draft.md"].decode()

    archive = Mock(
        directory=PurePosixPath("/archive"),
        publish=Mock(side_effect=publish),
        read_draft=Mock(side_effect=read),
    )
    poster = Mock(channel="C_DRAFT")
    poster.post.return_value = "123456.000001"
    review = DraftReview(path, archive, poster)

    before = review.read(meeting_id)
    assert before["text"] == "生成版"
    revised = review.update({**before, "action": "save", "text": "担当者による修正"})
    assert review.read(meeting_id) == revised
    assert archives[original_location] == generated
    with pytest.raises(MeetingError, match="別の更新"):
        review.update({**before, "action": "save", "text": "古い画面からの修正"})

    post = {**revised, "action": "post"}
    assert review.update(post)["messageTs"] == "123456.000001"
    assert DraftReview(path, archive, poster).update(post)["messageTs"] == "123456.000001"
    poster.post.assert_called_once_with(
        meeting_id,
        f"/archive/{meeting_id}/{revised['revision']}",
        "担当者による修正",
        reviewed=True,
    )


def test_ambiguous_delivery_is_not_resent(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    deliveries = Deliveries(path)
    post = Mock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        deliveries.send("recording:fingerprint", "C_DRAFT", post)
    with pytest.raises(DraftPostError, match="前回の投稿結果"):
        Deliveries(path).send("recording:fingerprint", "C_DRAFT", post)
    post.assert_called_once_with()


def test_rejected_monitor_notification_is_not_retried_automatically(tmp_path: Path) -> None:
    deliveries = Deliveries(tmp_path / "state.sqlite3")
    post = Mock(side_effect=DraftRejected("拒否"))
    with pytest.raises(DraftRejected):
        deliveries.send("recording:fingerprint", "C_DRAFT", post, retry_rejected=False)
    assert deliveries.send("recording:fingerprint", "C_DRAFT", post, retry_rejected=False) is None
    post.assert_called_once_with()


def test_confirmed_recording_is_claimed_only_once(tmp_path: Path) -> None:
    path = tmp_path / "meetings.sqlite3"
    meetings = MeetingStore(path)
    JobStore(path)
    meeting_id = meetings.start("web", MeetingEvent("start", NOW, NOW))
    ending = NOW + timedelta(minutes=5)
    meetings.end("web", MeetingEvent("end", ending, ending))
    timing = RecordingTiming(NOW, "manual_absolute", True)
    ConfirmedRecordings(path).queue(meeting_id, timing)
    assert ConfirmedRecordings(path).claim(meeting_id) == timing
    assert ConfirmedRecordings(path).claim(meeting_id) is None
