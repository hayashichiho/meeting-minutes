"""Slack Block Kit representation of the meeting controls."""

from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..meetings import Meeting, MeetingStatus, Presenter

START = "meeting_start"
SELECT = "meeting_select_presenter"
CHANGE = "meeting_change_presenter"
END = "meeting_end"
REFRESH = "meeting_refresh"
PANEL_TEXT = "ゼミ会議の操作パネル"


def _text(value: str) -> dict:
    return {"type": "plain_text", "text": value}


def _button(action_id: str, label: str, *, meeting_id: str | None = None) -> dict:
    button = {"type": "button", "action_id": action_id, "text": _text(label)}
    if meeting_id is not None:
        button["value"] = meeting_id
    return button


def render_panel(
    meeting: Meeting | None, presenters: tuple[Presenter, ...], timezone: ZoneInfo
) -> list[dict]:
    # Slack requires a new block ID on each message revision.
    revision = uuid4().hex

    def local(value: datetime) -> str:
        return value.astimezone(timezone).strftime("%m/%d %H:%M:%S %Z")

    lines = ["待機"]
    elements = [_button(START, "Zoom会議開始")]
    if meeting is not None:
        lines = [
            "会議中" if meeting.status == MeetingStatus.IN_PROGRESS else "録音待ち",
            f"会議ID {meeting.id}",
            f"開始 {local(meeting.started_at_utc)}",
        ]
        if meeting.presentations:
            if meeting.status == MeetingStatus.IN_PROGRESS:
                lines.append(f"現在の発表者 {meeting.presentations[-1].presenter_name_snapshot}")
            if len(meeting.presentations) > 15:
                lines.append(f"発表履歴（直近15件／全{len(meeting.presentations)}件）")
            else:
                lines.append("発表履歴")
            lines.extend(
                f"{local(presentation.started_at_utc)}  {presentation.presenter_name_snapshot}"
                for presentation in meeting.presentations[-15:]
            )
        if meeting.ended_at_utc is not None:
            lines.extend(
                [
                    f"終了 {local(meeting.ended_at_utc)}",
                    "会議の録音をgaborの指定フォルダに保存してください．",
                ]
            )
        else:
            change = _button(CHANGE, "発表者変更", meeting_id=meeting.id)
            change["confirm"] = {
                "title": _text("発表者変更"),
                "text": _text("選択した発表者の開始時刻を記録します．"),
                "confirm": _text("記録する"),
                "deny": _text("戻る"),
            }
            elements = [
                {
                    "type": "static_select",
                    "action_id": SELECT,
                    "placeholder": _text("発表者を選択"),
                    "options": [
                        {"text": _text(presenter.display_name), "value": presenter.id}
                        for presenter in presenters
                    ],
                },
                change,
                _button(END, "Zoom会議終了", meeting_id=meeting.id),
            ]

    return [
        {
            "type": "section",
            "block_id": f"meeting_status_{revision}",
            "text": _text("\n".join(lines)),
        },
        {
            "type": "actions",
            "block_id": f"meeting_controls_{revision}",
            "elements": [*elements, _button(REFRESH, "状態を更新")],
        },
    ]
