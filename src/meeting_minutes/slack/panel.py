"""Block Kit views for the channel launcher and meeting controls."""

from datetime import datetime
from zoneinfo import ZoneInfo

from ..meetings import Meeting, MeetingStatus, Presentation

OPEN = "meeting_open"
START = "meeting_start"
CHANGE = "meeting_change_presenter"
CHAIR = "meeting_set_chair"
MANUAL_START = "meeting_manual_start"
ADJUST_START = "meeting_adjust_start"
END = "meeting_end"
REFRESH = "meeting_refresh"
BACK = "meeting_back"
NEW = "meeting_new"
CONFIRM_END = "meeting_confirm_end"
END_EDIT = "meeting_edit_end"
CHAIR_EDIT = "meeting_edit_chair"
PRESENTATION_EDIT = "meeting_edit_presentation"
DELETE = "meeting_delete_presentation"
PAGE = "meeting_history_page"
MAIN_VIEW = "meeting_controls"
EDIT_VIEW = "meeting_edit_form"
PANEL_TEXT = "ゼミ会議の操作パネル"
PAGE_SIZE = 12
JST = ZoneInfo("Asia/Tokyo")

STATUS = {
    MeetingStatus.IN_PROGRESS: "会議中",
    MeetingStatus.WAITING_RECORDING: "録音待ち",
    MeetingStatus.PROCESSING: "処理中",
    MeetingStatus.STORED: "下書き保存済み",
    MeetingStatus.DRAFT_POSTED: "下書き投稿済み",
    MeetingStatus.NEEDS_REVIEW: "確認待ち",
    MeetingStatus.FAILED: "処理失敗",
}


def plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def button(action_id: str, label: str, *, style: str = "", value: str = "") -> dict:
    element = {"type": "button", "action_id": action_id, "text": plain(label)}
    if style:
        element["style"] = style
    if value:
        element["value"] = value
    return element


def actions(*elements: dict) -> dict:
    return {"type": "actions", "elements": list(elements)}


def section(text: str, accessory: dict | None = None) -> dict:
    block = {"type": "section", "text": plain(text)}
    if accessory:
        block["accessory"] = accessory
    return block


def field(
    key: str, label: str, value: str = "", *, time: bool = False, optional: bool = False
) -> dict:
    element = {"type": "plain_text_input", "action_id": "value", "max_length": 19 if time else 75}
    if value:
        element["initial_value"] = value
    if time:
        element["placeholder"] = plain("2027-01-01 13:00")
    return {
        "type": "input",
        "block_id": key,
        "label": plain(label),
        "optional": optional,
        "element": element,
    }


def local(value: datetime) -> str:
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")


def view(metadata: str, blocks: list[dict], *, title: str = "会議操作", submit: str = "") -> dict:
    modal = {
        "type": "modal",
        "callback_id": EDIT_VIEW if submit == "保存" else MAIN_VIEW,
        "title": plain(title),
        "private_metadata": metadata,
        "blocks": blocks,
    }
    if submit:
        modal["submit"] = plain(submit)
    return modal


def render_panel() -> list[dict]:
    return [actions(button(OPEN, "会議操作パネルを開く"))]


