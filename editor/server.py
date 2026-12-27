"""Run the loopback editor and its optional Telegram publication worker."""
import argparse
import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import unquote, urlsplit

from config import conversion_settings
from jobs.resource_slot import FlockSlot, SlotSettings
from jobs.scheduler import SubmissionError
from seven_tv.api import SevenTVError

from .catalog import EditorSevenTV, metadata
from .auth import Authorization, EditorError, State, credential, https_origin
from .publication import MAX_ITEMS as PUBLICATION_LIMIT, Publications
from .telegram_publish import ApiFailure, Telegram
from .workshop import PreparationError, Workshop

WEB = Path(__file__).with_name("web")
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".mjs": "text/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
         ".webp": "image/webp", ".webm": "video/webm", ".svg": "image/svg+xml"}
JOB_ROUTE = re.compile(r"/api/prepare/([0-9a-f]{32})/(status|cancel|finish|item/([0-9]{1,4}))")
PUBLICATION_ROUTE = re.compile(r"/api/publication/([0-9a-f]{32})/(status|cancel|confirm|file/([0-9]{1,4}))")
BRIDGE = b'<script src="https://telegram.org/js/telegram-web-app.js"></script>'


class RequestError(Exception):
    def __init__(self, code, status):
        self.code = code
        self.status = status


class EditorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, options, admission, *, catalog_factory=EditorSevenTV, origin=None, state=None,
                 token=None, telegram=None, allowed=None, unix_path=None):
        self.unix_path = unix_path
        self.bound_identity = None
        self.workshop = self.auth = self.publications = None
        self.origin, self.telegram = origin, telegram
        if unix_path is not None:
            if origin is None or not unix_path.is_absolute():
                raise ValueError("A Unix endpoint requires a hosted origin and an absolute path")
            self.address_family = socket.AF_UNIX
        address = os.fspath(unix_path) if unix_path is not None else ("127.0.0.1", port)
        super().__init__(address, EditorHandler)
        self.work_slots = BoundedSemaphore(2)
        self.item_slot = BoundedSemaphore(1)
        self.requests = BoundedSemaphore(32)
        self.options = options
        self.catalog_factory = catalog_factory
        try:
            self.workshop = Workshop(options, admission, catalog_factory=catalog_factory)
            if origin is not None:
                profile = telegram.profile()
                if profile.get("id") != int(token.partition(":")[0]):
                    raise ValueError("Editor credential does not match the Bot API identity")
                self.auth = Authorization(state, token, allowed=allowed)
                self.publications = Publications(state, token, profile["username"], telegram,
                                                 verify=lambda raw, fmt: self.workshop.call(self.workshop.verify(raw, fmt)))
        except BaseException:
            self.server_close()
            raise

    def server_bind(self):
        if self.unix_path is None:
            return super().server_bind()
        socketserver.TCPServer.server_bind(self)
        info = self.unix_path.lstat()
        self.bound_identity = info.st_dev, info.st_ino
        self.unix_path.chmod(0o660)
        self.server_name, self.server_port = "localhost", 0

    def process_request(self, request, address):
        if not self.requests.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.requests.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.requests.release()

    def server_close(self):
        try:
            if self.publications is not None:
                self.publications.close()
            if self.workshop is not None:
                self.workshop.close()
        finally:
            if self.telegram is not None:
                self.telegram.close()
            super().server_close()
            if self.bound_identity is not None:
                try:
                    info = self.unix_path.lstat()
                    if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == self.bound_identity:
                        self.unix_path.unlink()
                except FileNotFoundError:
                    pass


class EditorHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(12)
        super().setup()

    def log_message(self, *args):
        pass

    def _reply(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        hosted = self.server.origin is not None
        scripts = " https://telegram.org" if hosted else ""
        parents = "https://web.telegram.org" if hosted else "'none'"
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'self'{scripts}; style-src 'self'; worker-src 'self'; "
                         "connect-src 'self' https://cdn.7tv.app; img-src 'self' blob:; media-src 'self' blob:; "
                         f"base-uri 'none'; frame-ancestors {parents}; form-action 'self'")
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(content)
        except ConnectionError:
            pass

    def _json_reply(self, status, value):
        self._reply(status, json.dumps(value, ensure_ascii=False).encode(), TYPES[".json"])

    def _same_host(self):
        if self.server.origin is not None:
            return self.headers.get("Host") == urlsplit(self.server.origin).netloc
        return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}",
                                            f"localhost:{self.server.server_port}"}

    def do_GET(self):
        if not self._same_host():
            return self._json_reply(403, {"error": "origin"})
        path = unquote(urlsplit(self.path).path)
        if path == "/readyz":
            ready = self.server.workshop.thread.is_alive()
            if self.server.publications is not None:
                ready = ready and self.server.publications.thread.is_alive()
            return self._json_reply(200 if ready else 503, {"ready": ready})
        if path == "/editor-mode.json":
            service = self.server.publications
            return self._json_reply(200, {"bot": service.username if service else None})
        if path == "/":
            path = "/index.html"
        if not re.fullmatch(r"/(?:[a-z][a-z0-9-]*\.(?:html|css|mjs|json)|logo\.svg|demo/[a-z0-9-]+\.(?:webp|webm))", path):
            return self._json_reply(404, {"error": "not_found"})
        file = WEB / path[1:]
        if not file.is_file():
            return self._json_reply(404, {"error": "not_found"})
        data = file.read_bytes()
        if path == "/index.html" and self.server.origin is not None:
            data = data.replace(b'<script type="module"', BRIDGE + b'\n  <script type="module"', 1)
        self._reply(200, data, TYPES[file.suffix])

    def read_body(self, mime, limit):
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,8}", length) or not 0 < int(length) <= limit:
            raise RequestError("size", 413)
        if self.headers.get_content_type() != mime or self.headers.get("Transfer-Encoding"):
            raise RequestError("content_type", 415)
        data = self.rfile.read(int(length))
        if len(data) != int(length):
            raise RequestError("incomplete", 400)
        return data

    def handle_json(self, limit):
        value = json.loads(self.read_body("application/json", limit))
        if not isinstance(value, dict):
            raise RequestError("invalid_input", 400)
        return value

    def discard_contending_body(self):
        """Drain bounded authenticated input before an early 429 so relays see the reply."""
        length = self.headers.get("Content-Length", "")
        if (self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,8}", length)
                or not 0 < int(length) <= self.server.options.max_input_bytes):
            return
        remaining = int(length)
        until = monotonic() + 2
        original = self.request.gettimeout()
        try:
            while remaining and (budget := until - monotonic()) > 0:
                self.request.settimeout(budget)
                data = self.rfile.read1(min(remaining, 16_384))
                if not data:
                    break
                remaining -= len(data)
        except OSError:
            pass
        finally:
            self.request.settimeout(original)

    def catalog(self):
        value = self.handle_json(1024)
        if not isinstance(value.get("link"), str):
            raise RequestError("invalid_link", 400)
        return asyncio.run(metadata(value["link"], self.server.catalog_factory()))

    def prepare(self, match, owner):
        token, action, index = match.groups()
        service = self.server.workshop
        if action.startswith("item/"):
            index = int(index)
            if not self.server.item_slot.acquire(blocking=False):
                raise RequestError("busy", 429)
            try:
                if service.call(service.is_local(token, index, owner)):
                    raw = self.read_body("application/octet-stream", self.server.options.max_input_bytes)
                else:
                    self.handle_json(128)
                    raw = None
                result = service.call(service.item(token, index, raw, owner))
                if result["ready"] and owner is not None:
                    result["receipt"] = self.server.publications.receipts.issue(owner, result["sha256"], result["format"])
                return result
            finally:
                self.server.item_slot.release()
        self.handle_json(128)
        controls = {"status": service.status, "cancel": service.cancel, "finish": service.finish}
        return service.call(controls[action](token, owner))

    def authentication(self):
        data = self.handle_json(12_000)
        auth = self.server.auth
        if self.path == "/api/auth/mini":
            return auth.mini(data.get("data"), data.get("launch"))
        if self.path == "/api/auth/browser":
            return auth.browser(data.get("launch"))
        if self.path == "/api/auth/exchange":
            return auth.exchange(data.get("challenge"), data.get("proof"))
        if self.path == "/api/auth/session":
            return auth.resume(self.headers.get("Authorization"), data.get("data"))
        raise RequestError("not_found", 404)

    def publication(self, owner):
        service = self.server.publications
        match = PUBLICATION_ROUTE.fullmatch(self.path)
        if match:
            job, action, pos = match.groups()
            if pos is not None:
                if not self.server.item_slot.acquire(blocking=False):
                    raise RequestError("busy", 429)
                try:
                    data = self.read_body("application/octet-stream", 65_536)
                    return service.put(owner, job, int(pos), data, self.headers.get("X-7TG-Prepared"))
                finally:
                    self.server.item_slot.release()
            self.handle_json(128)
            if action == "confirm":
                return service.confirm(owner, job)
            return {"status": service.status, "cancel": service.cancel}[action](owner, job)
        if self.path == "/api/publication/stage":
            return service.stage(owner, self.handle_json(1_600_000))
        if self.path == "/api/publication/list":
            self.handle_json(128)
            return service.list(owner)
        raise RequestError("not_found", 404)

    def do_POST(self):
        origin = self.headers.get("Origin")
        expected = self.server.origin or ("http://" + (self.headers.get("Host") or ""))
        if (not self._same_host() or self.headers.get("X-7TG-Editor") != "1" or
                (origin != expected and (origin is not None or self.server.origin is not None))):
            return self._json_reply(403, {"error": "origin"})
        try:
            owner = None
            if self.server.auth is not None:
                if self.path.startswith("/api/auth/"):
                    return self._json_reply(200, self.authentication())
                owner = self.server.auth.check(self.headers.get("Authorization")).owner
                if self.path.startswith("/api/publication/"):
                    return self._json_reply(200, self.publication(owner))
            job = JOB_ROUTE.fullmatch(self.path)
            if job:
                result = self.prepare(job, owner)
            elif self.path in {"/api/set", "/api/prepare/start"}:
                if not self.server.work_slots.acquire(blocking=False):
                    raise RequestError("busy", 429)
                try:
                    if self.path == "/api/set":
                        result = self.catalog()
                    else:
                        payload = self.handle_json(400_000)
                        if (owner is not None and isinstance(payload.get("items"), list)
                                and len(payload["items"]) > PUBLICATION_LIMIT):
                            raise RequestError("publication_limit", 400)

                        async def start():
                            async with asyncio.timeout(65):
                                return await self.server.workshop.start(payload, owner)

                        result = self.server.workshop.call(start())
                finally:
                    self.server.work_slots.release()
            else:
                raise RequestError("not_found", 404)
            self._json_reply(200, result)
        except RequestError as error:
            if error.status == 429 and error.code == "busy":
                self.discard_contending_body()
            self._json_reply(error.status, {"error": error.code})
        except EditorError as error:
            self._json_reply(error.status, {"error": str(error)})
        except (SevenTVError, SubmissionError, PreparationError) as error:
            code = error.code if isinstance(error, SevenTVError) else str(error)
            self._json_reply(429 if code == "busy" else 400, {"error": code})
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            self._json_reply(400, {"error": "invalid_input"})
        except TimeoutError:
            self._json_reply(504, {"error": "deadline"})


