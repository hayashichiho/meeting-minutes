"""Run audio splitting locally using a recording acquired in Phase 3."""

import argparse
from pathlib import Path
from sqlite3 import Error as SQLiteError

from ..meeting_store import MeetingStore
from ..settings import SettingsError, load_audio_settings, load_settings
from ..storage.store import RecordingConflict, RecordingStore
from .boundaries import AudioError, RecordingTiming
from .media import FFmpeg
from .splitting import AudioSplitter


def main() -> None:
    parser = argparse.ArgumentParser(description="取得済み録音の検証と発表者区間の分割")
    parser.add_argument("meeting_id")
    timing_input = parser.add_mutually_exclusive_group(required=True)
    timing_input.add_argument("--recording-start", help="タイムゾーン付きの録音開始日時")
    timing_input.add_argument(
        "--offset-seconds", help="録音開始時刻からSlack会議開始時刻を引いた秒数"
    )
    parser.add_argument(
        "--confirm-recording",
        required=True,
        action="store_true",
        help="録音が完全に到着し，一時停止や分割がないことを確認した場合に指定",
    )
    args = parser.parse_args()
    root = Path.cwd()
    try:
        settings = load_settings(root)
        audio = load_audio_settings(root)
        meetings = MeetingStore(settings.database_path)
        meeting = meetings.get_meeting(args.meeting_id)
        if meeting is None:
            raise AudioError("指定した会議が見つかりません．")
        timing = RecordingTiming.from_input(
            meeting,
            recording_start=args.recording_start,
            offset_seconds=args.offset_seconds,
            confirmed=args.confirm_recording,
        )
        splitter = AudioSplitter(
            meetings,
            RecordingStore(settings.database_path),
            settings.work_dir,
            audio,
            FFmpeg(audio.media_timeout_sec),
        )
        output = splitter.split(args.meeting_id, timing)
        print(f"音声の分割結果を確定しました（会議ID {output.name}）．")
    except (SettingsError, RecordingConflict, AudioError) as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, SQLiteError):
        raise SystemExit("録音または分割結果の保存領域を確認できません．") from None


if __name__ == "__main__":
    main()
