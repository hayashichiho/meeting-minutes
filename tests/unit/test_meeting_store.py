import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import (
    MeetingError,
    MeetingEvent,
    MeetingStatus,
    Presentation,
    Presenter,
)

CHANNEL = "control"
JST = timezone(timedelta(hours=9))
START = datetime(2026, 12, 29, 13, tzinfo=JST)
ALICE = Presenter("a", "発表者A")
BOB = Presenter("b", "発表者B")


def at(minute: int) -> datetime:
    return START + timedelta(minutes=minute)


def event(key: str, minute: int, *, delay: int = 1) -> MeetingEvent:
    return MeetingEvent(key, at(minute), at(minute) + timedelta(seconds=delay))


def test_presentation_boundaries_and_recovery(tmp_path: Path) -> None:
    path = tmp_path / "meetings.sqlite3"
    store = MeetingStore(path)
    meeting_id = store.start(CHANNEL, event("start", 0))
    assert store.change_presenter(CHANNEL, event("first", 5), ALICE) == meeting_id

    reopened = MeetingStore(path)
    active = reopened.get_active_meeting()
    assert active is not None
    assert active.id == meeting_id
    assert active.status == MeetingStatus.IN_PROGRESS
    assert active.presentations == (Presentation("a", "発表者A", at(5), None),)

    reopened.change_presenter(CHANNEL, event("second", 65), BOB)
    assert reopened.end(CHANNEL, event("end", 150)) == meeting_id

    after_end = MeetingStore(path)
    assert after_end.get_active_meeting() is None
    meeting = after_end.get_meeting(meeting_id)
    assert meeting is not None
    assert meeting.status == MeetingStatus.WAITING_RECORDING
    assert meeting.started_at_utc == at(0)
    assert meeting.started_at_utc.tzinfo is UTC
    assert meeting.ended_at_utc == at(150)
    assert meeting.presentations == (
        Presentation("a", "発表者A", at(5), at(65)),
        Presentation("b", "発表者B", at(65), at(150)),
    )


