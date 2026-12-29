from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from slack_bolt import App
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.errors import SlackRequestError

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingStatus, Presenter
from meeting_minutes.slack import __main__ as slack_cli
from meeting_minutes.slack.controls import SlackControls
from meeting_minutes.slack.panel import CHANGE, END, REFRESH, SELECT, START

CHANNEL = "C111"
USER = "U111"
PRESENTERS = (Presenter("a", "発表者A"), Presenter("b", "発表者B"))
MESSAGE_TS = "1760000000.000000"
RECEIVED = datetime.fromtimestamp(1760001000, UTC)


@pytest.fixture
def controls(tmp_path: Path) -> SlackControls:
    return SlackControls(
        MeetingStore(tmp_path / "meetings.sqlite3"),
        CHANNEL,
        PRESENTERS,
        ZoneInfo("Asia/Tokyo"),
        lambda: RECEIVED,
    )


def send(
    controls: SlackControls,
    client: Mock,
    action_id: str,
    second: int,
    *,
    presenter: str | None = None,
    meeting_id: str | None = None,
    channel: str = CHANNEL,
    user: str = USER,
    timestamp: str | None = None,
) -> None:
    block_id = "meeting_controls_revision"
    body = {
        "channel": {"id": channel},
        "user": {"id": user},
        "container": {"message_ts": MESSAGE_TS},
        "state": {
            "values": {
                block_id: {SELECT: {"selected_option": {"value": presenter} if presenter else None}}
            }
        },
    }
    action = {
        "action_id": action_id,
        "action_ts": timestamp if timestamp is not None else f"{1760000000 + second}.123456",
        "block_id": block_id,
        "value": meeting_id,
    }
    ack = Mock()
    controls.on_action(ack, body, action, client)
    ack.assert_called_once_with()


def test_panel_actions_and_state_survive_restart(controls: SlackControls) -> None:
    client = Mock()
    controls.publish(client)
    idle_buttons = client.chat_postMessage.call_args.kwargs["blocks"][1]["elements"]
    assert [button["action_id"] for button in idle_buttons] == [START, REFRESH]

    send(controls, client, START, 1)
    meeting_id = controls.store.get_active_meeting().id
    message = client.chat_update.call_args.kwargs
    assert message["ts"] == MESSAGE_TS
    active = message["blocks"]
    assert "会議中" in active[0]["text"]["text"]
    assert [element["action_id"] for element in active[1]["elements"]] == [
        SELECT,
        CHANGE,
        END,
        REFRESH,
    ]
    assert active[1]["elements"][1]["value"] == meeting_id
    assert "confirm" in active[1]["elements"][1]

    send(controls, client, SELECT, 2, presenter="a")
    assert controls.store.get_active_meeting().presentations == ()
    assert client.chat_update.call_count == 1
    send(controls, client, CHANGE, 3, presenter="a", meeting_id=meeting_id)
    send(controls, client, CHANGE, 6, presenter="b", meeting_id=meeting_id)
    changed = client.chat_update.call_args.kwargs["blocks"]
    assert active[1]["block_id"] != changed[1]["block_id"]
    assert "現在の発表者 発表者B" in changed[0]["text"]["text"]
    send(controls, client, END, 9, meeting_id=meeting_id)

    reopened = SlackControls(
        MeetingStore(controls.store.path), CHANNEL, PRESENTERS, controls.timezone
    )
    restarted_client = Mock()
    reopened.publish(restarted_client)
    status = restarted_client.chat_postMessage.call_args.kwargs["blocks"][0]["text"]["text"]
    assert "録音待ち" in status and "gabor" in status and "JST" in status
    meeting = reopened.store.get_latest_meeting(CHANNEL)
    assert meeting.status is MeetingStatus.WAITING_RECORDING
    assert [entry.presenter_id for entry in meeting.presentations] == ["a", "b"]
    assert meeting.presentations[0].started_at_utc.microsecond == 123456
    assert meeting.presentations[0].ended_at_utc == meeting.presentations[1].started_at_utc
    assert meeting.presentations[1].ended_at_utc == meeting.ended_at_utc


def test_retries_and_stale_controls_do_not_change_other_meeting(controls: SlackControls) -> None:
    client = Mock()
    send(controls, client, START, 1)
    first = controls.store.get_active_meeting().id
    send(controls, client, CHANGE, 2, presenter="a", meeting_id=first)
    send(controls, client, END, 3, meeting_id=first)
    send(controls, client, START, 4)
    second = controls.store.get_active_meeting().id

    send(controls, client, START, 1)
    send(controls, client, CHANGE, 2, presenter="a", meeting_id=first)
    send(controls, client, END, 3, meeting_id=first)
    assert controls.store.get_active_meeting().id == second
    assert len(controls.store.get_meeting(first).presentations) == 1
    assert meeting_id_in_message(client) == second

    send(controls, client, END, 5, meeting_id=first)
    assert "別の会議" in client.chat_postEphemeral.call_args.kwargs["text"]
    assert controls.store.get_active_meeting().id == second


