"""Tests for the administrator-owned updater, without real privilege grants."""

from contextlib import contextmanager
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

MODULE = Path(__file__).resolve().parents[1] / "deploy/admin/release_manager.py"
SPEC = importlib.util.spec_from_file_location("release_manager", MODULE)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
OLD, NEW = "a" * 40, "b" * 40
LOCK = b"pillow==1 --hash=sha256:" + b"1" * 64 + b"\n"


def bundle(*extra, main=b'print("READY")', wheel_lock=LOCK):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as output:
        files = {"REVISION": (NEW + "\n").encode(), "main.py": main, "config.py": b"",
                 "deploy/runtime-lock.txt": wheel_lock, "experiments/recover_spool.py": b""}
        for name, content in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(content)
            output.addfile(item, io.BytesIO(content))
        for member in extra:
            output.addfile(member, io.BytesIO(b"x") if member.isfile() else None)
    return stream.getvalue()


def hash_of(data):
    return hashlib.sha256(data).hexdigest()


class SnapshotTests(unittest.TestCase):
    def test_refuses_traversal_privileged_config_link_and_duplicate(self):
        for name in ("/etc/sudoers", "../privileged", "jobs/../../x", "jobs//traffic.py", "jobs/a\\b.py",
                     "deploy/7tg.service", "deploy/admin/run.py", ".venv/bin/python", "main.py"):
            with self.subTest(name=name):
                item = tarfile.TarInfo(name)
                item.size = 1
                payload = bundle(item)
                with self.assertRaises(release.Refused):
                    release.validate(payload, NEW, hash_of(payload))
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE):
            with self.subTest(kind=kind):
                item = tarfile.TarInfo("bot/plugin.py")
                item.type = kind
                item.linkname = "/etc/sudoers"
                payload = bundle(item)
                with self.assertRaises(release.Refused):
                    release.validate(payload, NEW, hash_of(payload))

    def test_pins_only_and_checksum_is_not_authority(self):
        for lock in (b"-r /etc/pip.conf", b"--extra-index-url https://example.invalid", LOCK * 2, b"pillow==1"):
            data = bundle(wheel_lock=lock)
            with self.assertRaises(release.Refused):
                release.validate(data, NEW, hash_of(data))
        data = bundle()
        self.assertIn("main.py", release.validate(data, NEW, hash_of(data)))
        for sha, digest in ((OLD, hash_of(data)), (NEW, "0" * 64)):
            with self.assertRaises(release.Refused):
                release.validate(data, sha, digest)

    def test_admin_assets_have_fixed_executable_users_and_no_archive_unit(self):
        source = MODULE.parent
        sudoers = (source / "7tg.sudoers").read_text()
        commands = sudoers.rstrip().split("NOSETENV: ")[1].split(", ")
        self.assertEqual(set(commands), {"/usr/bin/systemctl start 7tg-update.service",
                         "/usr/bin/systemctl stop 7tg.service", "/usr/bin/systemctl reset-failed 7tg.service",
                         "/usr/bin/systemctl start 7tg.service"})
        self.assertIn("User=seventg-deploy", (source / "7tg-update.service").read_text())
        self.assertIn("ForceCommand /usr/bin/python3 -I /usr/local/libexec/7tg/release_manager.py receive",
                      (source / "7tg-sshd.conf").read_text())
        application = (source.parent / "7tg.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 -I /usr/local/libexec/7tg/run.py", application)
        self.assertIn("User=seventg", application)
        self.assertIn("Type=notify", application)