def test_existing_event_table_gains_value_column_and_keeps_events(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TABLE meetings (
            id TEXT PRIMARY KEY NOT NULL, channel_id TEXT NOT NULL, status TEXT NOT NULL,
            started_at_utc TEXT NOT NULL, ended_at_utc TEXT, recording_start_at_utc TEXT,
            offset_source TEXT
        )""")
        db.execute(
            """INSERT INTO meetings (id, channel_id, status, started_at_utc, ended_at_utc)
               VALUES ('older-id', 'control', 'WAITING_RECORDING',
                       '2026-12-28T04:00:00+00:00', '2026-12-28T05:00:00+00:00')"""
        )
        db.execute("""CREATE TABLE meeting_events (
            slack_event_key TEXT PRIMARY KEY NOT NULL,
            meeting_id TEXT NOT NULL REFERENCES meetings(id),
            kind TEXT NOT NULL, event_at_utc TEXT NOT NULL, received_at_utc TEXT NOT NULL,
            presenter_id TEXT, presenter_name_snapshot TEXT
        )""")
        db.execute("""INSERT INTO meeting_events VALUES
            ('original-event', 'older-id', 'START', '2026-12-28T04:00:00+00:00',
             '2026-12-28T04:00:00+00:00', NULL, NULL)
        """)
        db.commit()

    store = MeetingStore(path)
    meeting_id = store.start(CHANNEL, event("start", 0))
    store.set_chair(CHANNEL, event("chair", 1), "司会担当", expected_meeting_id=meeting_id)
    assert MeetingStore(path).get_meeting(meeting_id).chair_name == "司会担当"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT event_at_utc, value_text FROM meeting_events WHERE slack_event_key = 'original-event'"
        ).fetchone() == ("2026-12-28T04:00:00+00:00", None)


def test_retries_preserve_original_events(tmp_path: Path) -> None:
    path = tmp_path / "meetings.sqlite3"
    store = MeetingStore(path)
    meeting_id = store.start(CHANNEL, event("start", 0))
    store.change_presenter(CHANNEL, event("first", 5), ALICE)
    store.end(CHANNEL, event("end", 10))
    next_id = store.start(CHANNEL, event("next", 15))

    reopened = MeetingStore(path)
    assert reopened.start(CHANNEL, event("start", 0, delay=12)) == meeting_id
    assert reopened.change_presenter(CHANNEL, event("first", 5), ALICE) == meeting_id
    assert reopened.end(CHANNEL, event("end", 10)) == meeting_id
    with pytest.raises(MeetingError, match="イベントキー"):
        reopened.change_presenter(CHANNEL, event("first", 5), BOB)
    assert reopened.get_meeting(meeting_id).presentations == (
        Presentation("a", "発表者A", at(5), at(10)),
    )
    assert reopened.get_active_meeting().id == next_id

    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT received_at_utc FROM meeting_events WHERE slack_event_key = 'start'"
        ).fetchall()
    assert rows == [(event("start", 0).received_at.isoformat(timespec="microseconds"),)]


def test_invalid_operations_do_not_change_state(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    with pytest.raises(MeetingError):
        store.end(CHANNEL, event("unused", 0))
    meeting_id = store.start(CHANNEL, event("start", 0))
    with pytest.raises(MeetingError):
        store.start("other", event("second-start", 1))
    with pytest.raises(MeetingError):
        store.change_presenter("other", event("wrong-channel", 1), ALICE)
    with pytest.raises(MeetingError):
        store.change_presenter(CHANNEL, event("unselected", 1), Presenter("", ""))
    with pytest.raises(MeetingError):
        store.change_presenter(CHANNEL, event("too-early", -1), ALICE)

    store.change_presenter(CHANNEL, event("first", 0), ALICE)
    store.change_presenter(CHANNEL, event("second", 5), BOB)
    with pytest.raises(MeetingError):
        store.change_presenter(CHANNEL, event("out-of-order", 4), ALICE)
    with pytest.raises(MeetingError):
        store.end(CHANNEL, event("same-time", 5))
    assert store.get_active_meeting().presentations[-1] == Presentation("b", "発表者B", at(5), None)
    store.end(CHANNEL, event("end", 10))
    with pytest.raises(MeetingError):
        store.change_presenter(CHANNEL, event("late", 11), ALICE)
    with pytest.raises(MeetingError):
        store.start(CHANNEL, event("late-start", 9))
    assert store.get_meeting(meeting_id).ended_at_utc == at(10)


def test_ending_without_presentations_preserves_empty_history(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    meeting_id = store.start(CHANNEL, event("start", 0))
    with pytest.raises(MeetingError):
        store.end(CHANNEL, event("zero-length", 0))
    store.end(CHANNEL, event("end", 1))
    assert store.get_meeting(meeting_id).presentations == ()


def test_event_requires_aware_timestamps() -> None:
    with pytest.raises(MeetingError, match="タイムゾーン"):
        MeetingEvent("naive", START, START.replace(tzinfo=None))


def test_expected_meeting_protects_against_old_panels(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    first = store.start(CHANNEL, event("first", 0))
    end = event("end", 5)
    store.end(CHANNEL, end, expected_meeting_id=first)
    second = store.start(CHANNEL, event("second", 10))

    assert store.end(CHANNEL, end, expected_meeting_id=first) == first
    with pytest.raises(MeetingError, match="別の会議"):
        store.end(CHANNEL, event("old-end", 15), expected_meeting_id=first)
    with pytest.raises(MeetingError, match="別の会議"):
        store.change_presenter(CHANNEL, event("old-change", 15), ALICE, expected_meeting_id=first)
    assert store.get_latest_meeting(CHANNEL).id == second
    assert store.get_latest_meeting(CHANNEL).presentations == ()


def test_concurrent_starts_create_one_active_meeting(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    ready = Barrier(2)

    def start(key: str) -> str | None:
        ready.wait(timeout=5)
        try:
            return store.start(CHANNEL, event(key, 0))
        except MeetingError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(start, ("first", "second")))
    assert [meeting_id for meeting_id in results if meeting_id] == [store.get_active_meeting().id]
