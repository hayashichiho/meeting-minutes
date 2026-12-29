"""SQLite persistence for meeting events and presentation changes."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .meetings import Meeting, MeetingError, MeetingEvent, MeetingStatus, Presentation, Presenter

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY NOT NULL,
    channel_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    ended_at_utc TEXT,
    recording_start_at_utc TEXT,
    offset_source TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_meeting
ON meetings(status) WHERE status = 'IN_PROGRESS';

CREATE TABLE IF NOT EXISTS meeting_events (
    slack_event_key TEXT PRIMARY KEY NOT NULL,
    meeting_id TEXT NOT NULL REFERENCES meetings(id),
    kind TEXT NOT NULL,
    event_at_utc TEXT NOT NULL,
    received_at_utc TEXT NOT NULL,
    presenter_id TEXT,
    presenter_name_snapshot TEXT
);

CREATE INDEX IF NOT EXISTS meeting_event_history
ON meeting_events(meeting_id, kind, event_at_utc);
"""


class MeetingStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def start(self, channel_id: str, event: MeetingEvent) -> str:
        return self._apply(channel_id, event, "START")

    def change_presenter(
        self,
        channel_id: str,
        event: MeetingEvent,
        presenter: Presenter,
        *,
        expected_meeting_id: str | None = None,
    ) -> str:
        if not presenter.id.strip() or not presenter.display_name.strip():
            raise MeetingError("発表者を指定してください．")
        return self._apply(channel_id, event, "PRESENTER", presenter, expected_meeting_id)

    def end(
        self, channel_id: str, event: MeetingEvent, *, expected_meeting_id: str | None = None
    ) -> str:
        return self._apply(channel_id, event, "END", expected_meeting_id=expected_meeting_id)

    def _apply(
        self,
        channel_id: str,
        event: MeetingEvent,
        kind: str,
        presenter: Presenter | None = None,
        expected_meeting_id: str | None = None,
    ) -> str:
        if not channel_id.strip():
            raise MeetingError("操作チャンネルを指定してください．")
        event_at = event.occurred_at.isoformat(timespec="microseconds")
        received_at = event.received_at.isoformat(timespec="microseconds")
        presenter_id = presenter.id if presenter else None
        presenter_name = presenter.display_name if presenter else None

        with self._transaction(write=True) as db:
            prior = db.execute(
                """SELECT e.*, m.channel_id FROM meeting_events AS e
                   JOIN meetings AS m ON m.id = e.meeting_id WHERE e.slack_event_key = ?""",
                (event.key,),
            ).fetchone()
            if prior is not None:
                original = (
                    prior["channel_id"],
                    prior["kind"],
                    prior["event_at_utc"],
                    prior["presenter_id"],
                )
                if original != (channel_id, kind, event_at, presenter_id) or (
                    expected_meeting_id is not None and prior["meeting_id"] != expected_meeting_id
                ):
                    raise MeetingError("同じイベントキーが異なる操作に使われています．")
                return prior["meeting_id"]

            active = db.execute(
                "SELECT * FROM meetings WHERE status = ?", (MeetingStatus.IN_PROGRESS,)
            ).fetchone()
            if kind == "START":
                if active is not None:
                    raise MeetingError("進行中の会議があります．")
                last_end = db.execute("SELECT MAX(ended_at_utc) FROM meetings").fetchone()[0]
                if last_end is not None and event_at < last_end:
                    raise MeetingError("会議開始時刻が直前の会議の終了より前です．")
                meeting_id = uuid4().hex
                db.execute(
                    """INSERT INTO meetings (id, channel_id, status, started_at_utc)
                       VALUES (?, ?, ?, ?)""",
                    (meeting_id, channel_id, MeetingStatus.IN_PROGRESS, event_at),
                )
            else:
                if active is None or active["channel_id"] != channel_id:
                    raise MeetingError("このチャンネルに進行中の会議がありません．")
                meeting_id = active["id"]
                if expected_meeting_id is not None and meeting_id != expected_meeting_id:
                    raise MeetingError("この操作パネルは別の会議を表示しています．")
                last_change = db.execute(
                    """SELECT event_at_utc, presenter_id FROM meeting_events
                       WHERE meeting_id = ? AND kind = 'PRESENTER'
                       ORDER BY event_at_utc DESC LIMIT 1""",
                    (meeting_id,),
                ).fetchone()
                if event_at < active["started_at_utc"] or (
                    last_change is not None and event_at <= last_change["event_at_utc"]
                ):
                    raise MeetingError("操作時刻が会議開始または直前の発表と整合しません．")
                if (
                    presenter is not None
                    and last_change is not None
                    and (presenter.id == last_change["presenter_id"])
                ):
                    raise MeetingError("選択した発表者は現在発表中です．")
                if kind == "END":
                    if event_at == active["started_at_utc"]:
                        raise MeetingError("会議終了は会議開始より後でなければなりません．")
                    db.execute(
                        "UPDATE meetings SET status = ?, ended_at_utc = ? WHERE id = ?",
                        (MeetingStatus.WAITING_RECORDING, event_at, meeting_id),
                    )

            db.execute(
                """INSERT INTO meeting_events (
                       slack_event_key, meeting_id, kind, event_at_utc, received_at_utc,
                       presenter_id, presenter_name_snapshot
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (event.key, meeting_id, kind, event_at, received_at, presenter_id, presenter_name),
            )
        return meeting_id

    def get_meeting(self, meeting_id: str) -> Meeting | None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    def get_active_meeting(self) -> Meeting | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM meetings WHERE status = ?", (MeetingStatus.IN_PROGRESS,)
            ).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    def get_latest_meeting(self, channel_id: str) -> Meeting | None:
        with self._transaction() as db:
            row = db.execute(
                """SELECT * FROM meetings WHERE channel_id = ?
                   ORDER BY started_at_utc DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    def _read_meeting(self, db: sqlite3.Connection, row: sqlite3.Row) -> Meeting:
        changes = db.execute(
            """SELECT presenter_id, presenter_name_snapshot, event_at_utc FROM meeting_events
               WHERE meeting_id = ? AND kind = 'PRESENTER' ORDER BY event_at_utc""",
            (row["id"],),
        ).fetchall()
        starts = [datetime.fromisoformat(change["event_at_utc"]) for change in changes]
        ended_at = datetime.fromisoformat(row["ended_at_utc"]) if row["ended_at_utc"] else None
        presentations = tuple(
            Presentation(change["presenter_id"], change["presenter_name_snapshot"], start, end)
            for change, start, end in zip(changes, starts, [*starts[1:], ended_at])
        )
        return Meeting(
            row["id"],
            row["channel_id"],
            MeetingStatus(row["status"]),
            datetime.fromisoformat(row["started_at_utc"]),
            ended_at,
            presentations,
        )