def meeting_id_in_message(client: Mock) -> str:
    return client.chat_update.call_args.kwargs["blocks"][1]["elements"][1]["value"]


def test_repeated_current_presenter_is_refused_but_later_return_is_recorded(
    controls: SlackControls,
) -> None:
    client = Mock()
    send(controls, client, START, 1)
    meeting_id = controls.store.get_active_meeting().id
    for second, presenter in enumerate(("a", "a", "b", "a"), start=2):
        send(controls, client, CHANGE, second, presenter=presenter, meeting_id=meeting_id)
    assert "現在発表中" in client.chat_postEphemeral.call_args.kwargs["text"]
    assert [item.presenter_id for item in controls.store.get_active_meeting().presentations] == [
        "a",
        "b",
        "a",
    ]


def test_rejects_unselected_wrong_channel_and_bad_timestamp(controls: SlackControls) -> None:
    client = Mock()
    send(controls, client, START, 1, channel="C999")
    assert controls.store.get_active_meeting() is None
    client.chat_update.assert_not_called()
    send(controls, client, START, 1, timestamp="nan")
    assert "操作時刻" in client.chat_postEphemeral.call_args.kwargs["text"]
    assert controls.store.get_active_meeting() is None

    send(controls, client, START, 1)
    meeting_id = controls.store.get_active_meeting().id
    for selection in (None, "unknown"):
        send(controls, client, CHANGE, 2, meeting_id=meeting_id, presenter=selection)
        assert "発表者一覧" in client.chat_postEphemeral.call_args.kwargs["text"]
    assert controls.store.get_active_meeting().presentations == ()


def test_different_users_can_operate_the_panel(controls: SlackControls) -> None:
    client = Mock()
    send(controls, client, START, 1, user="U222")
    meeting_id = controls.store.get_active_meeting().id
    send(controls, client, CHANGE, 2, meeting_id=meeting_id, presenter="a", user="U333")
    send(controls, client, END, 3, meeting_id=meeting_id, user="U444")

    meeting = controls.store.get_meeting(meeting_id)
    assert meeting.status is MeetingStatus.WAITING_RECORDING
    assert [entry.presenter_id for entry in meeting.presentations] == ["a"]
    client.chat_postEphemeral.assert_not_called()


def test_display_failure_preserves_state_and_refresh_recovers(controls: SlackControls) -> None:
    client = Mock()
    client.chat_update.side_effect = SlackRequestError("private details")
    send(controls, client, START, 1)
    meeting_id = controls.store.get_active_meeting().id
    feedback = client.chat_postEphemeral.call_args.kwargs["text"]
    assert "状態を更新" in feedback
    assert "private details" not in feedback

    client.chat_update.side_effect = None
    send(controls, client, REFRESH, 2)
    assert meeting_id_in_message(client) == meeting_id


def test_registers_bolt_actions_and_acks_before_database_access(controls: SlackControls) -> None:
    app = Mock()
    listeners = {}
    app.action.side_effect = lambda action_id: (
        lambda callback: listeners.setdefault(action_id, callback)
    )
    controls.register(app)
    assert set(listeners) == {START, SELECT, CHANGE, END, REFRESH}

    ack = Mock()

    def clock() -> datetime:
        ack.assert_called_once_with()
        return RECEIVED

    controls.clock = clock
    app_client = Mock()
    listeners[START](
        ack,
        {
            "channel": {"id": CHANNEL},
            "user": {"id": USER},
            "container": {"message_ts": MESSAGE_TS},
        },
        {"action_id": START, "action_ts": MESSAGE_TS},
        app_client,
    )
    assert controls.store.get_active_meeting() is not None


def test_bolt_dispatches_socket_mode_action_without_network(
    controls: SlackControls, monkeypatch: pytest.MonkeyPatch
) -> None:
    def authorize(enterprise_id, team_id) -> AuthorizeResult:
        return AuthorizeResult(enterprise_id=enterprise_id, team_id=team_id, bot_user_id="UBOT")

    update = Mock()
    monkeypatch.setattr(WebClient, "chat_update", update)
    app = App(authorize=authorize, process_before_response=True)
    controls.register(app)
    result = app.dispatch(
        BoltRequest(
            mode="socket_mode",
            body={
                "type": "block_actions",
                "team": {"id": "T111"},
                "user": {"id": USER},
                "channel": {"id": CHANNEL},
                "container": {"type": "message", "message_ts": MESSAGE_TS},
                "actions": [{"type": "button", "action_id": START, "action_ts": MESSAGE_TS}],
            },
        )
    )
    assert result.status == 200
    update.assert_called_once()
    assert controls.store.get_active_meeting() is not None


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
        presenters=PRESENTERS,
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
