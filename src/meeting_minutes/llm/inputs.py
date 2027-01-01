"""Read completed ASR results and known meeting metadata."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path

from ..meetings import Meeting
from ..transcription.artifacts import read_json, sha256_file
from .client import MinutesError


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def fingerprint(value: object) -> str:
    return sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class Source:
    id: int
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class PresentationInput:
    ordinal: int
    presenter_id: str | None
    name: str | None
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class Transcript:
    revision: str
    manifest_sha256: str
    presentations: tuple[PresentationInput, ...]


def read_transcript(work_dir: Path, meeting: Meeting, revision: str) -> Transcript:
    if not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise MinutesError("確定済みの文字起こしの版を指定してください．")
    directory = work_dir / "transcripts" / meeting.id / revision
    try:
        manifest_path = directory / "manifest.json"
        manifest = read_json(manifest_path)
        if (
            directory.is_symlink()
            or manifest["plan"]["version"] != 1
            or manifest["plan"]["meeting_id"] != meeting.id
            or fingerprint(manifest["plan"]) != revision
            or meeting.recording_start_at_utc is None
        ):
            raise ValueError
        entries = manifest["segments"]
        expected = (
            [
                (
                    None,
                    None,
                    0.0,
                    (
                        meeting.presentations[0].started_at_utc - meeting.recording_start_at_utc
                    ).total_seconds(),
                )
            ]
            if entries and entries[0]["ordinal"] == 0 and meeting.presentations
            else []
        )
        for item in meeting.presentations:
            expected.append(
                (
                    item.presenter_id,
                    item.presenter_name_snapshot,
                    (item.started_at_utc - meeting.recording_start_at_utc).total_seconds(),
                    (item.ended_at_utc - meeting.recording_start_at_utc).total_seconds(),
                )
            )
        if not meeting.presentations or len(entries) != len(expected):
            raise ValueError
        offset = 0 if entries[0]["ordinal"] == 0 else 1
        presentations = tuple(
            _read_presentation(directory, entry, ordinal, expected_item, meeting.id)
            for ordinal, (entry, expected_item) in enumerate(zip(entries, expected), offset)
        )
        return Transcript(revision, sha256_file(manifest_path), presentations)
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        raise MinutesError("確定済みの文字起こしを会議・発表履歴と照合できません．") from None


def _read_presentation(
    directory: Path,
    entry: dict,
    ordinal: int,
    expected: tuple[str | None, str | None, float, float],
    meeting_id: str,
) -> PresentationInput:
    name = f"{ordinal:03d}"
    if entry["ordinal"] != ordinal or entry["directory"] != name:
        raise ValueError
    folder = directory / name
    path = folder / "transcript.json"
    if folder.is_symlink() or path.is_symlink() or sha256_file(path) != entry["json_sha256"]:
        raise ValueError
    transcript = read_json(path)
    presenter_id, presenter_name, start, end = expected
    actual = (
        transcript["presenter_id"],
        transcript["presenter_name"],
        transcript["recording_start_sec"],
        transcript["recording_end_sec"],
    )
    # Phase 4 labels the optional prelude as その他.
    if ordinal == 0:
        presenter_name = "その他"
    if (
        actual != (presenter_id, presenter_name, start, end)
        or transcript["meeting_id"] != meeting_id
        or transcript["ordinal"] != ordinal
        or transcript["audio_sha256"] != entry["audio_sha256"]
    ):
        raise ValueError
    sources = []
    previous = start
    segments = transcript["segments"]
    if not isinstance(segments, list):
        raise TypeError
    for index, item in enumerate(segments, 1):
        first, last, text = item["recording_start_sec"], item["recording_end_sec"], item["text"]
        if (
            type(first) not in (int, float)
            or type(last) not in (int, float)
            or not isfinite(first)
            or not isfinite(last)
            or not previous <= first < last <= end
            or not isinstance(text, str)
        ):
            raise ValueError
        if text.strip():
            sources.append(Source(index, first, last, text))
        previous = last
    return PresentationInput(ordinal, presenter_id, presenter_name, tuple(sources))


_TEXT_FIELDS = {"meeting_name", "sender_grade", "sender_name", "chair"}
_GROUP_FIELDS = {"attendees", "absentees"}


def single_line(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value.splitlines() == [value]
        and "\x00" not in value
    )


def read_metadata(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = read_json(path)
        if data.keys() - (_TEXT_FIELDS | _GROUP_FIELDS):
            raise ValueError
        for key in data.keys() & _TEXT_FIELDS:
            if not single_line(data[key]):
                raise ValueError
        for key in data.keys() & _GROUP_FIELDS:
            groups = data[key]
            if not isinstance(groups, list) or any(
                not isinstance(group, list)
                or not group
                or not all(single_line(name) for name in group)
                for group in groups
            ):
                raise ValueError
        return data
    except (OSError, ValueError, TypeError):
        raise MinutesError("会議情報の JSON の項目または形式が不正です．") from None
