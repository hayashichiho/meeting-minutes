"""Publish and verify a versioned gabor archive without overwriting existing files."""

import stat
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from functools import partial
from hashlib import sha256
from pathlib import Path, PurePosixPath
from uuid import uuid4

from paramiko import SFTPClient

from ..settings import SettingsError
from .sftp import load_sftp_settings, open_sftp


def load_archive(root: Path, env: dict[str, str | None]) -> "SFTPArchive":
    remote = PurePosixPath((env.get("GABOR_OUTPUT_DIR") or "").strip())
    sftp = load_sftp_settings(root, env)
    if not remote.is_absolute() or ".." in remote.parts:
        raise SettingsError("GABOR_OUTPUT_DIR に gabor 上の絶対パスを指定してください．")
    if remote == sftp.recordings_dir or remote.is_relative_to(sftp.recordings_dir):
        raise SettingsError("GABOR_OUTPUT_DIR は録音監視フォルダと分けてください．")
    return SFTPArchive(partial(open_sftp, sftp), remote)


def hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {name: sha256(data).hexdigest() for name, data in files.items()}


def _parents(files: dict) -> list[str]:
    return sorted(
        {
            str(parent)
            for name in files
            for parent in PurePosixPath(name).parents
            if parent != PurePosixPath(".")
        },
        key=lambda path: (path.count("/"), path),
    )


class SFTPArchive:
    def __init__(
        self, session: Callable[[], AbstractContextManager[SFTPClient]], directory: PurePosixPath
    ) -> None:
        self.session = session
        self.directory = directory

    @staticmethod
    def _directory(client: SFTPClient, path: PurePosixPath, *, create: bool = False) -> None:
        try:
            mode = client.lstat(str(path)).st_mode
        except FileNotFoundError:
            if not create:
                raise
            client.mkdir(str(path), mode=0o770)
            mode = client.lstat(str(path)).st_mode
        if mode is None or not stat.S_ISDIR(mode):
            raise OSError("保存先フォルダを確認できません．")

    @staticmethod
    def _read(client: SFTPClient, path: PurePosixPath, expected: str) -> bytes:
        mode = client.lstat(str(path)).st_mode
        if mode is None or not stat.S_ISREG(mode):
            raise OSError("保存済みのファイル形式が不正です．")
        with client.open(str(path), "rb") as file:
            data = file.read()
        if sha256(data).hexdigest() != expected:
            raise OSError("gabor 上のファイルの SHA-256 が一致しません．")
        return data

    def _verify(
        self, client: SFTPClient, directory: PurePosixPath, expected: dict[str, str]
    ) -> None:
        self._directory(client, directory.parent)
        self._directory(client, directory)
        for parent in _parents(expected):
            self._directory(client, directory / parent)
        for name, digest in expected.items():
            self._read(client, directory / name, digest)

    def publish(self, meeting_id: str, revision: str, files: dict[str, bytes]) -> str:
        target = self.directory / meeting_id / revision
        expected = hashes(files)
        with self.session() as client:
            self._directory(client, self.directory)
            self._directory(client, target.parent, create=True)
            try:
                client.lstat(str(target))
            except FileNotFoundError:
                self._upload(client, target, files, expected)
            self._verify(client, target, expected)
        return str(target)

    def _upload(
        self,
        client: SFTPClient,
        target: PurePosixPath,
        files: dict[str, bytes],
        expected: dict[str, str],
    ) -> None:
        stage = target.parent / f".upload-{uuid4().hex}"
        client.mkdir(str(stage), mode=0o770)
        try:
            for parent in _parents(files):
                client.mkdir(str(stage / parent), mode=0o770)
            for name, data in files.items():
                with client.open(str(stage / name), "wb") as output:
                    output.write(data)
            self._verify(client, stage, expected)
            try:
                # Standard SFTP rename requires the destination to be absent.
                client.rename(str(stage), str(target))
            except OSError:
                self._verify(client, target, expected)
        finally:
            for name in files:
                with suppress(OSError):
                    client.remove(str(stage / name))
            for parent in reversed(_parents(files)):
                with suppress(OSError):
                    client.rmdir(str(stage / parent))
            with suppress(OSError):
                client.rmdir(str(stage))

    def _location(self, location: str) -> PurePosixPath:
        path = PurePosixPath(location)
        if path.parent.parent != self.directory or ".." in path.parts:
            raise OSError("gabor 上の保存先が現在の設定と一致しません．")
        return path

    def verify(self, location: str, expected: dict[str, str]) -> None:
        with self.session() as client:
            self._verify(client, self._location(location), expected)

    def read_draft(self, location: str, expected: str) -> str:
        with self.session() as client:
            directory = self._location(location)
            self._directory(client, directory.parent)
            self._directory(client, directory)
            return self._read(client, directory / "draft.md", expected).decode("utf-8")
