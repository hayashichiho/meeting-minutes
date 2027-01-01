"""One bounded Slack notification for a verified draft archive."""

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from . import SLACK_TIMESTAMP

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
    def __init__(self, client: WebClient, channel: str) -> None:
        self.client = client
        self.channel = channel

    def post(self, meeting_id: str, archive: str, draft: str) -> str:
        header = f"AI生成・未確認\n会議 ID {meeting_id}\ngabor 保存先 {archive}\n\n"
        content = draft.removeprefix("AI生成・未確認").lstrip("\n")
        if len(header) + len(content) > 4000:
            suffix = "\n\n（抜粋．全文は gabor の保存先を参照してください．）"
            limit = 4000 - len(header) - len(suffix)
            if limit < 0:
                raise DraftRejected("Slack 投稿用の保存先表記が長すぎます．")
            content = content[:limit] + suffix
        try:
            reply = self.client.chat_postMessage(
                channel=self.channel,
                text=header + content,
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
