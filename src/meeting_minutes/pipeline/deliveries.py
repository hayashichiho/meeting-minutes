"""Track outbound notifications independently of initial pipeline draft posts."""

from collections.abc import Callable
from pathlib import Path

from ..database import transaction
from .drafts import DraftPostError, DraftRejected


class Deliveries:
    def __init__(self, path: Path) -> None:
        self.path = path
        with transaction(path, write=True) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS deliveries (
                    delivery_key TEXT NOT NULL, channel TEXT NOT NULL,
                    state TEXT NOT NULL, message_ts TEXT,
                    PRIMARY KEY (delivery_key, channel)
                )"""
            )

    def send(
        self, key: str, channel: str, post: Callable[[], str], *, retry_rejected: bool = True
    ) -> str | None:
        target = (key, channel)
        with transaction(self.path, write=True) as db:
            row = db.execute(
                "SELECT state, message_ts FROM deliveries WHERE delivery_key = ? AND channel = ?",
                target,
            ).fetchone()
            if row is not None:
                if row["state"] == "POSTED":
                    return row["message_ts"]
                if row["state"] == "SENDING":
                    raise DraftPostError("前回の投稿結果を Slack で確認してください．")
                if not retry_rejected:
                    return None
            db.execute(
                """INSERT INTO deliveries (delivery_key, channel, state) VALUES (?, ?, 'SENDING')
                   ON CONFLICT(delivery_key, channel) DO UPDATE SET state = 'SENDING'""",
                target,
            )
        try:
            timestamp = post()
        except DraftRejected:
            self._finish(target, "REJECTED")
            raise
        self._finish(target, "POSTED", timestamp)
        return timestamp

    def _finish(self, target: tuple[str, str], state: str, timestamp: str | None = None) -> None:
        with transaction(self.path, write=True) as db:
            db.execute(
                "UPDATE deliveries SET state = ?, message_ts = ? WHERE delivery_key = ? AND channel = ?",
                (state, timestamp, *target),
            )
