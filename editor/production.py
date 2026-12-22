"""Run the production editor within the existing 7TG service and resource envelope."""
import logging
import os
from pathlib import Path
import sys

from .preview import supervise


BOT_USERNAME = "seventelegram_bot"


def configuration():
    from bot.access import AccessPolicy
    from config import Settings
    from main import read_token

    from .auth import State, https_origin

    settings = Settings.from_env()
    if (settings.resource.mode, settings.resource.protocol, settings.jobs.workers) != ("required", "v2", 1):
        raise ValueError("The production editor requires single-worker required v2")
    token = read_token()
    access = AccessPolicy.from_env()
    allowed = access.user_ids if access.mode == "allowlist" else None
    directory = Path(os.environ["TG7_EDITOR_STATE"]).resolve(strict=True)
    if not directory.parent.is_mount() or not settings.spool.resolve().is_relative_to(directory.parent):
        raise ValueError("Editor state and bot spool require the dedicated workspace mount")
    return settings, token, access, allowed, https_origin(os.environ["TG7_EDITOR_ORIGIN"]), State(directory, token)


def bot():
    from main import build_application

    from .auth import Authorization

    settings, token, access, allowed, origin, database = configuration()
    app = build_application(token, settings, access, production=True,
                            editor=(origin, Authorization(database, token, allowed=allowed)))
    app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=0)
    return 78 if app.bot_data.get("conflict") else 0


def web():
    from .server import EditorServer
    from .telegram_publish import Telegram

    settings, token, _, allowed, origin, database = configuration()
    admission = settings.resource.admission()
    admission.check_configuration()
    telegram = Telegram(token)
    try:
        profile = telegram.profile()
        if profile["username"].casefold() != BOT_USERNAME or profile.get("id") != int(token.split(":", 1)[0]):
            raise ValueError("Unexpected production bot identity")
    except BaseException:
        telegram.close()
        raise
    endpoint = Path(os.environ["RUNTIME_DIRECTORY"]) / "http.sock"
    with EditorServer(0, settings.conversion, admission, origin=origin, state=database, token=token,
                      telegram=telegram, allowed=allowed, unix_path=endpoint) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def main():
    logging.basicConfig(level=logging.WARNING)
    for name in ("telegram", "httpx", "httpcore", "asyncio"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    role = sys.argv[1] if len(sys.argv) == 2 else None
    try:
        if role is None:
            return supervise("editor.production")
        return {"bot": bot, "web": web}[role]()
    except Exception as error:
        logging.getLogger("7tg").error("editor_start_or_runtime_failed type=%s", type(error).__name__)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
