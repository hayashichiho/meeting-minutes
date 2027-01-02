"""Dispatch confirmed jobs when the existing recording monitor stages a file."""

from datetime import datetime
from pathlib import Path
from time import sleep

from slack_sdk.errors import SlackClientError

from ..database import transaction
from ..storage.discovery import RecordingDiscovery
from ..storage.source import RecordingSource
from ..transcription.boundaries import RecordingTiming
from .deliveries import Deliveries
from .drafts import DraftPostError, DraftPoster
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
        if not timing.confirmed_complete_and_continuous:
            raise PipelineError("録音の完了・連続性を確認してください．")
        with transaction(self.path, write=True) as db:
            if db.execute("SELECT 1 FROM jobs WHERE meeting_id = ?", (meeting_id,)).fetchone():
                raise PipelineError("処理開始済みのため，既存のジョブを再開してください．")
            db.execute(
                """INSERT INTO confirmed_recordings (meeting_id, start_at, source) VALUES (?, ?, ?)
                   ON CONFLICT(meeting_id) DO UPDATE SET
                       start_at = excluded.start_at, source = excluded.source, claimed = 0""",
                (meeting_id, timing.start_at_utc.isoformat(), timing.source),
            )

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
                        lambda: poster.notify(
                            f"gabor の録音フォルダが更新されました．\n"
                            f"会議 ID {result.meeting_id} の録音を取得しました．"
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
