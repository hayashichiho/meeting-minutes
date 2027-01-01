"""Run, inspect, and reconcile one meeting job."""

import argparse
import json
import sqlite3
from functools import partial
from pathlib import Path, PurePosixPath

from slack_sdk import WebClient

from ..database import transaction
from ..llm.client import GEMINI_API_URL, Gemini, GeminiSettings
from ..llm.generation import MinutesWriter
from ..llm.summarize import Budget
from ..meeting_store import MeetingStore
from ..settings import (
    Settings,
    SettingsError,
    load_asr_settings,
    load_audio_settings,
    load_draft_posting,
    load_environment,
    load_minutes_settings,
    load_settings,
    runtime_dry_run,
)
from ..slack.drafts import DraftPoster
from ..storage.archive import SFTPArchive
from ..storage.sftp import load_sftp_settings, open_sftp
from ..storage.store import RecordingStore
from ..transcription.boundaries import AudioError, RecordingTiming
from ..transcription.media import FFmpeg
from ..transcription.splitting import AudioSplitter
from ..transcription.transcripts import TranscriptWriter
from ..transcription.whisper import FasterWhisper
from .jobs import JobStore, PipelineError
from .service import Pipeline


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="会議の議事録ジョブを実行・再開する")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="録音取得後のジョブを実行する")
    run.add_argument("meeting_id")
    run.add_argument("--connect", required=True, action="store_true")
    timing = run.add_mutually_exclusive_group()
    timing.add_argument("--recording-start", help="タイムゾーンを含む録音開始時刻")
    timing.add_argument("--offset-seconds", help="録音開始時刻 − 会議開始時刻の秒数")
    run.add_argument("--confirm-recording", action="store_true")
    run.add_argument("--metadata", type=Path)
    run.add_argument("--model-dir", type=Path)
    status = commands.add_parser("status", help="ジョブと投稿先の情報を確認する")
    status.add_argument("meeting_id")
    resolve = commands.add_parser("resolve-post", help="Slack 上で照合した投稿結果を記録する")
    resolve.add_argument("meeting_id")
    result = resolve.add_mutually_exclusive_group(required=True)
    result.add_argument("--message-ts", help="確認した Slack メッセージの時刻")
    result.add_argument(
        "--no-post-found", action="store_true", help="投稿が存在しないことを確認済み"
    )
    return parser


def _poster(root: Path, env: dict[str, str | None]) -> DraftPoster | None:
    if not load_draft_posting(root):
        return None
    draft = (env.get("SLACK_DRAFT_CHANNEL_ID") or "").strip()
    control = (env.get("SLACK_CONTROL_CHANNEL_ID") or "").strip()
    token = (env.get("SLACK_BOT_TOKEN") or "").strip()
    if not draft or not control or draft == control or not token:
        raise SettingsError(
            "Slack の操作用と確認用に別のチャンネル ID と Bot トークンを設定してください．"
        )
    return DraftPoster(WebClient(token=token, timeout=10, retry_handlers=[]), draft)


def _pipeline(
    root: Path,
    settings: Settings,
    env: dict[str, str | None],
    meetings: MeetingStore,
    jobs: JobStore,
    model_dir: Path | None,
) -> Pipeline:
    recordings = RecordingStore(settings.database_path)
    audio = load_audio_settings(root)
    asr = load_asr_settings(root)
    minutes = load_minutes_settings(root)
    gemini = GeminiSettings.from_environment(env)
    remote = PurePosixPath((env.get("GABOR_OUTPUT_DIR") or "").strip())
    sftp = load_sftp_settings(root, env)
    if not remote.is_absolute() or ".." in remote.parts:
        raise SettingsError("GABOR_OUTPUT_DIR に gabor 上の絶対パスを指定してください．")
    if remote == sftp.recordings_dir or remote.is_relative_to(sftp.recordings_dir):
        raise SettingsError("GABOR_OUTPUT_DIR は録音監視フォルダと分けてください．")
    return Pipeline(
        meetings,
        recordings,
        jobs,
        settings.work_dir,
        AudioSplitter(
            meetings, recordings, settings.work_dir, audio, FFmpeg(audio.media_timeout_sec)
        ),
        TranscriptWriter(
            meetings, recordings, settings.work_dir, asr, FasterWhisper(asr, model_dir)
        ),
        MinutesWriter(
            meetings,
            settings,
            minutes,
            Budget.from_environment(env),
            Gemini(gemini, minutes),
            model=gemini.model,
            endpoint=GEMINI_API_URL,
        ),
        SFTPArchive(partial(open_sftp, sftp), remote),
        _poster(root, env),
    )


def main() -> None:
    args = _parser().parse_args()
    root = Path.cwd()
    try:
        settings = load_settings(root)
        meetings = MeetingStore(settings.database_path)
        jobs = JobStore(settings.database_path)
        if args.command == "status":
            job = jobs.get(args.meeting_id)
            meeting = meetings.get_meeting(args.meeting_id)
            if job is None or meeting is None:
                raise PipelineError("ジョブが見つかりません．")
            print(
                json.dumps(
                    {
                        "meeting_id": job.meeting_id,
                        "status": meeting.status,
                        "stage": job.stage,
                        "attempts": job.attempts,
                        "draft_channel": job.inputs["draft_channel"],
                        "archive": job.results.get("archive"),
                        "slack_post": jobs.get_post(args.meeting_id),
                        "last_error": job.last_error,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if args.command == "resolve-post":
            with transaction(jobs.lock_path, write=True):
                jobs.resolve_post(args.meeting_id, args.message_ts)
            print("確認した Slack 投稿結果を記録しました．")
            return

        env = load_environment(root)
        if runtime_dry_run(settings, env):
            raise SettingsError("app.dry_run が有効です．")
        timing = None
        supplied_time = args.recording_start is not None or args.offset_seconds is not None
        if supplied_time or args.confirm_recording:
            meeting = meetings.get_meeting(args.meeting_id)
            if meeting is None:
                raise PipelineError("会議が見つかりません．")
            timing = RecordingTiming.from_input(
                meeting,
                recording_start=args.recording_start,
                offset_seconds=args.offset_seconds,
                confirmed=args.confirm_recording,
            )
        pipeline = _pipeline(root, settings, env, meetings, jobs, args.model_dir)
        job = pipeline.run(args.meeting_id, timing, args.metadata)
        print(f"議事録ジョブ完了（会議 ID {job.meeting_id}）．")
    except (SettingsError, PipelineError, AudioError) as exc:
        raise SystemExit(str(exc)) from None
    except sqlite3.IntegrityError:
        raise SystemExit("ジョブまたは Slack 投稿の識別情報が重複しています．") from None
    except (OSError, sqlite3.Error):
        raise SystemExit(
            "ジョブの作業領域を確認できません．別のワーカーが稼働中の可能性があります．"
        ) from None


if __name__ == "__main__":
    main()
