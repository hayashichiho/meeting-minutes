"""Run, inspect, and reconcile one meeting job."""

import argparse
import json
import sqlite3
from pathlib import Path

from paramiko import SSHException
from slack_sdk.errors import SlackClientError

from ..database import transaction
from ..llm.client import GEMINI_API_URL, Gemini, GeminiSettings
from ..llm.generation import MinutesWriter
from ..llm.summarize import Budget
from ..meeting_store import MeetingStore
from ..meetings import MeetingStatus
from ..settings import (
    Settings,
    SettingsError,
    load_asr_settings,
    load_audio_settings,
    load_draft_posting,
    load_environment,
    load_minutes_settings,
    load_settings,
    load_storage_settings,
    runtime_dry_run,
)
from ..storage.archive import LocalArchive, load_archive
from ..storage.discovery import RecordingDiscovery
from ..storage.sftp import connect_sftp, load_sftp_settings
from ..storage.store import RecordingStore
from ..transcription.boundaries import AudioError, RecordingTiming
from ..transcription.media import FFmpeg
from ..transcription.splitting import AudioSplitter
from ..transcription.transcripts import TranscriptWriter
from ..transcription.whisper import FasterWhisper
from .deliveries import Deliveries
from .drafts import DraftPoster, DraftPostError
from .jobs import JobStore, PipelineError
from .service import Pipeline
from .watch import ConfirmedRecordings, watch, watch_uploads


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
    run.add_argument(
        "--local", action="store_true", help="Web アップロード用のローカル保存先を使う"
    )
    test = commands.add_parser("test-slack", help="確認用チャンネルに固定文を投稿する")
    test.add_argument("--connect", required=True, action="store_true")
    monitor = commands.add_parser("watch", help="gabor を監視し，確認済み録音を処理する")
    monitor.add_argument("--connect", required=True, action="store_true")
    monitor.add_argument("--model-dir", type=Path)
    monitor.add_argument("--local", action="store_true", help="Web からのアップロードを待つ")
    queue = commands.add_parser("queue", help="確認済み録音を自動処理に登録する")
    queue.add_argument("meeting_id")
    queue.add_argument("--recording-start", required=True)
    queue.add_argument("--confirm-recording", required=True, action="store_true")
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


def _poster(root: Path, env: dict[str, str | None], *, local: bool) -> DraftPoster | None:
    if not load_draft_posting(root):
        return None
    return DraftPoster.from_environment(env, local_archive=local)


def _pipeline(
    root: Path,
    settings: Settings,
    env: dict[str, str | None],
    meetings: MeetingStore,
    jobs: JobStore,
    model_dir: Path | None,
    *,
    local: bool = False,
) -> Pipeline:
    recordings = RecordingStore(settings.database_path)
    audio = load_audio_settings(root)
    asr = load_asr_settings(root)
    minutes = load_minutes_settings(root)
    gemini = GeminiSettings.from_environment(env)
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
        LocalArchive(settings.work_dir) if local else load_archive(root, env),
        _poster(root, env, local=local),
    )


def main() -> None:
    args = _parser().parse_args()
    root = Path.cwd()
    try:
        settings = load_settings(root)
        if args.command == "test-slack":
            env = load_environment(root)
            if runtime_dry_run(settings, env):
                raise SettingsError("app.dry_run が有効です．")
            DraftPoster.from_environment(env).notify("議事録システムのテスト投稿です．")
            print("確認用 Slack チャンネルにテスト投稿しました．")
            return
        meetings = MeetingStore(settings.database_path)
        jobs = JobStore(settings.database_path)
        if args.command == "queue":
            meeting = meetings.get_meeting(args.meeting_id)
            if (
                meeting is None
                or meeting.status != MeetingStatus.WAITING_RECORDING
                or meeting.recording_start_at_utc is not None
            ):
                raise PipelineError("録音処理前の終了済み会議を指定してください．")
            confirmed = RecordingTiming.from_input(
                meeting,
                recording_start=args.recording_start,
                offset_seconds=None,
                confirmed=args.confirm_recording,
            )
            ConfirmedRecordings(settings.database_path).queue(meeting.id, confirmed)
            print("録音の開始時刻を確認し，自動処理に登録しました．")
            return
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
        if args.command == "watch":
            pipeline = _pipeline(
                root, settings, env, meetings, jobs, args.model_dir, local=args.local
            )
            confirmed = ConfirmedRecordings(settings.database_path)
            storage = load_storage_settings(root)
            if args.local:
                print("Web アップロードの処理を待機しています．", flush=True)
                watch_uploads(pipeline, confirmed, min(2, storage.poll_interval_sec))
                return
            discovery = RecordingDiscovery(pipeline.recordings, settings.work_dir, storage)
            deliveries = Deliveries(settings.database_path)
            with connect_sftp(load_sftp_settings(root, env)) as source:
                watch(discovery, source, pipeline, confirmed, deliveries, pipeline.poster)
            return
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
        if args.local:
            recording = RecordingStore(settings.database_path).get(args.meeting_id)
            if recording is None or not recording.source.path.startswith("web-upload/"):
                raise PipelineError("Web からアップロードした録音の会議 ID を指定してください．")
            if timing is None and jobs.get(args.meeting_id) is None:
                timing = ConfirmedRecordings(settings.database_path).timing(args.meeting_id)
        pipeline = _pipeline(root, settings, env, meetings, jobs, args.model_dir, local=args.local)
        job = pipeline.run(args.meeting_id, timing, args.metadata)
        print(f"議事録ジョブ完了（会議 ID {job.meeting_id}）．")
    except (SettingsError, PipelineError, AudioError, DraftPostError) as exc:
        raise SystemExit(str(exc)) from None
    except sqlite3.IntegrityError:
        raise SystemExit("ジョブまたは Slack 投稿の識別情報が重複しています．") from None
    except (OSError, EOFError, SSHException, SlackClientError, sqlite3.Error):
        raise SystemExit(
            "ジョブの作業領域を確認できません．別のワーカーが稼働中の可能性があります．"
        ) from None
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
