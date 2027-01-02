"""Socket Mode handlers for the Slack meeting modal."""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from sqlite3 import Error as SQLiteError
from time import monotonic
from uuid import uuid4

from slack_bolt import App
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError

from ..meeting_store import MeetingStore, typed_presenter
from ..meetings import (
    Meeting,
    MeetingError,
    MeetingEvent,
    MeetingStatus,
    Presentation,
    normalize_name,
)
from . import panel

_TIMESTAMP = re.compile(r"([0-9]{1,12})\.([0-9]{1,6})")
_LOCAL_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LOGGER = logging.getLogger(__name__)
_FORMS = {
    panel.MANUAL_START,
    panel.ADJUST_START,
    panel.END_EDIT,
    panel.CHAIR_EDIT,
    panel.PRESENTATION_EDIT,
}
_ACTIONS = {
    panel.OPEN,
    panel.REFRESH,
    panel.START,
    panel.CHAIR,
    panel.CHANGE,
    panel.END,
    panel.CONFIRM_END,
    panel.BACK,
    panel.NEW,
    panel.DELETE,
    panel.PAGE,
    f"{panel.PAGE}_next",
    *_FORMS,
}
_SAVED_ERROR = "保存できませんでした．時間をおいて操作パネルを開き直してください．"
_SLACK_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SLACK_SCHEMA_PATH = re.compile(
    r"\[json-pointer:((?:/(?:"
    r"view|blocks|[0-9]{1,3}|type|text|element|elements|title|close|submit|private_metadata|"
    r"callback_id|confirm|deny|style|value|action_id|block_id|optional|max_length|"
    r"initial_value|placeholder|label|trigger_id|interactivity_pointer|view_id|hash"
    r")){1,12})\]"
)


