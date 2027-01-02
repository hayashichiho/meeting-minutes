"""Read verified drafts and keep edited versions in the gabor archive."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath

from ..database import transaction
from ..meetings import MeetingError
from ..pipeline.deliveries import Deliveries
from ..pipeline.drafts import DraftPoster
from ..storage.archive import Archive, hashes
from .meetings import JST

MAX_DRAFT_BYTES = 512 * 1024


@dataclass(frozen=True)
class Draft:
    meeting_id: str
    starts_at: datetime
    revision: str
    archive: str
    sha256: str

    def summary(self) -> dict:
        return {
            "id": self.meeting_id,
            "startsAt": self.starts_at.astimezone(JST).isoformat(timespec="minutes"),
            "revision": self.revision,
        }


class DraftReview:
    def __init__(self, path: Path, archive: Archive, poster: DraftPoster | None) -> None:
        self.path = path
        self.archive = archive
        self.poster = poster
        self.deliveries = Deliveries(path)
        with transaction(path, write=True) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS draft_revisions (
                       id INTEGER PRIMARY KEY,
                       meeting_id TEXT NOT NULL REFERENCES meetings(id),
                       revision TEXT NOT NULL UNIQUE,
                       archive TEXT NOT NULL,
                       sha256 TEXT NOT NULL
                   )"""
            )

    def drafts(self, meeting_id: str | None = None) -> list[Draft]:
        with transaction(self.path) as db:
            rows = db.execute(
                """SELECT m.id, m.started_at_utc, j.results_json,
                          v.revision, v.archive, v.sha256
                   FROM jobs AS j JOIN meetings AS m ON m.id = j.meeting_id
                   LEFT JOIN draft_revisions AS v ON v.id = (
                       SELECT MAX(id) FROM draft_revisions WHERE meeting_id = m.id
                   )
                   WHERE (? IS NULL OR m.id = ?)
                   ORDER BY m.started_at_utc DESC""",
                (meeting_id, meeting_id),
            ).fetchall()
        drafts = []
        for row in rows:
            result = json.loads(row["results_json"])
            if "archive" not in result:
                continue
            location = row["archive"] or result["archive"]
            if PurePosixPath(location).parent.parent != self.archive.directory:
                continue
            drafts.append(
                Draft(
                    row["id"],
                    datetime.fromisoformat(row["started_at_utc"]),
                    row["revision"] or result["draft"],
                    location,
                    row["sha256"] or result["hashes"]["draft.md"],
                )
            )
        return drafts

    def _find(self, meeting_id: str) -> Draft:
        drafts = self.drafts(meeting_id)
        if not drafts:
            raise MeetingError("まだ議事録がありません．")
        return drafts[0]

    def read(self, meeting_id: str) -> dict:
        draft = self._find(meeting_id)
        return {**draft.summary(), "text": self._read(draft)}

    def _read(self, draft: Draft) -> str:
        return self.archive.read_draft(draft.archive, draft.sha256)

    def update(self, data: dict) -> dict:
        meeting_id = data.get("id")
        if not isinstance(meeting_id, str):
            raise MeetingError("会議を指定してください．")
        draft = self._find(meeting_id)
        if data.get("revision") != draft.revision:
            raise MeetingError(
                "別の更新が入りました．編集内容を控えて，下書きを開き直してください．"
            )
        action = data.get("action")
        if action == "save":
            return self._save(draft, data.get("text"))
        if action == "post":
            return self._post(draft)
        raise MeetingError("操作を確認してください．")

    def _save(self, draft: Draft, text: object) -> dict:
        if not isinstance(text, str) or not text.strip():
            raise MeetingError("議事録本文を入力してください．")
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_DRAFT_BYTES:
            raise MeetingError("議事録本文が大きすぎます．")
        files = {"draft.md": encoded}
        digest = hashes(files)["draft.md"]
        if digest == draft.sha256:
            return {**draft.summary(), "text": text}
        revision = (
            "review-" + sha256(f"{draft.meeting_id}:{draft.revision}:{digest}".encode()).hexdigest()
        )
        archive = self.archive.publish(draft.meeting_id, revision, files)
        with transaction(self.path, write=True) as db:
            row = db.execute(
                "SELECT revision FROM draft_revisions WHERE meeting_id = ? ORDER BY id DESC LIMIT 1",
                (draft.meeting_id,),
            ).fetchone()
            if row is not None and row["revision"] != draft.revision:
                raise MeetingError(
                    "別の更新が入りました．編集内容を控えて，下書きを開き直してください．"
                )
            db.execute(
                """INSERT INTO draft_revisions (meeting_id,revision,archive,sha256)
                   VALUES (?,?,?,?)""",
                (draft.meeting_id, revision, archive, digest),
            )
        return {**draft.summary(), "revision": revision, "text": text}

    def _post(self, draft: Draft) -> dict:
        if self.poster is None:
            raise MeetingError("確認用 Slack チャンネルの投稿が無効です．")
        if not draft.revision.startswith("review-"):
            raise MeetingError("修正版を保存してから投稿してください．")
        poster = self.poster
        text = self._read(draft)
        timestamp = self.deliveries.send(
            f"review:{draft.meeting_id}:{draft.revision}",
            poster.channel,
            lambda: poster.post(draft.meeting_id, draft.archive, text, reviewed=True),
        )
        return {"messageTs": timestamp}
