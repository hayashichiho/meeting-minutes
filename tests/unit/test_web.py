import json
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from meeting_minutes.meeting_store import MeetingStore
from meeting_minutes.meetings import MeetingError, MeetingEvent, MeetingStatus
from meeting_minutes.web.__main__ import MeetingWebServer
from meeting_minutes.web.meetings import change_meeting

START = datetime(2027, 1, 2, 4, tzinfo=UTC)


def change(store: MeetingStore, action: str, minute: int, meeting: dict | None = None, **data):
    target = {"id": meeting["id"], "revision": meeting["revision"]} if meeting else {}
    payload = {**target, **data, "action": action, "request_id": str(uuid4())}
    return change_meeting(store, payload, START + timedelta(minutes=minute))["meeting"]


def test_web_changes_are_saved_in_existing_meeting_store(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    meeting = change(store, "start", 2, time="2027-01-02T13:00")
    assert meeting["start"] == "2027-01-02T13:00:00"
    with pytest.raises(MeetingError, match="司会者と発表者"):
        change(store, "end", 3, meeting)

    without_chair = meeting
    meeting = change(store, "chair", 3, meeting, name="司会者")
    with pytest.raises(MeetingError, match="更新されました"):
        change(store, "present", 4, without_chair, name="発表者A")

    meeting = change(store, "present", 4, meeting, name="発表者A")
    meeting = change(store, "presentation", 8, meeting, name="発表者B", time="2027-01-02T13:06")
    first, second = meeting["presentations"]
    meeting = change(store, "end_time", 10, meeting, time="2027-01-02T13:09")
    meeting = change(
        store,
        "presentation",
        11,
        meeting,
        entry=first["id"],
        name="修正後",
        time="2027-01-02T13:07",
    )
    assert [entry["name"] for entry in meeting["presentations"]] == ["発表者B", "修正後"]
    change(store, "delete", 12, meeting, entry=second["id"])

    saved = MeetingStore(store.path).get_latest_meeting()
    assert saved is not None
    assert saved.status == MeetingStatus.WAITING_RECORDING
    assert saved.chair_name == "司会者"
    assert [
        (entry.presenter_name_snapshot, entry.ended_at_utc) for entry in saved.presentations
    ] == [
        ("修正後", START + timedelta(minutes=9)),
    ]


def test_legacy_meeting_is_read_and_updated_without_moving_rows(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    meeting_id = store.start("C_LEGACY", MeetingEvent("legacy", START, START))
    meeting = store.get_latest_meeting()
    assert meeting is not None
    data = {"id": meeting_id, "revision": meeting.revision}
    change(store, "chair", 1, data, name="司会者")
    saved = store.get_meeting(meeting_id)
    assert saved is not None
    assert saved.channel_id == "C_LEGACY"
    assert saved.chair_name == "司会者"


def test_web_serves_static_assets_and_requires_same_origin_for_changes(tmp_path: Path) -> None:
    store = MeetingStore(tmp_path / "meetings.sqlite3")
    password = "example-test-password"
    https_origin = "https://192.0.2.1:8443"
    with MeetingWebServer(0, store, password=password, https_origin=https_origin) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request("GET", "/")
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.SEE_OTHER
            assert reply.getheader("Location") == "/login"
            reply.read()

            connection.request("GET", "/api/meeting")
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.UNAUTHORIZED
            reply.read()

            connection.request("GET", "/login")
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            login = reply.read()
            assert b'name="password"' in login
            assert b'name="username"' not in login

            form = {"Content-Type": "application/x-www-form-urlencoded", "Origin": server.origin}
            connection.request(
                "POST",
                "/login",
                urlencode({"password": password}),
                {**form, "Origin": "https://example.invalid"},
            )
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.FORBIDDEN
            assert reply.getheader("Set-Cookie") is None
            reply.read()

            connection.request("POST", "/login", urlencode({"password": "wrong-password"}), form)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.UNAUTHORIZED
            assert reply.getheader("Set-Cookie") is None
            reply.read()

            connection.request(
                "POST",
                "/login",
                urlencode({"password": password}),
                {**form, "Host": "192.0.2.1:8443", "Origin": https_origin},
            )
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.SEE_OTHER
            assert "Secure" in (reply.getheader("Set-Cookie") or "")
            reply.read()

            connection.request("POST", "/login", urlencode({"password": password}), form)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.SEE_OTHER
            assert reply.getheader("Location") == "/"
            cookie = reply.getheader("Set-Cookie")
            assert cookie is not None and "HttpOnly" in cookie and "SameSite=Strict" in cookie
            session = {"Cookie": cookie.split(";", 1)[0]}
            reply.read()

            connection.request("GET", "/", headers=session)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            assert b"/app.js" in reply.read()

            connection.request("GET", "/style.css?v=2")
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            assert reply.getheader("Content-Type").startswith("text/css")
            reply.read()

            connection.request("GET", "/meeting.js", headers=session)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            assert b"initializeMeeting" in reply.read()

            data = json.dumps({"action": "start", "request_id": str(uuid4())})
            headers = {
                **session,
                "Content-Type": "application/json",
                "Origin": "https://example.invalid",
            }
            connection.request("POST", "/api/meeting", data, headers)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.FORBIDDEN
            reply.read()
            assert store.get_latest_meeting() is None

            connection.request("POST", "/api/meeting", data, {**headers, "Origin": server.origin})
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            assert json.loads(reply.read())["meeting"]["status"] == "IN_PROGRESS"
        finally:
            connection.close()
            server.shutdown()
            thread.join(timeout=2)
