import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from meeting_minutes.llm.client import GEMINI_API_URL, Gemini, GeminiSettings, MinutesError
from meeting_minutes.settings import MinutesSettings, SettingsError

ENV = {"GEMINI_API_KEY": "example-key", "GEMINI_MODEL": "gemini-test"}
SETTINGS = MinutesSettings(20, 0.2, 3, Path(), Path(), Path())


def response(value: dict) -> BytesIO:
    return BytesIO(json.dumps(value).encode())


def candidate(parts: list[dict] | None = None, reason: str = "STOP") -> dict:
    if parts is None:
        parts = [{"text": "{}"}]
    return {"candidates": [{"finishReason": reason, "content": {"parts": parts}}]}


@pytest.mark.parametrize(
    "values",
    [
        {"GEMINI_API_KEY": ""},
        {"GEMINI_API_KEY": "example\ninjected"},
        {"GEMINI_MODEL": ""},
        {"GEMINI_MODEL": "../gemini-test"},
        {"GEMINI_MODEL": "gemini-test:anotherMethod"},
    ],
)
def test_rejects_missing_or_invalid_connection_settings(values: dict) -> None:
    with pytest.raises(SettingsError):
        GeminiSettings.from_environment({**ENV, **values})


def test_generation_uses_fixed_https_endpoint_and_safe_request_settings() -> None:
    env = {**ENV, "GEMINI_MODEL": "models/gemini-test", "GEMINI_BASE_URL": "https://other.invalid"}
    connection = GeminiSettings.from_environment(env)
    assert "example-key" not in repr(connection)
    opener = Mock(
        return_value=response(
            candidate(
                [
                    {"text": "internal thought", "thought": True},
                    {"text": "{"},
                    {"text": "}", "thoughtSignature": "opaque"},
                ]
            )
        )
    )
    client = Gemini(connection, SETTINGS, open_request=opener)

    assert client.complete("instructions", "transcript data", 500) == "{}"
    request = opener.call_args.args[0]
    assert request.full_url == GEMINI_API_URL + "/models/gemini-test:generateContent"
    assert request.headers["X-goog-api-key"] == "example-key"
    assert json.loads(request.data) == {
        "systemInstruction": {"parts": [{"text": "instructions"}]},
        "contents": [{"role": "user", "parts": [{"text": "transcript data"}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 500,
            "responseMimeType": "application/json",
        },
    }
    assert opener.call_args.kwargs["timeout"] == 20


@pytest.mark.parametrize(
    "status,expected_attempts", [(302, 1), (401, 1), (403, 1), (429, 3), (503, 3)]
)
def test_retry_bound_and_no_sensitive_error_output(status: int, expected_attempts: int) -> None:
    def fail(*args, **kwargs):
        raise HTTPError("https://hidden.example", status, "secret response", {}, BytesIO(b""))

    opener = Mock(side_effect=fail)
    pause = Mock()
    client = Gemini(
        GeminiSettings.from_environment(ENV), SETTINGS, open_request=opener, pause=pause
    )
    with pytest.raises(MinutesError, match=f"HTTP {status}") as caught:
        client.complete("instructions", "transcript data", 500)
    assert "secret" not in str(caught.value)
    assert opener.call_count == expected_attempts
    assert pause.call_count == expected_attempts - 1


@pytest.mark.parametrize(
    "body,reason",
    [
        ({}, "未完了"),
        (candidate(reason="MAX_TOKENS"), "出力上限"),
        (candidate(reason="SAFETY"), "未完了"),
        (candidate([{"text": " "}]), "未完了"),
        (candidate([{"text": "hidden", "thought": True}]), "未完了"),
        (candidate([{"functionCall": {"name": "unexpected"}}]), "未完了"),
        ({"promptFeedback": {"blockReason": "SAFETY"}}, "ブロック"),
    ],
)
def test_incomplete_blocked_or_tool_response_is_rejected(body: dict, reason: str) -> None:
    opener = Mock(return_value=response(body))
    client = Gemini(GeminiSettings.from_environment(ENV), SETTINGS, open_request=opener)
    with pytest.raises(MinutesError, match=reason):
        client.complete("instructions", "transcript data", 500)
    assert opener.call_count == 1


def test_check_model_uses_configured_model_id_and_supported_method() -> None:
    opener = Mock(
        side_effect=[
            response(
                {"name": "models/gemini-test", "supportedGenerationMethods": ["generateContent"]}
            ),
            response(
                {"name": "models/gemini-test", "supportedGenerationMethods": ["embedContent"]}
            ),
        ]
    )
    client = Gemini(GeminiSettings.from_environment(ENV), SETTINGS, open_request=opener)
    client.check_model()
    request = opener.call_args.args[0]
    assert request.full_url == GEMINI_API_URL + "/models/gemini-test"
    assert request.get_method() == "GET"
    assert request.data is None
    with pytest.raises(MinutesError, match="テキスト生成"):
        client.check_model()
