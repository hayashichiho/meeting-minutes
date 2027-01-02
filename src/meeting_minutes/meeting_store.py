"""SQLite persistence for meeting events and presentation changes."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from .database import connect, transaction
from .meetings import (
    Meeting,
    MeetingError,
    MeetingEvent,
    MeetingStatus,
    Presentation,
    Presenter,
    normalize_name,
)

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
    presenter_name_snapshot TEXT,
    value_text TEXT
);

CREATE INDEX IF NOT EXISTS meeting_event_history
ON meeting_events(meeting_id, kind, event_at_utc);
"""


class MeetingStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(connect(self.path)) as db:
            db.executescript(_SCHEMA)
        with transaction(self.path, write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(meeting_events)")}
            if "value_text" not in columns:
                db.execute("ALTER TABLE meeting_events ADD COLUMN value_text TEXT")

    def start(self, channel_id: str, event: MeetingEvent) -> str:
        return self._apply(channel_id, event, "START")

    def set_manual_start(
        self,
        channel_id: str,
        event: MeetingEvent,
        started_at: datetime,
        *,
        expected_meeting_id: str | None,
        expected_revision: int | None = None,
    ) -> str:
        if started_at.utcoffset() is None:
            raise MeetingError("会議開始時刻にはタイムゾーンが必要です．")
        start = started_at.astimezone(UTC)
        if start > event.occurred_at:
            raise MeetingError("未来の時刻は会議開始時刻にできません．")
        return self._apply(
            channel_id,
            event,
            "MANUAL_START",
            expected_meeting_id=expected_meeting_id,
            value_text=start.isoformat(timespec="microseconds"),
            expected_revision=expected_revision,
        )

    def set_chair(
        self,
        channel_id: str,
        event: MeetingEvent,
        name: str,
        *,
        expected_meeting_id: str,
        expected_revision: int | None = None,
    ) -> str:
        return self._apply(
            channel_id,
            event,
            "CHAIR",
            expected_meeting_id=expected_meeting_id,
            value_text=normalize_name(name),
            expected_revision=expected_revision,
        )

    def correct_end(
        self,
        channel_id: str,
        event: MeetingEvent,
        ended_at: datetime,
        *,
        expected_meeting_id: str,
        expected_revision: int | None = None,
    ) -> str:
        timestamp = self._manual_timestamp(ended_at, event)
        return self._apply(
            channel_id,
            event,
            "END_EDIT",
            expected_meeting_id=expected_meeting_id,
            value_text=timestamp,
            expected_revision=expected_revision,
        )

    def edit_presentation(
        self,
        channel_id: str,
        event: MeetingEvent,
        *,
        expected_meeting_id: str,
        entry_id: str | None = None,
        name: str | None = None,
        started_at: datetime | None = None,
        remove: bool = False,
        expected_revision: int | None = None,
    ) -> str:
        if remove:
            if not entry_id:
                raise MeetingError("削除する発表を指定してください．")
            edit = {"entry_id": entry_id, "remove": True}
        else:
            if name is None or started_at is None:
                raise MeetingError("発表者名と開始時刻を入力してください．")
            edit = {
                "entry_id": entry_id,
                "name": normalize_name(name),
                "start": self._manual_timestamp(started_at, event),
            }
        return self._apply(
            channel_id,
            event,
            "PRESENTATION_EDIT",
            expected_meeting_id=expected_meeting_id,
            value_text=json.dumps(edit, ensure_ascii=False, sort_keys=True),
            expected_revision=expected_revision,
        )

    @staticmethod
    def _manual_timestamp(value: datetime, event: MeetingEvent) -> str:
        if value.utcoffset() is None:
            raise MeetingError("時刻にはタイムゾーンが必要です．")
        value = value.astimezone(UTC)
        if value > event.occurred_at:
            raise MeetingError("未来の時刻は指定できません．")
        return value.isoformat(timespec="microseconds")

    def change_presenter(
        self,
        channel_id: str,
        event: MeetingEvent,
        presenter: Presenter,
        *,
        expected_meeting_id: str | None = None,
        expected_revision: int | None = None,
    ) -> str:
        if not presenter.id.strip() or not presenter.display_name.strip():
            raise MeetingError("発表者を指定してください．")
        return self._apply(
            channel_id,
            event,
            "PRESENTER",
            presenter,
            expected_meeting_id,
            expected_revision=expected_revision,
        )

    def end(
        self,
        channel_id: str,
        event: MeetingEvent,
        *,
        expected_meeting_id: str | None = None,
        expected_revision: int | None = None,
    ) -> str:
        return self._apply(
            channel_id,
            event,
            "END",
            expected_meeting_id=expected_meeting_id,
            expected_revision=expected_revision,
        )

    def _apply(
        self,
        channel_id: str,
        event: MeetingEvent,
        kind: str,
        presenter: Presenter | None = None,
        expected_meeting_id: str | None = None,
        value_text: str | None = None,
        expected_revision: int | None = None,
    ) -> str:
        if not channel_id.strip():
            raise MeetingError("操作チャンネルを指定してください．")
        event_at = event.occurred_at.isoformat(timespec="microseconds")
        received_at = event.received_at.isoformat(timespec="microseconds")
        presenter_id = presenter.id if presenter else None
        presenter_name = presenter.display_name if presenter else None

        with transaction(self.path, write=True, timeout=1) as db:
            prior = db.execute(
                """SELECT e.*, m.channel_id FROM meeting_events AS e
                   JOIN meetings AS m ON m.id = e.meeting_id WHERE e.slack_event_key = ?""",
                (event.key,),
            ).fetchone()
            if prior is not None:
                original = (
                    prior["channel_id"],
                    prior["kind"],
                    prior["presenter_id"],
                    prior["value_text"],
                )
                if (
                    original != (channel_id, kind, presenter_id, value_text)
                    or (not event.occurred_at_is_receipt and prior["event_at_utc"] != event_at)
                    or (
                        expected_meeting_id is not None
                        and prior["meeting_id"] != expected_meeting_id
                    )
                ):
                    raise MeetingError("同じイベントキーが異なる操作に使われています．")
                return prior["meeting_id"]

            active = db.execute(
                "SELECT * FROM meetings WHERE status = ?", (MeetingStatus.IN_PROGRESS,)
            ).fetchone()
            if kind == "START" or (kind == "MANUAL_START" and expected_meeting_id is None):
                if active is not None:
                    raise MeetingError("進行中の会議があります．")
                start_at = value_text or event_at
                self._validate_start(db, start_at)
                meeting_id = uuid4().hex
                db.execute(
                    """INSERT INTO meetings (id, channel_id, status, started_at_utc)
                       VALUES (?, ?, ?, ?)""",
                    (meeting_id, channel_id, MeetingStatus.IN_PROGRESS, start_at),
                )
            elif kind in {"MANUAL_START", "CHAIR", "END_EDIT", "PRESENTATION_EDIT"}:
                target = db.execute(
                    "SELECT * FROM meetings WHERE id = ? AND channel_id = ?",
                    (expected_meeting_id, channel_id),
                ).fetchone()
                if target is None or target["status"] not in (
                    MeetingStatus.IN_PROGRESS,
                    MeetingStatus.WAITING_RECORDING,
                ):
                    raise MeetingError("編集できる会議をパネルから開き直してください．")
                meeting_id = target["id"]
                if (
                    expected_revision is not None
                    and meeting_revision(db, meeting_id) != expected_revision
                ):
                    raise MeetingError("会議の内容が更新されました．操作画面を開き直してください．")
                if target["recording_start_at_utc"] is not None:
                    raise MeetingError("録音分割後の会議情報は編集できません．")
                if kind == "MANUAL_START":
                    self._correct_start(db, target, value_text, event_at)
                elif kind == "END_EDIT":
                    self._correct_end(db, target, value_text)
                elif kind == "PRESENTATION_EDIT":
                    self._validate_presentation_edit(db, target, json.loads(value_text or "{}"))
                elif event_at < target["started_at_utc"]:
                    raise MeetingError("司会者の登録時刻が会議開始より前です．")
            else:
                if active is None or active["channel_id"] != channel_id:
                    raise MeetingError("このチャンネルに進行中の会議がありません．")
                meeting_id = active["id"]
                if expected_meeting_id is not None and meeting_id != expected_meeting_id:
                    raise MeetingError("この操作パネルは別の会議を表示しています．")
                if (
                    expected_revision is not None
                    and meeting_revision(db, meeting_id) != expected_revision
                ):
                    raise MeetingError("会議の内容が更新されました．最新の情報を確認してください．")
                self._validate_boundary(db, active, kind, event_at, presenter)

            db.execute(
                """INSERT INTO meeting_events (
                       slack_event_key, meeting_id, kind, event_at_utc, received_at_utc,
                       presenter_id, presenter_name_snapshot, value_text
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event.key,
                    meeting_id,
                    kind,
                    event_at,
                    received_at,
                    presenter_id,
                    presenter_name,
                    value_text,
                ),
            )
        return meeting_id

    @staticmethod
    def _validate_start(db: sqlite3.Connection, start_at: str) -> None:
        last_end = db.execute("SELECT MAX(ended_at_utc) FROM meetings").fetchone()[0]
        if last_end is not None and start_at < last_end:
            raise MeetingError("会議開始時刻が直前の会議の終了より前です．")

    def _correct_start(
        self, db: sqlite3.Connection, meeting: sqlite3.Row, start_at: str | None, event_at: str
    ) -> None:
        if start_at is None:
            raise MeetingError("会議開始時刻を指定してください．")
        meeting_id = meeting["id"]
        end = meeting["ended_at_utc"]
        if end is not None and start_at >= end:
            raise MeetingError("開始時刻は会議終了より前にしてください．")
        presentations = self._presentation_rows(db, meeting_id)
        latest_edit = db.execute(
            "SELECT MAX(event_at_utc) FROM meeting_events WHERE meeting_id = ? AND kind = 'MANUAL_START'",
            (meeting_id,),
        ).fetchone()[0]
        if latest_edit is not None and event_at < latest_edit:
            raise MeetingError("すでに新しい開始時刻の設定が記録されています．")
        if presentations and start_at > presentations[0][3]:
            raise MeetingError("開始時刻は最初の発表開始以前にしてください．")
        self._validate_window(db, meeting_id, start_at, end)
        db.execute("UPDATE meetings SET started_at_utc = ? WHERE id = ?", (start_at, meeting_id))

    def _correct_end(
        self, db: sqlite3.Connection, meeting: sqlite3.Row, end_at: str | None
    ) -> None:
        if end_at is None:
            raise MeetingError("会議終了時刻を指定してください．")
        start_at = meeting["started_at_utc"]
        presentations = self._presentation_rows(db, meeting["id"])
        if end_at <= start_at or (presentations and end_at <= presentations[-1][3]):
            raise MeetingError("終了時刻は会議開始と最後の発表開始より後にしてください．")
        self._validate_window(db, meeting["id"], start_at, end_at)
        db.execute(
            "UPDATE meetings SET status = ?, ended_at_utc = ? WHERE id = ?",
            (MeetingStatus.WAITING_RECORDING, end_at, meeting["id"]),
        )

    @staticmethod
    def _validate_window(
        db: sqlite3.Connection, meeting_id: str, start_at: str, end: str | None
    ) -> None:
        conflict = db.execute(
            """SELECT 1 FROM meetings WHERE id != ?
               AND (ended_at_utc IS NULL OR ended_at_utc > ?)
               AND (? IS NULL OR started_at_utc < ?) LIMIT 1""",
            (meeting_id, start_at, end, end),
        ).fetchone()
        if conflict is not None:
            raise MeetingError("指定した開始時刻は別の会議と重なります．")

    def _validate_presentation_edit(
        self, db: sqlite3.Connection, meeting: sqlite3.Row, edit: dict
    ) -> None:
        rows = self._presentation_rows(db, meeting["id"])
        entry = edit["entry_id"]
        if entry is not None and not any(row[0] == entry for row in rows):
            raise MeetingError("対象の発表が見つかりません．操作画面を開き直してください．")
        if edit.get("remove"):
            return
        start = edit["start"]
        end = meeting["ended_at_utc"]
        if start < meeting["started_at_utc"] or (end is not None and start >= end):
            raise MeetingError("発表開始時刻は会議の範囲内にしてください．")
        if any(row[0] != entry and row[3] == start for row in rows):
            raise MeetingError("同じ開始時刻の発表がすでにあります．")

    def _validate_boundary(
        self,
        db: sqlite3.Connection,
        active: sqlite3.Row,
        kind: str,
        event_at: str,
        presenter: Presenter | None,
    ) -> None:
        rows = self._presentation_rows(db, active["id"])
        last = rows[-1] if rows else None
        if event_at < active["started_at_utc"] or (last is not None and event_at <= last[3]):
            raise MeetingError("操作時刻が会議開始または直前の発表と整合しません．")
        if (
            presenter is not None
            and last is not None
            and (presenter.id == last[1] or presenter.display_name == last[2])
        ):
            raise MeetingError("入力した発表者は現在発表中です．")
        if kind == "END":
            if event_at == active["started_at_utc"]:
                raise MeetingError("会議終了は会議開始より後でなければなりません．")
            db.execute(
                "UPDATE meetings SET status = ?, ended_at_utc = ? WHERE id = ?",
                (MeetingStatus.WAITING_RECORDING, event_at, active["id"]),
            )

    def get_meeting(self, meeting_id: str) -> Meeting | None:
        with transaction(self.path) as db:
            row = db.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    def get_active_meeting(self) -> Meeting | None:
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM meetings WHERE status = ?", (MeetingStatus.IN_PROGRESS,)
            ).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    def get_latest_meeting(
        self, channel_id: str | None = None, *, timeout: float = 5
    ) -> Meeting | None:
        with transaction(self.path, timeout=timeout) as db:
            row = db.execute(
                """SELECT * FROM meetings WHERE ? IS NULL OR channel_id = ?
                   ORDER BY started_at_utc DESC LIMIT 1""",
                (channel_id, channel_id),
            ).fetchone()
            return self._read_meeting(db, row) if row is not None else None

    @staticmethod
    def _presentation_rows(
        db: sqlite3.Connection, meeting_id: str
    ) -> list[tuple[str, str, str, str]]:
        changes = db.execute(
            """SELECT * FROM meeting_events WHERE meeting_id = ?
               AND kind IN ('PRESENTER', 'PRESENTATION_EDIT') ORDER BY rowid""",
            (meeting_id,),
        )
        entries = {}
        for change in changes:
            identifier = uuid5(NAMESPACE_URL, change["slack_event_key"]).hex
            if change["kind"] == "PRESENTER":
                entries[identifier] = (
                    identifier,
                    change["presenter_id"],
                    change["presenter_name_snapshot"],
                    change["event_at_utc"],
                )
                continue
            edit = json.loads(change["value_text"])
            identifier = edit["entry_id"] or identifier
            if edit.get("remove"):
                entries.pop(identifier, None)
                continue
            prior = entries.get(identifier)
            name = edit["name"]
            presenter_id = prior[1] if prior and prior[2] == name else typed_presenter(name).id
            entries[identifier] = (identifier, presenter_id, name, edit["start"])
        return sorted(entries.values(), key=lambda item: item[3])

    def _read_meeting(self, db: sqlite3.Connection, row: sqlite3.Row) -> Meeting:
        changes = self._presentation_rows(db, row["id"])
        starts = [datetime.fromisoformat(change[3]) for change in changes]
        ended_at = datetime.fromisoformat(row["ended_at_utc"]) if row["ended_at_utc"] else None
        recording_start = row["recording_start_at_utc"]
        chair = db.execute(
            """SELECT value_text FROM meeting_events WHERE meeting_id = ? AND kind = 'CHAIR'
               ORDER BY event_at_utc DESC, rowid DESC LIMIT 1""",
            (row["id"],),
        ).fetchone()
        presentations = tuple(
            Presentation(change[1], change[2], start, end, change[0])
            for change, start, end in zip(changes, starts, [*starts[1:], ended_at])
        )
        return Meeting(
            row["id"],
            row["channel_id"],
            MeetingStatus(row["status"]),
            datetime.fromisoformat(row["started_at_utc"]),
            ended_at,
            presentations,
            datetime.fromisoformat(recording_start) if recording_start else None,
            row["offset_source"],
            chair["value_text"] if chair is not None else None,
            meeting_revision(db, row["id"]),
        )


def meeting_revision(db: sqlite3.Connection, meeting_id: str) -> int:
    return db.execute(
        "SELECT COALESCE(MAX(rowid), 0) FROM meeting_events WHERE meeting_id = ?", (meeting_id,)
    ).fetchone()[0]


def typed_presenter(name: str) -> Presenter:
    name = normalize_name(name)
    return Presenter(uuid5(NAMESPACE_URL, f"meeting-minutes:presenter:{name}").hex, name)
