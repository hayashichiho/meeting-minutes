"""Observe candidate files and stage a uniquely matched recording for validation."""

import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from ..settings import StorageSettings
from .source import RecordingSource, SourceFile, is_file_name
from .store import Recording, RecordingConflict, RecordingStore

_CHUNK_SIZE = 1024 * 1024


class DiscoveryStatus(StrEnum):
    WAITING_FILE = "WAITING_FILE"
    WAITING_STABLE = "WAITING_STABLE"
    PENDING_MEDIA_VALIDATION = "PENDING_MEDIA_VALIDATION"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class DiscoveryResult:
    meeting_id: str
    status: DiscoveryStatus
    detail: str = ""
    recording: Recording | None = None


class SourceChanged(OSError):
    """The recording changed or disappeared during transfer."""


class RecordingDiscovery:
    def __init__(self, store: RecordingStore, work_dir: Path, settings: StorageSettings) -> None:
        self.store = store
        self.directory = work_dir.resolve() / "recordings"
        self.settings = settings
        self.observations: dict[SourceFile, int] = {}

    def assign(self, meeting_id: str, file_name: str) -> None:
        if (
            not is_file_name(file_name)
            or PurePosixPath(file_name).suffix.lower() not in self.settings.extensions
        ):
            raise RecordingConflict("監視フォルダ内の対応形式のファイル名を指定してください．")
        self.store.assign(meeting_id, file_name)

    def scan(self, source: RecordingSource) -> list[DiscoveryResult]:
        files = self._list(source)
        self.observations = {
            file: min(self.observations.get(file, 0) + 1, self.settings.stable_observations)
            for file in files
        }
        assignments = self.store.assignments()
        return [
            self._discover(meeting_id, source, files, assignments)
            for meeting_id in self.store.waiting_meeting_ids()
        ]

    def _list(self, source: RecordingSource) -> list[SourceFile]:
        return [file for file in source.list_files() if file.suffix in self.settings.extensions]

    @staticmethod
    def _matches(
        meeting_id: str, files: list[SourceFile], assignments: dict[str, str]
    ) -> list[SourceFile]:
        explicit = assignments.get(meeting_id)
        if explicit is not None:
            return [file for file in files if file.name == explicit]
        reserved = set(assignments.values())
        return [
            file
            for file in files
            if file.name not in reserved and PurePosixPath(file.name).stem == meeting_id
        ]

    def _discover(
        self,
        meeting_id: str,
        source: RecordingSource,
        files: list[SourceFile],
        assignments: dict[str, str],
    ) -> DiscoveryResult:
        matches = self._matches(meeting_id, files, assignments)
        prior = self.store.get(meeting_id)
        try:
            if len(matches) > 1:
                raise RecordingConflict(
                    "複数の録音候補があります．対象ファイルを指定してください．"
                )
            if not matches:
                if prior is not None:
                    raise RecordingConflict("取得済みの録音が監視先に見つかりません．")
                return DiscoveryResult(meeting_id, DiscoveryStatus.WAITING_FILE)

            candidate = matches[0]
            if prior is not None and prior.source != candidate:
                raise RecordingConflict("取得済みの録音からファイルが差し替えられています．")
            if prior is not None and prior.local_path.exists():
                local_info = prior.local_path.lstat()
                if (
                    not stat.S_ISREG(local_info.st_mode)
                    or local_info.st_size != candidate.size_bytes
                ):
                    raise RecordingConflict("取得済みのローカルファイルの状態を確認してください．")
                return DiscoveryResult(
                    meeting_id, DiscoveryStatus.PENDING_MEDIA_VALIDATION, recording=prior
                )
            if candidate.size_bytes <= 0 or (
                self.observations[candidate] < self.settings.stable_observations
            ):
                return DiscoveryResult(meeting_id, DiscoveryStatus.WAITING_STABLE)

            recording = self._stage(source, meeting_id, candidate, assignments, prior)
        except SourceChanged:
            self.observations.pop(candidate, None)
            return DiscoveryResult(
                meeting_id, DiscoveryStatus.WAITING_STABLE, "取得中に録音が変化しました．"
            )
        except RecordingConflict as exc:
            return DiscoveryResult(meeting_id, DiscoveryStatus.NEEDS_REVIEW, str(exc))
        return DiscoveryResult(
            meeting_id, DiscoveryStatus.PENDING_MEDIA_VALIDATION, recording=recording
        )

    def _stage(
        self,
        source: RecordingSource,
        meeting_id: str,
        candidate: SourceFile,
        assignments: dict[str, str],
        prior: Recording | None,
    ) -> Recording:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, suffix=".part", delete=False) as out:
            temp_path = Path(out.name)
            try:
                digest = self._copy(source, candidate, out)
                out.flush()
                os.fsync(out.fileno())
                destination = self.directory / f"{digest}{candidate.suffix}"
                recording = Recording(meeting_id, candidate, digest, destination)
                if prior is not None and prior != recording:
                    raise RecordingConflict("取得済みの録音と再取得したデータが一致しません．")
                if self._matches(meeting_id, self._list(source), assignments) != [candidate]:
                    raise SourceChanged()
                out.close()
                try:
                    os.link(temp_path, destination)
                except FileExistsError:
                    if not stat.S_ISREG(destination.lstat().st_mode):
                        raise RecordingConflict("取得先に既存のファイルがあります．") from None
                    with destination.open("rb") as staged:
                        if file_digest(staged, "sha256").hexdigest() != digest:
                            raise RecordingConflict(
                                "取得先に内容が異なる既存ファイルがあります．"
                            ) from None
                return self.store.record(recording, assignments.get(meeting_id))
            finally:
                out.close()
                temp_path.unlink(missing_ok=True)

    @staticmethod
    def _copy(source: RecordingSource, candidate: SourceFile, out: BinaryIO) -> str:
        checksum = sha256()
        remaining = candidate.size_bytes
        try:
            if source.stat_file(candidate.name) != candidate:
                raise SourceChanged()
            with source.open_file(candidate.name) as stream:
                while chunk := stream.read(min(_CHUNK_SIZE, remaining + 1)):
                    if len(chunk) > remaining:
                        raise SourceChanged()
                    out.write(chunk)
                    checksum.update(chunk)
                    remaining -= len(chunk)
            if remaining or source.stat_file(candidate.name) != candidate:
                raise SourceChanged()
        except FileNotFoundError:
            raise SourceChanged() from None
        return checksum.hexdigest()
