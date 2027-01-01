"""Authenticated, bounded Gemini API client and injectable transport."""

import json
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..settings import MinutesSettings, SettingsError

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta"
_MODEL_ID = re.compile(r"gemini-[a-zA-Z0-9][a-zA-Z0-9._-]*")


class MinutesError(ValueError):
    """The input or generated minutes cannot safely be used."""


@dataclass(frozen=True)
class GeminiSettings:
    api_key: str = field(repr=False)
    model: str

    @classmethod
    def from_environment(cls, env: dict[str, str | None]) -> "GeminiSettings":
        key = (env.get("GEMINI_API_KEY") or "").strip()
        model = (env.get("GEMINI_MODEL") or "").strip().removeprefix("models/")
        if (
            not key
            or not key.isascii()
            or any(not char.isprintable() or char.isspace() for char in key)
        ):
            raise SettingsError("GEMINI_API_KEY を設定してください．")
        if not _MODEL_ID.fullmatch(model):
            raise SettingsError("GEMINI_MODEL に Gemini API のモデル ID を設定してください．")
        return cls(key, model)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Gemini:
    def __init__(
        self,
        connection: GeminiSettings,
        settings: MinutesSettings,
        *,
        open_request: Callable | None = None,
        pause: Callable[[float], None] = sleep,
    ) -> None:
        self.connection = connection
        self.settings = settings
        self._open = open_request or build_opener(ProxyHandler({}), _NoRedirect()).open
        self._pause = pause

    def _request(self, endpoint: str, payload: dict | None = None) -> dict:
        headers = {
            "X-Goog-Api-Key": self.connection.api_key,
            "Accept": "application/json",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(GEMINI_API_URL + endpoint, data=body, headers=headers)
        limit = 16 * 1024 * 1024
        for attempt in range(self.settings.max_attempts):
            try:
                with self._open(request, timeout=self.settings.timeout_sec) as response:
                    response_bytes = response.read(limit + 1)
            except HTTPError as exc:
                exc.close()
                status = exc.code
                retry = status in {408, 429} or 500 <= status < 600
                message = f"Gemini API が HTTP {status} を返しました．"
            except (URLError, OSError, HTTPException) as exc:
                retry = not isinstance(getattr(exc, "reason", exc), ssl.SSLError)
                message = "Gemini API との通信に失敗しました．"
            else:
                try:
                    if len(response_bytes) > limit:
                        raise ValueError
                    result = json.loads(response_bytes)
                    if not isinstance(result, dict):
                        raise TypeError
                    return result
                except (TypeError, UnicodeError, ValueError):
                    raise MinutesError("Gemini API の応答形式が不正です．") from None
            if not retry or attempt + 1 == self.settings.max_attempts:
                raise MinutesError(message) from None
            self._pause(min(2 ** min(attempt, 3), 8))
        raise MinutesError("Gemini API の試行上限に達しました．")

    def check_model(self) -> None:
        name = f"models/{self.connection.model}"
        model = self._request(f"/{name}")
        methods = model.get("supportedGenerationMethods")
        if (
            model.get("name") != name
            or not isinstance(methods, list)
            or "generateContent" not in methods
        ):
            raise MinutesError("設定した Gemini モデルでテキスト生成を利用できません．")

    def complete(self, system: str, content: str, max_output_tokens: int) -> str:
        response = self._request(
            f"/models/{self.connection.model}:generateContent",
            {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": content}]}],
                "generationConfig": {
                    "temperature": self.settings.temperature,
                    "maxOutputTokens": max_output_tokens,
                    "responseMimeType": "application/json",
                },
            },
        )
        try:
            feedback = response.get("promptFeedback")
            if feedback and feedback.get("blockReason"):
                raise MinutesError("Gemini API が入力をブロックしました．")
            candidates = response["candidates"]
            if not isinstance(candidates, list) or len(candidates) != 1:
                raise ValueError
            candidate = candidates[0]
            reason = candidate.get("finishReason")
            if reason == "MAX_TOKENS":
                raise MinutesError("Gemini API の応答が出力上限で打ち切られました．")
            if reason != "STOP":
                raise ValueError
            parts = candidate["content"]["parts"]
            if not isinstance(parts, list):
                raise TypeError
            visible = []
            for part in parts:
                if not isinstance(part, dict) or part.keys() - {
                    "text",
                    "thought",
                    "thoughtSignature",
                }:
                    raise ValueError
                if part.get("thought") is True:
                    continue
                text = part["text"]
                if not isinstance(text, str):
                    raise TypeError
                visible.append(text)
            result = "".join(visible)
            if not result.strip():
                raise ValueError
        except MinutesError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError):
            raise MinutesError("Gemini API の議事録応答が空，未完了，または不正です．") from None
        return result
