"""Serve the local meeting UI and its same-origin SQLite API."""

import argparse
import json
from base64 import b64encode
from datetime import UTC, datetime
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from sqlite3 import Error as SQLiteError
from urllib.parse import parse_qs, urlsplit

from paramiko import SSHException
from slack_sdk.errors import SlackClientError

from ..meeting_store import MeetingStore
from ..meetings import MeetingError
from ..pipeline.drafts import DraftPostError, DraftPoster
from ..pipeline.jobs import JobStore
from ..settings import (
    SettingsError,
    load_draft_posting,
    load_environment,
    load_settings,
    runtime_dry_run,
)
from ..storage.archive import load_archive
from .drafts import MAX_DRAFT_BYTES, DraftReview
from .meetings import change_meeting, meeting_payload

_ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/meeting.js": ("meeting.js", "text/javascript"),
    "/minutes.js": ("minutes.js", "text/javascript"),
}
_API = "/api/meeting"
_DRAFTS = "/api/drafts"
_MAX_REQUEST = 8192


class MeetingWebServer(ThreadingHTTPServer):
    def __init__(
        self,
        port: int,
        store: MeetingStore,
        *,
        review: DraftReview | None = None,
        password: str = "",
    ) -> None:
        self.store = store
        self.review = review
        self.authorization = (
            b"Basic " + b64encode(f"review:{password}".encode()) if password else None
        )
        super().__init__(("127.0.0.1", port), MeetingHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"


class MeetingHandler(BaseHTTPRequestHandler):
    server: MeetingWebServer

    def _write(self, status: HTTPStatus, body: bytes, media_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{media_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, value: dict) -> None:
        self._write(status, json.dumps(value, ensure_ascii=False).encode(), "application/json")

    def _allowed(self) -> bool:
        if self.headers.get("Host") != self.server.host:
            self._json(HTTPStatus.FORBIDDEN, {"error": "指定の URL を開いてください．"})
            return False
        expected = self.server.authorization
        if expected is not None and not compare_digest(
            self.headers.get("Authorization", "").encode(), expected
        ):
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Meeting Minutes", charset="UTF-8"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def do_GET(self) -> None:
        if not self._allowed():
            return
        request = urlsplit(self.path)
        if request.path == _DRAFTS:
            review = self.server.review
            if review is None:
                self._json(HTTPStatus.OK, {"available": False, "drafts": []})
                return
            meeting_id = parse_qs(request.query).get("id", [""])[0]
            try:
                value = (
                    review.read(meeting_id)
                    if meeting_id
                    else {
                        "available": True,
                        "canPost": review.poster is not None,
                        "drafts": [draft.summary() for draft in review.drafts()],
                    }
                )
            except MeetingError as error:
                self._json(HTTPStatus.NOT_FOUND, {"error": str(error)})
            except (OSError, SSHException, EOFError, SQLiteError, UnicodeError):
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE, {"error": "下書きを読み込めませんでした．"}
                )
            else:
                self._json(HTTPStatus.OK, value)
            return
        if self.path == _API:
            try:
                meeting = self.server.store.get_latest_meeting()
            except SQLiteError:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE, {"error": "会議を読み込めませんでした．"}
                )
                return
            self._json(HTTPStatus.OK, meeting_payload(meeting))
        elif self.path in _ASSETS:
            filename, media_type = _ASSETS[self.path]
            asset = files(__package__).joinpath("static", filename)
            self._write(HTTPStatus.OK, asset.read_bytes(), media_type)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "ページが見つかりません．"})

    def do_POST(self) -> None:
        if not self._allowed():
            return
        if self.headers.get("Origin") != self.server.origin:
            self._json(HTTPStatus.FORBIDDEN, {"error": "指定の URL を開いてください．"})
            return
        if self.path not in {_API, _DRAFTS}:
            self._json(HTTPStatus.NOT_FOUND, {"error": "操作が見つかりません．"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < length <= (2 * MAX_DRAFT_BYTES if self.path == _DRAFTS else _MAX_REQUEST)
                or self.headers.get_content_type() != "application/json"
            ):
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "入力内容を確認してください．"})
            return
        try:
            if self.path == _DRAFTS:
                if self.server.review is None:
                    raise MeetingError("Web UI を --connect で起動してください．")
                result = self.server.review.update(data)
            else:
                result = change_meeting(self.server.store, data, datetime.now(UTC))
        except MeetingError as error:
            self._json(HTTPStatus.CONFLICT, {"error": str(error)})
        except DraftPostError as error:
            self._json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
        except (OSError, SSHException, EOFError, SQLiteError, SlackClientError, UnicodeError):
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "保存できませんでした．"})
        else:
            self._json(HTTPStatus.OK, result)

    def log_message(self, format: str, *args: object) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="ローカルで会議操作 Web UI を起動する")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--connect", action="store_true", help="gabor の下書き表示と確認用投稿を有効化"
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port は 1〜65535 の範囲で指定してください．")
    try:
        root = Path.cwd()
        settings = load_settings(root)
        store = MeetingStore(settings.database_path)
        review = None
        password = ""
        if args.connect:
            env = load_environment(root)
            if runtime_dry_run(settings, env):
                raise SettingsError("app.dry_run が有効です．")
            password = env.get("WEB_UI_PASSWORD") or ""
            if not password.strip():
                raise SettingsError("WEB_UI_PASSWORD を設定してください．")
            archive = load_archive(root, env)
            poster = DraftPoster.from_environment(env) if load_draft_posting(root) else None
            JobStore(settings.database_path)
            review = DraftReview(settings.database_path, archive, poster)
        with MeetingWebServer(args.port, store, review=review, password=password) as server:
            print(f"会議操作 Web UI {server.origin}/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, SQLiteError, ValueError) as error:
        raise SystemExit(f"Web UI を起動できませんでした．{error}") from None


if __name__ == "__main__":
    main()
