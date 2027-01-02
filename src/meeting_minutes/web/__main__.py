"""Serve the local meeting UI and its same-origin SQLite API."""

import argparse
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from hmac import compare_digest
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from secrets import token_urlsafe
from sqlite3 import Error as SQLiteError
from subprocess import Popen
from urllib.parse import parse_qs, urlsplit

from paramiko import SSHException
from slack_sdk.errors import SlackClientError

from ..meeting_store import MeetingStore
from ..meetings import MeetingError
from ..pipeline.drafts import DraftPoster, DraftPostError
from ..pipeline.jobs import JobStore, PipelineError
from ..settings import (
    SettingsError,
    load_draft_posting,
    load_environment,
    load_settings,
    runtime_dry_run,
)
from ..storage.archive import LocalArchive, load_archive
from ..storage.store import RecordingConflict
from .drafts import MAX_DRAFT_BYTES, DraftReview
from .meetings import change_meeting, meeting_payload
from .uploads import RecordingUploads
from .worker import local_worker

_ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/meeting.js": ("meeting.js", "text/javascript"),
    "/minutes.js": ("minutes.js", "text/javascript"),
}
_API = "/api/meeting"
_DRAFTS = "/api/drafts"
_UPLOAD = "/api/upload"
_LOGIN = "/login"
_SESSION_COOKIE = "meeting_minutes_session"
_MAX_REQUEST = 8192


