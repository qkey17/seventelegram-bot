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

from bot.handlers import CANCEL_PREFIX, SCHEDULER_KEY, TelegramJob, handle_cancel, handle_message
from config import Settings
from converter.core import ConversionError, VIDEO_BUDGET
from jobs.results import DeliveryLimit, archive_part, plan
from jobs.scheduler import ItemResult, JobResult, Limits, Scheduler, SCRATCH_BYTES, SubmissionError, blocking
from main import stop_jobs
from seven_tv.api import Emote, SevenTVError, Target, Variant

SET = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")
SINGLE = Target("emote", "01G6REDHHR00068806HB3KD81P")
WEBP = Variant("4x.webp", "webp", 128, 128, 1, 100)
SMALL = Variant("3x.webp", "webp", 96, 96, 1, 80)

async def prepare(result, directory, maximum):
    parts, info = plan(result, directory, maximum)
    assert len(parts) == 1
    return await archive_part(result, directory, parts[0], info, 1, 1, maximum)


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

    async def fetch(self, target):
        if self.before_fetch:
            await self.before_fetch(target)
        return self.data[target.kind]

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


async def until(predicate):
    async with asyncio.timeout(6):
        while not predicate():
            await asyncio.sleep(0.002)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, data, *, limits=None, convert_file=fake_converter, admission=None):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        client = Client(data)
        self.root = Path(temporary.name)
        scheduler = Scheduler(client, self.root, limits, convert_file=convert_file, admission=admission)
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

            async def deliver(result, folder):
                reserved.append(service.reserved_bytes)

            result = await service.submit(1, 1, SINGLE, deliver=deliver).wait()
            self.assertEqual(reserved, [SCRATCH_BYTES + VIDEO_BUDGET + 4096])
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

        async def deliver(result, folder):
            package = await prepare(result, folder, service.limits.max_archive_bytes)
            with ZipFile(package.path) as archive:
                deliveries[result.id] = (folder, archive.namelist()[1:])
            return "checked"

        a = service.submit(1, 17, SET, deliver=deliver)
        b = service.submit(2, 18, SET, deliver=deliver)
        self.assertNotEqual(a.directory, b.directory)
        for result in await asyncio.gather(a.wait(), b.wait()):
            self.assertEqual(result.counts["success"], 4)
            folder, names = deliveries[result.id]
            self.assertEqual(names, ["0001-CON.webp", "0002-CON.webp", "0003-a_b.webp", "0004-a_b.webp"])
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

        async def deliver(result, directory):
            archive = await prepare(result, directory, service.limits.max_archive_bytes)
            with ZipFile(archive.path) as zip_file:
                self.assertEqual(zip_file.namelist(), ["manifest.txt", "0001-one.webp"])
            return "partial"

        client.before_download = download
        job = service.submit(1, 10, SET, deliver=deliver)
        await until(lambda: len(client.calls) == 2)
        self.assertTrue(service.cancel(job.id, 1, 10))
        result = await job.wait()
        self.assertEqual([row.state for row in result.items], ["success", "cancelled", "unprocessed"])
        self.assertEqual(result.delivery, "partial")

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
        self.assertEqual([row.state for row in result.items], ["failed", "success", "failed"])
        self.assertEqual(result.items[0].code, "network_error")
        self.assertEqual(result.items[1].variant, "3x.webp")
        self.assertEqual(result.items[2].code, "invalid_metadata")
        self.assertNotIn(("network", "3x.webp"), client.calls)

    async def test_disk_reservation_waits_while_existing_result_is_delivered(self):
        service, _ = self.make({"emote": (item("same"),)}, limits=Limits(disk_bytes=SCRATCH_BYTES + 100_000))
        waiting_upload = asyncio.Event()

        async def deliver(result, directory):
            await waiting_upload.wait()
            self.assertTrue((directory / result.items[0].filename).exists())

        first = service.submit(1, 10, SINGLE, deliver=deliver)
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

        first = service.submit(1, 10, SINGLE, deliver=deliver)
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

        async def deliver(result, directory):
            await blocking(archive, directory, stop=stopped)

        job = service.submit(1, 10, SINGLE, deliver=deliver)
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
        service, client = self.make({"emote": ()}, limits=Limits(job_seconds=0.05))
        client.before_fetch = lambda _: asyncio.sleep(10)
        job = service.submit(1, 10, SINGLE)
        result = await job.wait()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.code, "deadline")

    async def test_synthetic_582_mixed_results_and_bounded_zip(self):
        items = tuple(item(f"sample {n}", animated=n < 362) for n in range(582))
        service, _ = self.make({"set": items})
        peak = []

        async def deliver(result, directory):
            peak.append(service.reserved_bytes)
            pack = await prepare(result, directory, service.limits.max_archive_bytes)
            with ZipFile(pack.path) as archive:
                self.assertEqual(len(archive.namelist()), 583)
                self.assertEqual(sum(name.endswith(".webm") for name in archive.namelist()), 362)
                self.assertIsNone(archive.testzip())
            with self.assertRaises(DeliveryLimit):
                await prepare(result, directory, 100)
            return "checked"

        job = service.submit(3, 11, SET, deliver=deliver)
        result = await job.wait()
        self.assertEqual(result.counts["success"], 582)
        self.assertEqual(result.delivery, "checked")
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

        presenter = TelegramJob(SimpleNamespace(reply_document=send, reply_text=AsyncMock()), 4000)
        job = service.submit(1, 10, SET, deliver=presenter.deliver)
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
                result = JobResult("sample", SINGLE, "finished", (
                    ItemResult("demo", "success", filename=name, format=fmt),
                ))
                self.assertEqual(await TelegramJob(origin, 5000).deliver(result, directory), "sent")
                self.assertEqual(origin.reply_document.call_args.args[0].filename, name)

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
