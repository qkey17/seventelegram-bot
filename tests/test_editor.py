import asyncio
import io
import json
from pathlib import Path
import shutil
import unittest

import httpx
from PIL import Image

from editor.catalog import EditorSevenTV, metadata
from editor.validation import validate, webm_header

ROOT = Path(__file__).resolve().parents[1]
SET = "01M5SXSSG9QE3YT2P21T4HVJGH"
ITEM = "01F6PWXW5R0005589X3BDJC4QC"


class MetadataTests(unittest.TestCase):
    def test_pages_are_metadata_only_and_versioned(self):
        requests = []

        def respond(request):
            requests.append(str(request.url))
            query = json.loads(request.content)
            cursor = query["variables"]["page"]
            if query["variables"]["size"] != 64:
                raise AssertionError("Unexpected page size")
            rows = [{"alias": "Emote " + str(n), "emote": {
                "id": ITEM, "flags": {"animated": False, "private": False}, "deleted": False,
                "images": [{"url": "https://cdn.7tv.app/emote/" + ITEM + "/1x.webp",
                            "mime": "image/webp", "width": 32, "height": 32, "frameCount": 1, "size": 140}],
            }} for n in range(64 * (cursor - 1), min(65, cursor * 64))]
            body = {"data": {"emoteSets": {"emoteSet": {
                "id": SET, "name": "Editor mock", "updatedAt": "2026-12-20T00:00:00Z",
                "emotes": {"totalCount": 65, "items": rows},
            }}}}
            return httpx.Response(200, stream=httpx.ByteStream(json.dumps(body).encode()))

        async def run():
            return await metadata("https://7tv.app/emote-sets/" + SET,
                                  EditorSevenTV(transport=httpx.MockTransport(respond)))

        result = asyncio.run(run())
        self.assertEqual(requests, ["https://api.7tv.app/v4/gql"] * 2)
        self.assertEqual(len(result["items"]), 65)
        self.assertEqual(len({item["key"] for item in result["items"]}), 65)
        self.assertEqual(result["version"], "2026-12-20T00:00:00Z")
        self.assertEqual(len(result["fingerprint"]), 64)

    def test_arbitrary_link_is_rejected_and_client_closes(self):
        def respond(request):
            raise AssertionError("Request must not leave the adapter")
        async def run():
            with self.assertRaisesRegex(Exception, "invalid_link"):
                await metadata("https://example.invalid/emote-sets/" + SET,
                               EditorSevenTV(transport=httpx.MockTransport(respond)))
        asyncio.run(run())


class ReadyMediaTests(unittest.TestCase):
    def static(self, size, fmt):
        buffer = io.BytesIO()
        Image.new("RGBA", size, (200, 10, 40, 100)).save(buffer, format=fmt)
        return buffer.getvalue()

    def test_static_signature_and_size(self):
        for fmt in ("PNG", "WEBP"):
            source = self.static((100, 100), fmt)
            actual = validate(source)
            self.assertTrue(actual["ready"])
            self.assertTrue(actual["alpha"])
            self.assertEqual(actual["format"], fmt.lower())
        self.assertFalse(validate(self.static((99, 100), "PNG"))["ready"])
        self.assertFalse(validate(b"<html>no</html>")["ready"])

    def test_apng_is_not_ready_static(self):
        buffer = io.BytesIO()
        first = Image.new("RGBA", (100, 100), (255, 123, 64))
        second = Image.new("RGBA", (100, 100), (11, 79, 246))
        first.save(buffer, format="PNG", save_all=True, append_images=[second], duration=100)
        self.assertEqual(validate(buffer.getvalue()), {"ready": False, "reason": "needs_conversion"})

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
    def test_webm_requires_doctype_and_full_decode(self):
        data = (ROOT / "editor/web/demo/wave.webm").read_bytes()
        self.assertTrue(webm_header(data))
        self.assertFalse(webm_header(data.replace(b"webm", b"xxxx", 1)))
        report = validate(data)
        self.assertTrue(report["ready"])
        self.assertTrue(report["alpha"])
        self.assertEqual(report["frames"], 10)
        self.assertFalse(validate(data[:len(data) // 3])["ready"])