class MeetingWebServer(ThreadingHTTPServer):
    def __init__(
        self,
        port: int,
        store: MeetingStore,
        *,
        review: DraftReview | None = None,
        uploads: RecordingUploads | None = None,
        password: str,
        worker: Popen | None = None,
        bind: str = "127.0.0.1",
        https_origin: str = "",
    ) -> None:
        self.store = store
        self.review = review
        if not password.strip():
            raise ValueError("WEB_UI_PASSWORD を設定してください．")
        self.uploads = uploads
        self.worker = worker
        self.password = password.encode()
        self.session_token = token_urlsafe(32).encode()
        self.https_origin = self._https_origin(https_origin)
        super().__init__((bind, port), MeetingHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.origins = {self.host: self.origin}
        if self.https_origin:
            self.origins[urlsplit(self.https_origin).netloc] = self.https_origin

    @staticmethod
    def _https_origin(value: str) -> str:
        if not value:
            return ""
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError("MEETING_MINUTES_HTTPS_ORIGIN には HTTPS の接続先を指定してください．")
        port = f":{url.port}" if url.port not in (None, 443) else ""
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        return f"https://{host}{port}"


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

    def _same_host(self) -> bool:
        if self._origin() is None:
            self._json(HTTPStatus.FORBIDDEN, {"error": "指定の URL を開いてください．"})
            return False
        return True

    def _origin(self) -> str | None:
        return self.server.origins.get(self.headers.get("Host", "").lower())

    def _signed_in(self) -> bool:
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        session = cookies.get(_SESSION_COOKIE)
        return session is not None and compare_digest(
            session.value.encode(), self.server.session_token
        )

    def _redirect(self, destination: str, *, cookie: str | None = None) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", destination)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login_page(self, status: HTTPStatus = HTTPStatus.OK, message: str = "") -> None:
        asset = files(__package__).joinpath("static", "login.html")
        body = asset.read_text(encoding="utf-8").replace("{{error}}", message)
        self._write(status, body.encode(), "text/html")

    def _login(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < length <= _MAX_REQUEST
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
            ):
                raise ValueError
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=4)
        except ValueError:
            self._login_page(HTTPStatus.BAD_REQUEST, "パスワードを入力してください．")
            return
        if not compare_digest(fields.get("password", [""])[0].encode(), self.server.password):
            self._login_page(HTTPStatus.UNAUTHORIZED, "パスワードが一致しません．")
            return
        cookie = SimpleCookie()
        cookie[_SESSION_COOKIE] = self.server.session_token.decode()
        cookie[_SESSION_COOKIE]["path"] = "/"
        cookie[_SESSION_COOKIE]["httponly"] = True
        cookie[_SESSION_COOKIE]["samesite"] = "Strict"
        if self.server.https_origin and self._origin() == self.server.https_origin:
            cookie[_SESSION_COOKIE]["secure"] = True
        self._redirect("/", cookie=cookie[_SESSION_COOKIE].OutputString())

    def do_GET(self) -> None:
        if not self._same_host():
            return
        request = urlsplit(self.path)
        if request.path == _LOGIN:
            if self._signed_in():
                self._redirect("/")
            else:
                self._login_page()
            return
        if request.path != "/style.css" and not self._signed_in():
            if request.path == "/":
                self._redirect(_LOGIN)
            else:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "ログインしてください．"})
            return
        if request.path == _DRAFTS:
            review = self.server.review
            if review is None:
                self._json(HTTPStatus.OK, {"available": False, "drafts": [], "recordings": []})
                return
            meeting_id = parse_qs(request.query).get("id", [""])[0]
            try:
                value = (
                    review.read(meeting_id)
                    if meeting_id
                    else {
                        "available": True,
                        "canPost": review.poster is not None,
                        "workerRunning": (
                            self.server.worker is not None and self.server.worker.poll() is None
                        ),
                        "drafts": [draft.summary() for draft in review.drafts()],
                        "recordings": (
                            self.server.uploads.meetings_index()
                            if self.server.uploads is not None
                            else []
                        ),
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
            payload = meeting_payload(meeting)
            if meeting is not None:
                payload["meeting"]["uploadMode"] = self.server.uploads is not None
            self._json(HTTPStatus.OK, payload)
        elif request.path in _ASSETS:
            filename, media_type = _ASSETS[request.path]
            asset = files(__package__).joinpath("static", filename)
            self._write(HTTPStatus.OK, asset.read_bytes(), media_type)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "ページが見つかりません．"})

    def do_POST(self) -> None:
        if not self._same_host():
            return
        if self.headers.get("Origin") != self._origin():
            self._json(HTTPStatus.FORBIDDEN, {"error": "指定の URL を開いてください．"})
            return
        route = urlsplit(self.path)
        if route.path == _LOGIN:
            self._login()
            return
        if not self._signed_in():
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "ログインしてください．"})
            return
        if route.path == _UPLOAD and self.server.uploads is not None:
            self._upload(parse_qs(route.query))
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
                raise TypeError
        except (ValueError, TypeError):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "入力内容を確認してください．"})
            return
        try:
            if self.path == _DRAFTS:
                if self.server.review is None:
                    raise MeetingError("Web UI を --connect で起動してください．")
                result = self.server.review.update(data)
            else:
                result = change_meeting(self.server.store, data, datetime.now(UTC))
                if result["meeting"] is not None:
                    result["meeting"]["uploadMode"] = self.server.uploads is not None
        except MeetingError as error:
            self._json(HTTPStatus.CONFLICT, {"error": str(error)})
        except DraftPostError as error:
            self._json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
        except (OSError, SSHException, EOFError, SQLiteError, SlackClientError, UnicodeError):
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "保存できませんでした．"})
        else:
            self._json(HTTPStatus.OK, result)

    def _upload(self, query: dict[str, list[str]]) -> None:
        uploads = self.server.uploads
        if uploads is None:
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (
                length <= 0
                or self.headers.get_content_type() != "application/octet-stream"
                or self.headers.get("Transfer-Encoding") is not None
                or len(self.headers.get_all("Content-Length", [])) != 1
            ):
                raise ValueError
        except ValueError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "録音ファイルを確認してください．"})
            return
        if length > uploads.max_bytes:
            self._json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "録音ファイルが大きすぎます．"}
            )
            return
        self.connection.settimeout(30)
        try:
            meeting = uploads.receive(self.rfile, length, query)
        except (MeetingError, RecordingConflict, PipelineError) as error:
            self._json(HTTPStatus.CONFLICT, {"error": str(error)})
        except (OSError, SQLiteError):
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "録音を保存できませんでした．"})
        else:
            self._json(HTTPStatus.ACCEPTED, {"id": meeting.id})

    def log_message(self, format: str, *args: object) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="ローカルで会議操作 Web UI を起動する")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--bind",
        choices=("127.0.0.1", "0.0.0.0"),
        default="127.0.0.1",
        help="待ち受けアドレス．Docker コンテナ内でのみ 0.0.0.0 を指定する",
    )
    parser.add_argument(
        "--connect", action="store_true", help="gabor の下書き表示と確認用投稿を有効化"
    )
    parser.add_argument(
        "--local", action="store_true", help="録音アップロードとローカル保存を有効化"
    )
    parser.add_argument(
        "--upload-limit-mib", type=int, default=4096, help="Web 録音1件の上限（MiB）"
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port は 1〜65535 の範囲で指定してください．")
    if args.upload_limit_mib <= 0:
        parser.error("--upload-limit-mib は正の整数で指定してください．")
    try:
        root = Path.cwd()
        settings = load_settings(root)
        env = load_environment(root)
        password = env.get("WEB_UI_PASSWORD") or ""
        if not password.strip():
            raise SettingsError("WEB_UI_PASSWORD を設定してください．")
        store = MeetingStore(settings.database_path)
        review = None
        uploads = None
        if args.local or args.connect:
            if args.connect and runtime_dry_run(settings, env):
                raise SettingsError("app.dry_run が有効です．")
            archive = LocalArchive(settings.work_dir) if args.local else load_archive(root, env)
            poster = (
                DraftPoster.from_environment(env, local_archive=args.local)
                if args.connect and load_draft_posting(root)
                else None
            )
            JobStore(settings.database_path)
            review = DraftReview(settings.database_path, archive, poster)
            if args.local:
                uploads = RecordingUploads(
                    store, settings.work_dir, args.upload_limit_mib * 1024 * 1024
                )
        with MeetingWebServer(
            args.port,
            store,
            review=review,
            uploads=uploads,
            password=password,
            bind=args.bind,
            https_origin=env.get("MEETING_MINUTES_HTTPS_ORIGIN") or "",
        ) as server:
            print(f"会議操作 Web UI {server.origin}/", flush=True)
            worker_context = local_worker() if args.local and args.connect else nullcontext()
            with worker_context as worker:
                server.worker = worker
                server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, SQLiteError, ValueError) as error:
        raise SystemExit(f"Web UI を起動できませんでした．{error}") from None


if __name__ == "__main__":
    main()
