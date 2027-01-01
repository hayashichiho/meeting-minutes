"""Generate and checkpoint one draft from a completed transcript revision."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from ..database import transaction
from ..meeting_store import MeetingStore
from ..settings import MinutesSettings, Settings
from ..storage.source import is_file_name
from ..transcription.artifacts import read_json, sha256_file
from .client import MinutesError
from .inputs import canonical, fingerprint, read_metadata, read_transcript
from .render import render_minutes
from .summarize import (
    Budget,
    chunks,
    merge_notes,
    parse_notes,
    system_message,
    user_message,
    validate_notes,
)


class Completer(Protocol):
    def complete(self, system: str, content: str, max_output_tokens: int) -> str: ...


def _load_text(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise MinutesError("議事録用のテンプレート・指示文・単語集を読み込めません．") from None
    return text


def _checkpoint(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise MinutesError("成果物の保存先が正しくありません．")
    if path.exists():
        if path.read_bytes() != data:
            raise MinutesError("保存済みの議事録成果物が再実行結果と一致しません．")
        return
    with TemporaryDirectory(dir=path.parent, prefix=".minutes-") as tmp:
        staged = Path(tmp) / path.name
        staged.write_bytes(data)
        staged.rename(path)


class MinutesWriter:
    def __init__(
        self,
        meetings: MeetingStore,
        settings: Settings,
        minutes: MinutesSettings,
        budget: Budget,
        client: Completer,
        *,
        model: str,
        endpoint: str,
    ) -> None:
        self.meetings = meetings
        self.settings = settings
        self.minutes = minutes
        self.budget = budget
        self.client = client
        self.model = model
        self.endpoint = endpoint

    def generate(
        self, meeting_id: str, transcript_revision: str, metadata_path: Path | None
    ) -> Path:
        if not is_file_name(meeting_id):
            raise MinutesError("会議 ID が不正です．")
        meeting = self.meetings.get_meeting(meeting_id)
        if meeting is None or meeting.ended_at_utc is None:
            raise MinutesError("終了済みの会議を指定してください．")
        transcript = read_transcript(self.settings.work_dir, meeting, transcript_revision)
        metadata = read_metadata(metadata_path)
        template = _load_text(self.minutes.template_path)
        system = system_message(_load_text(self.minutes.system_prompt_path))
        vocabulary = "\n".join(
            dict.fromkeys(
                line
                for line in map(str.strip, _load_text(self.minutes.vocabulary_path).splitlines())
                if line and not line.startswith("#")
            )
        )
        # Detect template or budget problems before sending any transcript data.
        render_minutes(
            template,
            meeting,
            self.settings.timezone,
            metadata,
            [(section, merge_notes([])) for section in transcript.presentations],
        )
        work = [
            (section, chunks(section, vocabulary, system, self.budget))
            for section in transcript.presentations
        ]
        plan = {
            "version": 1,
            "meeting_id": meeting_id,
            "transcript_revision": transcript.revision,
            "transcript_sha256": transcript.manifest_sha256,
            "meeting_start_at": meeting.started_at_utc.isoformat(),
            "display_timezone": str(self.settings.timezone),
            "metadata_sha256": fingerprint(metadata),
            "template_sha256": fingerprint(template),
            "system_sha256": fingerprint(system),
            "vocabulary_sha256": fingerprint(vocabulary),
            "endpoint": self.endpoint,
            "model": self.model,
            "temperature": self.minutes.temperature,
            "budget": asdict(self.budget),
        }
        if meeting.chair_name is not None:
            plan["chair_sha256"] = fingerprint(meeting.chair_name)
        revision = fingerprint(plan)
        directory = self.settings.work_dir / "minutes" / meeting_id / revision
        parts = directory / "parts"
        parts.mkdir(mode=0o700, parents=True, exist_ok=True)
        with transaction(directory / ".minutes.sqlite3", write=True):
            complete = directory / "manifest.json"
            finished = complete.exists()
            rendered = []
            checkpoints = []
            for section, groups in work:
                notes = []
                for index, sources in enumerate(groups, 1):
                    path = parts / f"{section.ordinal:03d}-{index:03d}.json"
                    content = user_message(section, vocabulary, sources)
                    anchors = [
                        {"id": item.id, "start": item.start, "end": item.end} for item in sources
                    ]
                    prefix = {"request_sha256": fingerprint(content), "sources": anchors}
                    supplied_ids = {item.id for item in sources}
                    semantic_options = {"prelude": section.ordinal == 0}
                    if path.exists():
                        try:
                            saved = read_json(path)
                            if any(saved.get(key) != value for key, value in prefix.items()):
                                raise ValueError
                            result = validate_notes(
                                saved["notes"], supplied_ids, **semantic_options
                            )
                        except (OSError, KeyError, TypeError, ValueError):
                            raise MinutesError("途中の要約を検証できません．") from None
                    else:
                        if finished:
                            raise MinutesError("確定済み議事録の途中要約が見つかりません．")
                        text = self.client.complete(system, content, self.budget.output_tokens)
                        result = parse_notes(text, supplied_ids, **semantic_options)
                        _checkpoint(path, canonical({**prefix, "notes": result}) + b"\n")
                    notes.append(result)
                    checkpoints.append({"file": f"parts/{path.name}", "sha256": sha256_file(path)})
                rendered.append((section, merge_notes(notes)))
            draft = directory / "draft.md"
            output = render_minutes(template, meeting, self.settings.timezone, metadata, rendered)
            _checkpoint(draft, output.encode("utf-8"))
            _checkpoint(
                complete,
                canonical({"plan": plan, "parts": checkpoints, "draft_sha256": sha256_file(draft)})
                + b"\n",
            )
        return draft
