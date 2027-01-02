"""Dispatch confirmed jobs when the existing recording monitor stages a file."""

from contextlib import ExitStack
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED, Connection, OperationalError
from time import sleep

from slack_sdk.errors import SlackClientError

from ..database import transaction
from ..storage.discovery import RecordingDiscovery
from ..storage.source import RecordingSource
from ..transcription.boundaries import RecordingTiming
from .deliveries import Deliveries
from .drafts import DraftPoster, DraftPostError
from .jobs import PipelineError
from .service import Pipeline


class ConfirmedRecordings:
    def __init__(self, path: Path) -> None:
        self.path = path
        with transaction(path, write=True) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS confirmed_recordings (
                    meeting_id TEXT PRIMARY KEY REFERENCES meetings(id),
                    start_at TEXT NOT NULL, source TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
                )"""
            )

    def queue(self, meeting_id: str, timing: RecordingTiming) -> None:
        with transaction(self.path, write=True) as db:
            self.store_timing(db, meeting_id, timing, replace_claimed=True)

    @staticmethod
    def store_timing(
        db: Connection,
        meeting_id: str,
        timing: RecordingTiming,
        *,
        replace_claimed: bool = False,
    ) -> None:
        if not timing.confirmed_complete_and_continuous:
            raise PipelineError("録音の完了・連続性を確認してください．")
        if db.execute("SELECT 1 FROM jobs WHERE meeting_id = ?", (meeting_id,)).fetchone():
            raise PipelineError("処理開始済みのため，既存のジョブを再開してください．")
        updated = db.execute(
            """INSERT INTO confirmed_recordings (meeting_id, start_at, source) VALUES (?, ?, ?)
               ON CONFLICT(meeting_id) DO UPDATE SET
                   start_at = excluded.start_at, source = excluded.source, claimed = 0
               WHERE claimed = 0 OR ?""",
            (meeting_id, timing.start_at_utc.isoformat(), timing.source, replace_claimed),
        )
        if updated.rowcount != 1:
            raise PipelineError("録音の処理を開始しています．")

    def uploaded_pending(self) -> list[str]:
        with transaction(self.path) as db:
            return [
                row["meeting_id"]
                for row in db.execute(
                    """SELECT c.meeting_id FROM confirmed_recordings AS c
                       JOIN recordings AS r ON r.meeting_id = c.meeting_id
                       WHERE c.claimed = 0 AND r.remote_path LIKE 'web-upload/%'
                       ORDER BY r.id"""
                )
            ]

    def recover_unstarted_uploads(self) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                """UPDATE confirmed_recordings SET claimed = 0
                   WHERE claimed = 1
                     AND EXISTS (SELECT 1 FROM recordings AS r
                                 WHERE r.meeting_id = confirmed_recordings.meeting_id
                                 AND r.remote_path LIKE 'web-upload/%')
                     AND NOT EXISTS (SELECT 1 FROM jobs AS j
                                     WHERE j.meeting_id = confirmed_recordings.meeting_id)"""
            )

    def timing(self, meeting_id: str) -> RecordingTiming | None:
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT start_at, source FROM confirmed_recordings WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
        if row is None:
            return None
        return RecordingTiming(datetime.fromisoformat(row["start_at"]), row["source"], True)

    def claim(self, meeting_id: str) -> RecordingTiming | None:
        with transaction(self.path, write=True) as db:
            row = db.execute(
                """SELECT start_at, source FROM confirmed_recordings
                   WHERE meeting_id = ? AND claimed = 0""",
                (meeting_id,),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE confirmed_recordings SET claimed = 1 WHERE meeting_id = ?", (meeting_id,)
            )
        return RecordingTiming(datetime.fromisoformat(row["start_at"]), row["source"], True)


def watch_uploads(pipeline: Pipeline, confirmed: ConfirmedRecordings, interval: int) -> None:
    lock_path = confirmed.path.with_suffix(".upload-worker.sqlite3")
    with ExitStack() as lock:
        try:
            lock.enter_context(transaction(lock_path, write=True, timeout=0))
        except OperationalError as error:
            if (getattr(error, "sqlite_errorcode", 0) & 0xFF) in (SQLITE_BUSY, SQLITE_LOCKED):
                raise PipelineError("録音アップロードのワーカーはすでに稼働しています．") from None
            raise
        confirmed.recover_unstarted_uploads()
        while True:
            for meeting_id in confirmed.uploaded_pending():
                timing = confirmed.claim(meeting_id)
                if timing is not None:
                    try:
                        pipeline.run(meeting_id, timing)
                    except PipelineError as error:
                        print(f"会議 {meeting_id} の処理を確認してください．{error}", flush=True)
            sleep(interval)


def watch(
    discovery: RecordingDiscovery,
    source: RecordingSource,
    pipeline: Pipeline,
    confirmed: ConfirmedRecordings,
    deliveries: Deliveries,
    poster: DraftPoster | None,
) -> None:
    reported: set[str] = set()
    while True:
        for result in discovery.scan(source):
            if result.recording is None:
                continue
            recording = result.recording
            key = f"recording:{recording.sha256}"
            if poster is not None and key not in reported:
                try:
                    deliveries.send(
                        key,
                        poster.channel,
                        partial(
                            poster.notify,
                            f"gabor の録音フォルダが更新されました．\n"
                            f"会議 ID {result.meeting_id} の録音を取得しました．",
                        ),
                        retry_rejected=False,
                    )
                except (DraftPostError, SlackClientError, OSError):
                    print("録音取得通知の送信結果を Slack で確認してください．", flush=True)
                reported.add(key)
            timing = confirmed.claim(result.meeting_id)
            if timing is not None:
                try:
                    pipeline.run(result.meeting_id, timing)
                except PipelineError as error:
                    print(f"会議 {result.meeting_id} の処理を確認してください．{error}", flush=True)
        sleep(discovery.settings.poll_interval_sec)
