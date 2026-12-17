"""Job fairness, state transitions, resource ownership and bot adapters."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from telegram.error import TimedOut

from bot.handlers import CANCEL_PREFIX, SCHEDULER_KEY, TelegramJob, handle_cancel, handle_message
from config import Settings
from converter.core import ConversionError, VIDEO_BUDGET
from jobs.results import DeliveryFile
from jobs.scheduler import Limits, Scheduler, SCRATCH_BYTES, SubmissionError, blocking
from jobs.traffic import Traffic, TrafficLimits
from main import stop_jobs
from seven_tv.api import Emote, Page, SevenTVError, Target, Variant

SET = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")
SINGLE = Target("emote", "01G6REDHHR00068806HB3KD81P")
WEBP = Variant("4x.webp", "webp", 128, 128, 1, 100)
SMALL = Variant("3x.webp", "webp", 96, 96, 1, 80)

def item(name, animated=False, variants=(WEBP,)):
    return Emote(SINGLE.id, name, animated, variants)


class Client:
    def __init__(self, data):
        self.data = data
        self.closed = False
        self.calls = []
        self.failure = {}
        self.before_fetch = None
        self.before_download = None
        self.set_name = None

    async def pages(self, target):
        if self.before_fetch:
            await self.before_fetch(target)
        items = self.data[target.kind]
        for start in range(0, len(items), 64):
            yield Page(len(items), items[start:start + 64], self.set_name)
        if not items:
            yield Page(0, ())

    async def download(self, emote, variant, path):
        self.calls.append((emote.name, variant.name))
        if self.before_download:
            await self.before_download(emote)
        failure = self.failure.get((emote.name, variant.name))
        if failure:
            raise SevenTVError(failure)
        content = f"{int(emote.animated)}:{emote.name}".encode()
        path.write_bytes(content)
        return len(content)

    async def close(self):
        self.closed = True


def fake_converter(source, work, options, *, cancel):
    if cancel.is_set():
        raise ConversionError("cancelled", "fixture")
    media = source.read_bytes()
    fmt = "webm" if media.startswith(b"1:") else options.static_format
    output = work / f"output.{fmt}"
    output.write_bytes(media)
    return SimpleNamespace(path=output, validation="local", format=fmt, truncated=False)


async def until(predicate, seconds=6):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.002)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, data, *, limits=None, convert_file=fake_converter, admission=None, traffic=None):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        client = Client(data)
        self.root = Path(temporary.name)
        scheduler = Scheduler(client, self.root, limits, convert_file=convert_file, admission=admission,
                              traffic=traffic)
        scheduler.start()
        self.addAsyncCleanup(scheduler.close)
        return scheduler, client

    async def test_video_disk_reservation_and_exact_result_boundary(self):
        for size in (VIDEO_BUDGET, VIDEO_BUDGET + 1):
            def converter(source, work, options, *, cancel):
                output = fake_converter(source, work, options, cancel=cancel)
                output.path.write_bytes(bytes(size))
                return output

            service, _ = self.make({"emote": (item("video", animated=True),)}, convert_file=converter)
            reserved = []

            result = await service.submit(1, 1, SINGLE, send=AsyncMock(side_effect=lambda *_:
                                          reserved.append(service.reserved_bytes))).wait()

            self.assertEqual(reserved, [SCRATCH_BYTES + 65536 + 4096] if size == VIDEO_BUDGET else [])
            expected = "success" if size == VIDEO_BUDGET else "failed"
            self.assertEqual(result.items[0].state, expected)
            self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)
            await service.close()

    async def test_diagnostics_distinguish_cdn_and_codec_without_identifiers(self):
        def encoder_timeout(*args, **kwargs):
            raise ConversionError("timeout", "fixture-private /path", stage="vp9_encode")

        name = "emote-private"
        service, client = self.make({"emote": (item(name, variants=(WEBP, SMALL)),)}, convert_file=encoder_timeout)
        client.failure[(name, WEBP.name)] = "not_found"
        with self.assertLogs("jobs.scheduler", level="INFO") as logs:
            result = await service.submit(123456, 987654, SINGLE).wait()
        self.assertEqual(result.items[0].code, "timeout")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("stage=cdn_download code=not_found attempt=1", logs.output[0])
        self.assertIn("stage=vp9_encode code=timeout attempt=2", logs.output[1])
        for secret in (name, "fixture-private", "/path", "123456", "987654", SINGLE.id):
            self.assertNotIn(secret, "\n".join(logs.output))

    async def test_identical_links_use_separate_directories_and_no_name_conflicts(self):
        service, _ = self.make({"set": (item("../CON"), item("../CON"), item("a/b"), item("a\\b"))})
        deliveries = {}

        async def send(package, part, truncated):
            self.assertEqual(part, 1)
            with ZipFile(package.path) as archive:
                deliveries[package.path.parent] = archive.namelist()[1:]

        a = service.submit(1, 17, SET, send=send)
        b = service.submit(2, 18, SET, send=send)
        self.assertNotEqual(a.directory, b.directory)
        for folder, result in zip((a.directory, b.directory), await asyncio.gather(a.wait(), b.wait())):
            self.assertEqual(result.counts["success"], 4)
            self.assertEqual(deliveries[folder], ["0001-CON.webp", "0002-CON.webp", "0003-a_b.webp", "0004-a_b.webp"])
            self.assertFalse(folder.exists())
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_round_robin_owner_and_queue_limits(self):
        service, client = self.make({"set": (item("first"), item("second"), item("third")),
                                     "emote": (item("other"),)}, limits=Limits(max_jobs=2))
        hold_first = asyncio.Event()

        async def pause(emote):
            if emote.name == "first":
                await hold_first.wait()

        client.before_download = pause
        large = service.submit(1, 99, SET)
        await until(lambda: len(client.calls) == 1)
        other = service.submit(2, 99, SINGLE)
        await until(lambda: other.status == "queued")
        with self.assertRaisesRegex(SubmissionError, "owner_busy"):
            service.submit(1, 100, SINGLE)
        with self.assertRaisesRegex(SubmissionError, "queue_full"):
            service.submit(3, 100, SINGLE)
        hold_first.set()
        await asyncio.gather(large.wait(), other.wait())
        self.assertEqual([name for name, _ in client.calls], ["first", "other", "second", "third"])

    async def test_public_accepts_consecutive_repeats_and_all_queue_slots_can_hold_sets(self):
        clock = lambda: 0
        service, client = self.make({"set": (item("one"),)}, traffic=Traffic(TrafficLimits(), clock))
        for _ in range(4):
            result = await service.submit(1, 1, SET).wait()
            self.assertEqual(result.counts["success"], 1)
        release = asyncio.Event()
        client.before_download = lambda _: release.wait()
        jobs = [service.submit(i, i, SET) for i in range(1, 7)]
        with self.assertRaisesRegex(SubmissionError, "queue_full"):
            service.submit(7, 7, SET)
        release.set()
        for result in await asyncio.gather(*(job.wait() for job in jobs)):
            self.assertEqual(result.counts["success"], 1)

    async def test_rapid_cancel_strikes_only_for_valid_owner_callbacks(self):
        service, client = self.make({"set": (item("one"),)}, traffic=Traffic(TrafficLimits(), lambda: 0))
        pending = asyncio.Event()
        client.before_download = lambda _: pending.wait()
        for _ in range(4):
            job = service.submit(1, 1, SET)
            await until(lambda: job.status == "downloading")
            self.assertFalse(service.cancel(job.id, 2, 1))
            self.assertTrue(service.cancel(job.id, 1, 1))
            self.assertFalse(service.cancel(job.id, 1, 1))
            await job.wait()
        with self.assertRaisesRegex(SubmissionError, "rapid_cancel_limit"):
            service.submit(1, 1, SET)
        other = service.submit(2, 2, SET)
        pending.set()
        self.assertEqual((await other.wait()).counts["success"], 1)

    async def test_set_progress_can_exceed_idle_window(self):
        service, client = self.make({"set": (item("one"),) * 8}, limits=Limits(idle_seconds=0.4))
        client.before_download = lambda _: asyncio.sleep(0.1)
        result = await service.submit(1, 1, SET).wait()
        self.assertEqual(result.counts["success"], 8)
        self.assertEqual(result.status, "finished")

    async def test_pause_full_buffer_only_for_slow_job_and_cancel_delivers_buffer(self):
        service, _ = self.make({"set": (item("archive"),) * 650, "emote": (item("single"),)})
        allow_send = asyncio.Event()
        attempted = []

        async def send(file, part, _truncated):
            with ZipFile(file.path) as archive:
                attempted.append((part, len(archive.namelist()) - 1))
            if part == 1:
                await allow_send.wait()

        big = service.submit(1, 1, SET, send=send)
        await until(lambda: big.status == "delivery_backpressure", seconds=25)
        self.assertEqual(big.processed, 400)
        self.assertEqual(attempted, [(1, 200)])
        self.assertEqual(len(list(big.directory.glob("*.webp"))), 400)
        self.assertEqual(len(list(big.directory.glob("*.zip"))), 1)
        other = await service.submit(2, 2, SINGLE).wait()
        self.assertEqual(other.counts["success"], 1)
        self.assertTrue(service.cancel(big.id, 1, 1))
        allow_send.set()
        result = await big.wait()
        self.assertEqual(result.counts, {"success": 400, "unprocessed": 250})
        self.assertEqual((result.sent_items, result.sent_parts, result.status), (400, 2, "cancelled"))
        self.assertEqual(attempted, [(1, 200), (2, 200)])
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_size_split_then_unknown_send_does_not_retry_or_skip_ahead(self):
        service, _ = self.make({"set": (item("same"),) * 20}, limits=Limits(max_archive_bytes=530))
        attempts = []

        async def upload(file, part, _truncated):
            with ZipFile(file.path) as archive:
                self.assertLessEqual(file.size, 530)
                attempts.append((part, archive.namelist()[1:]))
            if part == 2:
                raise TimedOut()

        result = await service.submit(1, 1, SET, send=upload).wait()
        self.assertEqual([part for part, _ in attempts], [1, 2])
        confirmed = attempts[0][1]
        self.assertEqual(confirmed, [f"{i:04}-same.webp" for i in range(1, len(confirmed) + 1)])
        self.assertEqual(result.sent_items, len(confirmed))
        self.assertEqual(result.delivery, "partial")
        self.assertGreater(result.counts["unprocessed"], 0)
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_size_split_delivers_each_success_once_with_interleaved_failures(self):
        broken = Emote(None, "missing", False, error="no_source")
        entries = ((item("same"), broken, item("same")) * 8)
        service, _ = self.make({"set": entries}, limits=Limits(max_archive_bytes=600))
        names = []
        seen_parts = []

        async def send(file, part, _truncated):
            self.assertLessEqual(file.size, 600)
            seen_parts.append(part)
            with ZipFile(file.path) as archive:
                self.assertIsNone(archive.testzip())
                names.extend(archive.namelist()[1:])

        result = await service.submit(1, 1, SET, send=send).wait()
        self.assertEqual(names, [f"{i + 1:04}-same.webp" for i, row in enumerate(entries) if row.error is None])
        self.assertGreater(len(seen_parts), 1)
        self.assertEqual(seen_parts, list(range(1, result.sent_parts + 1)))
        self.assertEqual((result.sent_items, result.counts["failed"], result.delivery), (16, 8, "sent"))

    async def test_delivery_semaphore_wait_has_own_timeout_and_never_sends(self):
        limits = Limits(delivery_wait_seconds=0.15)
        service, _ = self.make({"emote": (item("upload"),)}, limits=limits)
        occupied, release = asyncio.Event(), asyncio.Event()

        async def first_upload(*_):
            occupied.set()
            await release.wait()

        first = service.submit(1, 1, SINGLE, send=first_upload)
        await until(occupied.is_set)
        unexpected = AsyncMock()
        second = await service.submit(2, 2, SINGLE, send=unexpected).wait()
        self.assertEqual(second.delivery, "expired")
        unexpected.assert_not_called()
        release.set()
        self.assertEqual((await first.wait()).sent_items, 1)
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_cancel_queued_checks_owner_chat_and_stale_job_id(self):
        service, client = self.make({"set": (item("active"),), "emote": (item("waiting"),)})
        hold = asyncio.Event()

        async def pause(emote):
            if emote.name == "active":
                await hold.wait()

        client.before_download = pause
        active = service.submit(1, 17, SET)
        await until(lambda: active.status == "downloading")
        waiting = service.submit(2, 18, SINGLE)
        await until(lambda: waiting.status == "queued")
        self.assertFalse(service.cancel(waiting.id, 1, 18))
        self.assertFalse(service.cancel(waiting.id, 2, 17))
        self.assertTrue(service.cancel(waiting.id, 2, 18))
        self.assertEqual((await waiting.wait()).counts["unprocessed"], 1)
        replacement = service.submit(2, 18, SINGLE)
        self.assertFalse(service.cancel(waiting.id, 2, 18))
        hold.set()
        await active.wait()
        self.assertEqual((await replacement.wait()).counts["success"], 1)

    async def test_cancel_metadata_interrupts_in_flight_request(self):
        service, client = self.make({"set": (item("unknown"),)})
        pending = asyncio.Event()
        closed = asyncio.Event()

        async def metadata(target):
            try:
                await pending.wait()
            finally:
                closed.set()

        client.before_fetch = metadata
        job = service.submit(1, 10, SET)
        await until(lambda: job.io_task is not None)
        await asyncio.sleep(0)
        self.assertTrue(service.cancel(job.id, 1, 10))
        result = await job.wait()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.items, ())
        self.assertTrue(closed.is_set())
        self.assertFalse(job.directory.exists())

    async def test_cancel_download_preserves_completed_result(self):
        service, client = self.make({"set": (item("one"), item("two"), item("three"))})
        blocked = asyncio.Event()

        async def download(emote):
            if emote.name == "two":
                await blocked.wait()

        async def send(archive, *_):
            with ZipFile(archive.path) as zip_file:
                self.assertEqual(zip_file.namelist(), ["manifest.txt", "0001-one.webp"])

        client.before_download = download
        job = service.submit(1, 10, SET, send=send)
        await until(lambda: len(client.calls) == 2)
        self.assertTrue(service.cancel(job.id, 1, 10))
        result = await job.wait()
        self.assertEqual(result.counts, {"success": 1, "cancelled": 1, "unprocessed": 1})
        self.assertEqual((result.status, result.sent_parts, result.sent_items), ("cancelled", 1, 1))

    async def test_network_error_and_invalid_input_fallback_are_partial(self):
        failed = Emote(None, "bad metadata", False, error="invalid_metadata")

        def fail_once(source, work, options, *, cancel):
            if source.read_bytes().endswith(b"convert") and not (work / "seen").exists():
                (work / "seen").touch()
                raise ConversionError("input_limit", "fixture")
            return fake_converter(source, work, options, cancel=cancel)

        service, client = self.make({"set": (item("network", variants=(WEBP, SMALL)),
                                           item("convert", variants=(WEBP, SMALL)), failed)},
                                    convert_file=fail_once)
        client.failure["network", WEBP.name] = "network_error"
        result = await service.submit(1, 10, SET).wait()
        self.assertEqual(result.counts, {"failed": 2, "success": 1, "unprocessed": 0})
        self.assertIn(("convert", "3x.webp"), client.calls)
        self.assertNotIn(("network", "3x.webp"), client.calls)

    async def test_disk_reservation_waits_while_existing_result_is_delivered(self):
        service, _ = self.make({"emote": (item("same"),)}, limits=Limits(disk_bytes=SCRATCH_BYTES + 100_000))
        waiting_upload = asyncio.Event()

        async def send(file, *_):
            await waiting_upload.wait()
            self.assertTrue(file.path.exists())

        first = service.submit(1, 10, SINGLE, send=send)
        await until(lambda: first.delivery_task is not None)
        second = service.submit(2, 11, SINGLE)
        await until(lambda: second.status == "waiting_disk")
        self.assertLessEqual(service.reserved_bytes, service.limits.disk_bytes)
        waiting_upload.set()
        await first.wait()
        self.assertEqual((await second.wait()).counts["success"], 1)
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_delivery_expiry_does_not_block_worker_and_does_not_leak_files(self):
        service, client = self.make({"emote": (item("upload"),)}, limits=Limits(result_seconds=0.25))
        never = asyncio.Event()

        async def deliver(*args):
            await never.wait()

        first = service.submit(1, 10, SINGLE, send=deliver)
        await until(lambda: first.delivery_task is not None)
        other = service.submit(2, 11, SINGLE)
        await until(lambda: len(client.calls) == 2)
        self.assertFalse(first.result.done())
        self.assertEqual((await other.wait()).counts["success"], 1)
        self.assertEqual((await first.wait()).delivery, "expired")
        self.assertFalse(first.directory.exists())
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES)

    async def test_delivery_expiry_joins_the_archive_thread_before_cleanup(self):
        service, _ = self.make({"emote": (item("thread"),)}, limits=Limits(result_seconds=0.15))
        stopped, finish = Event(), Event()

        def archive(directory):
            if not finish.wait(5):
                raise AssertionError("fixture did not release")
            self.assertTrue(directory.exists())

        async def deliver(file, *_):
            await blocking(archive, file.path.parent, stop=stopped)

        job = service.submit(1, 10, SINGLE, send=deliver)
        try:
            await until(stopped.is_set)
            self.assertFalse(job.result.done())
            self.assertTrue(job.directory.exists())
        finally:
            finish.set()
        self.assertEqual((await job.wait()).delivery, "expired")
        self.assertFalse(job.directory.exists())

    async def test_previous_run_counts_against_disk_and_is_never_deleted(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            stale = root / ("run-" + "f" * 32)
            stale.mkdir()
            (stale / "result.webp").write_bytes(bytes(16_000))
            foreign = root / "unrelated"
            foreign.mkdir()
            (foreign / "file").write_bytes(b"keep")
            client = Client({"emote": (item("blocked"),)})
            limits = Limits(disk_bytes=SCRATCH_BYTES + 22_000)
            service = Scheduler(client, root, limits, convert_file=fake_converter)
            try:
                with self.assertRaisesRegex(SubmissionError, "disk_limit"):
                    service.start()
            finally:
                await service.close()
            self.assertTrue((stale / "result.webp").is_file())
            self.assertEqual((foreign / "file").read_bytes(), b"keep")

    async def test_shutdown_waits_for_thread_before_releasing_external_slot_and_folder(self):
        began, finish = Event(), Event()
        released = asyncio.Event()

        @asynccontextmanager
        async def admission(stopped):
            try:
                yield
            finally:
                released.set()

        def converter(source, work, options, *, cancel):
            began.set()
            if not finish.wait(5):
                raise AssertionError("fixture did not release")
            self.assertTrue(source.exists())
            self.assertTrue(cancel.is_set())
            raise ConversionError("cancelled", "fixture")

        service, client = self.make({"emote": (item("slow"),)}, convert_file=converter, admission=admission)
        job = service.submit(1, 10, SINGLE)
        await until(began.is_set)
        app = SimpleNamespace(bot_data={SCHEDULER_KEY: service})
        shutdown = asyncio.create_task(stop_jobs(app))
        try:
            await until(job.stopped.is_set)
            self.assertFalse(released.is_set())
            self.assertFalse(shutdown.done())
            self.assertTrue(job.directory.exists())
        finally:
            finish.set()
        await shutdown
        self.assertTrue(released.is_set())
        self.assertFalse(job.directory.exists())
        self.assertTrue(client.closed)
        self.assertEqual((await job.wait()).counts["cancelled"], 1)

    async def test_waiting_external_slot_sees_cancellation(self):
        waiting = asyncio.Event()

        @asynccontextmanager
        async def admission(stopped):
            waiting.set()
            await stopped.wait()
            yield

        def converter(*args, **kwargs):
            self.fail("converter ran after stopping during slot acquisition")

        service, _ = self.make({"emote": (item("slow"),)}, convert_file=converter, admission=admission)
        job = service.submit(1, 10, SINGLE)
        await waiting.wait()
        self.assertTrue(service.cancel(job.id, 1, 10))
        self.assertEqual((await job.wait()).counts["cancelled"], 1)
        self.assertFalse(job.directory.exists())

    async def test_job_deadline_cancels_metadata(self):
        service, client = self.make({"emote": ()}, limits=Limits(idle_seconds=0.05))
        client.before_fetch = lambda _: asyncio.sleep(10)
        job = service.submit(1, 10, SINGLE)
        result = await job.wait()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.code, "idle_timeout")

    async def test_synthetic_582_mixed_results_and_bounded_zip(self):
        items = tuple(item(f"sample {n}", animated=n < 362) for n in range(582))
        service, _ = self.make({"set": items})
        peak = []

        names = []
        sizes = []

        async def send(pack, part, _truncated):
            peak.append(service.reserved_bytes)
            with ZipFile(pack.path) as archive:
                self.assertEqual(part, len(sizes) + 1)
                names.extend(archive.namelist()[1:])
                sizes.append(len(archive.namelist()) - 1)
                self.assertIsNone(archive.testzip())

        job = service.submit(3, 11, SET, send=send)
        result = await job.wait()
        self.assertEqual(result.counts["success"], 582)
        self.assertEqual(result.delivery, "sent")
        self.assertEqual(sizes, [200, 200, 182])
        self.assertEqual(len(set(names)), 582)
        self.assertEqual(sum(name.endswith(".webm") for name in names), 362)
        self.assertLessEqual(peak[0], service.limits.disk_bytes)
        self.assertFalse(job.directory.exists())

    async def test_shutdown_during_document_keeps_stream_until_cancel_acknowledged(self):
        service, _ = self.make({"set": (item("archive"),)}, limits=Limits(max_archive_bytes=4000))
        entered = asyncio.Event()
        finished = asyncio.Event()

        async def send(document, **kwargs):
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                self.assertFalse(document.input_file_content.closed)
                self.assertTrue(job.directory.exists())
                finished.set()

        presenter = TelegramJob(SimpleNamespace(reply_document=send, reply_text=AsyncMock()))
        job = service.submit(1, 10, SET, send=presenter.send)
        await asyncio.wait_for(entered.wait(), 5)
        self.assertEqual(service.reserved_bytes, SCRATCH_BYTES + 65536 + 4096 + 4000 + 4096)
        await service.close()
        self.assertTrue(finished.is_set())
        self.assertFalse(job.directory.exists())
        self.assertEqual((await job.wait()).delivery, "shutdown")

    async def test_callback_rejects_outsider_and_old_buttons(self):
        service, client = self.make({"emote": (item("button"),)})
        client.before_download = lambda _: asyncio.sleep(5)
        job = service.submit(111, 222, SINGLE)
        await until(lambda: job.status == "downloading")
        query = SimpleNamespace(data=f"{CANCEL_PREFIX}{job.id}", from_user=SimpleNamespace(id=333),
                                answer=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=222))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={SCHEDULER_KEY: service}))
        await handle_cancel(update, context)
        self.assertFalse(job.stopped.is_set())
        query.from_user.id = 111
        query.data = "cancel_job"
        await handle_cancel(update, context)
        self.assertFalse(job.stopped.is_set())
        query.data = f"{CANCEL_PREFIX}{job.id}"
        await handle_cancel(update, context)
        self.assertEqual((await job.wait()).status, "cancelled")

    async def test_telegram_message_uses_scheduler_and_streams_webp_document(self):
        service, _ = self.make({"emote": (item("plain"),)})
        document = asyncio.Event()

        async def upload(file, **kwargs):
            self.assertEqual(file.filename, "0001-plain.webp")
            self.assertEqual(file.input_file_content.read(), b"0:plain")
            document.set()

        message = SimpleNamespace(text=f"https://7tv.app/emotes/{SINGLE.id}", reply_document=upload,
                                  reply_text=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())))
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=1),
                                 effective_chat=SimpleNamespace(id=2))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={SCHEDULER_KEY: service}))
        await handle_message(update, context)
        async with asyncio.timeout(5):
            await document.wait()

    async def test_png_and_webm_can_be_delivered_directly(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for fmt in ("png", "webm"):
                name = f"0001-demo.{fmt}"
                (directory / name).write_bytes(b"fixture")
                origin = SimpleNamespace(reply_document=AsyncMock(), reply_text=AsyncMock())
                await TelegramJob(origin).send(DeliveryFile(directory / name, name, 7), None, fmt == "webm")
                self.assertEqual(origin.reply_document.call_args.args[0].filename, name)
                expected = "✂️ Первые 3 секунды анимации" if fmt == "webm" else None
                self.assertEqual(origin.reply_document.call_args.kwargs["caption"], expected)

    async def test_streaming_named_archives_update_one_card_and_number_first_after_delivery(self):
        for count in (1, 200, 201):
            service, client = self.make({"set": (item("archive"),) * count})
            client.set_name = "Набор <7TV>"
            card = SimpleNamespace(edit_text=AsyncMock())
            first = SimpleNamespace(edit_caption=AsyncMock())
            calls = []

            async def upload(file, *, caption, **kwargs):
                calls.append((file.filename, caption))
                return first if len(calls) == 1 else SimpleNamespace(edit_caption=AsyncMock())

            message = SimpleNamespace(reply_text=AsyncMock(return_value=card), reply_document=upload)
            presenter = TelegramJob(message)
            job = service.submit(1, 1, SET, notify=presenter.notify, send=presenter.send, finish=presenter.finish)
            result = await job.wait()
            message.reply_text.assert_awaited_once()
            self.assertIn("✅ Набор готов", card.edit_text.call_args.args[0])
            self.assertIn("Набор &lt;7TV&gt;", card.edit_text.call_args.args[0])
            self.assertIsNone(card.edit_text.call_args.kwargs["reply_markup"])
            self.assertEqual(result.sent_items, count)
            self.assertFalse(job.directory.exists())
            if count <= 200:
                self.assertEqual(calls, [("Набор_7TV.zip", None)])
                first.edit_caption.assert_not_called()
                self.assertNotIn("Отправлено:", presenter.last_text)
            else:
                self.assertEqual(calls, [("Набор_7TV-part-001.zip", None), ("Набор_7TV-part-002.zip", "📦 Часть 2")])
                first.edit_caption.assert_awaited_once_with(caption="📦 Часть 1")
                self.assertIn("Отправлено: 2 части", presenter.last_text)
            await service.close()

    async def test_cancel_during_final_upload_does_not_repeat_or_interrupt_confirmation(self):
        service, _ = self.make({"set": (item("archive"),)})
        started, complete = asyncio.Event(), asyncio.Event()
        message = SimpleNamespace(reply_text=AsyncMock())

        async def upload(document, **kwargs):
            started.set()
            await complete.wait()
            return SimpleNamespace(edit_caption=AsyncMock())

        message.reply_document = upload
        presenter = TelegramJob(message)
        job = service.submit(1, 1, SET, notify=presenter.notify, send=presenter.send, finish=presenter.finish)
        await asyncio.wait_for(started.wait(), 5)
        self.assertTrue(service.cancel(job.id, 1, 1))
        self.assertFalse(service.cancel(job.id, 1, 1))
        complete.set()
        result = await job.wait()
        self.assertEqual((result.status, result.sent_parts), ("cancelled", 1))
        message.reply_text.assert_awaited_once()
        self.assertEqual(message.reply_text.return_value.edit_text.call_args.kwargs["reply_markup"], None)
        self.assertIn("Задание отменено", presenter.last_text)
        self.assertFalse(job.directory.exists())

    def test_config_can_select_png_and_tighten_deadlines(self):
        with patch.dict("os.environ", {"7TG_CONVERSION_STATIC_FORMAT": "png",
                                      "7TG_CONVERSION_TIMEOUT_SECONDS": "4.5", "7TG_JOBS_MAX_JOBS": "3",
                                      "7TG_UPDATE_BUFFER": "20"}):
            settings = Settings.from_env()
        self.assertEqual((settings.conversion.static_format, settings.conversion.timeout_seconds), ("png", 4.5))
        self.assertEqual(settings.jobs.max_jobs, 3)
        self.assertEqual(settings.update_buffer, 20)

    def test_systemd_environment_names_take_precedence_over_legacy(self):
        with patch.dict("os.environ", {"TG7_SPOOL": "unit-spool", "7TG_SPOOL": "legacy-spool",
                                      "TG7_RESOURCE_MODE": "flock", "7TG_RESOURCE_MODE": "local",
                                      "TG7_JOBS_WORKERS": "1", "7TG_JOBS_WORKERS": "2",
                                      "TG7_CONVERSION_TIMEOUT_SECONDS": "10.5"}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.spool, Path("unit-spool"))
        self.assertEqual(settings.resource.mode, "flock")
        self.assertEqual(settings.jobs.workers, 1)
        self.assertEqual(settings.conversion.timeout_seconds, 10.5)
