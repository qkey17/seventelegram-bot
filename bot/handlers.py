"""Telegram adapter for the local job scheduler."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from jobs.results import DeliveryLimit, archive_part, plan
from jobs.scheduler import RESOURCE_WAIT_NOTICE_SECONDS, Job, JobResult, SubmissionError, blocking
from seven_tv.api import parse_link

SCHEDULER_KEY = "scheduler"
CANCEL_PREFIX = "7tg:cancel:"
CANCEL_PATTERN = re.compile(r"^(?:cancel_job|7tg:cancel:[0-9a-f]{32})$")

STATUSES = {
    "metadata": "Задание принято. Получаю данные из 7TV",
    "waiting_disk": "Ожидаю свободные ресурсы",
    "queued": "Задание в очереди",
    "downloading": "Скачиваю эмоут",
    "waiting_conversion": "Ожидаю свободные ресурсы",
    "converting": "Конвертирую эмоут",
    "waiting_delivery": "Результаты готовы. Ожидаю отправку",
    "delivery_expired": "Срок отправки истёк",
}
SUBMISSION_MESSAGES = {
    "owner_busy": "У вас уже есть незавершённое задание.",
    "queue_full": "Очередь занята. Попробуйте немного позже.",
    "storage_error": "Не удалось создать временный каталог.",
    "unavailable": "Обработка сейчас недоступна.",
    "rate_limited": "Вы недавно создали задание. Попробуйте немного позже.",
    "repeat_limited": "Эта ссылка недавно обрабатывалась. Попробуйте немного позже.",
    "sets_busy": "Достигнут временный предел обработки наборов. Попробуйте позже.",
}
JOB_ERRORS = {
    "disk_limit": "Набор превышает доступный дисковый бюджет.",
    "set_limit": "В наборе слишком много элементов.",
    "not_found": "7TV не нашёл указанную ссылку.",
    "invalid_metadata": "7TV вернул неподдерживаемые сведения.",
    "deadline": "Истекло время обработки задания.",
    "storage_error": "Обработка остановлена из-за ошибки временного хранилища.",
    "resource_unavailable": "Обработка сейчас недоступна.",
}
INTRO = ("7TG превращает эмоуты 7TV в файлы для эмодзи Telegram. "
         "Пришлите прямую ссылку 7tv.app/emotes/… или 7tv.app/emote-sets/…. "
         "Эмоут придёт документом, набор — одним или несколькими ZIP-архивами.")
LOG = logging.getLogger(__name__)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _receipt(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=True) + "\n")


class TelegramJob:
    def __init__(self, message, archive_limit: int, seconds=600, receipts=None):
        self.origin = message
        self.status_message = None
        self.last_text = None
        self.archive_limit = archive_limit
        self.seconds = seconds
        self.receipts = receipts

    async def _status(self, text, markup=None) -> None:
        if self.status_message is None:
            self.status_message = await self.origin.reply_text(text, reply_markup=markup)
        else:
            await self.status_message.edit_text(text, reply_markup=markup)
        self.last_text = text

    async def notify(self, job: Job) -> None:
        state = ("Отмена запрошена" if job.stopped.is_set() and not job.processing_done.is_set()
                 else STATUSES.get(job.status, "Обрабатываю"))
        if (job.status == "waiting_conversion" and not job.stopped.is_set()
                and asyncio.get_running_loop().time() - job.status_since < RESOURCE_WAIT_NOTICE_SECONDS):
            state = "Обрабатываю набор" if job.target.kind == "set" else "Обрабатываю эмоут"
        text = f"{state}.\nОбработано: {len(job.outcomes)} из {len(job.items)}." if job.items else f"{state}."
        markup = None if job.stopped.is_set() or job.processing_done.is_set() else InlineKeyboardMarkup([[
            InlineKeyboardButton("Отменить", callback_data=f"{CANCEL_PREFIX}{job.id}")
        ]])
        if text != self.last_text:
            await self._status(text, markup)

    async def deliver(self, result: JobResult, directory: Path) -> str:
        sent = total = 0
        state = "no_files"
        try:
            async with asyncio.timeout(self.seconds):
                parts, info = await blocking(plan, result, directory, self.archive_limit)
                total = len(parts)
                if total:
                    try:
                        async with asyncio.timeout(4):
                            await self._status("Отправляю результаты.")
                    except (TelegramError, TimeoutError):
                        pass
                for index, files in enumerate(parts, 1):
                    bundled = result.target.kind == "set"
                    file = (await archive_part(result, directory, files, info, index, total, self.archive_limit)
                            if bundled else files[0])
                    try:
                        digest = await blocking(_digest, file.path) if self.receipts else None
                        caption = (f"Часть {index} из {total}." if total > 1 else
                                   "Анимация сокращена до первых трёх секунд."
                                   if not bundled and any(item.truncated for item in result.items) else None)
                        with file.path.open("rb") as stream:
                            document = InputFile(stream, filename=file.name, read_file_handle=False)
                            reply = await self.origin.reply_document(document, caption=caption,
                                                                     disable_content_type_detection=True, connect_timeout=8,
                                                                     read_timeout=30, write_timeout=60, pool_timeout=5)
                        sent += 1
                        if self.receipts:
                            try:
                                await blocking(_receipt, self.receipts, {"name": file.name, "size": file.size,
                                               "sha256": digest, "file_id": reply.document.file_id})
                            except (AttributeError, OSError):
                                LOG.warning("Telegram acceptance receipt was not recorded")
                        if bundled:
                            for original in files:
                                original.path.unlink()
                    finally:
                        if bundled:
                            file.path.unlink(missing_ok=True)
                state = "sent" if total else "no_files"
        except DeliveryLimit:
            state = "archive_limit"
        except (TelegramError, TimeoutError, OSError, ValueError):
            state = "delivery_error"
        counts = result.counts
        if result.status == "cancelled":
            title = JOB_ERRORS.get(result.code, "Задание отменено.")
        elif result.status == "failed":
            title = JOB_ERRORS.get(result.code, "Не удалось получить или подготовить данные 7TV.")
        else:
            title = "Обработка завершена."
        if state == "archive_limit":
            delivery = "\nОдин из файлов с манифестом превышает предел размера архива."
        elif sent < total:
            delivery = f"\nПодтверждена отправка: {sent} из {total}. Следующая отправка не подтверждена."
        elif total:
            delivery = f"\nОтправлено: {sent} из {total}."
        elif state == "delivery_error":
            delivery = "\nНе удалось подготовить файлы к отправке."
        else:
            delivery = "\nГотовых файлов нет."
        summary = (f"{title}\nГотово: {counts['success']}. Ошибок: {counts['failed']}."
                   f"\nОтменено: {counts['cancelled']}. Не обработано: {counts['unprocessed']}.{delivery}")
        try:
            async with asyncio.timeout(4):
                await self._status(summary)
        except (TelegramError, TimeoutError):
            # A status edit failure after a successful upload must not
            # reclassify the document as undelivered.
            pass
        outcome = "partial" if 0 < sent < total else "sent" if sent and sent == total else state
        video_bytes = max((item.bytes for item in result.items if item.format == "webm" and item.state == "success"),
                          default=0) if outcome == "sent" else 0
        LOG.info("telegram_delivery kind=%s status=%s outcome=%s documents=%d video_max_bytes=%d",
                 result.target.kind, result.status, outcome, sent, video_bytes)
        return outcome


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if message is None or user is None or chat is None:
        return
    text = message.text or ""
    target = parse_link(text)
    if target is None:
        if "7tv.app" in text:
            await message.reply_text("Пришлите прямую HTTPS-ссылку на эмоут или набор 7TV.")
        return
    scheduler = context.application.bot_data[SCHEDULER_KEY]
    settings = context.application.bot_data.get("settings")
    presenter = TelegramJob(message, scheduler.limits.max_archive_bytes, scheduler.limits.result_seconds,
                            settings.receipts if settings else None)
    try:
        scheduler.submit(user.id, chat.id, target, notify=presenter.notify, deliver=presenter.deliver,
                         delivery_grace=5)
    except SubmissionError as exc:
        await message.reply_text(SUBMISSION_MESSAGES.get(str(exc), "Задание не принято."))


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
    await query.answer("Отмена запрошена." if cancelled else "Задание уже недоступно или принадлежит другому пользователю.")
    LOG.info("telegram_cancel accepted=%s", cancelled)


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(INTRO)
        LOG.info("telegram_info_reply")
