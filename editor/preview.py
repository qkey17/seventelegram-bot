"""Run the dedicated pre-release bot and editor in one systemd resource group."""
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
import json
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]


def configuration():
    from .auth import State, credential, https_origin
    from .telegram_publish import Telegram

    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = credential(credentials / "telegram-token")
    owner_record = json.loads((credentials / "preview-owner").read_bytes())
    owner, bot = int(owner_record["owner_id"]), int(owner_record["bot_id"])
    if not 0 < owner < 2**52 or int(token.partition(":")[0]) != bot:
        raise ValueError("Preview credential does not match the verified test identity")
    telegram = Telegram(token)
    try:
        profile = telegram.profile()
        if (profile.get("id") != bot or profile["username"].casefold() == "seventelegram_bot"
                or telegram.call("getWebhookInfo").get("url")):
            raise ValueError("Preview only accepts a dedicated bot without a webhook")
    finally:
        telegram.close()
    origin = https_origin(os.environ["TG7_EDITOR_ORIGIN"])
    runtime = Path(os.environ["RUNTIME_DIRECTORY"])
    return token, owner, origin, runtime, State(Path(os.environ["TG7_PREVIEW_DATA"]) / "state", token)


def bot_process():
    from bot.access import AccessPolicy
    from config import Settings
    from main import build_application
    from .auth import Authorization

    token, owner, origin, _, state = configuration()
    settings = Settings.from_env()
    if (settings.resource.mode, settings.resource.protocol, settings.jobs.workers) != ("required", "v2", 1):
        raise ValueError("Invalid preview scheduler settings")
    access = AccessPolicy("allowlist", frozenset({owner}))
    app = build_application(token, settings, access, editor=(origin, Authorization(state, token, allowed={owner})))
    app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=0)
    return 78 if app.bot_data.get("conflict") else 0


def web_process():
    from config import conversion_settings
    from jobs.resource_slot import SlotSettings
    from .server import EditorServer
    from .telegram_publish import Telegram

    token, owner, origin, runtime, state = configuration()
    admission = SlotSettings(mode="required", protocol="v2").admission()
    admission.check_configuration()
    with EditorServer(0, conversion_settings(ROOT), admission, origin=origin, state=state, token=token,
                      telegram=Telegram(token), allowed={owner}, unix_path=runtime / "http.sock") as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def notify():
    address = os.getenv("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(b"READY=1", "\0" + address[1:] if address.startswith("@") else address)


class UnixHTTPConnection(HTTPConnection):
    def __init__(self, host, path):
        super().__init__(host, timeout=1)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.fspath(self.path))


def supervise(module="editor.preview"):
    runtime = Path(os.environ["RUNTIME_DIRECTORY"])
    poll_path, web_path = runtime / "poll.sock", runtime / "http.sock"

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with ExitStack() as resources:
        polling = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        polling.bind(os.fspath(poll_path))
        polling.setblocking(False)
        resources.callback(poll_path.unlink, missing_ok=True)
        env = os.environ.copy()
        env["NOTIFY_SOCKET"] = os.fspath(poll_path)
        workers = []
        try:
            for role in ("bot", "web"):
                workers.append(subprocess.Popen([sys.executable, "-E", "-s", "-B", "-m", module, role], env=env))
            origin = os.environ["TG7_EDITOR_ORIGIN"].removeprefix("https://")
            ready, booted = False, False
            limit = monotonic() + 45
            while all(process.poll() is None for process in workers):
                if not ready:
                    if monotonic() > limit:
                        return 78
                    if not booted:
                        try:
                            booted = polling.recv(128) == b"READY=1"
                        except BlockingIOError:
                            pass
                    if booted:
                        client = UnixHTTPConnection(origin, web_path)
                        try:
                            client.request("GET", "/readyz")
                            response = client.getresponse()
                            ready = response.status == 200 and json.loads(response.read(128)) == {"ready": True}
                        except (OSError, HTTPException, ValueError):
                            pass
                        finally:
                            client.close()
                    if ready:
                        notify()
                sleep(0.25)
            return 1
        except KeyboardInterrupt:
            return 0
        finally:
            for process in workers:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
            limit = monotonic() + 35
            for process in workers:
                try:
                    process.wait(timeout=max(0, limit - monotonic()))
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main():
    logging.basicConfig(level=logging.WARNING)
    for name in ("telegram", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    role = sys.argv[1] if len(sys.argv) == 2 else "pair"
    operations = {"bot":bot_process, "web":web_process, "pair":supervise}
    try:
        return operations[role]()
    except Exception as error:
        print("7tg_preview_failed type=" + type(error).__name__, flush=True)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
