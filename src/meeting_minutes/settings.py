"""Local settings and presenter directory."""

import csv
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .meetings import Presenter

_SettingValue = TypeVar("_SettingValue", str, bool)


class SettingsError(ValueError):
    """The local settings or presenter directory are invalid."""


@dataclass(frozen=True)
class Settings:
    timezone: ZoneInfo
    dry_run: bool
    database_path: Path
    work_dir: Path
    presenters: tuple[Presenter, ...]
    transcription_model: str


def _get_value(
    config: dict, section: str, key: str, expected_type: type[_SettingValue]
) -> _SettingValue:
    table = config.get(section)
    value = table.get(key) if isinstance(table, dict) else None
    if not isinstance(value, expected_type) or (isinstance(value, str) and not value.strip()):
        raise SettingsError(f"設定項目 {section}.{key} が未指定または不正です．")
    return value


def _load_presenters(path: Path) -> tuple[Presenter, ...]:
    fields = ["presenter_id", "display_name", "slack_user_id"]
    presenters: dict[str, Presenter] = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if reader.fieldnames != fields:
                raise SettingsError("発表者一覧の列名が不正です．")
            for row in reader:
                if None in row or any(row[field] is None for field in fields):
                    raise SettingsError(f"発表者一覧の {reader.line_num} 行目の列数が不正です．")
                presenter_id, name, slack_user_id = (row[field].strip() for field in fields)
                if not presenter_id or not name or presenter_id in presenters:
                    raise SettingsError(
                        f"発表者一覧の {reader.line_num} 行目の ID または名前が不正です．"
                    )
                presenters[presenter_id] = Presenter(presenter_id, name, slack_user_id or None)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise SettingsError("発表者一覧を読み込めません．") from exc
    return tuple(presenters.values())


def load_settings(project_root: Path) -> Settings:
    """Load local settings, resolving relative paths from the project root."""
    root = project_root.resolve()
    try:
        with (root / "config/settings.toml").open("rb") as file:
            config = tomllib.load(file)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError("config/settings.toml を読み込めません．") from exc

    timezone_name = _get_value(config, "app", "timezone", str)
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SettingsError("app.timezone に有効なタイムゾーンを指定してください．") from exc

    return Settings(
        timezone=timezone,
        dry_run=_get_value(config, "app", "dry_run", bool),
        database_path=root / _get_value(config, "app", "database_path", str),
        work_dir=root / _get_value(config, "app", "work_dir", str),
        presenters=_load_presenters(root / _get_value(config, "files", "presenters", str)),
        transcription_model=_get_value(config, "transcription", "model", str),
    )
