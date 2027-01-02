"""Render structured notes through the repository's minutes template."""

import re
from datetime import tzinfo

from ..meetings import Meeting
from .client import MinutesError
from .inputs import PresentationInput, Source

_TOKENS = re.compile(r"\{\{([^{}\n]+)\}\}")
_BLOCK = re.compile(
    r"<!--\s*発表者ブロック開始[^>]*-->(.*?)<!--\s*発表者ブロック終了[^>]*-->", re.DOTALL
)
_COMMENTS = re.compile(r"<!--.*?-->", re.DOTALL)
_REVIEW = "要確認"
_EMPTY = "特記事項なし"


def _plain(text: str) -> str:
    value = re.sub(r"\s+", " ", text).strip()
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\]~#])", r"\\\1", value)


def _fill(template: str, values: dict[str, str]) -> str:
    try:
        return _TOKENS.sub(lambda match: values[match[1]], template)
    except KeyError:
        raise MinutesError(
            "議事録テンプレートに対応していないプレースホルダーがあります．"
        ) from None


def _groups(groups: list[list[str]] | None, presenters: set[str]) -> str:
    if groups is None:
        return _REVIEW
    return (
        "\n".join(
            "，".join(("*" if name in presenters else "") + _plain(name) for name in group)
            for group in groups
        )
        or "なし"
    )


def _anchor(item: dict, sources: dict[int, Source]) -> str:
    # Preserve the ASR range rather than inventing an exact point within a turn.
    start = min(sources[ref].start for ref in item["source_ids"])
    end = max(sources[ref].end for ref in item["source_ids"])
    return f"［録音 {start:.2f}–{end:.2f} 秒］"


def _items(
    items: list,
    sources: dict[int, Source],
    mark: str,
    fallback: str,
    *,
    qa: bool = False,
    unknown: bool = False,
) -> str:
    lines = []
    for item in items:
        speaker = "（質問者不明）" if unknown else ""
        line = f"{mark}{_plain(item['text'])}{speaker} {_anchor(item, sources)}"
        if qa:
            replies = sorted(item["replies"], key=lambda reply: min(reply["source_ids"]))
            line += "".join(
                f"\n→{_plain(reply['text'])} {_anchor(reply, sources)}" for reply in replies
            )
        lines.append(line)
    return "\n\n".join(lines) or f"{mark}{fallback}"


def _template_parts(template: str) -> tuple[str, str, str]:
    blocks = list(_BLOCK.finditer(template))
    if len(blocks) != 1:
        raise MinutesError("議事録テンプレートには発表者ブロックを1つ指定してください．")
    block = blocks[0]
    prefix, body, suffix = (
        _COMMENTS.sub("", part)
        for part in (
            template[: block.start()],
            block[1],
            template[block.end() :],
        )
    )
    required = {"発表者名", "進捗項目", "展望項目", "質疑項目", "先生項目"}
    if set(_TOKENS.findall(body)) != required or "連絡事項" not in _TOKENS.findall(prefix):
        raise MinutesError("議事録テンプレートに必要な発表・連絡事項の項目がありません．")
    return prefix, body, suffix


def render_minutes(
    template: str,
    meeting: Meeting,
    timezone: tzinfo,
    metadata: dict,
    sections: list[tuple[PresentationInput, dict]],
) -> str:
    prefix, body, suffix = _template_parts(template)
    start = meeting.started_at_utc.astimezone(timezone)
    presenters = {section.name for section, _ in sections if section.presenter_id is not None}
    fields = {
        "年": str(start.year),
        "月": str(start.month),
        "日": str(start.day),
        "開始時刻": start.strftime("%H:%M"),
        "投稿担当者の学年": _plain(metadata.get("sender_grade", _REVIEW)),
        "投稿担当者名": _plain(metadata.get("sender_name", _REVIEW)),
        "司会者名": _plain(meeting.chair_name or metadata.get("chair", _REVIEW)),
        "出席者一覧（グループごとに改行・発表者に*）": _groups(
            metadata.get("attendees"), presenters
        ),
        "欠席者一覧（グループごとに改行）": _groups(metadata.get("absentees"), set()),
    }
    if "meeting_name" in metadata:
        prefix = re.sub(
            r"^名称：[^\n]*",
            lambda _: "名称：" + _plain(metadata["meeting_name"]),
            prefix,
            count=1,
            flags=re.MULTILINE,
        )

    announcements = []
    speech_before_presentations = False
    rendered = []
    for section, notes in sections:
        sources = {record.id: record for record in section.sources}
        if notes["announcements"]:
            announcements.append(_items(notes["announcements"], sources, "・", _EMPTY))
        if section.ordinal == 0:
            speech_before_presentations = bool(sources)
            continue
        fallback = _EMPTY if sources else _REVIEW
        rendered.append(
            _fill(
                body,
                {
                    "発表者名": _plain(section.name or _REVIEW),
                    "進捗項目": _items(notes["progress"], sources, "○", fallback),
                    "展望項目": _items(notes["next_steps"], sources, "・", fallback),
                    "質疑項目": _items(
                        notes["questions"], sources, "・", fallback, qa=True, unknown=True
                    ),
                    "先生項目": _items(notes["faculty"], sources, "・", fallback, qa=True),
                },
            ).strip()
        )

    fields["連絡事項"] = "\n\n".join(announcements) or (
        f"・{_EMPTY}" if speech_before_presentations else f"・{_REVIEW}"
    )
    result = [
        "AI生成・未確認",
        _fill(prefix, fields).strip(),
        *rendered,
        _fill(suffix, fields).strip(),
    ]
    return "\n\n".join(part for part in result if part) + "\n"
