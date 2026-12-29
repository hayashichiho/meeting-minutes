"""Transcribe verified WAVs and checkpoint each presentation independently."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..meeting_store import MeetingStore
from ..settings import ASRSettings
from ..storage.source import is_file_name
from ..storage.store import RecordingStore
from .artifacts import SplitArtifacts, load_split, read_json, sha256_file
from .boundaries import AudioError, AudioSegment
from .recognition import InferenceMode, Recognition, Recognizer, recognize_with_retry

_WHISPER_TIMESTAMP_STEP = Decimal("0.02")


def _json_bytes(value: dict | tuple) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _write_json(path: Path, value: dict) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def _vocabulary(path: Path) -> tuple[str, ...]:
    try:
        with path.open(encoding="utf-8-sig") as source:
            terms = (line.strip() for line in source)
            return tuple(dict.fromkeys(term for term in terms if term and not term.startswith("#")))
    except (OSError, UnicodeError):
        raise AudioError("文字起こし用の専門用語・人名集を読み込めません．") from None


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    # The SQLite writer lock is released even if the process exits mid-job.
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise AudioError("この作業領域では別の文字起こしが進行中です．") from None
            raise
        yield


class TranscriptWriter:
    def __init__(
        self,
        meetings: MeetingStore,
        recordings: RecordingStore,
        work_dir: Path,
        settings: ASRSettings,
        backend: Recognizer,
        report: Callable[[str], None] = print,
    ) -> None:
        self.meetings = meetings
        self.recordings = recordings
        self.work_dir = work_dir.resolve()
        self.settings = settings
        self.backend = backend
        self.report = report

    def transcribe(self, meeting_id: str) -> Path:
        if not is_file_name(meeting_id):
            raise AudioError("会議IDが不正です．")
        meeting = self.meetings.get_meeting(meeting_id)
        recording = self.recordings.get_split_ready(meeting_id)
        if meeting is None or recording is None:
            raise AudioError("分割結果が確定済みの会議を指定してください．")
        split = load_split(self.work_dir / "segments" / meeting_id, meeting, recording)
        # Verify every input before starting a GPU job.
        for segment in split.segments:
            split.verify(segment)
        vocabulary = _vocabulary(self.settings.vocabulary_path)
        plan = {
            "version": 1,
            "meeting_id": meeting_id,
            "split_sha256": sha256(_json_bytes(split.manifest)).hexdigest(),
            "model": self.settings.model,
            "model_identity": self.backend.identity(),
            "device": self.settings.device,
            "compute_type": self.settings.compute_type,
            "batch_size": self.settings.batch_size,
            "language": self.settings.language,
            "vad_filter": self.settings.vad_filter,
            "allow_cpu_fallback": self.settings.allow_cpu_fallback,
            "prompt_max_tokens": self.settings.prompt_max_tokens,
            "vocabulary_sha256": sha256(_json_bytes(vocabulary)).hexdigest(),
        }
        revision = sha256(_json_bytes(plan)).hexdigest()
        directory = self.work_dir / "transcripts" / meeting_id / revision
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        gpu_lock = (
            _exclusive(self.work_dir / ".asr-gpu.sqlite3")
            if self.settings.device == "cuda"
            else nullcontext()
        )
        with _exclusive(directory / ".asr.sqlite3"), gpu_lock:
            self._produce(directory, plan, split, vocabulary)
        return directory

    def _produce(
        self, directory: Path, plan: dict, split: SplitArtifacts, vocabulary: tuple[str, ...]
    ) -> None:
        mode = InferenceMode(
            self.settings.device,
            self.settings.compute_type,
            self.settings.batch_size if self.settings.vad_filter else 1,
        )
        manifest = directory / "manifest.json"
        saved = read_json(manifest) if manifest.exists() else None
        completed = []
        for segment in split.segments:
            source = split.directory / segment.file_name
            destination = directory / f"{segment.ordinal:03d}"
            input_sha = split.manifest["sha256"][segment.file_name]
            if not destination.exists():
                if saved is not None:
                    raise AudioError("確定済みの文字起こしの一部が見つかりません．")
                recognized, mode = recognize_with_retry(
                    self.backend, source, self.settings, mode, vocabulary, self.report
                )
                split.verify(segment)
                transcript = _transcript(
                    recognized, mode, split, segment, input_sha, plan["meeting_id"]
                )
                self._publish_segment(destination, transcript)
            completed.append(self._check_segment(destination, segment, input_sha))

        expected = {"plan": plan, "segments": completed}
        if saved is not None:
            if saved != expected:
                raise AudioError("保存済みの文字起こし一覧が現在の結果と一致しません．")
            return
        with TemporaryDirectory(dir=directory, prefix=".complete-") as tmp:
            pending = Path(tmp) / "manifest.json"
            _write_json(pending, expected)
            pending.rename(manifest)

    @staticmethod
    def _publish_segment(destination: Path, transcript: dict) -> None:
        with TemporaryDirectory(dir=destination.parent, prefix=".transcribe-") as tmp:
            pending = Path(tmp) / "segment"
            pending.mkdir()
            output_json = pending / "transcript.json"
            output_text = pending / "transcript.txt"
            _write_json(output_json, transcript)
            text = "".join(f"{entry['text']}\n" for entry in transcript["segments"])
            output_text.write_text(text, encoding="utf-8")
            _write_json(
                pending / "checkpoint.json",
                {
                    "ordinal": transcript["ordinal"],
                    "audio_sha256": transcript["audio_sha256"],
                    "json_sha256": sha256_file(output_json),
                    "text_sha256": sha256_file(output_text),
                },
            )
            pending.rename(destination)

    @staticmethod
    def _check_segment(destination: Path, segment: AudioSegment, input_sha: str) -> dict:
        try:
            checkpoint = read_json(destination / "checkpoint.json")
            output_json = destination / "transcript.json"
            output_text = destination / "transcript.txt"
            if (
                destination.is_symlink()
                or checkpoint["ordinal"] != segment.ordinal
                or checkpoint["audio_sha256"] != input_sha
                or output_json.is_symlink()
                or output_text.is_symlink()
                or sha256_file(output_json) != checkpoint["json_sha256"]
                or sha256_file(output_text) != checkpoint["text_sha256"]
            ):
                raise AudioError("保存済みの文字起こしが音声または検証情報と一致しません．")
        except (OSError, ValueError, KeyError, TypeError) as error:
            if isinstance(error, AudioError):
                raise
            raise AudioError("保存済みの文字起こしを検証できません．") from None
        return {"directory": destination.name, **checkpoint}


def _transcript(
    recognized: Recognition,
    mode: InferenceMode,
    split: SplitArtifacts,
    segment: AudioSegment,
    input_sha: str,
    meeting_id: str,
) -> dict:
    audio_start = Decimal(split.manifest["plan"]["audio_start_sec"])
    sample = Decimal(1) / split.sample_rate
    origin = audio_start + Decimal(segment.start_sample) / split.sample_rate
    limit = min(
        segment.end_sec - origin,
        Decimal(segment.end_sample - segment.start_sample) / split.sample_rate,
    )
    utterances = []
    previous_end = Decimal(0)
    for unit in recognized.utterances:
        try:
            start, raw_end = Decimal(str(unit.start)), Decimal(str(unit.end))
            end = min(raw_end, limit)
            if (
                not start.is_finite()
                or not raw_end.is_finite()
                or not previous_end <= start < end
                or raw_end - limit > _WHISPER_TIMESTAMP_STEP + sample
            ):
                raise ValueError
        except (ValueError, InvalidOperation):
            raise AudioError("文字起こしの時刻が音声区間または発言順序と整合しません．") from None
        utterance = {
            "start_sec": float(start),
            "end_sec": float(end),
            "recording_start_sec": float(origin + start),
            "recording_end_sec": float(origin + end),
            "text": unit.text,
        }
        if raw_end != end:
            utterance["asr_end_sec"] = float(raw_end)
        utterances.append(utterance)
        previous_end = end
    return {
        "meeting_id": meeting_id,
        "ordinal": segment.ordinal,
        "presenter_id": segment.presenter_id,
        "presenter_name": segment.presenter_name,
        "recording_start_sec": float(segment.start_sec),
        "recording_end_sec": float(segment.end_sec),
        "audio_start_in_recording_sec": float(origin),
        "audio_sha256": input_sha,
        "detected_language": recognized.language,
        "device": mode.device,
        "compute_type": mode.compute_type,
        "batch_size": mode.batch_size,
        "segments": utterances,
    }
