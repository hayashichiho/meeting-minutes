"""Read-only source interface and local directory adapter."""

import stat
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol


def is_file_name(name: str) -> bool:
    return bool(
        name
        and name not in {".", ".."}
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
    )


@dataclass(frozen=True)
class SourceFile:
    path: str
    size_bytes: int
    mtime_ns: int

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def suffix(self) -> str:
        return PurePosixPath(self.name).suffix.lower()


class RecordingSource(Protocol):
    def list_files(self) -> list[SourceFile]: ...
    def stat_file(self, name: str) -> SourceFile | None: ...
    def open_file(self, name: str) -> AbstractContextManager[BinaryIO]: ...


class LocalRecordingSource:
    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve()

    def _path(self, name: str) -> Path:
        if not is_file_name(name) or ":" in name:
            raise ValueError("録音ファイル名が不正です．")
        return self.directory / name

    def list_files(self) -> list[SourceFile]:
        files = (
            self.stat_file(path.name)
            for path in self.directory.iterdir()
            if is_file_name(path.name) and ":" not in path.name
        )
        return [file for file in files if file is not None]

    def stat_file(self, name: str) -> SourceFile | None:
        path = self._path(name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return SourceFile(path.as_posix(), info.st_size, info.st_mtime_ns)

    def open_file(self, name: str) -> AbstractContextManager[BinaryIO]:
        return self._path(name).open("rb")
