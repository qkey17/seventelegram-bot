"""Telegram authorization at the first application handler group."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import Update
from telegram.error import Conflict

from bot.access import AccessPolicy
from config import Settings
from main import PollRequest, build_application, read_token, report_error


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_requires_successful_get_updates_response(self):
        request = PollRequest()
        with patch("main.HTTPXRequest.do_request", new_callable=AsyncMock) as wire, \
                patch.dict("os.environ", {}, clear=True):
            wire.side_effect = [(200, b'{"ok":false}'), (200, b'{"ok":true,"result":[]}')]
            await request.do_request("https://fixture.invalid", "POST")
            self.assertFalse(request.ready)
            await request.do_request("https://fixture.invalid", "POST")
            self.assertTrue(request.ready)
        await request.shutdown()
    def test_invalid_or_missing_list_is_closed_and_public_is_explicit(self):
        for fields in ({}, {"TG7_ACCESS_MODE": "typo", "TG7_ALLOWED_USER_IDS": "50"},
                       {"TG7_ALLOWED_USER_IDS": "50,0"}, {"TG7_ALLOWED_USER_IDS": "50,50"},
                       {"TG7_ALLOWED_USER_IDS": "4503599627370496"},
                       {"TG7_ACCESS_MODE": "public", "TG7_ALLOWED_USER_IDS": "50"}):
            with patch.dict("os.environ", fields, clear=True), self.assertRaises(ValueError):
                AccessPolicy.from_env()
        with patch.dict("os.environ", {"TG7_ACCESS_MODE": "public"}, clear=True):
            self.assertEqual(AccessPolicy.from_env().mode, "public")

    async def test_all_entry_points_use_owner_id_in_private_chat(self):
        with patch("main.about_command", new_callable=AsyncMock) as command, \
                patch("main.handle_message", new_callable=AsyncMock) as message, \
                patch("main.handle_cancel", new_callable=AsyncMock) as callback:
            app = build_application("1:fake", Settings.from_env(), AccessPolicy("allowlist", frozenset({42})))
        app._initialized = True
        # Telegram objects use bot.username when a command is parsed.
        app.bot._bot_user = SimpleNamespace(username="unit_test_bot")

        async def process(action, user_id, chat_type="private"):
            user = {"id": user_id, "is_bot": False, "first_name": "Test", "username": "same_name"}
            chat = {"id": user_id if chat_type == "private" else -20, "type": chat_type}
            payload = {"message_id": 1, "date": 1, "from": user, "chat": chat, "text": action}
            update = {"update_id": 1}
            if action.startswith("/"):
                payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(action)}]
            if action == "callback":
                update["callback_query"] = {"id": "q", "from": user, "chat_instance": "fixture",
                                            "message": payload, "data": "7tg:cancel:" + "a" * 32}
            else:
                update["message"] = payload
            await app.process_update(Update.de_json(update, app.bot))

        for action in ("/start", "/about", "https://7tv.app/emotes/test", "callback"):
            await process(action, 44)
            await process(action, 42, "group")
        for handler in (command, message, callback):
            handler.assert_not_awaited()
        for action in ("/start", "/about", "https://7tv.app/emotes/test", "callback"):
            await process(action, 42)
        self.assertEqual(command.await_count, 2)
        message.assert_awaited_once()
        callback.assert_awaited_once()

    async def test_polling_conflict_stops_and_marks_the_process(self):
        app = SimpleNamespace(bot_data={}, stop_running=Mock())
        await report_error(None, SimpleNamespace(error=Conflict("test"), application=app))
        self.assertTrue(app.bot_data["conflict"])
        app.stop_running.assert_called_once()

    def test_credential_file_is_authoritative(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
                "CREDENTIALS_DIRECTORY": directory, "TELEGRAM_BOT_TOKEN": "1:fixture"}, clear=True):
            with self.assertRaises(FileNotFoundError):
                read_token()
            (Path(directory) / "telegram-token").write_text("2:safe_fixture\n", encoding="ascii")
            self.assertEqual(read_token(), "2:safe_fixture")
