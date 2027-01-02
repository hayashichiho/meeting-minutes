"""Persistent recording assignments and verified local copies."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from ..database import connect, transaction
from ..meeting_store import meeting_revision
from ..meetings import MeetingStatus
from .source import SourceFile

_SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_assignments (
    meeting_id TEXT PRIMARY KEY NOT NULL REFERENCES meetings(id),
    file_name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY,
    meeting_id TEXT NOT NULL UNIQUE REFERENCES meetings(id),
    remote_path TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    local_path TEXT NOT NULL,
    duration_sec REAL,
    status TEXT NOT NULL
);
"""


class RecordingConflict(ValueError):
    """A recording or assignment needs operator review."""


@dataclass(frozen=True)
class Recording:
    meeting_id: str
    source: SourceFile
    sha256: str
    local_path: Path


class RecordingStore:
    def __init__(self, database_path: Path) -> None:
        self.path = database_path
        with closing(connect(self.path)) as db:
            db.executescript(_SCHEMA)

    def waiting_meeting_ids(self) -> tuple[str, ...]:
        with transaction(self.path) as db:
            return tuple(
                row["id"]
                for row in db.execute(
                    """SELECT id FROM meetings WHERE status = ? AND NOT EXISTS (
                           SELECT 1 FROM recordings
                           WHERE recordings.meeting_id = meetings.id AND status = 'SPLIT_READY'
                       ) ORDER BY started_at_utc""",
                    (MeetingStatus.WAITING_RECORDING,),
                )
            )

    def assignments(self) -> dict[str, str]:
        with transaction(self.path) as db:
            return {
                row["meeting_id"]: row["file_name"]
                for row in db.execute("SELECT meeting_id, file_name FROM recording_assignments")
            }

    def assign(self, meeting_id: str, name: str) -> None:
        with transaction(self.path, write=True) as db:
            if db.execute("SELECT id FROM meetings WHERE id = ?", (meeting_id,)).fetchone() is None:
                raise RecordingConflict("指定した会議が見つかりません．")
            same_stem = PurePosixPath(name).stem
            if (
                same_stem != meeting_id
                and db.execute("SELECT id FROM meetings WHERE id = ?", (same_stem,)).fetchone()
                is not None
            ):
                raise RecordingConflict("ファイル名が別の会議IDと一致しています．")
            prior = db.execute(
                "SELECT remote_path FROM recordings WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()
            if prior is not None and PurePosixPath(prior["remote_path"]).name != name:
                raise RecordingConflict("会議には取得済みの録音があります．")
            try:
                db.execute(
                    """INSERT INTO recording_assignments (meeting_id, file_name) VALUES (?, ?)
                       ON CONFLICT(meeting_id) DO UPDATE SET file_name = excluded.file_name""",
                    (meeting_id, name),
                )
            except sqlite3.IntegrityError:
                raise RecordingConflict("ファイルは別の会議に対応付け済みです．") from None

    def get(self, meeting_id: str) -> Recording | None:
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM recordings WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()
            return self._recording(row) if row is not None else None

    def get_split_ready(self, meeting_id: str) -> Recording | None:
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM recordings WHERE meeting_id = ? AND status = 'SPLIT_READY'",
                (meeting_id,),
            ).fetchone()
            return self._recording(row) if row is not None else None

    def record(
        self,
        recording: Recording,
        assignment: str | None,
        *,
        on_store: Callable[[sqlite3.Connection], None] | None = None,
    ) -> Recording:
        with transaction(self.path, write=True) as db:
            meeting = db.execute(
                "SELECT status FROM meetings WHERE id = ?", (recording.meeting_id,)
            ).fetchone()
            if meeting is None or meeting["status"] != MeetingStatus.WAITING_RECORDING:
                raise RecordingConflict("会議は録音待ち状態ではありません．")
            current = db.execute(
                "SELECT file_name FROM recording_assignments WHERE meeting_id = ?",
                (recording.meeting_id,),
            ).fetchone()
            if (current["file_name"] if current is not None else None) != assignment:
                raise RecordingConflict("取得中に会議への対応付けが変更されました．")
            owner = db.execute(
                "SELECT meeting_id FROM recording_assignments WHERE file_name = ?",
                (recording.source.name,),
            ).fetchone()
            if owner is not None and owner["meeting_id"] != recording.meeting_id:
                raise RecordingConflict("ファイルは別の会議に対応付け済みです．")
            prior = db.execute(
                "SELECT * FROM recordings WHERE meeting_id = ?", (recording.meeting_id,)
            ).fetchone()
            if prior is not None:
                existing = self._recording(prior)
                if existing != recording:
                    raise RecordingConflict("取得済みの録音と異なるファイルです．")
                if on_store is not None:
                    on_store(db)
                return existing
            try:
                db.execute(
                    """INSERT INTO recordings
                       (meeting_id, remote_path, size_bytes, mtime_ns, sha256, local_path, status)
                       VALUES (?, ?, ?, ?, ?, ?, 'PENDING_MEDIA_VALIDATION')""",
                    (
                        recording.meeting_id,
                        recording.source.path,
                        recording.source.size_bytes,
                        recording.source.mtime_ns,
                        recording.sha256,
                        str(recording.local_path),
                    ),
                )
            except sqlite3.IntegrityError:
                raise RecordingConflict(
                    "パスまたは内容が取得済みの録音と重複しています．"
                ) from None
            if on_store is not None:
                on_store(db)
        return recording

    def mark_split_ready(
        self,
        recording: Recording,
        start_at_utc: datetime,
        offset_source: str,
        duration_sec: float,
        *,
        expected_revision: int | None = None,
        publish: Callable[[], None] | None = None,
    ) -> None:
        start = start_at_utc.isoformat(timespec="microseconds")
        with transaction(self.path, write=True) as db:
            meeting = db.execute(
                "SELECT * FROM meetings WHERE id = ?", (recording.meeting_id,)
            ).fetchone()
            row = db.execute(
                "SELECT * FROM recordings WHERE meeting_id = ?", (recording.meeting_id,)
            ).fetchone()
            if meeting is None or meeting["status"] not in (
                MeetingStatus.WAITING_RECORDING,
                MeetingStatus.PROCESSING,
            ):
                raise RecordingConflict("会議は録音待ち状態ではありません．")
            if (
                expected_revision is not None
                and meeting_revision(db, recording.meeting_id) != expected_revision
            ):
                raise RecordingConflict(
                    "分割中に会議の内容が変わりました．分割結果を確認してください．"
                )
            if row is None or self._recording(row) != recording:
                raise RecordingConflict("分割中に録音の対応付けが変わりました．")
            if row["status"] == "SPLIT_READY":
                if (
                    meeting["recording_start_at_utc"],
                    meeting["offset_source"],
                    row["duration_sec"],
                ) != (start, offset_source, duration_sec):
                    raise RecordingConflict(
                        "分割済みの録音に異なる時刻または長さが指定されました．"
                    )
                if publish is not None:
                    publish()
                return
            if row["status"] != "PENDING_MEDIA_VALIDATION":
                raise RecordingConflict("録音は音声検証待ち状態ではありません．")
            if publish is not None:
                publish()
            db.execute(
                "UPDATE meetings SET recording_start_at_utc = ?, offset_source = ? WHERE id = ?",
                (start, offset_source, recording.meeting_id),
            )
            db.execute(
                "UPDATE recordings SET duration_sec = ?, status = 'SPLIT_READY' WHERE id = ?",
                (duration_sec, row["id"]),
            )

    @staticmethod
    def _recording(row: sqlite3.Row) -> Recording:
        return Recording(
            row["meeting_id"],
            SourceFile(row["remote_path"], row["size_bytes"], row["mtime_ns"]),
            row["sha256"],
            Path(row["local_path"]),
        )
