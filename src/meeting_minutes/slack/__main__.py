"""Opt-in Socket Mode entry point for the Slack control panel."""

import argparse
import os
from pathlib import Path
from sqlite3 import Error as SQLiteError

from dotenv import dotenv_values
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackClientError

from ..meeting_store import MeetingStore
from ..settings import SettingsError, load_settings
from .controls import SlackControls


def main() -> None:
    parser = argparse.ArgumentParser(description="Slack会議操作パネルの起動")
    parser.add_argument("--connect", action="store_true", help="許可済みのSlackへ接続する")
    parser.add_argument("--publish-panel", action="store_true", help="操作パネルを1件投稿する")
    args = parser.parse_args()
    if not args.connect:
        parser.error("実サービスへの接続には --connect を指定してください．")

    root = Path.cwd()
    try:
        settings = load_settings(root)
        if settings.dry_run:
            raise SettingsError("app.dry_run が有効です．")
        env = {**dotenv_values(root / ".env", interpolate=False), **os.environ}
        names = (
            "SLACK_BOT_TOKEN",
            "SLACK_APP_TOKEN",
            "SLACK_CONTROL_CHANNEL_ID",
            "SLACK_ALLOWED_USER_IDS",
        )
        missing = [name for name in names if not (env.get(name) or "").strip()]
        if missing:
            raise SettingsError(f"Slackの設定が未指定です（{', '.join(missing)}）．")
        allowed_users = frozenset(
            user.strip() for user in env["SLACK_ALLOWED_USER_IDS"].split(",") if user.strip()
        )
        controls = SlackControls(
            MeetingStore(settings.database_path),
            env["SLACK_CONTROL_CHANNEL_ID"].strip(),
            allowed_users,
            settings.presenters,
            settings.timezone,
        )
    except (OSError, SQLiteError):
        raise SystemExit("ローカルの設定または会議データベースを確認できません．") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    client = WebClient(token=env["SLACK_BOT_TOKEN"].strip(), timeout=5)
    try:
        app = App(client=client)
        controls.register(app)
        handler = SocketModeHandler(app, env["SLACK_APP_TOKEN"].strip())
        if args.publish_panel:
            controls.publish(client)
        handler.start()
    except (SlackClientError, OSError, SQLiteError):
        raise SystemExit("Slackに接続できないか，操作パネルを表示できませんでした．") from None


if __name__ == "__main__":
    main()
