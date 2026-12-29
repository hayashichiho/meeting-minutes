import tomllib
from pathlib import Path

from meeting_minutes import __version__


def test_version():
    assert __version__ == "0.1.0"


def test_safe_defaults():
    root = Path(__file__).resolve().parents[2]
    with (root / "config" / "settings.toml").open("rb") as file:
        settings = tomllib.load(file)
    assert settings["app"]["dry_run"] is True
    assert settings["slack"]["auto_post_final"] is False
    assert settings["transcription"]["model"] == "large-v3"
    assert settings["storage"]["require_confirmed_recording_start"] is True
