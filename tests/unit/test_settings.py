from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from meeting_minutes.__main__ import main
from meeting_minutes.meetings import Presenter
from meeting_minutes.settings import SettingsError, load_settings

SETTINGS = """
[app]
timezone = "Asia/Tokyo"
dry_run = true
database_path = "var/meetings.sqlite3"
work_dir = "var/work"

[transcription]
model = "large-v3"

[files]
presenters = "config/presenters.csv"
"""
HEADER = "presenter_id,display_name,slack_user_id\n"


def write_config(
    root: Path, *, settings: str = SETTINGS, presenters: str = HEADER + "a,発表者A,\n"
) -> None:
    config = root / "config"
    config.mkdir()
    (config / "settings.toml").write_text(settings, encoding="utf-8")
    (config / "presenters.csv").write_text(presenters, encoding="utf-8")


def test_load_settings_resolves_project_paths(tmp_path: Path) -> None:
    write_config(tmp_path, presenters=HEADER + 'a,"発表者A, Jr.",\nb,発表者B,U000\n')
    settings = load_settings(tmp_path)
    assert settings.timezone == ZoneInfo("Asia/Tokyo")
    assert settings.dry_run is True
    assert settings.database_path == tmp_path / "var/meetings.sqlite3"
    assert settings.work_dir == tmp_path / "var/work"
    assert settings.transcription_model == "large-v3"
    assert settings.presenters == (
        Presenter("a", "発表者A, Jr."),
        Presenter("b", "発表者B", "U000"),
    )


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (SETTINGS.replace("dry_run = true", 'dry_run = "true"'), "app.dry_run"),
        (SETTINGS.replace("Asia/Tokyo", "Invalid/Timezone"), "app.timezone"),
        ("[broken", "config/settings.toml"),
    ],
)
def test_rejects_invalid_settings(tmp_path: Path, settings: str, message: str) -> None:
    write_config(tmp_path, settings=settings)
    with pytest.raises(SettingsError, match=message):
        load_settings(tmp_path)


@pytest.mark.parametrize(
    "presenters",
    [HEADER + "a,A,\na,B,\n", HEADER + "a,A\n", HEADER + "a,A,,extra\n", "a,A,\n"],
)
def test_rejects_invalid_presenter_directory(tmp_path: Path, presenters: str) -> None:
    write_config(tmp_path, presenters=presenters)
    with pytest.raises(SettingsError, match="発表者一覧"):
        load_settings(tmp_path)


def test_main_initializes_local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    main()
    assert (tmp_path / "var/meetings.sqlite3").is_file()