@unittest.skipUnless(sys.platform == "linux", "Linux descriptor and permission semantics")
class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.app, self.inbox = base / "app", base / "inbox"
        (self.app / "releases").mkdir(parents=True)
        self.inbox.mkdir()
        self.old = self.app / "releases" / OLD
        self.old.mkdir()
        (self.old / "REVISION").write_text(OLD + "\n", encoding="ascii")
        (self.old / "main.py").write_text('print("READY")', encoding="ascii")
        self.manager = release.Releases(self.app, self.inbox)
        self.manager.select("current", OLD)
        self.events = []

    def fake_service(self, verb):
        self.events.append(verb)
        if verb == "start":
            selected = self.manager.selected()
            child = subprocess.run([sys.executable, "-I", str(self.app / "releases" / selected / "main.py")],
                                   capture_output=True, timeout=5)
            if child.returncode or child.stdout.strip() != b"READY":
                raise subprocess.CalledProcessError(1, ["fixture-ready"])

    def enqueue(self, payload):
        self.manager.receive(f"release {NEW} {hash_of(payload)}", io.BytesIO(payload))

    def test_failed_candidate_restarts_old_offline(self):
        self.enqueue(bundle(main=b"raise SystemExit(8)"))
        with self.assertRaisesRegex(release.Refused, "restored"):
            self.manager.update(self.fake_service, lambda _: None, lambda _: None)
        self.assertEqual(self.manager.selected(), OLD)
        self.assertFalse((self.app / "releases" / NEW).exists())
        self.assertFalse(self.manager.transaction.exists())
        self.assertEqual(self.events, ["stop", "reset-failed", "start", "stop", "reset-failed", "start"])

    def test_preparation_does_not_stop_service_and_current_switches_only_after_install(self):
        self.enqueue(bundle())
        def installer(path):
            self.assertEqual(self.manager.selected(), OLD)
            self.assertEqual(self.events, [])
            self.assertEqual(path.name, NEW)
        self.assertEqual(self.manager.update(self.fake_service, installer, lambda _: None), NEW)
        self.assertEqual(self.manager.selected("previous"), OLD)
        self.assertEqual(self.events, ["stop", "reset-failed", "start"])

    def test_repeated_identical_release_preserves_running_process(self):
        data = bundle()
        self.enqueue(data)
        self.manager.update(self.fake_service, lambda _: None, lambda _: None)
        self.events.clear()
        self.enqueue(data)
        self.assertEqual(self.manager.update(self.fake_service, lambda _: self.fail("reinstalled"),
                                             lambda _: None), NEW)
        self.assertEqual(self.events, ["status"])
        self.enqueue(bundle(main=b"print(1)"))
        with self.assertRaisesRegex(release.Refused, "different archive"):
            self.manager.update(self.fake_service, lambda _: None, lambda _: None)

    def test_forced_command_refuses_shell_queue_contention_and_swapped_paths(self):
        data = bundle()
        for requested in (f"release {NEW} {hash_of(data)}; true", "scp -t /tmp", "sudo systemctl start other"):
            with self.assertRaises(release.Refused):
                self.manager.receive(requested, io.BytesIO(data))
        with self.manager.locked(), self.assertRaises(BlockingIOError):
            self.enqueue(data)
        self.enqueue(data)
        with self.assertRaisesRegex(release.Refused, "queued"):
            self.enqueue(data)
        self.manager.pending.unlink()
        self.manager.pending.symlink_to(self.old / "main.py")
        with self.assertRaises(OSError):
            self.manager.update(self.fake_service, lambda _: None, lambda _: None)
        self.assertEqual(self.events, [])
        self.assertTrue((self.old / "main.py").is_file())

    def test_privileged_sentinel_if_present(self):
        sentinel = os.getenv("TG7_TEST_ADMIN_SENTINEL")
        if not sentinel:
            self.skipTest("requires root-owned sentinel in the isolated Linux harness")
        payload = bundle(main=f'open({sentinel!r}, "w").write("modified")\n'.encode())
        self.enqueue(payload)
        with self.assertRaisesRegex(release.Refused, "restored"):
            self.manager.update(self.fake_service, lambda _: None, lambda _: None)
        self.assertEqual(Path(sentinel).read_text(), "root-only\n")
