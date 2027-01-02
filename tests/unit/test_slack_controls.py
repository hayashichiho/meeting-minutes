import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from slack_bolt import App
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingStatus
from meeting_minutes.slack import __main__ as slack_cli
from meeting_minutes.slack import panel
from meeting_minutes.slack.controls import SlackControls

CHANNEL = "C_CONTROL"
START = datetime(2027, 1, 1, 4, tzinfo=UTC)
USER = {"id": "U_MEMBER"}


@pytest.fixture
def controls(tmp_path: Path) -> SlackControls:
    return SlackControls(
        MeetingStore(tmp_path / "meetings.sqlite3"),
        CHANNEL,
        clock=lambda: START + timedelta(hours=1),
    )


def launcher(controls: SlackControls, client: Mock) -> dict:
    client.views_open.return_value = {"view": {"id": "V_MODAL", "hash": "opening"}}
    controls.on_action(
        Mock(),
        {"channel": {"id": CHANNEL}, "user": USER, "trigger_id": "trigger"},
        {"action_id": panel.OPEN},
        client,
    )
    return client.views_open.call_args.kwargs["view"]


def action(
    controls: SlackControls,
    client: Mock,
    view: dict,
    action_id: str,
    minute: int = 0,
    *,
    value: str = "",
    chair: str = "",
    presenter: str = "",
) -> dict:
    token = json.loads(view["private_metadata"])["token"]
    fields = {
        f"chair_{token}": {"value": {"value": chair}},
        f"presenter_{token}": {"value": {"value": presenter}},
    }
    body = {
        "view": {**view, "id": "V_MODAL", "hash": "revision"},
        "user": USER,
        "state": {"values": fields},
    }
    ack = Mock()
    controls.on_action(
        ack,
        body,
        {
            "action_id": action_id,
            "action_ts": f"{START.timestamp() + minute * 60:.6f}",
            "value": value,
        },
        client,
    )
    ack.assert_called_once_with()
    assert client.views_update.call_args.kwargs["hash"] == "revision"
    return client.views_update.call_args.kwargs["view"]


def submit(controls: SlackControls, view: dict, **values: str) -> dict:
    fields = {key: {"value": {"value": value}} for key, value in values.items()}
    ack = Mock()
    controls.on_submit(ack, {"user": USER}, {**view, "id": "V_MODAL", "state": {"values": fields}})
    return ack.call_args.kwargs


def displayed(view: dict) -> str:
    return json.dumps(view["blocks"], ensure_ascii=False)


def test_launcher_scope_and_legacy_upgrade(controls: SlackControls) -> None:
    client = Mock()
    controls.publish(client)
    blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    assert len(blocks) == 1
    assert blocks[0]["elements"] == [panel.button(panel.OPEN, "会議操作パネルを開く")]
    controls.on_action(
        Mock(),
        {"channel": {"id": "C_OTHER"}, "user": USER, "trigger_id": "trigger"},
        {"action_id": panel.OPEN},
        client,
    )
    client.views_open.assert_not_called()
    controls.on_action(
        Mock(),
        {"container": {"channel_id": CHANNEL, "message_ts": "1.0"}, "user": USER},
        {"action_id": panel.REFRESH},
        client,
    )
    assert client.chat_update.call_args.kwargs["blocks"] == blocks
    assert "会議開始前" in displayed(launcher(controls, client))
    assert controls.store.get_active_meeting() is None


def test_bolt_dispatch_opens_modal_in_socket_mode(
    controls: SlackControls, monkeypatch: pytest.MonkeyPatch
) -> None:
    def authorize(enterprise_id, team_id) -> AuthorizeResult:
        return AuthorizeResult(enterprise_id=enterprise_id, team_id=team_id, bot_user_id="U_BOT")

    opened = Mock(return_value={"view": {"id": "V_MODAL", "hash": "opening"}})
    updated = Mock()
    latest = Mock(return_value=None)
    calls = Mock()
    calls.attach_mock(opened, "open")
    calls.attach_mock(latest, "read")
    calls.attach_mock(updated, "update")
    monkeypatch.setattr(controls.store, "get_latest_meeting", latest)
    monkeypatch.setattr(WebClient, "views_open", opened)
    monkeypatch.setattr(WebClient, "views_update", updated)
    app = App(authorize=authorize, process_before_response=True)
    controls.register(app)
    result = app.dispatch(
        BoltRequest(
            mode="socket_mode",
            body={
                "type": "block_actions",
                "team": {"id": "T_TEST"},
                "user": USER,
                "channel": {"id": CHANNEL},
                "container": {"type": "message", "message_ts": "1.0"},
                "trigger_id": "trigger",
                "actions": [{"type": "button", "action_id": panel.OPEN}],
            },
        )
    )
    assert result.status == 200
    assert [call[0] for call in calls.mock_calls] == ["read", "open"]
    latest.assert_called_once_with(CHANNEL, timeout=0.05)
    assert "会議開始前" in displayed(opened.call_args.kwargs["view"])
    updated.assert_not_called()


