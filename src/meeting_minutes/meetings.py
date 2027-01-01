"""Meeting state and presentation boundaries."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


class MeetingError(ValueError):
    """The meeting operation violates an event or state constraint."""


def normalize_name(value: str) -> str:
    if value.splitlines() != [value]:
        raise MeetingError("氏名を1〜75文字の1行で入力してください．")
    name = " ".join(value.split())
    if not name or len(name) > 75 or not name.isprintable():
        raise MeetingError("氏名を1〜75文字の1行で入力してください．")
    return name


class MeetingStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    WAITING_RECORDING = "WAITING_RECORDING"
    PROCESSING = "PROCESSING"
    STORED = "STORED"
    DRAFT_POSTED = "DRAFT_POSTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    FAILED = "FAILED"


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
    occurred_at_is_receipt: bool = False

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise MeetingError("イベントキーが空です．")
        for field_name in ("occurred_at", "received_at"):
            value = getattr(self, field_name)
            if value.utcoffset() is None:
                raise MeetingError("イベント時刻にはタイムゾーンが必要です．")
            object.__setattr__(self, field_name, value.astimezone(UTC))


@dataclass(frozen=True)
class Presentation:
    presenter_id: str
    presenter_name_snapshot: str
    started_at_utc: datetime
    ended_at_utc: datetime | None
    entry_id: str = field(default="", compare=False)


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
    chair_name: str | None = None
    revision: int = field(default=0, compare=False)

    @property
    def can_edit_timeline(self) -> bool:
        return self.status == MeetingStatus.IN_PROGRESS or (
            self.status == MeetingStatus.WAITING_RECORDING and self.recording_start_at_utc is None
        )