def _history(meeting: Meeting, page: int) -> list[dict]:
    entries = meeting.presentations
    page = max(0, min(page, (len(entries) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    editable = meeting.can_edit_timeline
    add = button(PRESENTATION_EDIT, "発表を追加") if editable else None
    blocks = [section("発表履歴（JST）", add)]
    if not entries:
        blocks.append(section("まだ発表はありません．"))
    for entry in entries[start : start + PAGE_SIZE]:
        active = meeting.ended_at_utc is None and entry is entries[-1]
        line = f"{local(entry.started_at_utc)}  {entry.presenter_name_snapshot}"
        edit = button(PRESENTATION_EDIT, "編集", value=entry.entry_id) if editable else None
        blocks.append(section(line + ("（発表中）" if active else ""), edit))
    navigation = []
    if page:
        navigation.append(button(PAGE, "前の履歴", value=str(page - 1)))
    if start + PAGE_SIZE < len(entries):
        navigation.append(button(f"{PAGE}_next", "次の履歴", value=str(page + 1)))
    if navigation:
        blocks.append(actions(*navigation))
    return blocks


def main_view(
    metadata: str,
    meeting: Meeting | None,
    *,
    token: str,
    page: int = 0,
    chair: str = "",
    presenter: str = "",
    notice: str = "",
) -> dict:
    blocks = [section(notice), {"type": "divider"}] if notice else []
    if meeting is None:
        blocks.extend(
            [
                {"type": "header", "text": plain("会議開始前")},
                actions(
                    button(START, "会議開始", style="primary"),
                    button(MANUAL_START, "開始時刻を手入力"),
                ),
            ]
        )
        return view(metadata, blocks)

    live = meeting.status == MeetingStatus.IN_PROGRESS
    current = (
        meeting.presentations[-1].presenter_name_snapshot
        if live and meeting.presentations
        else "なし"
    )
    editable = meeting.can_edit_timeline
    blocks.extend(
        [
            {"type": "header", "text": plain(STATUS[meeting.status])},
            section(
                f"開始  {local(meeting.started_at_utc)} JST",
                button(ADJUST_START, "開始時刻を編集") if editable else None,
            ),
            section(
                f"司会者  {meeting.chair_name or '未登録'}",
                button(CHAIR_EDIT, "編集") if editable and not live else None,
            ),
            section(f"現在の発表者  {current}"),
        ]
    )
    if meeting.ended_at_utc:
        blocks.append(
            section(
                f"終了  {local(meeting.ended_at_utc)} JST",
                button(END_EDIT, "終了時刻を編集") if editable else None,
            )
        )
    if meeting.status == MeetingStatus.WAITING_RECORDING:
        blocks.append(section("会議の録音を gabor の指定フォルダに保存してください．"))
    blocks.append({"type": "divider"})
    if live:
        blocks.extend(
            [
                field(f"chair_{token}", "司会者名", chair, optional=True),
                actions(button(CHAIR, "登録", style="primary")),
                field(f"presenter_{token}", "発表者名", presenter, optional=True),
                actions(button(CHANGE, "発表開始", style="primary")),
                {"type": "divider"},
            ]
        )
    blocks.extend(_history(meeting, page))
    footer = button(END, "会議終了", style="danger") if live else button(NEW, "次の会議")
    blocks.extend([{"type": "divider"}, actions(footer)])
    return view(metadata, blocks, submit="閉じる" if live else "")


def edit_view(
    metadata: str,
    operation: str,
    meeting: Meeting | None,
    entry: Presentation | None,
) -> dict:
    blocks = []
    if operation in {CHAIR_EDIT, PRESENTATION_EDIT}:
        name = entry.presenter_name_snapshot if entry else ""
        if operation == CHAIR_EDIT and meeting:
            name = meeting.chair_name or ""
        blocks.append(field("name", "司会者名" if operation == CHAIR_EDIT else "発表者名", name))
    if operation != CHAIR_EDIT:
        initial = entry.started_at_utc if entry else None
        label = "発表開始日時"
        if operation in {MANUAL_START, ADJUST_START}:
            label = "会議開始日時"
            initial = meeting.started_at_utc if meeting else None
        elif operation == END_EDIT and meeting:
            label = "会議終了日時"
            initial = meeting.ended_at_utc
            if initial is None:
                blocks.append(section("保存すると，指定した時刻で会議を終了します．"))
        blocks.append(
            field("time", f"{label}（JST）", local(initial) if initial else "", time=True)
        )
    buttons = [button(BACK, "戻る")]
    if entry:
        remove = button(DELETE, "発表を削除", style="danger")
        remove["confirm"] = {
            "title": plain("発表履歴を削除"),
            "text": plain("この発表を履歴から削除しますか？"),
            "confirm": plain("削除"),
            "deny": plain("戻る"),
            "style": "danger",
        }
        buttons.append(remove)
    blocks.append(actions(*buttons))
    return view(metadata, blocks, title="手動入力" if meeting is None else "編集", submit="保存")
