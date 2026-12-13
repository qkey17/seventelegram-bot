import asyncio
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZIP_STORED, ZipFile

import httpx
from telegram import InputFile
from telegram.error import TimedOut
from telegram.request import HTTPXRequest, RequestData
from telegram.request._requestparameter import RequestParameter

from bot.handlers import INTRO, TelegramJob, about_command
from experiments.verify_telegram_receipts import verify
from jobs.results import DeliveryLimit, archive_part, entry_size, manifest, plan
from jobs.scheduler import ItemResult, Job, JobResult, Limits, Scheduler
from jobs.spool import Spool
from seven_tv.api import Target

TARGET = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")


def fixture(directory, count, size=70):
    items = []
    for index in range(count):
        name = f"{index + 1:04}-same.webp"
        (directory / name).write_bytes(bytes([index % 256]) * size)
        items.append(ItemResult("same", "success", filename=name, bytes=size, truncated=index == 0))
    items.append(ItemResult("../private/path", "failed", "not_found"))
    return JobResult("private-job", TARGET, "cancelled", tuple(items))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_slot_pause_keeps_set_progress_and_persistent_wait_is_shown(self):
        loop = asyncio.get_running_loop()
        job = Job("unit", 1, 1, TARGET, Path("."), loop.create_future(), loop.time() + 60)
        job.items = (None, None)
        job.outcomes.append(ItemResult("one", "success"))
        origin = SimpleNamespace(reply_text=AsyncMock())
        presentation = TelegramJob(origin, 4000)
        scheduler = Scheduler(None, Path("."))
        scheduler._set_status(job, "waiting_conversion")
        with patch("jobs.scheduler.RESOURCE_WAIT_NOTICE_SECONDS", 0.02), \
                patch("bot.handlers.RESOURCE_WAIT_NOTICE_SECONDS", 0.02):
            watcher = asyncio.create_task(scheduler._watch(job, presentation.notify))
            try:
                async with asyncio.timeout(1):
                    while origin.reply_text.return_value.edit_text.await_count == 0:
                        await asyncio.sleep(0.002)
                self.assertEqual(origin.reply_text.call_args.args[0], "Обрабатываю набор.\nОбработано: 1 из 2.")
                self.assertEqual(origin.reply_text.return_value.edit_text.call_args.args[0],
                                 "Ожидаю свободные ресурсы.\nОбработано: 1 из 2.")
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    async def test_exact_boundary_and_independent_582_item_archives(self):
        result = fixture(self.directory, 582, 120000)
        ceiling = 19_000_000
        parts, info = plan(result, self.directory, ceiling)
        self.assertGreater(len(parts), 1)
        exact = 22 + entry_size("manifest.txt", len(info)) + entry_size(parts[0][0].name, 120000)
        self.assertEqual(len(plan(result, self.directory, exact)[0]), 582)
        with self.assertRaises(DeliveryLimit):
            plan(result, self.directory, exact - 1)
        names = []
        for index, files in enumerate(parts, 1):
            package = await archive_part(result, self.directory, files, info, index, len(parts), ceiling)
            self.assertEqual(package.size, 22 + entry_size("manifest.txt", len(info))
                             + sum(entry_size(f.name, f.size) for f in files))
            self.assertLessEqual(package.size, ceiling)
            self.assertIn(f"-{index:03}-of-", package.name)
            with ZipFile(package.path) as z:
                self.assertEqual(z.read("manifest.txt"), info)
                self.assertTrue(all(item.compress_type == ZIP_STORED for item in z.infolist()))
                self.assertIsNone(z.testzip())
                names.extend(z.namelist()[1:])
            package.path.unlink()
        self.assertEqual(names, [item.filename for item in result.items[:-1]])
        text = info.decode()
        self.assertIn("первые 3 секунды", text)
        self.assertIn("исходник отсутствует", text)
        self.assertNotIn("private", text)

    def test_rejects_unsafe_and_duplicate_archive_members(self):
        for names in (("../outside.webp",), ("A.webp", "a.webp")):
            (self.directory / "A.webp").write_bytes(b"safe")
            result = JobResult("id", TARGET, "finished", tuple(
                ItemResult("x", "success", filename=name) for name in names))
            with self.assertRaises(ValueError):
                plan(result, self.directory, 5000)

    def test_production_limit_and_explicit_readback_limit(self):
        result = fixture(self.directory, 1)
        item = result.items[0]
        overhead = 22 + entry_size("manifest.txt", len(manifest(result))) + entry_size(item.filename, 0)
        self.assertEqual(Limits().max_archive_bytes, 49_000_000)
        self.assertEqual(Limits(max_archive_bytes=19_000_000).max_archive_bytes, 19_000_000)
        with (self.directory / item.filename).open("r+b") as stream:
            stream.truncate(49_000_000 - overhead)
        self.assertEqual(len(plan(result, self.directory, Limits().max_archive_bytes)[0]), 1)
        with self.assertRaises(DeliveryLimit):
            plan(result, self.directory, 19_000_000)
        with (self.directory / item.filename).open("r+b") as stream:
            stream.truncate(49_000_001 - overhead)
        with self.assertRaises(DeliveryLimit):
            plan(result, self.directory, Limits().max_archive_bytes)

    async def test_partial_upload_stops_without_repeating_and_releases_first_part(self):
        result = fixture(self.directory, 3, 300)
        limit = 22 + entry_size("manifest.txt", len(manifest(result))) + entry_size("0001-same.webp", 300)
        message = SimpleNamespace(
            reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
            reply_document=AsyncMock(side_effect=[None, TimedOut()]),
        )
        job = TelegramJob(message, limit)
        self.assertEqual(await job.deliver(result, self.directory), "partial")
        self.assertEqual(message.reply_document.await_count, 2)
        self.assertFalse((self.directory / "0001-same.webp").exists())
        self.assertFalse((self.directory / "delivery.zip").exists())
        self.assertIn("Подтверждена отправка: 1 из 3", job.last_text)

    async def test_no_file_and_send_deadline(self):
        message = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
                                  reply_document=AsyncMock(side_effect=lambda *a, **kw: None))
        job = TelegramJob(message, 2000, seconds=0.05)
        empty = JobResult("id", TARGET, "cancelled", (ItemResult("x", "unprocessed"),))
        self.assertEqual(await job.deliver(empty, self.directory), "no_files")
        message.reply_document.assert_not_called()
        self.assertIn("Готовых файлов нет", job.last_text)

        async def slow(*args, **kwargs):
            await asyncio.sleep(5)

        message.reply_document.side_effect = slow
        self.assertEqual(await job.deliver(fixture(self.directory, 1), self.directory), "delivery_error")
        self.assertFalse((self.directory / "delivery.zip").exists())
        self.assertIn("0 из 1", job.last_text)

    async def test_intro(self):
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock()))
        await about_command(update, None)
        update.effective_message.reply_text.assert_awaited_once_with(INTRO)

    async def test_receipt_capture_and_mocked_download_hash(self):
        path = self.directory / "receipts" / "test.jsonl"
        data = b"unchanged bytes"
        (self.directory / "result.webp").write_bytes(data)
        origin = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock(
            return_value=SimpleNamespace(document=SimpleNamespace(file_id="offline-file"))))
        item = ItemResult("result", "success", filename="result.webp")
        result = JobResult("local", Target("emote", TARGET.id), "finished", (item,))
        self.assertEqual(await TelegramJob(origin, 2000, receipts=path).deliver(result, self.directory), "sent")
        self.assertEqual(json.loads(path.read_text())["sha256"], hashlib.sha256(data).hexdigest())

        async def download(target):
            target.write_bytes(data)

        client = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)))
        with patch("experiments.verify_telegram_receipts.Bot") as factory:
            factory.return_value.__aenter__.return_value = client
            self.assertTrue(await verify(path, ""))
        client.get_file.assert_awaited_once_with("offline-file")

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
