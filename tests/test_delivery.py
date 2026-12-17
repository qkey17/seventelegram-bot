import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZIP_STORED, ZipFile

import httpx
from telegram import InputFile
from telegram.constants import ParseMode
from telegram.request import HTTPXRequest, RequestData
from telegram.request._requestparameter import RequestParameter

from bot.handlers import INTRO, TelegramJob, about_command
from experiments.verify_telegram_receipts import verify
from jobs.results import Batch, DeliveryFile, entry_size, failure_line
from jobs.scheduler import Job, JobResult, Limits, Scheduler
from jobs.spool import Spool
from seven_tv.api import Target

TARGET = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")


def fixture(directory, index, size=70):
    name = f"{index:04}-same.webp"
    path = directory / name
    path.write_bytes(bytes([index % 256]) * size)
    return DeliveryFile(path, name, size)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    async def test_short_slot_pause_and_explicit_transition_to_useful_work(self):
        loop = asyncio.get_running_loop()
        job = Job("unit", 1, 1, TARGET, Path("."), loop.create_future(), loop.time())
        job.total, job.processed, job.counts["success"] = 2, 1, 1
        origin = SimpleNamespace(reply_text=AsyncMock())
        presentation = TelegramJob(origin)
        scheduler = Scheduler(None, Path("."))
        scheduler._set_status(job, "waiting_conversion")
        with patch("jobs.scheduler.RESOURCE_WAIT_NOTICE_SECONDS", 0.05), \
                patch("bot.cards.RESOURCE_WAIT_NOTICE_SECONDS", 0.05):
            watcher = asyncio.create_task(scheduler._watch(job, presentation.notify))
            try:
                editor = origin.reply_text.return_value.edit_text
                async with asyncio.timeout(1):
                    while editor.await_count == 0:
                        await asyncio.sleep(0.002)
                    self.assertIn("Конвертация набора", origin.reply_text.call_args.args[0])
                    self.assertIn("Ожидаю ресурсы", editor.call_args.args[0])
                    self.assertIn("Обработано: 1 / 2", editor.call_args.args[0])
                    scheduler._set_status(job, "converting")
                    while editor.await_count < 2:
                        await asyncio.sleep(0.002)
                    self.assertIn("Конвертация набора", editor.call_args.args[0])
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    def test_exact_boundary_manifest_and_stored_contents(self):
        file = fixture(self.directory, 1, 300)
        batch = Batch(TARGET.id, 1, 5000, skipped=2)
        self.assertTrue(batch.add(file, True))
        exact = 22 + entry_size("manifest.txt", len(batch.info)) + entry_size(file.name, file.size)
        boundary = Batch(TARGET.id, 1, exact, skipped=2)
        self.assertTrue(boundary.add(file, True))
        self.assertTrue(boundary.full())
        package = boundary.write(self.directory, Event())
        self.assertEqual(package.size, exact)
        self.assertTrue(package.name.endswith("-part-001.zip"))
        with ZipFile(package.path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertTrue(all(item.compress_type == ZIP_STORED for item in archive.infolist()))
            self.assertEqual(archive.namelist(), ["manifest.txt", file.name])
            self.assertEqual(archive.read(file.name), file.path.read_bytes())
            text = archive.read("manifest.txt").decode()
            self.assertIn("первые 3 секунды", text)
            self.assertRegex(text, r"Пропущено при подготовке части: +2")
        self.assertFalse(Batch(TARGET.id, 1, exact - 1).add(file, True))

    def test_rejects_unsafe_and_duplicate_archive_members(self):
        batch = Batch(TARGET.id, 1, 5000)
        path = (self.directory / "A.webp")
        path.write_bytes(b"safe")
        self.assertTrue(batch.add(DeliveryFile(path, "A.webp", 4), False))
        for name in ("../outside.webp", "a.webp"):
            with self.assertRaises(ValueError):
                batch.add(DeliveryFile(path, name, 4), False)

    def test_failure_examples_are_bounded_and_cannot_displace_first_file(self):
        sample = fixture(self.directory, 1, 300)
        reference = Batch(TARGET.id, 1, 5000)
        self.assertTrue(reference.add(sample, False))
        exact = 22 + entry_size("manifest.txt", len(reference.info)) + entry_size(sample.name, sample.size)
        bounded = Batch(TARGET.id, 1, exact)
        for index in range(1, 12):
            bounded.skip(failure_line(index, "../unsafe/Alias", "budget_exhausted"))
        self.assertLessEqual(len(bounded.failures), 5)
        self.assertTrue(bounded.add(sample, False))
        self.assertNotIn(b"../", bounded.info)
        self.assertIn(b"11", bounded.info)
        self.assertEqual(bounded.write(self.directory, Event()).size, exact)

    def test_production_limit_and_explicit_readback_limit(self):
        name = "sparse.webp"
        path = self.directory / name
        batch = Batch(TARGET.id, 1, 49_000_000)
        self.assertTrue(batch.add(DeliveryFile(path, name, 1), False))
        overhead = 22 + entry_size("manifest.txt", len(batch.info)) + entry_size(name, 0)
        self.assertEqual(Limits().max_archive_bytes, 49_000_000)
        self.assertEqual(Limits(max_archive_bytes=19_000_000).max_archive_bytes, 19_000_000)
        exact = DeliveryFile(path, name, 49_000_000 - overhead)
        with path.open("wb") as stream:
            stream.truncate(exact.size)
        boundary = Batch(TARGET.id, 1, Limits().max_archive_bytes)
        self.assertTrue(boundary.add(exact, False))
        self.assertEqual(boundary.write(self.directory, Event()).size, 49_000_000)
        self.assertFalse(Batch(TARGET.id, 1, 19_000_000).add(exact, False))
        above = DeliveryFile(path, name, exact.size + 1)
        self.assertFalse(Batch(TARGET.id, 1, Limits().max_archive_bytes).add(above, False))

    async def test_no_file_summary(self):
        message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
        job = TelegramJob(message)
        empty = JobResult("id", TARGET, "cancelled", Counter(unprocessed=1), total=1)
        await job.finish(empty)
        message.reply_document.assert_not_called()
        self.assertIn("Не обработано: 1", job.last_text)
        self.assertNotIn("Части", job.last_text)

    async def test_intro(self):
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock()))
        await about_command(update, None)
        update.effective_message.reply_text.assert_awaited_once_with(INTRO, parse_mode=ParseMode.HTML)

    async def test_receipt_capture_and_mocked_download_hash(self):
        path = self.directory / "receipts" / "test.jsonl"
        data = b"unchanged bytes"
        (self.directory / "result.webp").write_bytes(data)
        origin = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock(
            return_value=SimpleNamespace(document=SimpleNamespace(file_id="offline-file"))))
        await TelegramJob(origin, receipts=path).send(DeliveryFile(self.directory / "result.webp",
                                                                  "result.webp", len(data)), None, False)
        self.assertEqual(json.loads(path.read_text())["sha256"], hashlib.sha256(data).hexdigest())

        async def download(target):
            target.write_bytes(data)

        client = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)))
        with patch("experiments.verify_telegram_receipts.Bot") as factory:
            factory.return_value.__aenter__.return_value = client
            self.assertTrue(await verify(path, ""))
        client.get_file.assert_awaited_once_with("offline-file")

    async def test_first_caption_updates_after_second_confirmation_before_finish(self):
        first = SimpleNamespace(edit_caption=AsyncMock())
        origin = SimpleNamespace(reply_document=AsyncMock(side_effect=[first, object()]))
        presenter = TelegramJob(origin)
        file = fixture(self.directory, 1)
        await presenter.send(file, 1, False)
        first.edit_caption.assert_not_called()
        await presenter.send(file, 2, False)
        await asyncio.wait_for(presenter.caption_update, 2)
        first.edit_caption.assert_awaited_once_with(caption="📦 Часть 1")

    async def test_ptb_httpx_stream_large_file_without_reading_whole_body(self):
        class Transport(httpx.AsyncBaseTransport):
            count = 0

            async def handle_async_request(self, request):
                async for chunk in request.stream:
                    self.count += chunk.count(b"\xa7")
                return httpx.Response(200, content=b"{}")

        class Tracked:
            def __init__(self, stream):
                self.stream = stream
                self.reads = []

            def read(self, size=-1):
                self.reads.append(size)
                return self.stream.read(size)

            def __getattr__(self, attr):
                return getattr(self.stream, attr)

        path = self.directory / "large.zip"
        block = b"\xa7" * 1024**2
        with path.open("wb") as stream:
            for _ in range(21):
                stream.write(block)
        transport = Transport()
        request = HTTPXRequest(httpx_kwargs={"transport": transport})
        try:
            with path.open("rb") as stream:
                tracked = Tracked(stream)
                upload = InputFile(tracked, filename=path.name, read_file_handle=False)
                payload = RequestData([RequestParameter.from_input("document", upload)])
                self.assertEqual(tracked.reads, [])
                self.assertEqual(await request.do_request("http://example.invalid/upload", "POST", payload), (200, b"{}"))
                self.assertTrue(tracked.reads)
                self.assertTrue(all(0 < size <= 65536 for size in tracked.reads))
                self.assertEqual(transport.count, 21 * 1024**2)
        finally:
            await request.shutdown()


class SpoolTests(unittest.TestCase):
    def test_exclusion_recovery_and_conservative_same_boot_policy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, second = Spool(root), Spool(root)
            first.boot = second.boot = "a" * 36
            first.acquire()
            try:
                active = first.create()
                with self.assertRaises(OSError):
                    second.acquire()
                first.recover()
                self.assertTrue(active.is_dir())
                with self.assertRaises(RuntimeError):
                    second.recover_confirmed_stopped(active.name)
                foreign = root / ("run-" + "f" * 32)
                foreign.mkdir()
            finally:
                first.release()
            second.acquire()
            try:
                second.recover()
                self.assertTrue(active.is_dir())
                second.boot = "b" * 36
                second.recover()
                self.assertFalse(active.exists())
                self.assertTrue(foreign.is_dir())
                with self.assertRaises(ValueError):
                    second.recover_confirmed_stopped(foreign.name)
                with self.assertRaises(ValueError):
                    second.recover_confirmed_stopped("../outside")
                old = second.create()
                second.recover_confirmed_stopped(old.name)
                self.assertFalse(old.exists())
                fresh = second.create()
                second.finish(fresh)
                self.assertFalse(fresh.exists())
            finally:
                second.release()
