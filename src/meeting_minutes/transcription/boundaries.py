"""Convert confirmed UTC boundaries to recording time and audio sample ranges."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from ..meetings import Meeting

_MICROSECOND = timedelta(microseconds=1)


class AudioError(ValueError):
    """The recording or its boundaries cannot be safely used."""


@dataclass(frozen=True)
class RecordingTiming:
    start_at_utc: datetime
    source: str
    confirmed_complete_and_continuous: bool

    @classmethod
    def from_input(
        cls,
        meeting: Meeting,
        *,
        recording_start: str | None,
        offset_seconds: str | None,
        confirmed: bool,
    ) -> "RecordingTiming":
        if (recording_start is None) == (offset_seconds is None):
            raise AudioError("録音開始時刻または会議開始からの差を一方だけ指定してください．")
        if recording_start is not None:
            try:
                start = datetime.fromisoformat(recording_start)
                if start.utcoffset() is None:
                    raise ValueError
                start = start.astimezone(UTC)
            except (ValueError, OverflowError):
                raise AudioError(
                    "録音開始時刻にはタイムゾーン付きの日時を指定してください．"
                ) from None
            return cls(start, "manual_absolute", confirmed)
        if offset_seconds is None or not re.fullmatch(
            r"[+-]?[0-9]+(?:\.[0-9]{1,6})?", offset_seconds
        ):
            raise AudioError("開始時刻の差はマイクロ秒単位までの有限の秒数で指定してください．")
        try:
            offset = Decimal(offset_seconds)
            seconds = int(offset)
            microseconds = int((offset - seconds) * 1_000_000)
            start = meeting.started_at_utc + timedelta(seconds=seconds, microseconds=microseconds)
        except (InvalidOperation, ValueError, OverflowError):
            raise AudioError(
                "開始時刻の差はマイクロ秒単位までの有限の秒数で指定してください．"
            ) from None
        return cls(start.astimezone(UTC), "manual_offset", confirmed)


@dataclass(frozen=True)
class AudioTimeline:
    stream_index: int
    recording_duration_sec: Decimal
    audio_start_sec: Decimal
    audio_duration_sec: Decimal

    @property
    def audio_end_sec(self) -> Decimal:
        return min(self.recording_duration_sec, self.audio_start_sec + self.audio_duration_sec)


@dataclass(frozen=True)
class AudioSegment:
    ordinal: int
    presenter_id: str | None
    presenter_name: str
    start_sec: Decimal
    end_sec: Decimal
    start_sample: int
    end_sample: int

    @property
    def file_name(self) -> str:
        return f"{self.ordinal:03d}.wav"


def _seconds(instant: datetime, recording_start: datetime) -> Decimal:
    return Decimal((instant - recording_start) // _MICROSECOND) / 1_000_000


def build_segments(
    meeting: Meeting,
    timing: RecordingTiming,
    timeline: AudioTimeline,
    sample_rate: int,
    *,
    include_prelude: bool,
) -> tuple[AudioSegment, ...]:
    if not timing.confirmed_complete_and_continuous:
        raise AudioError("録音が完全に到着し，一時停止や分割がないことを確認してください．")
    if timing.start_at_utc.utcoffset() != timedelta(0):
        raise AudioError("録音開始時刻はUTCで指定してください．")
    if meeting.ended_at_utc is None or meeting.ended_at_utc <= meeting.started_at_utc:
        raise AudioError("終了済みで開始・終了時刻が正しい会議を指定してください．")
    if not meeting.presentations:
        raise AudioError("会議に確定済みの発表区間がありません．")

    def segment(
        ordinal: int, presenter_id: str | None, name: str, start: Decimal, end: Decimal
    ) -> AudioSegment:
        if not timeline.audio_start_sec <= start < end <= timeline.audio_end_sec:
            raise AudioError("分割区間の時刻が録音の音声範囲と整合しません．")
        bounds = [
            int(
                ((value - timeline.audio_start_sec) * sample_rate).to_integral_value(
                    rounding=ROUND_CEILING
                )
            )
            for value in (start, end)
        ]
        if bounds[0] == bounds[1]:
            raise AudioError("サンプル境界に換算すると長さがゼロになる区間があります．")
        return AudioSegment(ordinal, presenter_id, name, start, end, *bounds)

    first_start = _seconds(meeting.presentations[0].started_at_utc, timing.start_at_utc)
    segments = []
    if include_prelude and first_start > 0:
        segments.append(segment(0, None, "その他", Decimal(0), first_start))

    expected_start = meeting.presentations[0].started_at_utc
    for ordinal, presentation in enumerate(meeting.presentations, 1):
        start, end = presentation.started_at_utc, presentation.ended_at_utc
        if (
            end is None
            or start < meeting.started_at_utc
            or start != expected_start
            or end > meeting.ended_at_utc
        ):
            raise AudioError("発表履歴と会議の境界が整合しません．")
        segments.append(
            segment(
                ordinal,
                presentation.presenter_id,
                presentation.presenter_name_snapshot,
                _seconds(start, timing.start_at_utc),
                _seconds(end, timing.start_at_utc),
            )
        )
        expected_start = end
    if expected_start != meeting.ended_at_utc:
        raise AudioError("最後の発表区間の終端が会議終了と一致しません．")
    return tuple(segments)
