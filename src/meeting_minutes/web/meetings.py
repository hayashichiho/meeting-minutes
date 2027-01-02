"""Adapt browser meeting requests to the existing SQLite store."""

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ..meeting_store import MeetingStore, typed_presenter
from ..meetings import Meeting, MeetingError, MeetingEvent

JST = ZoneInfo("Asia/Tokyo")
WEB_CHANNEL = "web"
_LOCAL_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?")


def _text(data: dict, key: str, label: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise MeetingError(f"{label}を入力してください．")
    return value


def _local(instant: datetime) -> str:
    return instant.astimezone(JST).isoformat(timespec="seconds")[:19]


def parse_local_time(data: dict, original: datetime | None = None) -> datetime:
    value = _text(data, "time", "日時")
    try:
        if not _LOCAL_TIME.fullmatch(value):
            raise ValueError
        instant = datetime.fromisoformat(value).replace(tzinfo=JST).astimezone(UTC)
    except (ValueError, OverflowError):
        raise MeetingError("日時を確認してください．") from None
    if original is not None and instant == original.replace(microsecond=0):
        return original
    return instant


def meeting_payload(meeting: Meeting | None) -> dict:
    if meeting is None:
        return {"meeting": None}
    return {
        "meeting": {
            "id": meeting.id,
            "revision": meeting.revision,
            "status": meeting.status,
            "editable": meeting.can_edit_timeline,
            "start": _local(meeting.started_at_utc),
            "end": _local(meeting.ended_at_utc) if meeting.ended_at_utc else None,
            "chair": meeting.chair_name,
            "presentations": [
                {
                    "id": entry.entry_id,
                    "name": entry.presenter_name_snapshot,
                    "time": _local(entry.started_at_utc),
                }
                for entry in meeting.presentations
            ],
        }
    }


def change_meeting(store: MeetingStore, data: dict, now: datetime) -> dict:
    action = _text(data, "action", "操作")
    request_id = _text(data, "request_id", "操作 ID")
    if not re.fullmatch(r"[a-f0-9-]{36}", request_id):
        raise MeetingError("操作 ID が不正です．")
    event = MeetingEvent(f"web:{request_id}", now, now, occurred_at_is_receipt=True)

    if action == "start":
        if data.get("time"):
            meeting_id = store.set_manual_start(
                WEB_CHANNEL, event, parse_local_time(data), expected_meeting_id=None
            )
        else:
            meeting_id = store.start(WEB_CHANNEL, event)
        return meeting_payload(store.get_meeting(meeting_id))

    meeting_id = _text(data, "id", "会議")
    meeting = store.get_meeting(meeting_id)
    revision = data.get("revision")
    if meeting is None or type(revision) is not int:
        raise MeetingError("会議を読み直してください．")
    target = {"expected_meeting_id": meeting.id, "expected_revision": revision}
    channel = meeting.channel_id
    if action == "chair":
        store.set_chair(channel, event, _text(data, "name", "司会者名"), **target)
    elif action == "present":
        presenter = typed_presenter(_text(data, "name", "発表者名"))
        store.change_presenter(channel, event, presenter, **target)
    elif action in {"end", "end_time"}:
        if meeting.ended_at_utc is None and (not meeting.chair_name or not meeting.presentations):
            raise MeetingError("会議終了前に司会者と発表者を登録してください．")
        if action == "end":
            store.end(channel, event, **target)
        else:
            store.correct_end(
                channel, event, parse_local_time(data, meeting.ended_at_utc), **target
            )
    elif action == "start_time":
        store.set_manual_start(
            channel, event, parse_local_time(data, meeting.started_at_utc), **target
        )
    elif action == "delete":
        store.edit_presentation(
            channel, event, entry_id=_text(data, "entry", "発表"), remove=True, **target
        )
    elif action == "presentation":
        entry_id = data.get("entry")
        entry = next((item for item in meeting.presentations if item.entry_id == entry_id), None)
        if entry_id is not None and entry is None:
            raise MeetingError("発表履歴を読み直してください．")
        store.edit_presentation(
            channel,
            event,
            entry_id=entry.entry_id if entry else None,
            name=_text(data, "name", "発表者名"),
            started_at=parse_local_time(data, entry.started_at_utc if entry else None),
            **target,
        )
    else:
        raise MeetingError("この操作は現在の会議状態では使えません．")
    return meeting_payload(store.get_meeting(meeting_id))