@dataclass(frozen=True)
class Context:
    channel: str
    user: str
    meeting_id: str | None = None
    revision: int = 0
    screen: str = "main"
    page: int = 0
    operation: str = ""
    entry_id: str = ""
    token: str = ""

    def metadata(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


def _timestamp(value: object) -> datetime:
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid Slack timestamp")
    seconds, fraction = match.groups()
    return _EPOCH + timedelta(seconds=int(seconds), microseconds=int(fraction.ljust(6, "0")))


def _action_age_ms(action_ts: object, now: datetime) -> int | str:
    try:
        return round((now - _timestamp(action_ts)).total_seconds() * 1000)
    except (ValueError, OverflowError):
        return "unknown"


def _time(value: str, original: datetime | None = None) -> datetime:
    if original is not None and value == panel.local(original):
        return original
    try:
        if not _LOCAL_TIME.fullmatch(value):
            raise ValueError
        return datetime.fromisoformat(value).replace(tzinfo=panel.JST).astimezone(UTC)
    except (ValueError, OverflowError):
        raise MeetingError("日時は YYYY-MM-DD HH:MM の形式で入力してください．") from None


def _input(payload: dict, key: str) -> str:
    values = (payload.get("state") or {}).get("values") or {}
    return ((values.get(key) or {}).get("value") or {}).get("value") or ""


def _name(value: str, label: str) -> str:
    try:
        return normalize_name(value)
    except MeetingError:
        raise MeetingError(f"{label}を入力してください．") from None


def _require_meeting_names(meeting: Meeting) -> None:
    if not meeting.chair_name or not meeting.presentations:
        raise MeetingError("会議終了前に司会者と発表者を登録してください．")


def _entry(meeting: Meeting | None, identifier: str) -> Presentation | None:
    if not identifier:
        return None
    if meeting:
        for entry in meeting.presentations:
            if entry.entry_id == identifier:
                return entry
    raise MeetingError("発表履歴が更新されました．操作画面を開き直してください．")


def _slack_error(error: SlackApiError) -> tuple[str, str]:
    data = error.response.data
    if not isinstance(data, dict):
        return "unknown", ""
    code = data.get("error")
    metadata = data.get("response_metadata")
    messages = metadata.get("messages") if isinstance(metadata, dict) else None
    # Slack's message text can embed input values. Retain only schema paths.
    paths = (
        dict.fromkeys(
            path
            for message in messages[:10]
            if isinstance(message, str)
            for path in _SLACK_SCHEMA_PATH.findall(message)
        )
        if isinstance(messages, list)
        else {}
    )
    safe_code = code if isinstance(code, str) and _SLACK_ERROR_CODE.fullmatch(code) else "unknown"
    return safe_code, f" fields={','.join(paths)}" if paths else ""


class SlackControls:
    def __init__(
        self,
        store: MeetingStore,
        channel_id: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not channel_id:
            raise ValueError("操作チャンネルを設定してください．")
        self.store = store
        self.channel_id = channel_id
        self.clock = clock

    def _message(self) -> dict:
        return {
            "channel": self.channel_id,
            "text": panel.PANEL_TEXT,
            "blocks": panel.render_panel(),
        }

    def publish(self, client: WebClient) -> None:
        client.chat_postMessage(**self._message())

    def register(self, app: App) -> None:
        for action_id in _ACTIONS:
            app.action(action_id)(self.on_action)
        app.view(panel.MAIN_VIEW)(self.close)
        app.view(panel.EDIT_VIEW)(self.on_submit)

    @staticmethod
    def close(ack: Callable[[], object]) -> None:
        ack()

    def _context(self, body: dict, view: dict) -> Context:
        try:
            context = Context(**json.loads(view["private_metadata"]))
            user = (body.get("user") or {}).get("id")
            if (
                context.channel == self.channel_id
                and user
                and user == context.user
                and view.get("id")
            ):
                return context
        except (KeyError, TypeError, ValueError):
            pass
        raise MeetingError("チャンネルの操作パネルから開き直してください．")

    def _meeting(self, context: Context) -> Meeting | None:
        if context.meeting_id is None:
            return None
        meeting = self.store.get_meeting(context.meeting_id)
        if meeting is None or meeting.channel_id != self.channel_id:
            raise MeetingError("会議を確認できませんでした．操作パネルを開き直してください．")
        return meeting

    @staticmethod
    def _main(
        context: Context,
        meeting: Meeting | None,
        *,
        page: int = 0,
        chair: str = "",
        presenter: str = "",
        notice: str = "",
    ) -> dict:
        context = replace(
            context,
            meeting_id=meeting.id if meeting else None,
            revision=meeting.revision if meeting else 0,
            screen="main",
            page=page,
            operation="",
            entry_id="",
            token=uuid4().hex,
        )
        return panel.main_view(
            context.metadata(),
            meeting,
            token=context.token,
            page=page,
            chair=chair,
            presenter=presenter,
            notice=notice,
        )

    def on_action(
        self,
        ack: Callable[[], object],
        body: dict,
        action: dict,
        client: WebClient,
    ) -> None:
        ack()
        user = (body.get("user") or {}).get("id")
        if not user:
            return
        current_view = body.get("view")
        action_id = action.get("action_id")
        method = "views.update"
        if not current_view:
            method = "views.open" if action_id == panel.OPEN else "chat.update"
        try:
            if not current_view:
                opened = self._launcher(body, action, client, user)
                if opened is None:
                    return
                context, current_view = opened
                method = "views.update"
                rendered = self._main(context, self.store.get_latest_meeting(self.channel_id))
            else:
                context = self._context(body, current_view)
                rendered = self._act(context, current_view, body, action)
            args = {"hash": current_view["hash"]} if current_view.get("hash") else {}
            client.views_update(view_id=current_view["id"], view=rendered, **args)
        except MeetingError as error:
            self._notify(client, user, str(error))
        except SlackApiError as error:
            code, fields = _slack_error(error)
            if method == "views.update" and code == "hash_conflict":
                return
            _LOGGER.warning(
                "Slack %s failed: action=%s error=%s%s",
                method,
                action_id if action_id in _ACTIONS else "unknown",
                code,
                fields,
            )
            if method == "chat.update" and code in {"cant_update_message", "edit_window_closed"}:
                message = (
                    "このメッセージを更新できません．Bot から新しい操作パネルを投稿してください．"
                )
            elif method == "views.open":
                message = "操作画面を開けませんでした．もう一度ボタンを押してください．"
            else:
                message = "操作画面を更新できませんでした．開き直して状態を確認してください．"
            self._notify(client, user, message)
        except (SlackClientError, OSError, SQLiteError) as error:
            _LOGGER.warning("Slack meeting operation failed (%s)", type(error).__name__)
            self._notify(
                client, user, "操作画面を更新できませんでした．開き直して状態を確認してください．"
            )

    def _launcher(
        self,
        body: dict,
        action: dict,
        client: WebClient,
        user: str,
    ) -> tuple[Context, dict] | None:
        container = body.get("container") or {}
        channel = (body.get("channel") or {}).get("id") or container.get("channel_id")
        if channel != self.channel_id:
            return None
        if action.get("action_id") != panel.OPEN:
            message_ts = container.get("message_ts") or (body.get("message") or {}).get("ts")
            if message_ts:
                client.chat_update(ts=message_ts, **self._message())
            return None
        trigger = body.get("trigger_id")
        pointer = body.get("interactivity_pointer") or (body.get("interactivity") or {}).get(
            "interactivity_pointer"
        )
        if not trigger and not pointer:
            raise MeetingError("操作画面を開けませんでした．もう一度ボタンを押してください．")
        invocation = {"trigger_id": trigger} if trigger else {"interactivity_pointer": pointer}
        context = Context(self.channel_id, user)
        read_started = monotonic()
        loading = False
        meeting = None
        try:
            meeting = self.store.get_latest_meeting(self.channel_id, timeout=0.05)
        except SQLiteError as error:
            if (getattr(error, "sqlite_errorcode", 0) & 0xFF) not in (SQLITE_BUSY, SQLITE_LOCKED):
                raise
            loading = True
        read_ms = round((monotonic() - read_started) * 1000)
        rendered = (
            panel.view(context.metadata(), [panel.section("会議の状態を読み込み中…")])
            if loading
            else self._main(context, meeting)
        )
        age_ms = _action_age_ms(action.get("action_ts"), self.clock())
        api_started = monotonic()
        try:
            opened = client.views_open(view=rendered, **invocation)
        except SlackApiError as error:
            if error.response.get("error") == "expired_trigger_id":
                _LOGGER.warning(
                    "Slack modal timing: action_age_ms=%s sqlite_ms=%d api_ms=%d",
                    age_ms,
                    read_ms,
                    round((monotonic() - api_started) * 1000),
                )
            raise
        return (context, opened["view"]) if loading else None

    def _act(self, context: Context, view: dict, body: dict, action: dict) -> dict:
        action_id = action["action_id"]
        meeting = self._meeting(context)
        if action_id == panel.NEW:
            latest = self.store.get_latest_meeting(self.channel_id)
            active = latest if latest and latest.status == MeetingStatus.IN_PROGRESS else None
            return self._main(context, active)
        if action_id == panel.BACK:
            return self._main(context, meeting, page=context.page)
        if action_id in _FORMS:
            if action_id != panel.MANUAL_START and (
                meeting is None or not meeting.can_edit_timeline
            ):
                raise MeetingError("この会議の修正受付は終了しました．")
            entry_id = (action.get("value") or "") if action_id == panel.PRESENTATION_EDIT else ""
            form = replace(
                context,
                screen="form",
                operation=action_id,
                entry_id=entry_id,
                token=uuid4().hex,
                revision=meeting.revision if meeting else 0,
            )
            return panel.edit_view(form.metadata(), action_id, meeting, _entry(meeting, entry_id))
        state = body if "state" in body else view
        chair = _input(state, f"chair_{context.token}")
        presenter = _input(state, f"presenter_{context.token}")
        if action_id.startswith(panel.PAGE):
            return self._main(
                context, meeting, page=int(action["value"]), chair=chair, presenter=presenter
            )
        try:
            if action_id == panel.END and meeting and meeting.status == MeetingStatus.IN_PROGRESS:
                _require_meeting_names(meeting)
                confirming = replace(context, screen="confirm", revision=meeting.revision)
                return panel.view(
                    confirming.metadata(),
                    [
                        panel.section("会議を終了しますか？"),
                        panel.actions(
                            panel.button(panel.BACK, "戻る"),
                            panel.button(panel.END_EDIT, "終了時刻を手入力"),
                            panel.button(panel.CONFIRM_END, "会議終了を確定", style="danger"),
                        ),
                    ],
                    title="会議終了の確認",
                )
            event = self._click(context, view["id"], action)
            if action_id == panel.START and meeting is None:
                meeting = self.store.get_meeting(self.store.start(self.channel_id, event))
            elif meeting and action_id == panel.CHAIR:
                self.store.set_chair(
                    self.channel_id,
                    event,
                    _name(chair, "司会者名"),
                    expected_meeting_id=meeting.id,
                    expected_revision=context.revision,
                )
                chair = ""
            elif meeting and action_id == panel.CHANGE:
                self.store.change_presenter(
                    self.channel_id,
                    event,
                    typed_presenter(_name(presenter, "発表者名")),
                    expected_meeting_id=meeting.id,
                    expected_revision=context.revision,
                )
                presenter = ""
            elif meeting and action_id == panel.CONFIRM_END and context.screen == "confirm":
                _require_meeting_names(meeting)
                self.store.end(
                    self.channel_id,
                    event,
                    expected_meeting_id=meeting.id,
                    expected_revision=context.revision,
                )
            elif (
                meeting
                and action_id == panel.DELETE
                and (context.screen == "form" and context.operation == panel.PRESENTATION_EDIT)
            ):
                self.store.edit_presentation(
                    self.channel_id,
                    event,
                    expected_meeting_id=meeting.id,
                    entry_id=context.entry_id,
                    remove=True,
                    expected_revision=context.revision,
                )
        except MeetingError as error:
            latest = (
                self.store.get_meeting(meeting.id)
                if meeting
                else self.store.get_latest_meeting(self.channel_id)
            )
            return self._main(context, latest, chair=chair, presenter=presenter, notice=str(error))
        latest = self.store.get_meeting(meeting.id) if meeting else None
        return self._main(context, latest, page=context.page, chair=chair, presenter=presenter)

    def _click(self, context: Context, view_id: str, action: dict) -> MeetingEvent:
        try:
            occurred_at = _timestamp(action.get("action_ts"))
        except (ValueError, OverflowError):
            raise MeetingError("Slack の操作時刻を確認できませんでした．") from None
        return MeetingEvent(
            json.dumps(
                [context.channel, context.user, view_id, action["action_id"], action["action_ts"]]
            ),
            occurred_at,
            self.clock(),
        )

    def on_submit(self, ack: Callable[..., object], body: dict, view: dict) -> None:
        field = "time"
        try:
            context = self._context(body, view)
            operation = context.operation
            if operation not in _FORMS or context.screen != "form":
                raise MeetingError("操作画面を開き直してください．")
            name = ""
            if operation in {panel.CHAIR_EDIT, panel.PRESENTATION_EDIT}:
                field = "name"
                label = "司会者名" if operation == panel.CHAIR_EDIT else "発表者名"
                name = _name(_input(view, field), label)
            field = "name" if operation == panel.CHAIR_EDIT else "time"
            meeting = self._meeting(context)
            received = self.clock()
            event = MeetingEvent(
                json.dumps(["modal", view["id"], context.token, context.user]),
                received,
                received,
                occurred_at_is_receipt=True,
            )
            meeting_id = self._save(context, meeting, event, _input(view, "time").strip(), name)
            updated = self.store.get_meeting(meeting_id)
        except MeetingError as error:
            ack(response_action="errors", errors={field: str(error)})
            return
        except SQLiteError:
            ack(response_action="errors", errors={field: _SAVED_ERROR})
            return
        ack(response_action="update", view=self._main(context, updated, page=context.page))

    def _save(
        self,
        context: Context,
        meeting: Meeting | None,
        event: MeetingEvent,
        raw_time: str,
        name: str,
    ) -> str:
        operation = context.operation
        if operation == panel.MANUAL_START and meeting is None:
            return self.store.set_manual_start(
                self.channel_id,
                event,
                _time(raw_time),
                expected_meeting_id=None,
            )
        if meeting is None:
            raise MeetingError("会議を確認できませんでした．")
        target = {"expected_meeting_id": meeting.id, "expected_revision": context.revision}
        if operation == panel.ADJUST_START:
            return self.store.set_manual_start(
                self.channel_id,
                event,
                _time(raw_time, meeting.started_at_utc),
                **target,
            )
        if operation == panel.END_EDIT:
            if meeting.ended_at_utc is None:
                _require_meeting_names(meeting)
            return self.store.correct_end(
                self.channel_id,
                event,
                _time(raw_time, meeting.ended_at_utc),
                **target,
            )
        if operation == panel.CHAIR_EDIT:
            return self.store.set_chair(self.channel_id, event, name, **target)
        entry = _entry(meeting, context.entry_id)
        return self.store.edit_presentation(
            self.channel_id,
            event,
            entry_id=context.entry_id or None,
            name=name,
            started_at=_time(raw_time, entry.started_at_utc if entry else None),
            **target,
        )

    def _notify(self, client: WebClient, user: str, message: str) -> None:
        try:
            client.chat_postEphemeral(channel=self.channel_id, user=user, text=message)
        except (SlackClientError, OSError):
            return
