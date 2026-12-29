"""FFmpeg and ffprobe adapter for local MP4/M4A recordings."""

import json
import subprocess
import wave
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .boundaries import AudioError, AudioSegment, AudioTimeline


class FFmpeg:
    def __init__(
        self, timeout_sec: int, *, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe"
    ) -> None:
        self.timeout_sec = timeout_sec
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe

    def _run(self, command: list[str], *, capture_output: bool = False) -> bytes:
        try:
            result = subprocess.run(
                command,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self.timeout_sec,
            )
        except FileNotFoundError:
            raise AudioError("ffmpeg と ffprobe を実行できるようにしてください．") from None
        except subprocess.TimeoutExpired:
            raise AudioError("音声の検証または分割がタイムアウトしました．") from None
        except subprocess.CalledProcessError:
            raise AudioError("音声の検証または分割に失敗しました．") from None
        return result.stdout or b""

    def probe(self, source: Path) -> AudioTimeline:
        output = self._run(
            [
                self.ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-enable_drefs",
                "0",
                "-select_streams",
                "a",
                "-show_entries",
                "format=start_time,duration:stream=index,start_time,duration",
                "-of",
                "json",
                str(source.resolve()),
            ],
            capture_output=True,
        )
        try:
            document = json.loads(output)
            streams = document["streams"]
            if len(streams) != 1:
                raise AudioError("録音には音声トラックが1本必要です．")
            stream = streams[0]
            container = document["format"]
            duration = Decimal(container["duration"])
            audio_duration = Decimal(stream["duration"])
            audio_start = Decimal(stream["start_time"]) - Decimal(container["start_time"])
            stream_index = int(stream["index"])
            if not all(value.is_finite() for value in (duration, audio_duration, audio_start)):
                raise ValueError
            if duration <= 0 or audio_duration <= 0 or not 0 <= audio_start < duration:
                raise ValueError
        except AudioError:
            raise
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise AudioError("録音の音声トラックや有効な再生時間を確認できません．") from None
        return AudioTimeline(stream_index, duration, audio_start, audio_duration)

    def decode(self, source: Path, destination: Path, stream_index: int, sample_rate: int) -> int:
        self._run(
            [
                self.ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-n",
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-enable_drefs",
                "0",
                "-err_detect",
                "explode",
                "-i",
                str(source.resolve()),
                "-map",
                f"0:{stream_index}",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-c:a",
                "pcm_s16le",
                str(destination),
            ]
        )
        return wave_frames(destination, sample_rate)

    def split(
        self, source: Path, destination: Path, segment: AudioSegment, sample_rate: int
    ) -> None:
        seek_seconds, start_sample = divmod(segment.start_sample, sample_rate)
        samples = segment.end_sample - segment.start_sample
        end_sample = start_sample + samples
        self._run(
            [
                self.ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-xerror",
                "-n",
                "-protocol_whitelist",
                "file",
                "-ss",
                str(seek_seconds),
                "-i",
                str(source),
                "-af",
                f"atrim=start_sample={start_sample}:end_sample={end_sample},asetpts=PTS-STARTPTS",
                "-c:a",
                "pcm_s16le",
                str(destination),
            ]
        )
        if wave_frames(destination, sample_rate) != samples:
            raise AudioError("分割した音声の長さが指定した境界と一致しません．")


def wave_frames(path: Path, sample_rate: int) -> int:
    try:
        with wave.open(str(path), "rb") as wav:
            frames = wav.getnframes()
            if (
                wav.getnchannels() != 1
                or wav.getsampwidth() != 2
                or wav.getframerate() != sample_rate
                or wav.getcomptype() != "NONE"
                or frames <= 0
                or path.stat().st_size < 44 + 2 * frames
            ):
                raise AudioError("WAVの音声形式または長さが正しくありません．")
            return frames
    except (OSError, EOFError, wave.Error):
        raise AudioError("分割用のWAVを読み込めません．") from None
