import asyncio
import json
import logging
import os
from pathlib import Path
import re
import socket

from telegram import BotCommand, Update
from telegram.error import Conflict
from telegram.ext import (ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          MessageHandler, TypeHandler, filters)
from telegram.request import HTTPXRequest

from bot.access import AccessPolicy
from bot.handlers import (CANCEL_PATTERN, EDITOR_ZIP_PATTERN, SCHEDULER_KEY, about_command, editor_command, editor_zip,
                          handle_cancel, handle_message, start_command)
from config import Settings
from jobs.scheduler import Scheduler
from jobs.traffic import Traffic
from seven_tv.api import SevenTV

LOG = logging.getLogger("7tg")


def read_token() -> str:
    credentials = os.getenv("CREDENTIALS_DIRECTORY")
    token = ((Path(credentials) / "telegram-token").read_text(encoding="ascii").strip()
             if credentials else os.getenv("TELEGRAM_BOT_TOKEN", ""))
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Telegram credential unavailable or invalid")
    return token


class PollRequest(HTTPXRequest):
    def __init__(self):
        super().__init__()
        self.ready = False

    async def do_request(self, *args, **kwargs):
        status, content = await super().do_request(*args, **kwargs)
        if status == 200 and not self.ready:
            try:
                update_reply = json.loads(content)
            except (ValueError, UnicodeError):
                return status, content
            if (not isinstance(update_reply, dict) or update_reply.get("ok") is not True
                    or not isinstance(update_reply.get("result"), list)):
                return status, content
            address = os.getenv("NOTIFY_SOCKET")
            if address:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                    notify.settimeout(1)
                    notify.sendto(b"READY=1", "\0" + address[1:] if address.startswith("@") else address)
            self.ready = True
            LOG.info("telegram_polling_ready")
        return status, content


async def post_init(app):
    settings = app.bot_data["settings"]
    if app.bot.username.lower() != "seventelegram_bot" and app.bot_data["production"]:
        raise ValueError("Unexpected production Telegram bot")
    if (await app.bot.get_webhook_info()).url:
        raise Conflict("An active webhook prevents polling")
    admission = settings.resource.admission()
    if admission is not None:
        admission.check_configuration()
    scheduler = Scheduler(SevenTV(settings.network), settings.spool, settings.jobs, options=settings.conversion,
                          admission=admission, traffic=app.bot_data["traffic"])
    app.bot_data[SCHEDULER_KEY] = scheduler
    try:
        scheduler.start()
        commands = [BotCommand("start", "Начать"), BotCommand("about", "О боте")]
        if app.bot_data.get("editor"):
            commands.append(BotCommand("editor", "Открыть редактор"))
        await app.bot.set_my_commands(commands)
    except BaseException:
        await scheduler.close()
        raise


async def stop_jobs(app):
    scheduler = app.bot_data.get(SCHEDULER_KEY)
    if scheduler is not None:
        await scheduler.close()


async def report_error(_update, context):
    error = context.error
    if isinstance(error, Conflict):
        LOG.error("telegram_polling_conflict")
        context.application.bot_data["conflict"] = True
        context.application.stop_running()
    else:
        LOG.warning("telegram_operation_failed type=%s", type(error).__name__)


def build_application(token, settings, access, *, production=False, editor=None):
    app = (ApplicationBuilder().token(token).get_updates_request(PollRequest())
           .update_queue(asyncio.Queue(maxsize=settings.update_buffer))
           .post_init(post_init).post_stop(stop_jobs).post_shutdown(stop_jobs).build())
    traffic = Traffic(settings.traffic) if access.mode == "public" else None
    app.bot_data.update(settings=settings, production=production, traffic=traffic, editor=editor)

    async def guard(update, context):
        await access.guard(update, context)
        if traffic is not None and not traffic.update(update.effective_user.id, update.callback_query is not None):
            raise ApplicationHandlerStop

    app.add_handler(TypeHandler(Update, guard), group=-100)
    app.add_handler(CommandHandler("start", start_command if editor else about_command))
    app.add_handler(CommandHandler("about", about_command))
    app.add_handler(CallbackQueryHandler(handle_cancel, pattern=CANCEL_PATTERN))
    if editor:
        app.add_handler(CommandHandler("editor", editor_command))
        app.add_handler(CallbackQueryHandler(editor_zip, pattern=EDITOR_ZIP_PATTERN))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(report_error)
    return app


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    for logger in (LOG, *(logging.getLogger(name) for name in
                           ("bot.access", "bot.handlers", "jobs.resource_slot", "jobs.scheduler"))):
        logger.setLevel(logging.INFO)
    # All application diagnostics are class names or fixed messages. PTB and
    # HTTPX can include request URLs in their own error stacks.
    for name in ("telegram", "httpx", "httpcore", "asyncio"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    try:
        if os.getenv("CREDENTIALS_DIRECTORY") and os.getenv("TG7_EDITOR_ORIGIN"):
            from editor.production import main as editor_main

            return editor_main()
        token = read_token()
        editor_origin, editor_state = os.getenv("TG7_EDITOR_ORIGIN"), os.getenv("TG7_EDITOR_STATE")
        if bool(editor_origin) != bool(editor_state):
            raise ValueError("Editor origin and state must be configured together")
        editor = None
        if editor_origin:
            from editor.auth import Authorization, State, https_origin

            editor = https_origin(editor_origin), Authorization(State(editor_state, token), token)
        app = build_application(token, Settings.from_env(), AccessPolicy.from_env(), editor=editor,
                                production=bool(os.getenv("CREDENTIALS_DIRECTORY")))
        app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=0)
        return 78 if app.bot_data.get("conflict") else 0
    except (Conflict, ValueError, OSError) as exc:
        LOG.error("telegram_start_refused type=%s", type(exc).__name__)
        return 78
    except Exception as exc:
        LOG.error("telegram_runtime_failed type=%s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
