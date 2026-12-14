"""Admission, scheduler cancellation and Linux descriptor lifetime."""

import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import Context
import errno
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
import unittest
from unittest.mock import patch

from PIL import Image

from converter._process import ConversionError, Deadline, media_slot_fd
from converter.core import convert
from jobs.resource_slot import DEMAND_NAME, FlockSlot, SlotSettings
from jobs.scheduler import Limits, Scheduler, blocking
from test_scheduler import Client, SET, SINGLE, fake_converter, item, until

LINUX = sys.platform == "linux"
WORKER = Path(__file__).with_name("resource_slot_worker.py")


class AdmissionSettingsTests(unittest.TestCase):
    def test_defaults_and_explicit_local(self):
        self.assertEqual(SlotSettings(), SlotSettings("flock", 60, 1))
        self.assertIsNone(SlotSettings("local").admission())
        with patch("jobs.resource_slot.sys.platform", "win32"):
            with self.assertRaisesRegex(ValueError, "select local explicitly"):
                SlotSettings().admission()
        for changes in ({"mode": ""}, {"warning_seconds": float("nan")}, {"cooldown_seconds": -1}):
            with self.assertRaises(ValueError):
                SlotSettings(**changes)


class PriorityLogicTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    @contextmanager
    def fake_file(path):
        yield 2, path.name, 3

    async def test_cooldown_is_applied_to_v1_and_v2_demand_only(self):
        for protocol in ("v1", "v2-demand", "v2"):
            with self.subTest(protocol=protocol):
                gate = FlockSlot(SlotSettings(protocol=protocol))
                with patch.object(gate, "_open", self.fake_file), patch.object(gate, "_verify"), \
                        patch.object(gate, "_exclusive", return_value=True) as lock:
                    async with gate(asyncio.Event()):
                        self.assertEqual(media_slot_fd.get(), "resource.lock")
                    self.assertEqual(lock.call_count, 1 if protocol == "v1" else 3)
                    if protocol == "v2":
                        self.assertLessEqual(gate._next_acquire, monotonic())
                    else:
                        self.assertGreater(gate._next_acquire - monotonic(), 0.9)

    async def test_second_check_declines_and_closes_main_descriptor(self):
        closed = []
        gate = FlockSlot(SlotSettings(protocol="v2"))

        @contextmanager
        def open_file(path):
            try:
                yield 2, path.name, 3
            finally:
                closed.append(path.name)

        with ExitStack() as lease, patch.object(gate, "_open", open_file), patch.object(gate, "_verify"), \
                patch.object(gate, "_exclusive", side_effect=[True, True, False]) as lock:
            self.assertIsNone(gate._try_acquire(lease))
            self.assertEqual(closed, [DEMAND_NAME, DEMAND_NAME, "resource.lock"])
            self.assertEqual([call.args[0] for call in lock.call_args_list],
                             [DEMAND_NAME, "resource.lock", DEMAND_NAME])


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    def start_scheduler(self, admission, convert_file):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        scheduler = Scheduler(Client({"emote": (item("one"),)}), Path(temp.name),
                              admission=admission, convert_file=convert_file)
        scheduler.start()
        self.addAsyncCleanup(scheduler.close)
        return scheduler

    async def test_rechecks_absolute_deadline_after_admission(self):
        waiting, allowed = asyncio.Event(), asyncio.Event()

        @asynccontextmanager
        async def admission(stopped):
            waiting.set()
            await allowed.wait()
            yield

        def unexpected(*args, **kwargs):
            self.fail("conversion began after the job deadline")

        scheduler = self.start_scheduler(admission, unexpected)
        job = scheduler.submit(1, 1, SINGLE)
        await until(waiting.is_set)
        job.timer.cancel()
        job.deadline = asyncio.get_running_loop().time() - 1
        allowed.set()
        result = await job.wait()
        self.assertEqual(result.code, "idle_timeout")
        self.assertEqual(result.counts["cancelled"], 1)

    async def test_shutdown_and_job_task_repeated_cancel_cannot_release_early(self):
        entered, leave = Event(), Event()
        released = asyncio.Event()

        @asynccontextmanager
        async def admission(stopped):
            try:
                yield
            finally:
                released.set()

        def wait_in_worker(source, work, options, *, cancel):
            entered.set()
            if not leave.wait(5):
                raise AssertionError("test did not release the worker")
            self.assertTrue(source.is_file())
            self.assertTrue(cancel.is_set())
            raise ConversionError("cancelled", "fixture")

        scheduler = self.start_scheduler(admission, wait_in_worker)
        job = scheduler.submit(1, 1, SINGLE)
        await until(entered.is_set)
        shutdown = asyncio.create_task(scheduler.close())
        try:
            await until(job.stopped.is_set)
            for _ in range(3):
                job.task.cancel()
                shutdown.cancel()
                await asyncio.sleep(0)
            self.assertTrue(job.directory.is_dir())
            self.assertFalse(shutdown.done())
            self.assertFalse(released.is_set())
        finally:
            leave.set()
            with self.assertRaises(asyncio.CancelledError):
                await shutdown
        self.assertTrue(released.is_set())
        self.assertFalse(job.directory.exists())

    async def test_repeated_cancel_during_process_creation_joins_real_child(self):
        creating, created = Event(), Event()
        launched = []
        cancel = Event()
        real_popen = subprocess.Popen

        def slow_popen(*args, **kwargs):
            creating.set()
            if not created.wait(5):
                raise AssertionError("test did not unblock Popen")
            proc = real_popen(*args, **kwargs)
            launched.append(proc)
            return proc

        with patch("converter._process.subprocess.Popen", side_effect=slow_popen):
            operation = asyncio.create_task(blocking(Deadline(10, cancel).run,
                [sys.executable, "-c", "import time; time.sleep(60)"], receive=True, stop=cancel))
            try:
                await until(creating.is_set)
                for _ in range(3):
                    operation.cancel()
                    await asyncio.sleep(0)
                self.assertTrue(cancel.is_set())
                self.assertFalse(operation.done())
            finally:
                created.set()
                with self.assertRaises(asyncio.CancelledError):
                    await operation
        self.assertEqual(len(launched), 1)
        self.assertIsNotNone(launched[0].returncode)
        self.assertTrue(launched[0].stdout.closed)


