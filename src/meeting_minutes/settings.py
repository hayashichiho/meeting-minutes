"""Local settings and presenter directory."""

import csv
import math
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

from .meetings import Presenter

_SettingValue = TypeVar("_SettingValue", str, bool, int, list)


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


@dataclass(frozen=True)
class StorageSettings:
    poll_interval_sec: int
    stable_observations: int
    extensions: tuple[str, ...]


@dataclass(frozen=True)
class AudioSettings:
    sample_rate: int
    include_prelude: bool
    media_timeout_sec: int


@dataclass(frozen=True)
class ASRSettings:
    model: str
    device: str
    compute_type: str
    batch_size: int
    language: str
    vad_filter: bool
    allow_cpu_fallback: bool
    prompt_max_tokens: int
    vocabulary_path: Path


@dataclass(frozen=True)
class MinutesSettings:
    timeout_sec: int
    temperature: float
    max_attempts: int
    vocabulary_path: Path
    template_path: Path
    system_prompt_path: Path


def _get_value(
    config: dict, section: str, key: str, expected_type: type[_SettingValue]
) -> _SettingValue:
    table = config.get(section)
    value = table.get(key) if isinstance(table, dict) else None
    if type(value) is not expected_type or (isinstance(value, str) and not value.strip()):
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


def _load_toml(root: Path) -> dict:
    try:
        with (root / "config/settings.toml").open("rb") as file:
            return tomllib.load(file)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError("config/settings.toml を読み込めません．") from exc


def load_settings(project_root: Path) -> Settings:
    """Load local settings, resolving relative paths from the project root."""
    root = project_root.resolve()
    config = _load_toml(root)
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


def load_storage_settings(project_root: Path) -> StorageSettings:
    config = _load_toml(project_root)
    interval = _get_value(config, "storage", "poll_interval_sec", int)
    observations = _get_value(config, "storage", "stable_observations", int)
    formats = _get_value(config, "storage", "extensions", list)
    if interval < 1 or observations < 2:
        raise SettingsError("storageの監視間隔は1秒以上，安定確認回数は2回以上です．")
    if not formats or any(
        not isinstance(ext, str) or ext.lower() not in {".m4a", ".mp4"} for ext in formats
    ):
        raise SettingsError("storage.extensions には .m4a または .mp4 を指定してください．")
    return StorageSettings(interval, observations, tuple(ext.lower() for ext in formats))


def load_audio_settings(project_root: Path) -> AudioSettings:
    config = _load_toml(project_root)
    sample_rate = _get_value(config, "transcription", "sample_rate", int)
    config["transcription"].setdefault("include_prelude", False)
    config["transcription"].setdefault("media_timeout_sec", 1800)
    include_prelude = _get_value(config, "transcription", "include_prelude", bool)
    timeout = _get_value(config, "transcription", "media_timeout_sec", int)
    if sample_rate < 1 or timeout < 1:
        raise SettingsError("音声のサンプルレートと処理タイムアウトは正の値を指定してください．")
    return AudioSettings(sample_rate, include_prelude, timeout)


def load_asr_settings(project_root: Path) -> ASRSettings:
    config = _load_toml(project_root)
    model = _get_value(config, "transcription", "model", str)
    device = _get_value(config, "transcription", "device", str)
    batch = _get_value(config, "transcription", "batch_size", int)
    workers = _get_value(config, "transcription", "max_gpu_workers", int)
    config["transcription"].setdefault("prompt_max_tokens", 100)
    prompt_max_tokens = _get_value(config, "transcription", "prompt_max_tokens", int)
    if model != "large-v3" or device not in {"cpu", "cuda"}:
        raise SettingsError("文字起こしには large-v3 と cpu または cuda を指定してください．")
    if batch < 1 or workers != 1 or not 0 <= prompt_max_tokens <= 223:
        raise SettingsError("バッチサイズは1以上，GPUワーカー数は1，プロンプト上限は0〜223です．")
    return ASRSettings(
        model,
        device,
        _get_value(config, "transcription", "compute_type", str),
        batch,
        _get_value(config, "transcription", "language", str),
        _get_value(config, "transcription", "vad_filter", bool),
        _get_value(config, "transcription", "allow_cpu_fallback", bool),
        prompt_max_tokens,
        project_root.resolve() / _get_value(config, "files", "vocabulary", str),
    )


def load_minutes_settings(project_root: Path) -> MinutesSettings:
    root = project_root.resolve()
    config = _load_toml(root)
    attempts = _get_value(config, "llm", "max_attempts", int)
    timeout = _get_value(config, "llm", "timeout_sec", int)
    temperature = config["llm"].get("temperature")
    if (
        type(temperature) not in (int, float)
        or not math.isfinite(temperature)
        or not 0 <= temperature <= 2
    ):
        raise SettingsError("llm.temperature は0以上2以下の数値を指定してください．")
    if timeout < 1 or attempts < 1:
        raise SettingsError("LLMのタイムアウトと試行上限は1以上を指定してください．")
    return MinutesSettings(
        timeout,
        float(temperature),
        attempts,
        root / _get_value(config, "files", "vocabulary", str),
        root / _get_value(config, "files", "minutes_template", str),
        root / _get_value(config, "files", "llm_system_prompt", str),
    )


def load_draft_posting(project_root: Path) -> bool:
    config = _load_toml(project_root)
    if _get_value(config, "slack", "auto_post_final", bool):
        raise SettingsError("slack.auto_post_final は false に設定してください．")
    return _get_value(config, "slack", "auto_post_drafts", bool)


def load_environment(project_root: Path) -> dict[str, str | None]:
    return {**dotenv_values(project_root / ".env", interpolate=False), **os.environ}


def runtime_dry_run(settings: Settings, env: dict[str, str | None]) -> bool:
    value = (env.get("MEETING_MINUTES_DRY_RUN") or "").strip().lower()
    if not value:
        return settings.dry_run
    if value not in {"true", "false"}:
        raise SettingsError("MEETING_MINUTES_DRY_RUN に true または false を指定してください．")
    return value == "true"
