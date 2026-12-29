"""Local entry point for verifying settings and initializing SQLite."""

from pathlib import Path
from sqlite3 import Error as SQLiteError

from .meeting_store import MeetingStore
from .settings import SettingsError, load_settings


def main() -> None:
    try:
        settings = load_settings(Path.cwd())
        MeetingStore(settings.database_path)
    except SettingsError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, SQLiteError):
        raise SystemExit("会議データベースを初期化できません．") from None

    print("設定と発表者一覧を読み込み，ローカルの会議データベースを確認しました．")
    print(f"ASR model: {settings.transcription_model}")


if __name__ == "__main__":
    main()
