"""Paramiko connections and recording reads with explicit host-key verification."""

import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from paramiko import RejectPolicy, SFTPAttributes, SFTPClient, SSHClient
from paramiko.sftp_file import SFTPFile

from ..settings import SettingsError
from .source import SourceFile, is_file_name


@dataclass(frozen=True)
class SFTPSettings:
    host: str
    port: int
    username: str
    key_path: Path
    known_hosts: Path
    recordings_dir: PurePosixPath


def load_sftp_settings(root: Path, env: dict[str, str | None]) -> SFTPSettings:
    names = (
        "GABOR_HOST",
        "GABOR_USERNAME",
        "GABOR_SSH_KEY_PATH",
        "GABOR_KNOWN_HOSTS_PATH",
        "GABOR_RECORDINGS_DIR",
    )
    values = {name: (env.get(name) or "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SettingsError(f"SFTPの設定が未指定です（{', '.join(missing)}）．")
    try:
        port = int(env.get("GABOR_PORT") or "22")
    except ValueError:
        raise SettingsError("GABOR_PORT に有効なポート番号を指定してください．") from None
    if not 1 <= port <= 65535:
        raise SettingsError("GABOR_PORT に有効なポート番号を指定してください．")
    directory = PurePosixPath(values["GABOR_RECORDINGS_DIR"])
    if not directory.is_absolute() or ".." in directory.parts:
        raise SettingsError("GABOR_RECORDINGS_DIR に絶対パスを指定してください．")
    return SFTPSettings(
        values["GABOR_HOST"],
        port,
        values["GABOR_USERNAME"],
        root / Path(values["GABOR_SSH_KEY_PATH"]).expanduser(),
        root / Path(values["GABOR_KNOWN_HOSTS_PATH"]).expanduser(),
        directory,
    )


class SFTPRecordingSource:
    def __init__(self, client: SFTPClient, directory: PurePosixPath) -> None:
        self.client = client
        self.directory = directory

    def _path(self, name: str) -> str:
        if not is_file_name(name):
            raise ValueError("録音ファイル名が不正です．")
        return str(self.directory / name)

    def list_files(self) -> list[SourceFile]:
        files = (
            self._file(self._path(entry.filename), entry)
            for entry in self.client.listdir_attr(str(self.directory))
            if is_file_name(entry.filename)
        )
        return [file for file in files if file is not None]

    def stat_file(self, name: str) -> SourceFile | None:
        path = self._path(name)
        try:
            return self._file(path, self.client.lstat(path))
        except FileNotFoundError:
            return None

    def open_file(self, name: str) -> SFTPFile:
        return self.client.open(self._path(name), "rb")

    @staticmethod
    def _file(path: str, info: SFTPAttributes) -> SourceFile | None:
        if (
            info.st_mode is None
            or not stat.S_ISREG(info.st_mode)
            or info.st_size is None
            or info.st_mtime is None
        ):
            return None
        return SourceFile(path, info.st_size, int(info.st_mtime * 1_000_000_000))


@contextmanager
def open_sftp(settings: SFTPSettings) -> Iterator[SFTPClient]:
    with SSHClient() as ssh:
        ssh.load_host_keys(str(settings.known_hosts))
        ssh.set_missing_host_key_policy(RejectPolicy())
        ssh.connect(
            hostname=settings.host,
            port=settings.port,
            username=settings.username,
            key_filename=str(settings.key_path),
            allow_agent=False,
            look_for_keys=False,
            timeout=15,
            banner_timeout=15,
            auth_timeout=15,
        )
        with ssh.open_sftp() as sftp:
            sftp.get_channel().settimeout(30)
            yield sftp


@contextmanager
def connect_sftp(settings: SFTPSettings) -> Iterator[SFTPRecordingSource]:
    with open_sftp(settings) as sftp:
        yield SFTPRecordingSource(sftp, settings.recordings_dir)
