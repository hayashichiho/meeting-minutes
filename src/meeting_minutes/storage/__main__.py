"""Local recording association and opt-in monitoring."""

import argparse
from contextlib import nullcontext
from pathlib import Path
from sqlite3 import Error as SQLiteError
from time import sleep

from paramiko import SSHException

from ..meeting_store import MeetingStore
from ..settings import (
    SettingsError,
    load_environment,
    load_settings,
    load_storage_settings,
    runtime_dry_run,
)
from .discovery import DiscoveryResult, RecordingDiscovery
from .sftp import connect_sftp, load_sftp_settings
from .source import LocalRecordingSource, RecordingSource
from .store import RecordingConflict, RecordingStore


def _watch(discovery: RecordingDiscovery, source: RecordingSource) -> None:
    previous: dict[str, DiscoveryResult] = {}
    while True:
        results = discovery.scan(source)
        for result in results:
            if previous.get(result.meeting_id) != result:
                print(f"{result.meeting_id} {result.status} {result.detail}".rstrip(), flush=True)
        previous = {result.meeting_id: result for result in results}
        sleep(discovery.settings.poll_interval_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="録音の監視と会議への対応付け")
    commands = parser.add_subparsers(dest="command", required=True)
    watch = commands.add_parser("watch", help="録音を監視し，検証用のローカルコピーを作る")
    source = watch.add_mutually_exclusive_group(required=True)
    source.add_argument("--local-dir", type=Path, help="ローカルの模擬録音フォルダ")
    source.add_argument("--connect", action="store_true", help="許可済みのgaborへ接続する")
    associate = commands.add_parser("associate", help="会議に録音ファイル名を明示的に対応付ける")
    associate.add_argument("meeting_id")
    associate.add_argument("file_name")
    args = parser.parse_args()

    root = Path.cwd()
    try:
        settings = load_settings(root)
        storage_settings = load_storage_settings(root)
        MeetingStore(settings.database_path)
        discovery = RecordingDiscovery(
            RecordingStore(settings.database_path), settings.work_dir, storage_settings
        )
        if args.command == "associate":
            discovery.assign(args.meeting_id, args.file_name)
            print("録音ファイル名を会議に対応付けました．")
            return
        if args.connect:
            env = load_environment(root)
            if runtime_dry_run(settings, env):
                raise SettingsError("app.dry_run が有効です．")
            connection = connect_sftp(load_sftp_settings(root, env))
        else:
            connection = nullcontext(LocalRecordingSource(args.local_dir))
        with connection as recording_source:
            _watch(discovery, recording_source)
    except (SettingsError, RecordingConflict) as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, SSHException, SQLiteError, EOFError):
        raise SystemExit(
            "録音の監視に失敗しました．接続・権限・保存領域を確認してください．"
        ) from None
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
