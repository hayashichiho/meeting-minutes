"""Meeting state and presentation boundaries."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class MeetingError(ValueError):
    """The meeting operation violates an event or state constraint."""


class MeetingStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    WAITING_RECORDING = "WAITING_RECORDING"


@dataclass(frozen=True)
class Presenter:
    id: str
    display_name: str
    slack_user_id: str | None = None


@dataclass(frozen=True)
class MeetingEvent:
    key: str
    occurred_at: datetime
    received_at: datetime

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise MeetingError("イベントキーが空です．")
        for field in ("occurred_at", "received_at"):
            value = getattr(self, field)
            if value.utcoffset() is None:
                raise MeetingError("イベント時刻にはタイムゾーンが必要です．")
            object.__setattr__(self, field, value.astimezone(UTC))


@dataclass(frozen=True)
class Presentation:
    presenter_id: str
    presenter_name_snapshot: str
    started_at_utc: datetime
    ended_at_utc: datetime | None


@dataclass(frozen=True)
class Meeting:
    id: str
    channel_id: str
    status: MeetingStatus
    started_at_utc: datetime
    ended_at_utc: datetime | None
    presentations: tuple[Presentation, ...]
    recording_start_at_utc: datetime | None = None
    offset_source: str | None = None
