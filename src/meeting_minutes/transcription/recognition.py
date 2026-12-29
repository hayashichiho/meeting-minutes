"""Backend-neutral speech recognition results and bounded retries."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..settings import ASRSettings
from .boundaries import AudioError


class GPUOutOfMemory(AudioError):
    def __init__(self, *, during_load: bool = False) -> None:
        super().__init__("GPU メモリが不足しました．")
        self.during_load = during_load


@dataclass(frozen=True)
class InferenceMode:
    device: str
    compute_type: str
    batch_size: int


@dataclass(frozen=True)
class Utterance:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Recognition:
    utterances: tuple[Utterance, ...]
    language: str | None


class Recognizer(Protocol):
    def identity(self) -> dict[str, str]: ...
    def recognize(
        self, source: Path, mode: InferenceMode, vocabulary: tuple[str, ...]
    ) -> Recognition: ...


def recognize_with_retry(
    backend: Recognizer,
    source: Path,
    settings: ASRSettings,
    mode: InferenceMode,
    vocabulary: tuple[str, ...],
    report: Callable[[str], None],
) -> tuple[Recognition, InferenceMode]:
    while True:
        try:
            return backend.recognize(source, mode, vocabulary), mode
        except GPUOutOfMemory as error:
            if mode.device != "cuda":
                raise
            if not error.during_load and mode.batch_size > 1:
                mode = InferenceMode("cuda", mode.compute_type, mode.batch_size // 2)
                report(
                    f"GPU メモリ不足のためバッチサイズを {mode.batch_size} に下げて再試行します．"
                )
            elif settings.allow_cpu_fallback:
                mode = InferenceMode("cpu", "int8", 1)
                report("GPU メモリ不足のため設定に従って CPU で再試行します．")
            else:
                raise
