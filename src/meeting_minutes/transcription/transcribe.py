"""Local faster-whisper command for a meeting with a verified split."""

import argparse
from pathlib import Path
from sqlite3 import Error as SQLiteError

from ..meeting_store import MeetingStore
from ..settings import SettingsError, load_asr_settings, load_settings
from ..storage.store import RecordingStore
from .boundaries import AudioError
from .transcripts import TranscriptWriter
from .whisper import FasterWhisper


def main() -> None:
    parser = argparse.ArgumentParser(description="確定済みの発表区間をローカルで文字起こしする")
    parser.add_argument("meeting_id")
    parser.add_argument(
        "--model-dir", type=Path, help="用意済みの CTranslate2 large-v3 モデルの場所"
    )
    args = parser.parse_args()
    root = Path.cwd()
    try:
        settings = load_settings(root)
        asr = load_asr_settings(root)
        meetings = MeetingStore(settings.database_path)
        writer = TranscriptWriter(
            meetings,
            RecordingStore(settings.database_path),
            settings.work_dir,
            asr,
            FasterWhisper(asr, args.model_dir),
        )
        output = writer.transcribe(args.meeting_id)
        print(f"文字起こしを保存しました（会議ID {output.parent.name}，版 {output.name}）．")
    except (SettingsError, AudioError) as error:
        raise SystemExit(str(error)) from None
    except (OSError, SQLiteError, ValueError):
        raise SystemExit("文字起こしの設定・入力・保存結果を確認できません．") from None


if __name__ == "__main__":
    main()
