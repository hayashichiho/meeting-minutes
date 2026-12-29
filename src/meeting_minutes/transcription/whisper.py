"""Local faster-whisper adapter, loaded only for actual inference."""

from importlib.metadata import version
from pathlib import Path

from ..settings import ASRSettings
from .artifacts import sha256_file
from .boundaries import AudioError
from .recognition import GPUOutOfMemory, InferenceMode, Recognition, Utterance

_MODEL_FILES = ("config.json", "model.bin", "tokenizer.json")
_ALLOC_ERRORS = ("out of memory", "cuda_error_out_of_memory", "alloc_failed")


class FasterWhisper:
    def __init__(self, settings: ASRSettings, model_dir: Path | None = None) -> None:
        self.settings = settings
        self._model_dir = model_dir
        self._model = None
        self._device: tuple[str, str] | None = None

    def identity(self) -> dict[str, str]:
        try:
            from faster_whisper import download_model
            from packaging.version import Version

            whisper_version = version("faster-whisper")
            if Version(whisper_version) < Version("1.2.1"):
                raise AudioError("faster-whisper 1.2.1 以降を導入してください．")

            directory = self._model_dir
            if directory is None:
                directory = Path(download_model(self.settings.model, local_files_only=True))
            directory = directory.resolve()
            files = [directory / name for name in _MODEL_FILES]
            if not all(path.is_file() for path in files):
                raise AudioError(
                    "ローカルモデルに config.json，model.bin，tokenizer.json が必要です．"
                )
            files.extend(
                directory / name
                for name in ("preprocessor_config.json", "vocabulary.json")
                if (directory / name).is_file()
            )
            identity = {path.name: sha256_file(path) for path in files}
            identity["faster-whisper"] = whisper_version
            identity["ctranslate2"] = version("ctranslate2")
        except AudioError:
            raise
        except ImportError:
            raise AudioError("ASR オプションの依存関係を導入してください．") from None
        except (OSError, RuntimeError, ValueError):
            raise AudioError(
                "ローカルの large-v3 モデルまたはキャッシュを確認してください．"
            ) from None
        self._model_dir = directory
        return identity

    def _load(self, mode: InferenceMode):
        from faster_whisper import WhisperModel

        if self._model_dir is None:
            raise AudioError("ローカルモデルを確認してから文字起こししてください．")
        device = (mode.device, mode.compute_type)
        if self._model is None or device != self._device:
            self._model = None
            self._model = WhisperModel(
                str(self._model_dir),
                device=mode.device,
                compute_type=mode.compute_type,
                num_workers=1,
                local_files_only=True,
            )
            self._device = device
        return self._model

    def _prompt(self, model, vocabulary: tuple[str, ...]) -> str | None:
        prompt = ""
        for term in vocabulary:
            candidate = f"{prompt}, {term}" if prompt else term
            tokens = model.hf_tokenizer.encode(" " + candidate, add_special_tokens=False).ids
            if len(tokens) > self.settings.prompt_max_tokens:
                break
            prompt = candidate
        return prompt or None

    def recognize(
        self, source: Path, mode: InferenceMode, vocabulary: tuple[str, ...]
    ) -> Recognition:
        from faster_whisper import BatchedInferencePipeline

        loading = True
        try:
            model = self._load(mode)
            loading = False
            options = {
                "language": None if self.settings.language == "auto" else self.settings.language,
                "task": "transcribe",
                "vad_filter": self.settings.vad_filter,
                "initial_prompt": self._prompt(model, vocabulary),
            }
            if self.settings.vad_filter:
                results, info = BatchedInferencePipeline(model).transcribe(
                    str(source), batch_size=mode.batch_size, **options
                )
            else:
                results, info = model.transcribe(str(source), **options)
            # Inference is lazy. A failure while consuming the iterator invalidates the attempt.
            utterances = tuple(
                Utterance(result.start, result.end, result.text) for result in results
            )
            return Recognition(utterances, info.language if utterances else None)
        except AudioError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            if mode.device == "cuda" and any(
                marker in str(exc).lower() for marker in _ALLOC_ERRORS
            ):
                raise GPUOutOfMemory(during_load=loading) from None
            raise AudioError("faster-whisper の初期化または推論に失敗しました．") from None
