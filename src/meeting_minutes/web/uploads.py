"""Stage a complete browser upload using the existing recording and job stores."""

import os
import stat
from datetime import datetime
from hashlib import file_digest, sha256
from pathlib import Path
from sqlite3 import Connection
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from ..database import transaction
from ..meeting_store import MeetingStore, meeting_revision
from ..meetings import Meeting, MeetingError, MeetingStatus
from ..pipeline.jobs import JobStore
from ..pipeline.watch import ConfirmedRecordings
from ..storage.source import SourceFile
from ..storage.store import Recording, RecordingStore
from .meetings import JST

_CHUNK_SIZE = 1024 * 1024


class RecordingUploads:
    def __init__(self, meetings: MeetingStore, work_dir: Path, max_bytes: int) -> None:
        self.meetings = meetings
        self.recordings = RecordingStore(meetings.path)
        JobStore(meetings.path)
        ConfirmedRecordings(meetings.path)
        self.directory = work_dir.resolve() / "recordings"
        self.max_bytes = max_bytes

    def meetings_index(self) -> list[dict]:
        with transaction(self.meetings.path) as db:
            rows = db.execute(
                """SELECT m.id, m.started_at_utc, m.status, m.recording_start_at_utc,
                          r.id AS recording_id, c.meeting_id AS confirmed_id,
                          (SELECT COALESCE(MAX(rowid), 0) FROM meeting_events
                           WHERE meeting_id = m.id) AS revision
                   FROM meetings AS m
                   LEFT JOIN recordings AS r ON r.meeting_id = m.id
                   LEFT JOIN confirmed_recordings AS c ON c.meeting_id = m.id
                   WHERE m.ended_at_utc IS NOT NULL ORDER BY m.started_at_utc DESC"""
            ).fetchall()
        return [
            {
                "id": row["id"],
                "startsAt": datetime.fromisoformat(row["started_at_utc"])
                .astimezone(JST)
                .isoformat(timespec="minutes"),
                "revision": row["revision"],
                "status": row["status"],
                "received": row["recording_id"] is not None,
                "confirmed": row["confirmed_id"] is not None,
                "available": row["recording_id"] is None
                and row["recording_start_at_utc"] is None
                and row["status"] == MeetingStatus.WAITING_RECORDING,
            }
            for row in rows
        ]

    def receive(self, stream: BinaryIO, length: int, query: dict[str, list[str]]) -> Meeting:
        meeting_id = query.get("id", [""])[0]
        extension = query.get("extension", [""])[0].lower()
        if extension not in {".m4a", ".mp4"}:
            raise MeetingError(".m4a または .mp4 の録音を選択してください．")
        meeting = self.meetings.get_meeting(meeting_id)
        if (
            meeting is None
            or meeting.status != MeetingStatus.WAITING_RECORDING
            or meeting.ended_at_utc is None
            or not meeting.can_edit_timeline
        ):
            raise MeetingError("終了済みの会議を指定してください．")
        if query.get("revision", [""])[0] != str(meeting.revision):
            raise MeetingError("会議情報が更新されました．ページを再読み込みしてください．")
        if not 0 < length <= self.max_bytes:
            raise MeetingError("録音のファイルサイズを確認してください．")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.resolve() != self.directory:
            raise OSError("アップロード先の作業フォルダを確認してください．")

        with NamedTemporaryFile(dir=self.directory, prefix=".upload-") as temp:
            digest = self._copy(stream, temp, length)
            temp.flush()
            os.fsync(temp.fileno())
            destination = self.directory / f"{digest}{extension}"
            source = SourceFile(f"web-upload/{meeting.id}{extension}", length, 0)
            recording = Recording(meeting.id, source, digest, destination)
            assignment = self.recordings.assignments().get(meeting.id)

            def publish(db: Connection) -> None:
                if meeting_revision(db, meeting.id) != meeting.revision:
                    raise MeetingError("アップロード中に会議情報が更新されました．")
                try:
                    os.link(temp.name, destination)
                except FileExistsError:
                    if not stat.S_ISREG(destination.lstat().st_mode):
                        raise OSError("録音の保存先を確認できません．") from None
                    with destination.open("rb") as existing:
                        if file_digest(existing, "sha256").hexdigest() != digest:
                            raise OSError("既存の録音データが一致しません．") from None

            self.recordings.record(recording, assignment, on_store=publish)
        return meeting

    @staticmethod
    def _copy(stream: BinaryIO, target: BinaryIO, length: int) -> str:
        digest = sha256()
        remaining = length
        while remaining:
            chunk = stream.read(min(remaining, _CHUNK_SIZE))
            if not chunk:
                raise MeetingError("録音のアップロードが途中で中断されました．")
            target.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        return digest.hexdigest()