def test_locked_database_opens_before_waiting_for_state(
    controls: SlackControls, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Mock()
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
    read = Mock(side_effect=[busy, None])
    calls = Mock()
    calls.attach_mock(read, "read")
    calls.attach_mock(client.views_open, "open")
    calls.attach_mock(client.views_update, "update")
    monkeypatch.setattr(controls.store, "get_latest_meeting", read)

    loading = launcher(controls, client)

    assert [call[0] for call in calls.mock_calls] == ["read", "open", "read", "update"]
    assert "読み込み中" in displayed(loading)
    assert client.views_update.call_args.kwargs["hash"] == "opening"
    assert "会議開始前" in displayed(client.views_update.call_args.kwargs["view"])


@pytest.mark.parametrize("code", ["invalid_arguments", "expired_trigger_id"])
def test_rejected_modal_logs_method_action_and_safe_diagnostics(
    controls: SlackControls, caplog: pytest.LogCaptureFixture, code: str
) -> None:
    client = Mock()
    failure = SlackResponse(
        client=client,
        http_verb="POST",
        api_url="https://slack.com/api/views.open",
        req_args={},
        data={
            "ok": False,
            "error": code,
            "response_metadata": {
                "messages": [
                    "invalid value example-private-input [json-pointer:/view/blocks/0/text]",
                    "[json-pointer:/view/example-private-field]",
                ]
            },
        },
        headers={},
        status_code=200,
    )
    client.views_open.side_effect = SlackApiError("example-private-response", failure)
    ack = Mock()
    controls.on_action(
        ack,
        {"channel": {"id": CHANNEL}, "user": USER, "trigger_id": "example-private-trigger"},
        {"action_id": panel.OPEN},
        client,
    )
    ack.assert_called_once_with()
    assert f"views.open failed: action=meeting_open error={code}" in caplog.text
    if code == "expired_trigger_id":
        assert "Slack modal timing: action_age_ms=unknown sqlite_ms=" in caplog.text
        assert "api_ms=" in caplog.text
    assert "fields=/view/blocks/0/text" in caplog.text
    assert "example-private" not in caplog.text
    client.chat_postEphemeral.assert_called_once()


def test_modal_controls_use_click_times_and_survive_restart(controls: SlackControls) -> None:
    client = Mock()
    view = action(controls, client, launcher(controls, client), panel.START)
    assert "未登録" in displayed(view)
    assert "2027-01-01 13:00:00 JST" in displayed(view)
    view = action(controls, client, view, panel.CHANGE, 10, presenter="発表者A", chair="入力途中")
    assert "発表中" in displayed(view)
    assert "入力途中" in displayed(view)
    presenter_field = next(
        block for block in view["blocks"] if block.get("block_id", "").startswith("presenter_")
    )
    assert "initial_value" not in presenter_field["element"]
    view = action(controls, client, view, panel.CHAIR, 11, chair="司会者A", presenter="発表者B")
    assert "発表者B" in displayed(view)
    view = action(controls, client, view, panel.CHANGE, 20, presenter="発表者B")
    confirm = action(controls, client, view, panel.END, 25)
    active = controls.store.get_active_meeting()
    assert active is not None
    assert active.id not in displayed(view)
    assert "close" not in view and view["submit"]["text"] == "閉じる"
    assert "close" not in confirm and "submit" not in confirm
    assert "手動修正" not in displayed(view)
    ended = action(controls, client, confirm, panel.CONFIRM_END, 30)
    assert "録音待ち" in displayed(ended)
    assert "gabor" in displayed(ended)
    client.chat_postMessage.assert_not_called()
    client.chat_update.assert_not_called()

    restarted = SlackControls(MeetingStore(controls.store.path), CHANNEL)
    meeting = restarted.store.get_latest_meeting(CHANNEL)
    assert meeting is not None
    assert meeting.chair_name == "司会者A"
    assert [p.started_at_utc for p in meeting.presentations] == [
        START + timedelta(minutes=10),
        START + timedelta(minutes=20),
    ]
    assert [p.ended_at_utc for p in meeting.presentations] == [
        START + timedelta(minutes=20),
        START + timedelta(minutes=30),
    ]
    assert "録音待ち" in displayed(launcher(restarted, client))


def test_names_are_required_for_registration_and_end(controls: SlackControls) -> None:
    client = Mock()
    view = action(controls, client, launcher(controls, client), panel.START)
    view = action(controls, client, view, panel.CHAIR, 1)
    assert "司会者名を入力してください" in displayed(view)
    view = action(controls, client, view, panel.CHANGE, 2)
    assert "発表者名を入力してください" in displayed(view)
    assert "1〜75文字" not in displayed(view)
    view = action(controls, client, view, panel.CHAIR, 3, chair="最初の司会")
    view = action(controls, client, view, panel.END, 4)
    assert "会議終了前に司会者と発表者を登録" in displayed(view)
    assert "会議終了を確定" not in displayed(view)
    view = action(controls, client, view, panel.CHAIR, 5, chair="変更後の司会")
    view = action(controls, client, view, panel.CHANGE, 6, presenter="発表者")
    assert "変更後の司会" in displayed(view)
    assert "最初の司会" not in displayed(view)
    assert "会議終了を確定" in displayed(action(controls, client, view, panel.END, 7))


def test_manual_entry_and_all_corrections_after_end(controls: SlackControls) -> None:
    client = Mock()
    before = launcher(controls, client)
    form = action(controls, client, before, panel.MANUAL_START)
    view = submit(controls, form, time="2027-01-01 13:00")["view"]
    view = action(controls, client, view, panel.CHAIR, 10, chair="最初の司会者")
    view = action(controls, client, view, panel.CHANGE, 20, presenter="変更前")
    confirm = action(controls, client, view, panel.END, 30)
    view = action(controls, client, confirm, panel.CONFIRM_END, 31)
    meeting = controls.store.get_latest_meeting(CHANNEL)
    assert meeting is not None
    assert meeting.chair_name == "最初の司会者"
    assert meeting.status == MeetingStatus.WAITING_RECORDING
    original_entry = meeting.presentations[0].entry_id

    def edit(view: dict, operation: str, entry: str = "", **values: str) -> dict:
        form = action(controls, client, view, operation, value=entry)
        return submit(controls, form, **values)["view"]

    view = edit(view, panel.ADJUST_START, time="2027-01-01 12:59")
    view = edit(view, panel.END_EDIT, time="2027-01-01 13:35")
    view = edit(view, panel.CHAIR_EDIT, name="司会者")
    view = edit(view, panel.PRESENTATION_EDIT, name="追加", time="2027-01-01 13:10")
    view = edit(
        view, panel.PRESENTATION_EDIT, original_entry, name="変更後", time="2027-01-01 13:05"
    )
    meeting = controls.store.get_latest_meeting(CHANNEL)
    assert meeting is not None
    assert meeting.started_at_utc == START - timedelta(minutes=1)
    assert meeting.ended_at_utc == START + timedelta(minutes=35)
    assert meeting.chair_name == "司会者"
    assert [entry.presenter_name_snapshot for entry in meeting.presentations] == ["変更後", "追加"]
    assert meeting.presentations[0].ended_at_utc == meeting.presentations[1].started_at_utc

    entry = meeting.presentations[1].entry_id
    row = next(
        block for block in view["blocks"] if block.get("accessory", {}).get("value") == entry
    )
    assert row["accessory"]["text"]["text"] == "編集"
    editor = action(controls, client, view, panel.PRESENTATION_EDIT, value=entry)
    action(controls, client, editor, panel.DELETE, 40)
    updated = controls.store.get_latest_meeting(CHANNEL)
    assert updated is not None
    assert [entry.presenter_name_snapshot for entry in updated.presentations] == ["変更後"]
    assert updated.presentations[0].ended_at_utc == updated.ended_at_utc


def test_repeated_and_stale_actions_cannot_change_the_timeline(controls: SlackControls) -> None:
    client = Mock()
    before = launcher(controls, client)
    view = action(controls, client, before, panel.START)
    action(controls, client, before, panel.START)
    action(controls, client, view, panel.CHANGE, 10, presenter="発表者A")
    action(controls, client, view, panel.CHANGE, 10, presenter="発表者A")
    rejected = action(controls, client, view, panel.CHANGE, 15, presenter="発表者B")
    assert "会議の内容が更新されました" in displayed(rejected)
    meeting = controls.store.get_active_meeting()
    assert meeting is not None
    assert len(meeting.presentations) == 1
    form = action(controls, client, rejected, panel.ADJUST_START)
    assert submit(controls, form, time="2027-01-01 13:11")["response_action"] == "errors"
    values = {"time": "2027-01-01 12:59"}
    assert submit(controls, form, **values)["response_action"] == "update"
    assert submit(controls, form, **values)["response_action"] == "update"
    add = action(controls, client, rejected, panel.PRESENTATION_EDIT)
    outcome = submit(controls, add, name="重複", time="2027-01-01 13:10")
    assert "同じ開始時刻" in outcome["errors"]["time"]


def test_modal_cannot_be_operated_under_another_user(controls: SlackControls) -> None:
    client = Mock()
    view = launcher(controls, client)
    controls.on_action(
        Mock(),
        {"view": {**view, "id": "V_MODAL"}, "user": {"id": "U_OTHER"}},
        {"action_id": panel.START, "action_ts": f"{START.timestamp():.6f}"},
        client,
    )
    client.views_update.assert_not_called()
    assert controls.store.get_active_meeting() is None


def test_manual_end_uses_supplied_time_and_closes_last_presentation(
    controls: SlackControls,
) -> None:
    client = Mock()
    view = action(controls, client, launcher(controls, client), panel.START)
    view = action(controls, client, view, panel.CHANGE, 10, presenter="発表者")
    view = action(controls, client, view, panel.CHAIR, 11, chair="司会者")
    confirm = action(controls, client, view, panel.END, 12)
    form = action(controls, client, confirm, panel.END_EDIT)
    assert "指定した時刻で会議を終了" in displayed(form)
    assert submit(controls, form, time="2027-01-01 13:05")["response_action"] == "errors"
    result = submit(controls, form, time="2027-01-01 13:30")
    assert "録音待ち" in displayed(result["view"])
    meeting = controls.store.get_latest_meeting(CHANNEL)
    assert meeting is not None
    assert meeting.presentations[-1].ended_at_utc == START + timedelta(minutes=30)


def test_cli_requires_opt_in_before_loading_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Mock()
    monkeypatch.setattr(slack_cli, "load_settings", settings)
    monkeypatch.setattr("sys.argv", ["slack", "--publish-panel"])
    with pytest.raises(SystemExit):
        slack_cli.main()
    settings.assert_not_called()


def test_cli_dry_run_blocks_connect_before_creating_web_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Mock()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(slack_cli, "load_settings", lambda _: Mock(dry_run=True))
    monkeypatch.setattr(slack_cli, "load_environment", lambda _: {})
    monkeypatch.setattr(slack_cli, "WebClient", client)
    monkeypatch.setattr("sys.argv", ["slack", "--connect", "--publish-panel"])
    with pytest.raises(SystemExit, match="dry_run"):
        slack_cli.main()
    client.assert_not_called()


def test_cli_connects_with_only_control_channel_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = SimpleNamespace(
        dry_run=True,
        database_path=tmp_path / "meetings.sqlite3",
        timezone=ZoneInfo("Asia/Tokyo"),
    )
    handler = Mock()
    client = Mock()
    monkeypatch.setattr(slack_cli, "load_settings", lambda _: settings)
    monkeypatch.setattr(
        slack_cli,
        "load_environment",
        lambda *args, **kwargs: {
            "SLACK_BOT_TOKEN": "example-bot",
            "SLACK_APP_TOKEN": "example-app",
            "SLACK_CONTROL_CHANNEL_ID": CHANNEL,
            "MEETING_MINUTES_DRY_RUN": "false",
        },
    )
    monkeypatch.setattr(slack_cli, "WebClient", Mock(return_value=client))
    monkeypatch.setattr(slack_cli, "App", Mock())
    monkeypatch.setattr(slack_cli, "SocketModeHandler", Mock(return_value=handler))
    monkeypatch.setattr("sys.argv", ["slack", "--connect"])

    slack_cli.main()

    handler.start.assert_called_once_with()
    client.chat_postMessage.assert_not_called()
