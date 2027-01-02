"""Build the verified archive and remove its local staging inputs."""

import re
import stat
from hashlib import sha256
from pathlib import Path
from shutil import rmtree

from ..llm.inputs import canonical, fingerprint
from ..meetings import Meeting
from ..storage.archive import hashes
from ..storage.store import Recording
from ..transcription.artifacts import read_json, sha256_file
from .jobs import PipelineError

_REVISION = re.compile(r"[0-9a-f]{64}")
_PART = re.compile(r"[0-9]{3,}-[0-9]{3,}\.json")
_ORDINAL = re.compile(r"[0-9]{3,}")


def _read(path: Path, expected: str) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode) or path.resolve() != path:
        raise PipelineError("成果物が作業フォルダにある通常ファイルではありません．")
    contents = path.read_bytes()
    if sha256(contents).hexdigest() != expected:
        raise PipelineError("ローカル成果物の SHA-256 が一致しません．")
    return contents


def collect(
    work: Path,
    meeting: Meeting,
    recording: Recording,
    transcript_revision: str,
    draft_revision: str,
) -> dict[str, bytes]:
    transcript_dir = work / "transcripts" / meeting.id / transcript_revision
    minutes_dir = work / "minutes" / meeting.id / draft_revision
    if not all(_REVISION.fullmatch(value) for value in (transcript_revision, draft_revision)):
        raise PipelineError("成果物の版が不正です．")
    transcript = read_json(transcript_dir / "manifest.json")
    minutes = read_json(minutes_dir / "manifest.json")
    if (
        fingerprint(transcript["plan"]) != transcript_revision
        or fingerprint(minutes["plan"]) != draft_revision
        or minutes["plan"]["transcript_revision"] != transcript_revision
        or transcript["plan"]["meeting_id"] != meeting.id
        or minutes["plan"]["meeting_id"] != meeting.id
    ):
        raise PipelineError("文字起こしと議事録の版を照合できません．")
    _read(transcript_dir / "manifest.json", minutes["plan"]["transcript_sha256"])
    files = {"draft.md": _read(minutes_dir / "draft.md", minutes["draft_sha256"])}
    for entry in transcript["segments"]:
        ordinal = entry["directory"]
        if not _ORDINAL.fullmatch(ordinal):
            raise PipelineError("文字起こし区間の保存先が不正です．")
        for extension in ("json", "txt"):
            key = "json_sha256" if extension == "json" else "text_sha256"
            files[f"transcripts/{ordinal}.{extension}"] = _read(
                transcript_dir / ordinal / f"transcript.{extension}", entry[key]
            )
    for entry in minutes["parts"]:
        name = entry["file"].removeprefix("parts/")
        if not _PART.fullmatch(name):
            raise PipelineError("途中要約の保存先が不正です．")
        files[f"parts/{name}"] = _read(minutes_dir / "parts" / name, entry["sha256"])

    metadata = {
        "version": 1,
        "meeting_id": meeting.id,
        "started_at_utc": meeting.started_at_utc.isoformat(),
        "ended_at_utc": meeting.ended_at_utc.isoformat(),
        "recording_start_at_utc": meeting.recording_start_at_utc.isoformat(),
        "offset_source": meeting.offset_source,
        "chair_name": meeting.chair_name,
        "recording": {"sha256": recording.sha256, "size_bytes": recording.source.size_bytes},
        "presentations": [
            {
                "presenter_id": item.presenter_id,
                "presenter_name": item.presenter_name_snapshot,
                "started_at_utc": item.started_at_utc.isoformat(),
                "ended_at_utc": item.ended_at_utc.isoformat(),
            }
            for item in meeting.presentations
        ],
        "transcript": transcript,
        "minutes": minutes,
        "artifacts": hashes(files),
    }
    files["metadata.json"] = canonical(metadata) + b"\n"
    return files


def cleanup(
    work: Path,
    recording: Recording,
    transcript_revision: str,
    draft_revision: str,
    archived: dict[str, str],
) -> None:
    expected = work / "recordings" / f"{recording.sha256}{recording.source.suffix}"
    if recording.local_path != expected or expected.resolve() != expected:
        raise PipelineError("録音の一時保存先を確認できないため片付けを中断しました．")
    if not all(_REVISION.fullmatch(value) for value in (transcript_revision, draft_revision)):
        raise PipelineError("成果物の版が不正です．")
    meeting = recording.meeting_id
    targets = (
        work / "segments" / meeting,
        work / "transcripts" / meeting / transcript_revision,
        work / "minutes" / meeting / draft_revision,
    )
    if any(path.resolve() != path or (path.exists() and not path.is_dir()) for path in targets):
        raise PipelineError("成果物の一時保存先を確認できません．")
    if expected.exists() and (
        not stat.S_ISREG(expected.lstat().st_mode) or sha256_file(expected) != recording.sha256
    ):
        raise PipelineError("録音の一時ファイルが取得時の内容と一致しません．")
    draft = targets[2] / "draft.md"
    if draft.exists():
        _read(draft, archived["draft.md"])
    for name, digest in archived.items():
        if name.startswith("transcripts/"):
            ordinal, extension = _transcript_file(name)
            path = targets[1] / ordinal / f"transcript.{extension}"
        elif name.startswith("parts/"):
            path = targets[2] / name
        else:
            continue
        if path.exists():
            _read(path, digest)
    for path in targets:
        if path.exists():
            rmtree(path)
    expected.unlink(missing_ok=True)


def _transcript_file(name: str) -> tuple[str, str]:
    prefix, _, file = name.partition("/")
    stem, _, extension = file.partition(".")
    if prefix != "transcripts" or not _ORDINAL.fullmatch(stem) or extension not in {"txt", "json"}:
        raise PipelineError("文字起こしの保存先が不正です．")
    return stem, extension
