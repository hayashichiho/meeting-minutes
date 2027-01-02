"""One bounded Slack notification for a verified draft archive."""

import re

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from ..settings import SettingsError

SLACK_TIMESTAMP = re.compile(r"[0-9]+\.[0-9]{6}")

_DEFINITE_REJECTIONS = {
    "channel_not_found",
    "not_in_channel",
    "is_archived",
    "invalid_auth",
    "not_authed",
    "token_revoked",
    "missing_scope",
    "no_permission",
    "restricted_action",
    "ratelimited",
    "msg_too_long",
    "invalid_arguments",
}


class DraftPostError(ValueError):
    """The Slack delivery could not be confirmed."""


class DraftRejected(DraftPostError):
    """Slack explicitly rejected the request."""


class DraftPoster:
    def __init__(self, client: WebClient, channel: str, *, local_archive: bool = False) -> None:
        self.client = client
        self.channel = channel
        self.local_archive = local_archive

    @classmethod
    def from_environment(
        cls,
        env: dict[str, str | None],
        *,
        local_archive: bool = False,
    ) -> "DraftPoster":
        channel = (env.get("SLACK_DRAFT_CHANNEL_ID") or "").strip()
        token = (env.get("SLACK_BOT_TOKEN") or "").strip()
        if not channel or not token:
            raise SettingsError("Slack の確認用チャンネル ID と Bot トークンを設定してください．")
        return cls(
            WebClient(token=token, timeout=10, retry_handlers=[]),
            channel,
            local_archive=local_archive,
        )

    def post(self, meeting_id: str, archive: str, draft: str, *, reviewed: bool = False) -> str:
        title = "修正版・確認用" if reviewed else "AI生成・未確認"
        location = (
            "全文は Web UI で確認できます．" if self.local_archive else f"gabor 保存先 {archive}"
        )
        header = f"{title}\n会議 ID {meeting_id}\n{location}\n\n"
        content = draft.removeprefix("AI生成・未確認").lstrip("\n")
        if len(header) + len(content) > 4000:
            destination = "Web UI" if self.local_archive else "gabor の保存先"
            suffix = f"\n\n（抜粋．全文は {destination} を参照してください．）"
            limit = 4000 - len(header) - len(suffix)
            if limit < 0:
                raise DraftRejected("Slack 投稿用の保存先表記が長すぎます．")
            content = content[:limit] + suffix
        return self.notify(header + content)

    def notify(self, text: str) -> str:
        try:
            reply = self.client.chat_postMessage(
                channel=self.channel,
                text=text,
                mrkdwn=False,
                parse="none",
                link_names=False,
                unfurl_links=False,
                unfurl_media=False,
            )
        except SlackApiError as error:
            code = error.response.get("error")
            if error.response.get("ok") is False and code in _DEFINITE_REJECTIONS:
                raise DraftRejected(f"Slack が下書き投稿を拒否しました（{code}）．") from None
            raise DraftPostError("Slack 投稿の成否を確認できません．") from None
        timestamp = reply.get("ts")
        if (
            reply.get("ok") is not True
            or reply.get("channel") != self.channel
            or reply.get("split_message_timestamps")
            or not isinstance(timestamp, str)
            or not SLACK_TIMESTAMP.fullmatch(timestamp)
        ):
            raise DraftPostError("Slack 投稿の応答を確認できません．")
        return timestamp
