import stat
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock, Mock

import pytest
from paramiko import RejectPolicy, SFTPAttributes

from meeting_minutes.settings import SettingsError
from meeting_minutes.storage import sftp
from meeting_minutes.storage.source import SourceFile


def entry(name: str, mode: int) -> SFTPAttributes:
    result = SFTPAttributes()
    result.filename = name
    result.st_mode = mode
    result.st_size = 3
    result.st_mtime = 100
    return result


def test_sftp_reads_regular_files_and_uses_configured_host_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ssh_context = MagicMock()
    ssh = ssh_context.__enter__.return_value
    client = ssh.open_sftp.return_value.__enter__.return_value
    client.listdir_attr.return_value = [
        entry("file.M4A", stat.S_IFREG),
        entry("link.m4a", stat.S_IFLNK),
        entry("folder.mp4", stat.S_IFDIR),
        entry("../outside.m4a", stat.S_IFREG),
    ]
    client.lstat.return_value = entry("file.M4A", stat.S_IFREG)
    client.open.return_value = BytesIO(b"123")
    monkeypatch.setattr(sftp, "SSHClient", Mock(return_value=ssh_context))
    settings = sftp.load_sftp_settings(
        tmp_path,
        {
            "GABOR_HOST": "sftp.example.invalid",
            "GABOR_PORT": "2222",
            "GABOR_USERNAME": "test-user",
            "GABOR_SSH_KEY_PATH": "example-key",
            "GABOR_KNOWN_HOSTS_PATH": "known_hosts",
            "GABOR_RECORDINGS_DIR": "/recordings",
        },
    )

    with sftp.connect_sftp(settings) as source:
        files = source.list_files()
        assert files == [SourceFile("/recordings/file.M4A", 3, 100_000_000_000)]
        assert source.stat_file("file.M4A") == files[0]
        with source.open_file("file.M4A") as stream:
            assert stream.read() == b"123"
        with pytest.raises(ValueError):
            source.open_file("../outside.m4a")

    ssh.load_host_keys.assert_called_once_with(str(tmp_path / "known_hosts"))
    assert isinstance(ssh.set_missing_host_key_policy.call_args.args[0], RejectPolicy)
    assert ssh.connect.call_args.kwargs["port"] == 2222
    assert ssh.connect.call_args.kwargs["allow_agent"] is False
    assert ssh.connect.call_args.kwargs["look_for_keys"] is False
    client.open.assert_called_once_with("/recordings/file.M4A", "rb")
    ssh_context.__exit__.assert_called_once()


def test_sftp_requires_verified_host_key_settings(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="GABOR_KNOWN_HOSTS_PATH"):
        sftp.load_sftp_settings(tmp_path, {})


def test_disappearing_sftp_file_has_no_metadata() -> None:
    client = Mock()
    client.lstat.side_effect = FileNotFoundError
    source = sftp.SFTPRecordingSource(client, PurePosixPath("/recordings"))
    assert source.stat_file("file.m4a") is None