def resource(options):
    if options.resource == "local":
        if options.slot_path is not None:
            raise ValueError("--slot-path requires --resource v2")
        return None
    settings = SlotSettings(mode="required", protocol="v2")
    admission = settings.admission()
    if options.slot_path is not None:
        admission = FlockSlot(settings, path=options.slot_path, uid=os.getuid(), gid=os.getgid())
    admission.check_configuration()
    return admission


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    endpoint = parser.add_mutually_exclusive_group()
    endpoint.add_argument("--port", type=int, default=8754)
    endpoint.add_argument("--unix-socket", type=Path)
    parser.add_argument("--ffmpeg")
    parser.add_argument("--ffprobe")
    parser.add_argument("--resource", choices=["local", "v2"], default="local")
    parser.add_argument("--slot-path", type=Path, help="private slot path for Linux qualification")
    parser.add_argument("--origin", help="HTTPS origin of a trusted loopback reverse proxy")
    parser.add_argument("--state", type=Path, help="private SQLite state directory")
    parser.add_argument("--token-file", type=Path, help="file containing the publication bot token")
    parser.add_argument("--owner", type=int, action="append", help="restrict the editor to selected Telegram users")
    args = parser.parse_args()
    options = conversion_settings(Path(__file__).resolve().parents[1])
    options = replace(options, ffmpeg=args.ffmpeg or options.ffmpeg, ffprobe=args.ffprobe or options.ffprobe,
                      color_sampling="420")
    if any((args.origin, args.state, args.token_file)) and not all((args.origin, args.state, args.token_file)):
        parser.error("--origin, --state, and --token-file are required together")
    token = credential(args.token_file) if args.origin else None
    origin = https_origin(args.origin) if args.origin else None
    admission = resource(args)
    try:
        server = EditorServer(args.port, options, admission, origin=origin, token=token,
                              state=State(args.state, token) if token else None,
                              telegram=Telegram(token) if token else None, allowed=set(args.owner) if args.owner else None,
                              unix_path=args.unix_socket)
    except ApiFailure as exc:
        parser.error("Telegram editor startup failed: " + exc.kind)
    with server:
        address = "unix socket" if args.unix_socket else f"http://127.0.0.1:{server.server_port}/"
        print(f"7TG Editor: {address} ({args.resource})", flush=True)
        def stop(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
