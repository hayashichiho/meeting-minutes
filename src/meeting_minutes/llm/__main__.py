"""Opt-in Open WebUI model check and generation from local transcripts."""

import argparse
from dataclasses import replace
from pathlib import Path
from sqlite3 import Error as SQLiteError

from ..meeting_store import MeetingStore
from ..settings import (
    SettingsError,
    load_environment,
    load_minutes_settings,
    load_settings,
    runtime_dry_run,
)
from .client import MinutesError, OpenWebUI, OpenWebUISettings
from .generation import MinutesWriter
from .summarize import Budget


def main() -> None:
    parser = argparse.ArgumentParser(description="Open WebUI で議事録の下書きを生成する")
    parser.add_argument("meeting_id", nargs="?")
    parser.add_argument("--transcript-revision", help="確定済み文字起こしの版")
    parser.add_argument("--metadata", type=Path, help="出欠・司会などの確認済み情報の JSON")
    parser.add_argument("--connect", action="store_true", help="許可済みの Open WebUI へ接続する")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-model", action="store_true", help="設定モデルの一覧確認のみ行う")
    checks.add_argument(
        "--probe", action="store_true", help="固定のテスト文でモデルの推論を確認する"
    )
    args = parser.parse_args()
    if not args.connect:
        parser.error("実サービス接続には --connect が必要です．")
    if args.check_model or args.probe:
        if args.meeting_id or args.transcript_revision or args.metadata:
            parser.error("接続確認では会議情報を指定できません．")
    elif not args.meeting_id or not args.transcript_revision:
        parser.error("会議IDと --transcript-revision を指定してください．")

    try:
        root = Path.cwd()
        settings = load_settings(root)
        env = load_environment(root)
        if runtime_dry_run(settings, env):
            raise SettingsError("app.dry_run が有効です．")
        minutes = load_minutes_settings(root)
        connection = OpenWebUISettings.from_environment(env)
        client = OpenWebUI(connection, replace(minutes, max_attempts=1) if args.probe else minutes)
        if args.check_model:
            client.check_model()
            print("Open WebUI に設定されたモデル ID を確認しました．")
            return
        if args.probe:
            client.complete(
                "接続確認です．短い返答を1つ返してください．", "OK と返してください．", 32
            )
            print("Open WebUI のモデルから応答を確認しました．")
            return

        writer = MinutesWriter(
            MeetingStore(settings.database_path),
            settings,
            minutes,
            Budget.from_environment(env),
            client,
            model=connection.model,
            endpoint=connection.base_url,
        )
        draft = writer.generate(args.meeting_id, args.transcript_revision, args.metadata)
        print(
            f"下書きを保存しました（会議ID {draft.parent.parent.name}，版 {draft.parent.name}）．"
        )
    except (SettingsError, MinutesError) as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, SQLiteError, ValueError):
        raise SystemExit("議事録の設定・入力・保存結果を確認できません．") from None


if __name__ == "__main__":
    main()
