"""User-visible cards for ongoing and completed jobs."""

import asyncio
from collections import Counter
from pathlib import Path
import unittest

from bot.cards import final_card, progress_card
from jobs.scheduler import ItemResult, Job, JobResult
from test_scheduler import SET, SINGLE


class CardTests(unittest.IsolatedAsyncioTestCase):
    def job(self):
        loop = asyncio.get_running_loop()
        return Job("card", 1, 1, SET, Path("."), loop.create_future(), loop.time(), name="7TV <&>")

    async def test_queue_metadata_and_non_flickering_status(self):
        job = self.job()
        self.assertIn("Получаю данные", progress_card(job, 0))
        job.status, job.status_since = "queued", 1
        self.assertIn("Задание в очереди", progress_card(job, 3))
        job.status = "waiting_conversion"
        self.assertIn("Конвертация набора", progress_card(job, 3))
        self.assertIn("Ожидаю ресурсы", progress_card(job, 8))
        self.assertIn("7TV &lt;&amp;&gt;", progress_card(job, 8))

    async def test_estimate_updates_when_smaller_byte_limited_parts_are_created(self):
        job = self.job()
        job.total, job.processed, job.counts["success"] = 582, 247, 247
        job.planned_parts, job.planned_items, job.sent_parts = 1, 200, 1
        self.assertIn("Отправлено: 1 из ≈3 частей", progress_card(job, 9))
        job.planned_parts, job.planned_items, job.sent_parts = 2, 247, 2
        self.assertIn("Отправлено: 2 из ≈5 частей", progress_card(job, 9))
        job.total = 247
        self.assertIn("Отправлено: 2 из ≈2 частей", progress_card(job, 9))
        job.total, job.processed, job.counts["success"] = 4200, 0, 0
        job.planned_parts = job.planned_items = job.sent_parts = 0
        self.assertIn("Отправлено: 0 из ≈21 части", progress_card(job, 9))

    async def test_single_partial_cancelled_and_failed(self):
        single = JobResult("card", SINGLE, "finished", Counter(success=1), sent_items=1, sent_parts=1,
                           item=ItemResult("SHTO", "success"))
        self.assertIn("✅ Эмоут готов", final_card(single))
        self.assertIn("SHTO", final_card(single))
        self.assertNotIn("Отправлено:", final_card(single))
        partial = JobResult("card", SET, "finished", Counter(success=580, failed=2), delivery="sent",
                            sent_items=580, sent_parts=3, total=582, failures=("внутренняя запись",))
        self.assertIn("Готово: 580 / 582", final_card(partial))
        self.assertIn("Ошибок: 2", final_card(partial))
        self.assertIn("Отправлено: 3 части", final_card(partial))
        self.assertNotIn("внутренняя запись", final_card(partial))
        cancelled = JobResult("card", SET, "cancelled", Counter(success=22, unprocessed=10),
                              code="cancelled", sent_items=22, sent_parts=1, total=32)
        self.assertIn("Задание отменено", final_card(cancelled))
        self.assertNotIn("Отменено: 0", final_card(cancelled))
        error = JobResult("card", SET, "failed", Counter(), code="not_found")
        self.assertIn("7TV не нашёл эту ссылку", final_card(error))