@unittest.skipUnless(LINUX, "Linux flock and procfs required")
class LinuxSlotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        directory = self.root / "shared"
        directory.mkdir()
        directory.chmod(0o750)
        self.path = directory / "resource.lock"
        self.path.touch()
        self.path.chmod(0o660)
        self.demand = directory / DEMAND_NAME
        self.demand.touch()
        self.demand.chmod(0o660)

    def slot(self, cooldown=0, warning=60, protocol="v1", **owner):
        return FlockSlot(SlotSettings(cooldown_seconds=cooldown, warning_seconds=warning, protocol=protocol),
                         path=self.path,
                         uid=owner.get("uid", os.getuid()), gid=owner.get("gid", os.getgid()))

    def probe(self, busy, path=None):
        candidate = subprocess.run([sys.executable, str(WORKER), "probe", str(path or self.path)],
                                   capture_output=True, timeout=5)
        self.assertEqual(candidate.returncode, int(busy), candidate.stderr)

    @staticmethod
    def close_demand(process):
        process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        process.stdout.close()

    def hold_demand(self):
        process = subprocess.Popen([sys.executable, str(WORKER), "demand", str(self.demand)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.close_demand, process)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=5))
            self.assertEqual(process.stdout.readline(), b"ready\n")
        return process

    async def test_v2_modes_and_cooldown(self):
        for protocol in ("v1", "v2-demand", "v2"):
            with self.subTest(protocol=protocol):
                gate = self.slot(cooldown=1, protocol=protocol)
                async with gate(asyncio.Event()):
                    self.probe(busy=True)
                start = monotonic()
                async with gate(asyncio.Event()):
                    elapsed = monotonic() - start
                if protocol == "v2":
                    self.assertLess(elapsed, 0.5)
                else:
                    self.assertGreaterEqual(elapsed, 0.99)

    async def test_demand_before_first_check_and_last_independent_holder(self):
        first, second = self.hold_demand(), self.hold_demand()
        # v1 continues to cooperate only via the main file.
        async with self.slot()(asyncio.Event()):
            self.probe(busy=True)
        gate = self.slot(protocol="v2")
        entered = asyncio.Event()

        async def admit():
            async with gate(asyncio.Event()):
                entered.set()

        task = asyncio.create_task(admit())
        try:
            await asyncio.sleep(0)
            self.probe(busy=False)
            self.close_demand(first)
            self.assertFalse(entered.is_set())
            self.probe(busy=True, path=self.demand)
            self.close_demand(second)
            await asyncio.wait_for(task, 2)
            self.assertTrue(entered.is_set())
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_demand_appears_between_checks(self):
        gate = self.slot(protocol="v2")
        check = gate._demand_clear
        demand = []

        def publish():
            clear = check()
            if clear and not demand:
                demand.append(self.hold_demand())
            return clear

        stopped = asyncio.Event()

        async def admit():
            async with gate(stopped):
                self.fail("second check admitted despite published demand")

        with patch.object(gate, "_demand_clear", side_effect=publish) as checks:
            task = asyncio.create_task(admit())
            await until(lambda: checks.call_count >= 2)
            self.probe(busy=False)
            stopped.set()
            with self.assertRaises(ConversionError) as error:
                await task
        self.assertEqual(error.exception.code, "cancelled")

    async def test_after_admission_demand_does_not_interrupt_or_leak(self):
        gate = self.slot(protocol="v2")
        initial = len(list(Path("/proc/self/fd").iterdir()))
        async with gate(asyncio.Event()):
            self.probe(busy=False, path=self.demand)
            other = self.hold_demand()
            self.probe(busy=True)
            child = await blocking(Deadline(2, None).run, [sys.executable, "-c", """
import os, sys
from pathlib import Path
key = os.stat(sys.argv[1])
assert all((p.stat().st_dev, p.stat().st_ino) != (key.st_dev, key.st_ino)
           for p in Path('/proc/self/fd').iterdir() if p.exists())
""", str(self.demand)])
            self.assertEqual(child.returncode, 0)
            self.close_demand(other)
        self.probe(busy=False)
        self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), initial)

    async def test_v2_missing_replaced_or_invalid_demand_file_refuses(self):
        async def reject(gate):
            with self.assertRaises(ConversionError) as error:
                async with gate(asyncio.Event()):
                    self.fail("invalid demand file admitted conversion")
            self.assertEqual(error.exception.code, "resource_unavailable")
            self.probe(busy=False)

        gate = self.slot(protocol="v2")
        gate.check_configuration()
        self.demand.rename(self.demand.with_suffix(".previous"))
        await reject(gate)
        with self.assertRaises(OSError):
            self.slot(protocol="v2-demand").check_configuration()
        self.demand.symlink_to(self.path)
        await reject(self.slot(protocol="v2"))
        self.demand.unlink()
        self.demand.touch()
        self.demand.chmod(0o666)
        await reject(self.slot(protocol="v2"))
        self.demand.chmod(0o660)
        await reject(gate)

    async def test_v2_contention_does_not_hold_demand_and_shutdown_cancels_wait(self):
        gate = self.slot(protocol="v2")
        scheduler = self.start_scheduler(gate)
        import fcntl
        with self.path.open("r+b") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            job = scheduler.submit(1, 1, SINGLE)
            await until(lambda: job.status == "waiting_conversion")
            self.probe(busy=False, path=self.demand)
            self.hold_demand()
        self.probe(busy=False)
        await asyncio.wait_for(scheduler.close(), 2)
        self.assertEqual((await job.wait()).code, "shutdown")

    def start_scheduler(self, admission, convert_file=fake_converter, *, seconds=5):
        data = {"set": (item("one"), item("two")), "emote": (item("one"),)}
        scheduler = Scheduler(Client(data), self.root / "spool", Limits(idle_seconds=seconds),
                              admission=admission, convert_file=convert_file)
        scheduler.start()
        self.addAsyncCleanup(scheduler.close)
        return scheduler

    async def test_independent_exclusion_cooldown_warning_and_wait_cancellation(self):
        gate = self.slot(cooldown=1)
        other = self.slot(warning=0.05)
        cancelled = asyncio.Event()
        acquired = asyncio.Event()

        async def enter(slot, stop):
            async with slot(stop):
                acquired.set()
                return monotonic()

        async with gate(asyncio.Event()):
            self.probe(busy=True)
            with self.assertRaisesRegex(ConversionError, "Nested"):
                async with gate(asyncio.Event()):
                    self.fail("nested acquisition succeeded")
            # The other task represents a separate caller, without this lease context.
            with self.assertLogs("jobs.resource_slot", "WARNING") as entries:
                waiting = asyncio.create_task(enter(other, cancelled), context=Context())
                try:
                    await until(lambda: any("long_wait" in message for message in entries.output))
                    self.assertFalse(acquired.is_set())
                finally:
                    cancelled.set()
                    with self.assertRaisesRegex(ConversionError, "wait cancelled"):
                        await waiting
        released = monotonic()
        self.probe(busy=False)
        self.assertGreaterEqual(await enter(gate, asyncio.Event()), released + 0.99)
        self.probe(busy=False)

    async def test_fail_closed_without_altering_or_following_invalid_path(self):
        async def rejected(gate):
            with self.assertRaises(ConversionError) as error:
                async with gate(asyncio.Event()):
                    self.fail("invalid configuration admitted conversion")
            self.assertEqual(error.exception.code, "resource_unavailable")

        await rejected(self.slot(uid=os.getuid() + 1))
        await rejected(self.slot(gid=os.getgid() + 1))
        self.path.parent.chmod(0o755)
        await rejected(self.slot())
        self.path.parent.chmod(0o750)
        self.path.chmod(0o666)
        await rejected(self.slot())
        self.path.unlink()
        await rejected(self.slot())
        self.assertFalse(self.path.exists())
        target = self.root / "outside"
        target.write_bytes(b"kept")
        target.chmod(0o660)
        self.path.symlink_to(target)
        await rejected(self.slot())
        self.assertEqual(target.read_bytes(), b"kept")
        self.path.unlink()
        os.mkfifo(self.path, 0o660)
        await rejected(self.slot())

    async def test_path_replacement_and_flock_mechanism_error_fail_closed(self):
        import fcntl

        real_flock = fcntl.flock
        original = self.path.with_name("original")

        def replace(fd, flags):
            real_flock(fd, flags)
            self.path.rename(original)
            self.path.touch()
            self.path.chmod(0o660)

        with patch("fcntl.flock", side_effect=replace):
            with self.assertRaises(ConversionError) as error:
                async with self.slot()(asyncio.Event()):
                    self.fail("replacement was admitted")
        self.assertEqual(error.exception.code, "resource_unavailable")
        self.assertNotEqual(original.stat().st_ino, self.path.stat().st_ino)
        with patch("fcntl.flock", side_effect=OSError(errno.ENOLCK, "fixture")):
            with self.assertRaisesRegex(ConversionError, "unavailable"):
                async with self.slot()(asyncio.Event()):
                    self.fail("failed flock was admitted")
        self.probe(busy=False)

    async def test_scheduler_deadline_delivers_partial_and_shutdown_stops_waiters(self):
        import fcntl

        other = self.path.open("r+b")
        self.addCleanup(other.close)
        gate = self.slot(cooldown=0.03)
        scheduler = self.start_scheduler(gate, seconds=2)

        async def occupy_after_first(emote):
            if emote.name == "two":
                fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        async def send(file, part, _truncated):
            self.assertTrue(file.path.is_file())
            self.assertEqual(part, 1)

        scheduler.client.before_download = occupy_after_first
        finished = await scheduler.submit(1, 1, SET, send=send).wait()
        self.assertEqual((finished.code, finished.delivery, finished.sent_items), ("idle_timeout", "sent", 1))
        self.assertEqual(finished.counts["cancelled"], 1)
        cancelled = scheduler.submit(2, 2, SINGLE)
        await until(lambda: cancelled.status == "waiting_conversion")
        self.assertTrue(scheduler.cancel(cancelled.id, cancelled.owner, cancelled.chat))
        self.assertEqual((await cancelled.wait()).code, "cancelled")
        pending = scheduler.submit(3, 3, SINGLE)
        await until(lambda: pending.status == "waiting_conversion")
        await asyncio.wait_for(scheduler.close(), 1)
        self.assertEqual((await pending.wait()).code, "shutdown")
        self.assertFalse(pending.directory.exists())
        self.probe(busy=True)
        other.close()
        self.probe(busy=False)

    async def test_scheduler_passes_full_core_budget_and_denies_missing_lock(self):
        import fcntl

        calls = []

        def convert(source, work, options, *, cancel):
            fd = media_slot_fd.get()
            self.assertIsNotNone(fd)
            self.assertFalse(os.get_inheritable(fd))
            self.assertEqual(os.fstat(fd).st_ino, self.path.stat().st_ino)
            calls.append(options.timeout_seconds)
            return fake_converter(source, work, options, cancel=cancel)

        scheduler = self.start_scheduler(self.slot(), convert)
        with self.path.open("r+b") as other:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            waiting = scheduler.submit(1, 1, SINGLE)
            await until(lambda: waiting.status == "waiting_conversion")
            await asyncio.sleep(0.22)
            self.assertEqual(calls, [])
        self.assertEqual((await waiting.wait()).counts["success"], 1)
        self.assertEqual(calls, [20])
        self.path.unlink()
        result = await scheduler.submit(1, 1, SET).wait()
        self.assertEqual(result.code, "resource_unavailable")
        self.assertEqual(result.counts, {"failed": 1, "unprocessed": 1})
        self.assertEqual(calls, [20])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
    async def test_real_animated_core_through_admission(self):
        source = self.root / "animation.webp"
        first, last = [Image.new("RGBA", (44, 35), (80, 50, 20, alpha)) for alpha in (100, 155)]
        first.save(source, save_all=True, append_images=[last], duration=[250, 250], lossless=True)

        class MediaClient(Client):
            async def download(self, emote, variant, path):
                shutil.copyfile(source, path)

        scheduler = Scheduler(MediaClient({"emote": (item("real", animated=True),)}), self.root / "spool",
                              convert_file=convert, admission=self.slot())
        scheduler.start()
        self.addAsyncCleanup(scheduler.close)
        result = await scheduler.submit(1, 1, SINGLE).wait()
        self.assertEqual(result.counts["success"], 1, result)
        self.assertEqual(result.items[0].format, "webm")
        self.probe(busy=False)

    async def test_timeout_start_error_and_close_on_exec_do_not_leak(self):
        gate = self.slot()
        async with gate(asyncio.Event()):
            fd = media_slot_fd.get()
            # A launch outside the core must not inherit the lock.
            self.assertFalse(os.get_inheritable(fd))
            observer = subprocess.run([sys.executable, "-c", "import os, sys; "
                "sys.exit(os.path.exists('/proc/self/fd/' + sys.argv[1]))", str(fd)],
                close_fds=False, timeout=5)
            self.assertEqual(observer.returncode, 0)
            self.probe(busy=True)
            with self.assertRaises(ConversionError) as error:
                await blocking(Deadline(1, None).run, ["not-a-7tg-media-command"])
            self.assertEqual(error.exception.code, "dependency_missing")
            with self.assertRaises(ConversionError) as error:
                await blocking(Deadline(0.2, None).run, [sys.executable, "-c", "import time; time.sleep(60)"])
            self.assertEqual(error.exception.code, "timeout")
        with self.assertRaises(OSError) as error:
            os.fstat(fd)
        self.assertEqual(error.exception.errno, errno.EBADF)
        self.probe(busy=False)

    async def _check_crash(self, mode, executable="", protocol="v1"):
        if mode == "decoder":
            pipe = self.root / "static.rgba"
            Image.new("RGBA", (40, 30), (40, 80, 100, 95)).save(self.root / "source.png")
        else:
            pipe = self.root / "raw"
        os.mkfifo(pipe)
        holder = subprocess.Popen([sys.executable, str(WORKER), "hold", str(self.path),
                                   mode, str(self.root), executable, protocol], stdout=subprocess.DEVNULL)
        pids = set()

        def children(pid):
            # Popen is issued from an executor thread, rather than the main thread.
            result = []
            for task in Path(f"/proc/{pid}/task").glob("*/children"):
                with suppress(OSError):
                    result.extend(map(int, task.read_text().split()))
            return result

        def inherited(pid):
            expected = self.path.stat()
            for fd in Path(f"/proc/{pid}/fd").glob("*"):
                with suppress(OSError):
                    opened = fd.stat()
                    if (opened.st_dev, opened.st_ino) == (expected.st_dev, expected.st_ino):
                        return True
            return False

        def execed(pid, binary):
            with suppress(OSError):
                return Path(f"/proc/{pid}/exe").resolve(strict=True) == Path(binary).resolve(strict=True)
            return False

        def exited(pid):
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
            except FileNotFoundError:
                return True
            # An orphan in a test container can remain a zombie until PID 1 reaps it.
            return state in {"Z", "X"}

        def find_worker():
            for direct in children(holder.pid):
                pids.add(direct)
                if mode == "decoder":
                    try:
                        command = Path(f"/proc/{direct}/cmdline").read_bytes().split(b"\0")
                    except OSError:
                        continue
                    if b"converter._render" in command and execed(direct, sys.executable) and inherited(direct):
                        return direct, None
                elif mode == "nested":
                    for child in children(direct):
                        pids.add(child)
                        if execed(child, executable) and inherited(direct) and inherited(child):
                            return child, direct
                elif execed(direct, executable) and inherited(direct):
                    return direct, None
            return None

        try:
            async with asyncio.timeout(12):
                while (worker := find_worker()) is None:
                    self.assertIsNone(holder.poll(), f"holder exited while starting {mode}")
                    await asyncio.sleep(0.02)
            leaf, intermediate = worker
            self.probe(busy=True)
            holder.kill()
            holder.wait(timeout=6)
            self.assertEqual(holder.returncode, -signal.SIGKILL)
            if intermediate is not None:
                os.kill(intermediate, signal.SIGKILL)
                await until(lambda: exited(intermediate))
                pids.discard(intermediate)
            self.assertTrue(inherited(leaf), f"{mode} released the inherited file when the holder died")
            self.probe(busy=True)
            # Let the actual program complete naturally. Until then the pipe
            # keeps a decoder write or an FFmpeg/FFprobe read blocked.
            if mode == "decoder":
                fd = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    received = bytearray()

                    def read_frame():
                        with suppress(BlockingIOError):
                            received.extend(os.read(fd, 100 * 100 * 4))
                        return len(received) == 100 * 100 * 4

                    await until(read_frame)
                finally:
                    os.close(fd)
            else:
                async with asyncio.timeout(5):
                    while True:
                        try:
                            fd = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK)
                            break
                        except OSError as exc:
                            if exc.errno != errno.ENXIO:
                                raise
                            await asyncio.sleep(0.02)
                try:
                    os.write(fd, bytes(12))
                finally:
                    os.close(fd)
            await until(lambda: exited(leaf))
            self.assertFalse(inherited(leaf))
            pids.discard(leaf)
            self.probe(busy=False)
        finally:
            if holder.poll() is None:
                pids.update(children(holder.pid))
                holder.kill()
            holder.wait(timeout=6)
            for pid in pids:
                if inherited(pid):
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    async def test_sigkill_owner_real_decoder(self):
        await self._check_crash("decoder")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    async def test_sigkill_owner_real_ffmpeg(self):
        await self._check_crash("ffmpeg", shutil.which("ffmpeg"))

    @unittest.skipUnless(shutil.which("ffprobe"), "FFprobe required")
    async def test_sigkill_owner_real_ffprobe(self):
        await self._check_crash("ffprobe", shutil.which("ffprobe"), protocol="v2")

    @unittest.skipUnless(shutil.which("ffprobe"), "FFprobe required")
    async def test_sigkill_owner_and_intermediate_real_nested_ffprobe(self):
        await self._check_crash("nested", shutil.which("ffprobe"), protocol="v2-demand")
