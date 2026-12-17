"""Telegram adapter for the local job scheduler."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.cards import BAD_LINK, INTRO, SUBMISSION_MESSAGES, final_card, progress_card
from jobs.results import DeliveryFile
from jobs.scheduler import Job, JobResult, SubmissionError, blocking
from seven_tv.api import parse_link

SCHEDULER_KEY = "scheduler"
CANCEL_PREFIX = "7tg:cancel:"
CANCEL_PATTERN = re.compile(r"^(?:cancel_job|7tg:cancel:[0-9a-f]{32})$")

LOG = logging.getLogger(__name__)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _receipt(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=True) + "\n")


class TelegramJob:
    def __init__(self, message, receipts=None):
        self.origin = message
        self.status_message = None
        self.last_text = None
        self.last_markup = None
        self.first_archive = None
        self.caption_update = None
        self.receipts = receipts

    async def _status(self, text, markup=None) -> None:
        if text == self.last_text and markup == self.last_markup:
            return
        if self.status_message is None:
            self.status_message = await self.origin.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        else:
            await self.status_message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        self.last_text, self.last_markup = text, markup

    async def notify(self, job: Job) -> None:
        text = progress_card(job, asyncio.get_running_loop().time())
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("🚫 Отменить", callback_data=f"{CANCEL_PREFIX}{job.id}")
        ]]) if job.can_cancel() else None
        await self._status(text, markup)

    async def send(self, file: DeliveryFile, part: int | None, truncated: bool) -> None:
        digest = await blocking(_digest, file.path) if self.receipts else None
        caption = (f"📦 Часть {part}" if part is not None and part > 1 else
                   "✂️ Первые 3 секунды анимации" if truncated else None)
        with file.path.open("rb") as stream:
            document = InputFile(stream, filename=file.name, read_file_handle=False)
            reply = await self.origin.reply_document(document, caption=caption, disable_content_type_detection=True,
                                                      connect_timeout=8, read_timeout=30, write_timeout=60,
                                                      pool_timeout=5)
        if part == 1:
            self.first_archive = reply
        elif part == 2 and self.first_archive is not None:
            self.caption_update = asyncio.create_task(self._number_first_archive(self.first_archive))
            self.first_archive = None
        if self.receipts:
            try:
                await blocking(_receipt, self.receipts, {"name": file.name, "size": file.size,
                               "sha256": digest, "file_id": reply.document.file_id})
            except (AttributeError, OSError):
                LOG.warning("Telegram acceptance receipt was not recorded")

    @staticmethod
    async def _number_first_archive(message) -> None:
        try:
            async with asyncio.timeout(1):
                await message.edit_caption(caption="📦 Часть 1")
        except (TelegramError, TimeoutError):
            pass

    async def finish(self, result: JobResult) -> None:
        try:
            await self._status(final_card(result))
        except (TelegramError, TimeoutError):
            pass
        if self.caption_update is not None:
            await self.caption_update
        LOG.info("telegram_delivery kind=%s status=%s outcome=%s documents=%d video_max_bytes=%d",
                 result.target.kind, result.status, result.delivery, result.sent_parts, result.video_max_bytes)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if message is None or user is None or chat is None:
        return
    text = message.text or ""
    target = parse_link(text)
    if target is None:
        if "7tv.app" in text:
            await message.reply_text(BAD_LINK, parse_mode=ParseMode.HTML)
        return
    scheduler = context.application.bot_data[SCHEDULER_KEY]
    settings = context.application.bot_data.get("settings")
    presenter = TelegramJob(message, settings.receipts if settings else None)
    try:
        scheduler.submit(user.id, chat.id, target, notify=presenter.notify, send=presenter.send,
                         finish=presenter.finish)
    except SubmissionError as exc:
        await message.reply_text(SUBMISSION_MESSAGES.get(str(exc), "⚠️ <b>Задание не принято</b>"),
                                 parse_mode=ParseMode.HTML)


async def handle_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, chat = update.callback_query, update.effective_chat
    if query is None:
        return
    data = query.data
    cancelled = False
    if (chat is not None and isinstance(data, str) and data.startswith(CANCEL_PREFIX)
            and CANCEL_PATTERN.fullmatch(data)):
        scheduler = context.application.bot_data[SCHEDULER_KEY]
        cancelled = scheduler.cancel(data[len(CANCEL_PREFIX):], query.from_user.id, chat.id)
    await query.answer("Отмена запрошена" if cancelled else "Задание уже недоступно")
    LOG.info("telegram_cancel accepted=%s", cancelled)


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(INTRO, parse_mode=ParseMode.HTML)
        LOG.info("telegram_info_reply")
