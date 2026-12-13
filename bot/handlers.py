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

from jobs.results import DeliveryFile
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
}
SUBMISSION_MESSAGES = {
    "owner_busy": "У вас уже есть незавершённое задание.",
    "queue_full": "Очередь занята. Попробуйте немного позже.",
    "storage_error": "Не удалось создать временный каталог.",
    "unavailable": "Обработка сейчас недоступна.",
    "rapid_cancel_limit": "Было слишком много быстрых отмен подряд. Попробуйте немного позже.",
}
JOB_ERRORS = {
    "disk_limit": "Недостаточно временного места для обработки.",
    "not_found": "7TV не нашёл указанную ссылку.",
    "invalid_metadata": "7TV вернул неподдерживаемые сведения.",
    "invalid_pagination": "Не удалось дочитать набор из 7TV.",
    "set_changed": "Набор изменился во время обработки.",
    "idle_timeout": "Обработка остановлена из-за длительного отсутствия прогресса.",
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
    def __init__(self, message, receipts=None):
        self.origin = message
        self.status_message = None
        self.last_text = None
        self.last_markup = None
        self.receipts = receipts

    async def _status(self, text, markup=None) -> None:
        if text == self.last_text and markup == self.last_markup:
            return
        if self.status_message is None:
            self.status_message = await self.origin.reply_text(text, reply_markup=markup)
        else:
            await self.status_message.edit_text(text, reply_markup=markup)
        self.last_text, self.last_markup = text, markup

    async def notify(self, job: Job) -> None:
        if job.stopped.is_set() and not job.processing_done.is_set():
            state = "Отмена запрошена" if job.reason == "cancelled" else "Завершаю обработку"
        elif job.status in {"complete", "delivery_backpressure"}:
            if job.delivery_state == "sending":
                state = "Отправляю результаты"
            elif job.delivery_state:
                state = "Результаты готовы. Ожидаю отправку"
            else:
                state = "Готовлю результаты к отправке"
        else:
            state = STATUSES.get(job.status, "Обрабатываю")
            if job.status == "metadata" and job.processed:
                state = "Получаю следующую часть набора из 7TV"
            if (job.status == "waiting_conversion"
                    and asyncio.get_running_loop().time() - job.status_since < RESOURCE_WAIT_NOTICE_SECONDS):
                state = "Обрабатываю набор" if job.target.kind == "set" else "Обрабатываю эмоут"
        text = f"{state}."
        if job.target.kind == "set" and job.total is not None:
            text += (f"\nОбработано: {job.processed} из {job.total}. "
                     f"Готово: {job.counts['success']}. Ошибок: {job.counts['failed']}."
                     f"\nОтправлено частей: {job.sent_parts}.")
            if job.delivery_state == "sending" and job.status not in {"complete", "delivery_backpressure"}:
                text += " Отправляю часть."
        markup = None if job.stopped.is_set() or job.processing_done.is_set() else InlineKeyboardMarkup([[
            InlineKeyboardButton("Отменить", callback_data=f"{CANCEL_PREFIX}{job.id}")
        ]])
        await self._status(text, markup)

    async def send(self, file: DeliveryFile, part: int | None, truncated: bool) -> None:
        digest = await blocking(_digest, file.path) if self.receipts else None
        caption = (f"Часть {part}." if part is not None else
                   "Анимация сокращена до первых трёх секунд." if truncated else None)
        with file.path.open("rb") as stream:
            document = InputFile(stream, filename=file.name, read_file_handle=False)
            reply = await self.origin.reply_document(document, caption=caption, disable_content_type_detection=True,
                                                      connect_timeout=8, read_timeout=30, write_timeout=60,
                                                      pool_timeout=5)
        if self.receipts:
            try:
                await blocking(_receipt, self.receipts, {"name": file.name, "size": file.size,
                               "sha256": digest, "file_id": reply.document.file_id})
            except (AttributeError, OSError):
                LOG.warning("Telegram acceptance receipt was not recorded")

    async def finish(self, result: JobResult) -> None:
        if result.status == "cancelled":
            title = JOB_ERRORS.get(result.code, "Задание отменено.")
        elif result.status == "failed":
            title = JOB_ERRORS.get(result.code, "Обработка завершилась с ошибкой.")
        else:
            title = "Обработка завершена."
        counts = result.counts
        if result.target.kind == "set":
            delivery = f"Отправлено частей: {result.sent_parts}. Эмоутов: {result.sent_items}."
        else:
            delivery = "Документ отправлен." if result.sent_parts else "Файл не отправлен."
        if result.delivery in {"partial", "delivery_error", "expired"}:
            delivery += " Следующая отправка не подтверждена."
        if result.code == "archive_limit":
            delivery += " Один из файлов превышает предел размера ZIP."
        remaining = ("неизвестно" if result.target.kind == "set" and result.total is None
                     else str(counts["unprocessed"]))
        summary = (f"{title}\nГотово: {counts['success']}. Ошибок: {counts['failed']}. "
                   f"Отменено: {counts['cancelled']}. Не обработано: {remaining}.\n{delivery}")
        if result.failures and result.target.kind == "set":
            summary += "\n\n" + "\n".join(result.failures)
            if counts["failed"] > len(result.failures):
                summary += f"\nЕщё ошибок: {counts['failed'] - len(result.failures)}."
        try:
            await self._status(summary)
        except (TelegramError, TimeoutError):
            pass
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
            await message.reply_text("Пришлите прямую HTTPS-ссылку на эмоут или набор 7TV.")
        return
    scheduler = context.application.bot_data[SCHEDULER_KEY]
    settings = context.application.bot_data.get("settings")
    presenter = TelegramJob(message, settings.receipts if settings else None)
    try:
        scheduler.submit(user.id, chat.id, target, notify=presenter.notify, send=presenter.send,
                         finish=presenter.finish)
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
