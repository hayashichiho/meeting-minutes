"""Authenticated, bounded Open WebUI client and injectable transport."""

import json
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..settings import MinutesSettings, SettingsError


class MinutesError(ValueError):
    """The input or generated minutes cannot safely be used."""


@dataclass(frozen=True)
class OpenWebUISettings:
    base_url: str
    api_key: str = field(repr=False)
    model: str = "qwen3-coder:30b"

    @classmethod
    def from_environment(cls, env: dict[str, str | None]) -> "OpenWebUISettings":
        url = (env.get("OPENWEBUI_BASE_URL") or "").strip()
        key = (env.get("OPENWEBUI_API_KEY") or "").strip()
        model = (env.get("OPENWEBUI_MODEL") or cls.model).strip()
        allow_http = (env.get("ALLOW_INSECURE_OPENWEBUI_HTTP") or "false").strip().lower()
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise SettingsError("OPENWEBUI_BASE_URL が不正です．") from None
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or not parsed.path.rstrip("/").endswith("/api")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or port == 0
            or any(char.isspace() for char in url)
        ):
            raise SettingsError("OPENWEBUI_BASE_URL に Open WebUI の /api を指定してください．")
        if parsed.scheme == "http" and allow_http != "true":
            raise SettingsError("HTTP 接続には管理者の許可と明示設定が必要です．")
        if not key or not model or "\r" in key or "\n" in key:
            raise SettingsError("Open WebUI の API キーとモデルを設定してください．")
        return cls(url.rstrip("/"), key, model)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OpenWebUI:
    def __init__(
        self,
        connection: OpenWebUISettings,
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
            "Authorization": f"Bearer {self.connection.api_key}",
            "Accept": "application/json",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(self.connection.base_url + endpoint, data=body, headers=headers)
        limit = 16 * 1024 * 1024
        for attempt in range(self.settings.max_attempts):
            try:
                with self._open(request, timeout=self.settings.timeout_sec) as response:
                    response_bytes = response.read(limit + 1)
            except HTTPError as exc:
                exc.close()
                status = exc.code
                retry = status in {408, 429} or 500 <= status < 600
                message = f"Open WebUI が HTTP {status} を返しました．"
            except (URLError, OSError, HTTPException) as exc:
                retry = not isinstance(getattr(exc, "reason", exc), ssl.SSLError)
                message = "Open WebUI との通信に失敗しました．"
            else:
                try:
                    if len(response_bytes) > limit:
                        raise ValueError
                    result = json.loads(response_bytes)
                    if not isinstance(result, dict):
                        raise TypeError
                    return result
                except (TypeError, UnicodeError, ValueError):
                    raise MinutesError("Open WebUI の応答形式が不正です．") from None
            if not retry or attempt + 1 == self.settings.max_attempts:
                raise MinutesError(message) from None
            self._pause(min(2 ** min(attempt, 3), 8))
        raise MinutesError("Open WebUI の試行上限に達しました．")

    def check_model(self) -> None:
        models = self._request("/models").get("data")
        if not isinstance(models, list) or not any(
            isinstance(item, dict) and item.get("id") == self.connection.model for item in models
        ):
            raise MinutesError("Open WebUI から設定されたモデル ID を確認できません．")

    def complete(self, system: str, content: str, max_output_tokens: int) -> str:
        response = self._request(
            "/chat/completions",
            {
                "model": self.connection.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
                "stream": False,
                "temperature": self.settings.temperature,
                "max_tokens": max_output_tokens,
                "tool_ids": [],
            },
        )
        try:
            choice = response["choices"][0]
            message = choice["message"]
            text = message["content"]
            if (
                len(response["choices"]) != 1
                or choice["finish_reason"] != "stop"
                or message.get("tool_calls")
                or message.get("function_call")
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise ValueError
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise MinutesError("Open WebUI の議事録応答が空，未完了，または不正です．") from None
        return text
