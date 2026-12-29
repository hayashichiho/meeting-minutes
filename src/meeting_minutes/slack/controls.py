"""Slack action handling with an injected Slack client and clock."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from sqlite3 import Error as SQLiteError
from threading import Lock
from zoneinfo import ZoneInfo

from slack_bolt import App
from slack_sdk import WebClient
from slack_sdk.errors import SlackClientError

from ..meeting_store import MeetingStore
from ..meetings import MeetingError, MeetingEvent, Presenter
from .panel import CHANGE, END, PANEL_TEXT, REFRESH, SELECT, START, render_panel

_TIMESTAMP = re.compile(r"([0-9]{1,12})\.([0-9]{1,6})")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _timestamp(value: object) -> datetime:
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid Slack timestamp")
    seconds, fraction = match.groups()
    return _EPOCH + timedelta(seconds=int(seconds), microseconds=int(fraction.ljust(6, "0")))


class SlackControls:
    def __init__(
        self,
        store: MeetingStore,
        channel_id: str,
        allowed_users: frozenset[str],
        presenters: tuple[Presenter, ...],
        timezone: ZoneInfo,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not channel_id or not allowed_users:
            raise ValueError("操作チャンネルと許可ユーザーを設定してください．")
        if not 1 <= len(presenters) <= 100 or any(
            len(presenter.display_name) > 75 or len(presenter.id) > 150 for presenter in presenters
        ):
            raise ValueError("Slackの発表者一覧は1〜100件，名前は75文字以内，IDは150文字以内です．")
        self.store = store
        self.channel_id = channel_id
        self.allowed_users = allowed_users
        self.presenters = presenters
        self.timezone = timezone
        self.clock = clock
        self._lock = Lock()

    def _message(self) -> dict:
        meeting = self.store.get_latest_meeting(self.channel_id)
        return {
            "channel": self.channel_id,
            "text": PANEL_TEXT,
            "blocks": render_panel(meeting, self.presenters, self.timezone),
        }

    def publish(self, client: WebClient) -> None:
        client.chat_postMessage(**self._message())

    def register(self, app: App) -> None:
        for action_id in (START, SELECT, CHANGE, END, REFRESH):
            app.action(action_id)(self.on_action)

    def on_action(
        self, ack: Callable[[], object], body: dict, action: dict, client: WebClient
    ) -> None:
        ack()
        received_at = self.clock()
        channel = (body.get("channel") or {}).get("id")
        user = (body.get("user") or {}).get("id")
        if channel != self.channel_id or not user:
            return
        if user not in self.allowed_users:
            self._notify(client, user, "この操作を行う権限がありません．")
            return

        message_ts = (body.get("container") or {}).get("message_ts")
        action_id = action.get("action_id")
        try:
            _timestamp(message_ts)
            if action_id not in (START, SELECT, CHANGE, END, REFRESH):
                raise ValueError("unknown action")
            occurred_at = _timestamp(action["action_ts"])
            event = MeetingEvent(
                key=json.dumps([channel, message_ts, user, action_id, occurred_at.isoformat()]),
                occurred_at=occurred_at,
                received_at=received_at,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            self._notify(client, user, "Slackの操作時刻を確認できませんでした．")
            return

        if action_id == SELECT:
            return

        # Serialize writes and panel updates so a slow response cannot render an older state.
        with self._lock:
            try:
                self._apply(action_id, body, action, event)
            except MeetingError as exc:
                self._notify(client, user, str(exc))
                return
            except SQLiteError:
                self._notify(
                    client, user, "会議状態の保存を確認できませんでした．状態を更新してください．"
                )
                return

            try:
                client.chat_update(ts=message_ts, **self._message())
            except (SlackClientError, OSError, SQLiteError):
                self._notify(
                    client, user, "表示の更新に失敗しました．「状態を更新」を押してください．"
                )

    def _apply(self, action_id: str, body: dict, action: dict, event: MeetingEvent) -> None:
        if action_id == REFRESH:
            return
        if action_id == START:
            self.store.start(self.channel_id, event)
            return

        meeting_id = action.get("value")
        if not isinstance(meeting_id, str) or not meeting_id:
            raise MeetingError("パネルから会議を確認できませんでした．状態を更新してください．")
        if action_id == END:
            self.store.end(self.channel_id, event, expected_meeting_id=meeting_id)
            return

        values = (body.get("state") or {}).get("values") or {}
        select = (values.get(action.get("block_id")) or {}).get(SELECT) or {}
        selected_id = (select.get("selected_option") or {}).get("value")
        presenter = next((entry for entry in self.presenters if entry.id == selected_id), None)
        if presenter is None:
            raise MeetingError("発表者一覧から選択してから「発表者変更」を押してください．")
        self.store.change_presenter(
            self.channel_id, event, presenter, expected_meeting_id=meeting_id
        )

    def _notify(self, client: WebClient, user: str, text: str) -> None:
        try:
            client.chat_postEphemeral(channel=self.channel_id, user=user, text=text)
        except (SlackClientError, OSError):
            # Do not log Slack response bodies or connection details.
            return
