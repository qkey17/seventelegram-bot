"""Tests for the administrator-owned updater, without real privilege grants."""

from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "deploy/admin/release_manager.py"
SPEC = importlib.util.spec_from_file_location("release_manager", MODULE)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
OLD, NEW = "a" * 40, "b" * 40
LOCK = b"pillow==1 --hash=sha256:" + b"1" * 64 + b"\n"


def bundle(*extra, main=b'print("READY")', wheel_lock=LOCK, media=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as output:
        files = {"REVISION": (NEW + "\n").encode(), "main.py": main, "config.py": b"",
                 "deploy/runtime-lock.txt": wheel_lock, "experiments/recover_spool.py": b""}
        files.update(media or {})
        for name, content in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(content)
            output.addfile(item, io.BytesIO(content))
        for member in extra:
            output.addfile(member, io.BytesIO(b"x") if member.isfile() else None)
    return stream.getvalue()


def hash_of(data):
    return hashlib.sha256(data).hexdigest()


def compact_media():
    binaries = {f".media/bin/{name}": f"{name} fixture".encode() for name in ("ffmpeg", "ffprobe")}
    return {**binaries, ".media/manifest.json": json.dumps({
        "architecture": "x86_64", "profile": 0, "libvpx9": "1.14.0-1ubuntu2.3",
        "libc6": "2.39-0ubuntu8.13",
        "tools": {Path(name).name: {"size": len(data), "sha256": hash_of(data)}
                  for name, data in binaries.items()},
    }).encode()}


class SnapshotTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "qualified pair is Linux-only")
    def test_compact_settings_require_both_tools_and_keep_profile_zero(self):
        from config import conversion_settings

        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            files = compact_media()
            pin = root / ".media/manifest.json"
            pin.parent.mkdir()
            pin.write_bytes(files[".media/manifest.json"])
            with self.assertRaisesRegex(ValueError, "incomplete"):
                conversion_settings(root)
            for name in release.MEDIA_BINARIES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(files[name])
            settings = conversion_settings(root)
            self.assertEqual(settings.color_sampling, "420")
            self.assertEqual(settings.ffprobe, str(root / ".media/bin/ffprobe"))
            with patch.dict(os.environ, {"TG7_CONVERSION_COLOR_SAMPLING": "adaptive"}):
                with self.assertRaisesRegex(ValueError, "Profile 0"):
                    conversion_settings(root)
            pin.unlink()
            self.assertEqual(conversion_settings(root).color_sampling, "adaptive")

    def test_compact_pair_requires_both_hash_matched_tools_and_the_pin(self):
        data = compact_media()
        valid = bundle(media=data)
        self.assertEqual(release.validate(valid, NEW, hash_of(valid))[".media/bin/ffprobe"],
                         data[".media/bin/ffprobe"])
        for changed in ({k: v for k, v in data.items() if k != ".media/manifest.json"},
                        {k: v for k, v in data.items() if k != ".media/bin/ffprobe"},
                        {**data, ".media/bin/ffmpeg": b"unreviewed tool"},
                        {**data, ".media/bin/other": b"unexpected executable"}):
            payload = bundle(media=changed)
            with self.assertRaises(release.Refused):
                release.validate(payload, NEW, hash_of(payload))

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

    def test_editor_runtime_admits_media_and_excludes_admin_files(self):
        assets = {"editor/production.py": b"pass", "editor/web/index.html": b"<html></html>",
                  "editor/web/demo/wave.webm": b"video"}
        valid = bundle(media=assets)
        self.assertTrue(assets.keys() <= release.validate(valid, NEW, hash_of(valid)).keys())
        for name in ("editor/web/token.pem", "editor/web/admin/run.py",
                     "deploy/editor-production/50-editor.conf"):
            with self.subTest(name=name), self.assertRaises(release.Refused):
                invalid = bundle(media={**assets, name: b"admin"})
                release.validate(invalid, NEW, hash_of(invalid))

    def test_editor_virtual_host_is_named_and_has_only_dedicated_upstream(self):
        spec = importlib.util.spec_from_file_location(
            "editor_vhost", MODULE.parents[1] / "editor-production/vhost.py")
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        rendered = renderer.render("editor.example.org", tls=True)
        self.assertIn("server_name editor.example.org;", rendered)
        self.assertIn("proxy_pass http://127.0.0.1:18843;", rendered)
        self.assertNotIn("default_server", rendered)
        self.assertNotIn("ssl_certificate", renderer.render("editor.example.org", tls=False))
        for value in ("", "editor.example.org; include /etc/nginx", "129.153.145.173", "*.example.org"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                renderer.render(value, tls=True)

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

    def test_bad_compact_dependencies_do_not_stop_running_release(self):
        self.enqueue(bundle(media=compact_media()))
        with patch.object(release, "verify_compact_runtime",
                          side_effect=release.Refused("compact media dependency version mismatch")):
            with self.assertRaisesRegex(release.Refused, "dependency version mismatch"):
                self.manager.update(self.fake_service, lambda _: self.fail("unexpected install"),
                                    lambda _: None)
        self.assertEqual(self.manager.selected(), OLD)
        self.assertEqual(self.events, [])
        self.assertFalse((self.app / "releases" / NEW).exists())

    def test_compact_tools_are_executable_and_rollback_keeps_old_pair(self):
        old_media = self.old / ".media/bin"
        old_media.mkdir(parents=True)
        (old_media / "ffmpeg").write_bytes(b"old fixture")
        self.enqueue(bundle(main=b"raise SystemExit(8)", media=compact_media()))

        def inspect_tools(path, pin):
            self.assertEqual(self.manager.selected(), OLD)
            self.assertEqual(self.events, [])
            self.assertEqual(pin["profile"], 0)
            self.assertTrue(os.access(path / ".media/bin/ffmpeg", os.X_OK))
            self.assertTrue(os.access(path / ".media/bin/ffprobe", os.X_OK))

        with patch.object(release, "verify_compact_runtime", side_effect=inspect_tools):
            with self.assertRaisesRegex(release.Refused, "restored"):
                self.manager.update(self.fake_service, lambda _: None, lambda _: None)
        self.assertEqual(self.manager.selected(), OLD)
        self.assertEqual((old_media / "ffmpeg").read_bytes(), b"old fixture")
        self.assertFalse((self.app / "releases" / NEW).exists())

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
