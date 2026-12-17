"""Compact Telegram HTML cards with bounded, escaped metadata."""

from html import escape
from math import ceil
from unicodedata import category

from jobs.results import PART_ITEMS
from jobs.scheduler import RESOURCE_WAIT_NOTICE_SECONDS

INTRO = ("🎨 <b>7TG Converter</b>\n\n"
         "Пришлите ссылку на эмоут или набор с 7tv.app. "
         "Эмоут придёт документом, набор — ZIP-архивами по мере готовности")

SUBMISSION_MESSAGES = {
    "owner_busy": "⚠️ <b>У вас уже есть задание</b>\nДождитесь результата или отмените его в карточке",
    "queue_full": "⏳ <b>Очередь заполнена</b>\nПопробуйте позже",
    "storage_error": "⚠️ <b>Временное хранилище недоступно</b>",
    "unavailable": "⚠️ <b>Обработка сейчас недоступна</b>",
    "rapid_cancel_limit": "⚠️ <b>Слишком много быстрых отмен</b>\nПопробуйте немного позже",
}
BAD_LINK = "🔗 <b>Нужна прямая ссылка 7TV</b>\nПодойдут ссылки на эмоуты и наборы"
JOB_ERRORS = {
    "disk_limit": "Недостаточно временного места",
    "not_found": "7TV не нашёл эту ссылку",
    "invalid_metadata": "7TV вернул неподдерживаемые данные",
    "invalid_pagination": "Не удалось дочитать набор из 7TV",
    "set_changed": "Набор изменился во время обработки",
    "idle_timeout": "Обработка остановилась из-за длительного отсутствия прогресса",
    "storage_error": "Ошибка временного хранилища",
    "resource_unavailable": "Обработка сейчас недоступна",
    "archive_limit": "Файл превышает предел размера ZIP",
    "delivery_error": "Отправка не подтверждена",
    "expired": "Истекло время отправки",
}


def _title(title, is_set, name):
    # Names come from a third party. Drop invisible controls and escape HTML.
    label = "".join(c for c in (name or "")[:80] if category(c)[0] != "C" or c.isspace())
    label = " ".join(label.split())
    return f"<b>{title}</b>\n\n{'📦' if is_set else '🎨'} {escape(label or ('Набор 7TV' if is_set else 'Эмоут 7TV'))}"


def _parts_estimate(job):
    remaining = max(0, (job.total or 0) - job.processed)
    if job.stopped.is_set() or job.processing_done.is_set():
        remaining = 0
    elif job.processed:
        remaining = ceil(remaining * job.counts["success"] / job.processed)
    unpackaged = job.counts["success"] - job.planned_items + remaining
    capacity = job.planned_items / job.planned_parts if job.planned_parts else PART_ITEMS
    return max(job.sent_parts, job.planned_parts + ceil(max(0, unpackaged) / capacity))


def _parts_word(count, *, estimated=False):
    if count % 100 not in range(11, 15):
        if count % 10 == 1:
            return "части" if estimated else "часть"
        if not estimated and count % 10 in (2, 3, 4):
            return "части"
    return "частей"


def progress_card(job, now):
    is_set = job.target.kind == "set"
    working = "Конвертация набора" if is_set else "Конвертация эмоута"
    if job.stopped.is_set():
        title = "🚫 Отменяю задание" if job.reason == "cancelled" else "⏳ Завершаю обработку"
    elif job.status in {"complete", "delivery_backpressure"}:
        title = {"sending": "📤 Отправляю результат",
                 "waiting_delivery": "🕓 Ожидаю отправку"}.get(job.delivery_state, "📦 Готовлю выдачу")
    elif job.status == "metadata" and not job.processed:
        title = "🔎 Получаю данные 7TV"
    elif job.status == "queued" and not job.processed:
        title = "🕓 Задание в очереди"
    elif job.status in {"waiting_disk", "waiting_conversion"} and now - job.status_since >= RESOURCE_WAIT_NOTICE_SECONDS:
        title = "🕓 Ожидаю ресурсы"
    else:
        title = f"⏳ {working}"
    rows = [_title(title, is_set, job.name)]
    if is_set and job.total:
        rows.append(f"🎨 Обработано: {job.processed} / {job.total}")
        if job.counts["failed"]:
            rows.append(f"❗ Ошибок: {job.counts['failed']}")
        estimate = _parts_estimate(job)
        if estimate > 1:
            rows.append(f"📤 Отправлено: {job.sent_parts} из ≈{estimate} {_parts_word(estimate, estimated=True)}")
    return "\n".join(rows)


def final_card(result):
    is_set = result.target.kind == "set"
    counts = result.counts
    ready = counts["success"]
    sent = result.sent_items
    if result.status == "cancelled" and result.code == "cancelled":
        title = "🚫 Задание отменено"
    elif sent and (result.status != "finished" or counts["failed"] or sent < ready):
        title = "⚠️ Набор обработан частично" if is_set else "⚠️ Доставка неполная"
    elif result.status != "finished" or not sent:
        title = "❌ Результат не получен"
    else:
        title = "✅ Набор готов" if is_set else "✅ Эмоут готов"
    rows = [_title(title, is_set, result.name or (result.item.name if result.item else None))]
    if is_set and ready:
        rows.append(f"🎨 Готово: {ready}" + (f" / {result.total}" if result.total and ready != result.total else ""))
    for key, label in (("failed", "❗ Ошибок"), ("cancelled", "🚫 Отменено"), ("unprocessed", "⏭ Не обработано")):
        if counts[key]:
            rows.append(f"{label}: {counts[key]}")
    if is_set and result.sent_parts > 1:
        parts = result.sent_parts
        rows.append(f"📤 Отправлено: {parts} {_parts_word(parts)}")
    if sent < ready:
        rows.append(f"📎 Доставлено файлов: {sent} / {ready}")
    if result.code in JOB_ERRORS:
        rows.append(JOB_ERRORS[result.code])
    elif result.delivery in {"partial", "delivery_error", "expired"}:
        rows.append("Отправка подтверждена частично" if sent else "Отправка не подтверждена")
    elif not sent and not counts["failed"] and result.status == "finished":
        rows.append("Готовых файлов нет")
    return "\n".join(rows)
