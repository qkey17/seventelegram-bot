import asyncio
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import io
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from config import conversion_settings
from converter.core import ConversionError
from editor.catalog import EditorSevenTV, metadata
from editor.validation import validate
from editor.workshop import PreparationError, Workshop
from jobs.resource_slot import DEMAND_NAME, FlockSlot, SlotSettings

ROOT = Path(__file__).resolve().parents[1]
SET = "01M5SXSSG9QE3YT2P21T4HVJGH"
ITEM = "01F6PWXW5R0005589X3BDJC4QC"
LINK = "https://7tv.app/emote-sets/" + SET


def raster(size=100, *, animated=False):
    data = io.BytesIO()
    image = Image.new("RGBA", (size, size), (100, 20, 200, 150))
    if animated:
        other = Image.new("RGBA", image.size, (10, 50, 220, 210))
        image.save(data, "GIF", save_all=True, append_images=[other], duration=100, loop=0)
    else:
        image.save(data, "PNG")
    return data.getvalue()


class EditorPreparationTests(unittest.TestCase):
    def workshop(self, admission=None, **fixtures):
        service = Workshop(conversion_settings(ROOT), admission, **fixtures)
        self.addCleanup(service.close)
        return service

    def plan(self, service, *descriptors):
        return service.call(service.start({"items": list(descriptors)}))["token"]

    def wait_for_slot(self, service, token):
        limit = monotonic() + 4
        while service.call(service.status(token))["phase"] != "waiting_conversion":
            self.assertLess(monotonic(), limit)
            sleep(0.015)

    def clean(self, service):
        self.assertEqual([p for p in Path(service.temp.name).rglob("*") if p.is_file()
                          and p.name not in {".7tg-run.json", ".7tg.lock"}], [])

    def test_local_passthrough_conversion_failure_and_recovery(self):
        service = self.workshop()
        token = self.plan(service, *[{"kind": "local"}] * 3)
        png = raster()
        ready = service.call(service.item(token, 0, png))
        self.assertTrue(ready["unchanged"])
        self.assertEqual(b64decode(ready["bytes"]), png)
        invalid = service.call(service.item(token, 1, b"invalid"))
        self.assertFalse(invalid["ready"])
        resized = service.call(service.item(token, 2, raster(121)))
        self.assertTrue(resized["ready"], resized)
        self.assertFalse(resized["unchanged"])
        self.assertTrue(validate(b64decode(resized["bytes"]))["ready"])
        self.assertEqual(service.call(service.status(token))["complete"], 2)
        service.call(service.finish(token))
        self.clean(service)

    def test_revalidate_cached_upload_without_conversion(self):
        service = self.workshop()
        with patch("editor.workshop.convert", side_effect=AssertionError("normal conversion must not run")) as convert:
            self.assertTrue(service.call(service.verify(raster(), "png")))
            self.assertFalse(service.call(service.verify(raster(121), "png")))
            self.assertFalse(service.call(service.verify(raster(), "webm")))
            convert.assert_not_called()
        self.clean(service)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
    def test_animated_conversion_and_webm_passthrough(self):
        service = self.workshop()
        token = self.plan(service, {"kind": "local"}, {"kind": "local"})
        known_webm = (ROOT / "editor/web/demo/wave.webm").read_bytes()
        ready = service.call(service.item(token, 0, known_webm))
        self.assertTrue(ready["unchanged"])
        self.assertEqual(b64decode(ready["bytes"]), known_webm)
        motion = service.call(service.item(token, 1, raster(121, animated=True)))
        self.assertTrue(motion["ready"], motion)
        self.assertFalse(motion["unchanged"])
        actual = validate(b64decode(motion["bytes"]))
        self.assertTrue(actual["ready"], actual)
        self.assertGreater(actual["frames"], 1)
        self.clean(service)

    def test_only_selected_remote_original_is_downloaded(self):
        selected = []
        ids = [ITEM, "01F6PWXW5R0005589X3BDJC4QD"]

        def catalog_factory():
            def respond(request):
                self.assertEqual(str(request.url), "https://api.7tv.app/v4/gql")
                items = [{"alias": str(index), "emote": {
                    "id": id_, "flags": {"animated": False, "private": False}, "deleted": False,
                    "images": [{"url": "https://cdn.7tv.app/emote/" + id_ + "/1x.webp",
                                "mime": "image/webp", "width": 32, "height": 32,
                                "frameCount": 1, "size": 170}],
                }} for index, id_ in enumerate(ids)]
                document = {"data": {"emoteSets": {"emoteSet": {
                    "id": SET, "name": "Fixture", "updatedAt": "2026-12-20T00:00:00Z",
                    "emotes": {"totalCount": 2, "items": items},
                }}}}
                return httpx.Response(200, stream=httpx.ByteStream(json.dumps(document).encode()))

            return EditorSevenTV(transport=httpx.MockTransport(respond))

        class Remote:
            async def close(self):
                pass

            async def download(self, emote, variant, destination):
                selected.append(emote.id)
                destination.write_bytes(raster(32))

        service = self.workshop(catalog_factory=catalog_factory, remote_factory=Remote)
        snapshot = asyncio.run(metadata(LINK, catalog_factory()))
        remote = {"kind": "7tv", "setId": SET, "key": snapshot["items"][1]["key"],
                  "version": snapshot["version"], "fingerprint": snapshot["fingerprint"]}
        with self.assertRaisesRegex(PreparationError, "set_changed"):
            self.plan(service, dict(remote, fingerprint="stale"))
        token = self.plan(service, remote)
        self.assertEqual(selected, [])
        ready = service.call(service.item(token, 0, None))
        self.assertTrue(ready["ready"], ready)
        self.assertEqual(selected, [ids[1]])
        self.clean(service)

    def test_cancel_during_admission_cleans_spool(self):
        @asynccontextmanager
        async def blocked(stopped):
            while not stopped.is_set():
                await asyncio.sleep(0.01)
            raise ConversionError("cancelled", "Cancelled in the admission fixture.")
            yield

        service = self.workshop(blocked)
        token = self.plan(service, {"kind": "local"})
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(service.call, service.item(token, 0, raster()))
            try:
                self.wait_for_slot(service, token)
            finally:
                self.assertTrue(service.call(service.cancel(token))["cancelled"])
            with self.assertRaisesRegex(PreparationError, "cancelled"):
                pending.result(5)
        service.call(service.finish(token))
        self.clean(service)

    @unittest.skipUnless(sys.platform == "linux", "Kernel flock requires Linux")
    def test_required_v2_demand_and_release(self):
        import fcntl

        with TemporaryDirectory() as temp:
            directory = Path(temp)
            directory.chmod(0o750)
            paths = [directory / name for name in ("resource.lock", DEMAND_NAME)]
            for file in paths:
                file.touch()
                file.chmod(0o660)
            slot = FlockSlot(SlotSettings(mode="required", protocol="v2"),
                             path=paths[0], uid=os.getuid(), gid=os.getgid())
            slot.check_configuration()
            service = self.workshop(slot)
            token = self.plan(service, *[{"kind": "local"}] * 3)
            with paths[1].open("r+b") as demand, ThreadPoolExecutor(max_workers=1) as workers:
                fcntl.flock(demand, fcntl.LOCK_EX)
                pending = workers.submit(service.call, service.item(token, 0, raster()))
                try:
                    self.wait_for_slot(service, token)
                    self.assertFalse(pending.done())
                    with paths[0].open("r+b") as main:
                        fcntl.flock(main, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    fcntl.flock(demand, fcntl.LOCK_UN)
                self.assertTrue(pending.result(5)["unchanged"])
            before = monotonic()
            self.assertTrue(service.call(service.item(token, 1, raster()))["unchanged"])
            self.assertLess(monotonic() - before, 0.9, "An idle slot must not incur the old one-second delay")
            if shutil.which("ffmpeg") and shutil.which("ffprobe"):
                result = service.call(service.item(token, 2, raster(121, animated=True)))
                self.assertTrue(result["ready"], result)
                self.assertTrue(validate(b64decode(result["bytes"]))["ready"])
            with paths[0].open("r+b") as main:
                fcntl.flock(main, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.clean(service)
