"""SQLite job checkpoints and the Slack delivery ledger."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..database import connect, transaction
from ..meetings import MeetingStatus
from .drafts import SLACK_TIMESTAMP


class PipelineError(ValueError):
    """The operator must review the current pipeline stage."""


class Stage(StrEnum):
    SPLIT = "SPLIT"
    TRANSCRIBE = "TRANSCRIBE"
    GENERATE = "GENERATE"
    STORE = "STORE"
    CLEANUP = "CLEANUP"
    POST = "POST"
    DONE = "DONE"


@dataclass(frozen=True)
class Job:
    meeting_id: str
    stage: Stage
    inputs: dict
    results: dict
    attempts: int
    last_error: str | None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    meeting_id TEXT PRIMARY KEY REFERENCES meetings(id),
    stage TEXT NOT NULL,
    inputs_json TEXT NOT NULL,
    results_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS slack_posts (
    meeting_id TEXT PRIMARY KEY REFERENCES jobs(meeting_id),
    channel_id TEXT NOT NULL,
    state TEXT NOT NULL,
    message_ts TEXT,
    UNIQUE (channel_id, message_ts)
);
"""


class JobStore:
    def __init__(self, database_path: Path) -> None:
        self.path = database_path
        self.lock_path = self.path.with_name(self.path.name + ".pipeline-lock.sqlite3")
        with closing(connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            row["meeting_id"],
            Stage(row["stage"]),
            json.loads(row["inputs_json"]),
            json.loads(row["results_json"]),
            row["attempts"],
            row["last_error"],
        )

    def get(self, meeting_id: str) -> Job | None:
        with transaction(self.path) as db:
            row = db.execute("SELECT * FROM jobs WHERE meeting_id = ?", (meeting_id,)).fetchone()
            return self._job(row) if row is not None else None

    def create(self, meeting_id: str, inputs: dict) -> Job:
        with transaction(self.path, write=True) as db:
            db.execute(
                "INSERT INTO jobs (meeting_id, stage, inputs_json, results_json) VALUES (?, ?, ?, '{}')",
                (meeting_id, Stage.SPLIT, json.dumps(inputs)),
            )
        return Job(meeting_id, Stage.SPLIT, inputs, {}, 0, None)

    def start(self, job: Job) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                """UPDATE jobs SET attempts = attempts + 1, last_error = NULL,
                   updated_at = CURRENT_TIMESTAMP WHERE meeting_id = ?""",
                (job.meeting_id,),
            )
            self._meeting_status(db, job.meeting_id, MeetingStatus.PROCESSING)

    def advance(self, job: Job, stage: Stage, **results: object) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                """UPDATE jobs SET stage = ?, results_json = ?,
                   updated_at = CURRENT_TIMESTAMP WHERE meeting_id = ?""",
                (stage, json.dumps({**job.results, **results}), job.meeting_id),
            )
            if job.stage == Stage.CLEANUP:
                db.execute(
                    "UPDATE recordings SET status = 'ARCHIVED' WHERE meeting_id = ?",
                    (job.meeting_id,),
                )
            if stage == Stage.DONE:
                self._meeting_status(db, job.meeting_id, MeetingStatus.STORED)

    def fail(self, meeting_id: str, message: str, *, review: bool = False) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                "UPDATE jobs SET last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE meeting_id = ?",
                (message, meeting_id),
            )
            status = MeetingStatus.NEEDS_REVIEW if review else MeetingStatus.FAILED
            self._meeting_status(db, meeting_id, status)

    def get_post(self, meeting_id: str) -> dict | None:
        with transaction(self.path) as db:
            row = db.execute(
                "SELECT channel_id, state, message_ts FROM slack_posts WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            return dict(row) if row else None

    def begin_post(self, meeting_id: str, channel: str) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                "INSERT INTO slack_posts (meeting_id, channel_id, state) VALUES (?, ?, 'SENDING')",
                (meeting_id, channel),
            )

    def resolve_post(self, meeting_id: str, message_ts: str | None) -> None:
        with transaction(self.path, write=True) as db:
            row = db.execute(
                """SELECT p.state, j.stage FROM slack_posts p JOIN jobs j USING (meeting_id)
                   WHERE p.meeting_id = ?""",
                (meeting_id,),
            ).fetchone()
            if row is None or row["state"] != "SENDING" or row["stage"] != Stage.POST:
                raise PipelineError("照合待ちの Slack 投稿がありません．")
            if message_ts is None:
                db.execute("DELETE FROM slack_posts WHERE meeting_id = ?", (meeting_id,))
                self._meeting_status(db, meeting_id, MeetingStatus.FAILED)
                return
            if not SLACK_TIMESTAMP.fullmatch(message_ts):
                raise PipelineError("Slack メッセージの時刻形式が不正です．")
            db.execute(
                """UPDATE slack_posts SET state = 'POSTED', message_ts = ? WHERE meeting_id = ?""",
                (message_ts, meeting_id),
            )
            db.execute(
                """UPDATE jobs SET stage = 'DONE', last_error = NULL,
                   updated_at = CURRENT_TIMESTAMP WHERE meeting_id = ?""",
                (meeting_id,),
            )
            self._meeting_status(db, meeting_id, MeetingStatus.DRAFT_POSTED)

    @staticmethod
    def _meeting_status(db: sqlite3.Connection, meeting_id: str, status: MeetingStatus) -> None:
        db.execute("UPDATE meetings SET status = ? WHERE id = ?", (status, meeting_id))
