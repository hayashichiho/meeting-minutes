import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from meeting_minutes.llm.client import MinutesError, OpenWebUI, OpenWebUISettings
from meeting_minutes.settings import MinutesSettings, SettingsError

ENV = {
    "OPENWEBUI_BASE_URL": "https://lab.example.invalid/api",
    "OPENWEBUI_API_KEY": "example-key",
    "OPENWEBUI_MODEL": "qwen3-coder:30b",
}
SETTINGS = MinutesSettings(20, 0.2, 3, Path(), Path(), Path())


def response(value: dict) -> BytesIO:
    return BytesIO(json.dumps(value).encode())


def completed(**kwargs) -> dict:
    return {
        "choices": [
            {
                "finish_reason": kwargs.get("reason", "stop"),
                "message": {"content": kwargs.get("text", "{}"), **kwargs.get("extras", {})},
            }
        ]
    }


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://lab.example.invalid/api",
        "https://lab.example.invalid/v1",
        "https://name:secret@lab.example.invalid/api",
        "https://lab.example.invalid/api?token=x",
    ],
)
def test_rejects_missing_insecure_or_invalid_urls(url: str) -> None:
    with pytest.raises(SettingsError):
        OpenWebUISettings.from_environment({**ENV, "OPENWEBUI_BASE_URL": url})


def test_explicit_http_and_safe_request_settings() -> None:
    env = {
        **ENV,
        "OPENWEBUI_BASE_URL": "http://lab.example.invalid/api/",
        "ALLOW_INSECURE_OPENWEBUI_HTTP": "true",
    }
    connection = OpenWebUISettings.from_environment(env)
    assert "example-key" not in repr(connection)
    opener = Mock(return_value=response(completed()))
    client = OpenWebUI(connection, SETTINGS, open_request=opener)

    assert client.complete("instructions", "transcript data", 500) == "{}"
    request = opener.call_args.args[0]
    assert request.full_url == "http://lab.example.invalid/api/chat/completions"
    assert request.headers["Authorization"] == "Bearer example-key"
    body = json.loads(request.data)
    assert body["messages"] == [
        {"role": "system", "content": "instructions"},
        {"role": "user", "content": "transcript data"},
    ]
    assert body["model"] == ENV["OPENWEBUI_MODEL"]
    assert body["stream"] is False and body["tool_ids"] == [] and body["max_tokens"] == 500
    assert opener.call_args.kwargs["timeout"] == 20


@pytest.mark.parametrize(
    "status,expected_attempts", [(302, 1), (401, 1), (403, 1), (429, 3), (503, 3)]
)
def test_retry_bound_and_no_sensitive_error_output(status: int, expected_attempts: int) -> None:
    def fail(*args, **kwargs):
        raise HTTPError("https://hidden.example", status, "secret response", {}, BytesIO(b""))

    opener = Mock(side_effect=fail)
    pause = Mock()
    client = OpenWebUI(
        OpenWebUISettings.from_environment(ENV), SETTINGS, open_request=opener, pause=pause
    )
    with pytest.raises(MinutesError, match=f"HTTP {status}") as caught:
        client.complete("instructions", "transcript data", 500)
    assert "secret" not in str(caught.value)
    assert opener.call_count == expected_attempts
    assert pause.call_count == expected_attempts - 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        completed(reason="length"),
        completed(text="  "),
        completed(text=None),
        completed(extras={"tool_calls": [{"id": "unexpected"}]}),
    ],
)
def test_incomplete_or_tool_response_is_not_accepted(body: dict) -> None:
    opener = Mock(return_value=response(body))
    client = OpenWebUI(OpenWebUISettings.from_environment(ENV), SETTINGS, open_request=opener)
    with pytest.raises(MinutesError, match="未完了"):
        client.complete("instructions", "transcript data", 500)
    assert opener.call_count == 1


def test_check_models_uses_configured_identifier() -> None:
    opener = Mock(
        side_effect=[
            response({"data": [{"id": ENV["OPENWEBUI_MODEL"]}]}),
            response({"data": [{"id": "other"}]}),
        ]
    )
    client = OpenWebUI(OpenWebUISettings.from_environment(ENV), SETTINGS, open_request=opener)
    client.check_model()
    assert opener.call_args.args[0].full_url.endswith("/api/models")
    with pytest.raises(MinutesError, match="モデル ID"):
        client.check_model()
