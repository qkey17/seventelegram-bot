"""Offline characterization of the existing adapters and archive behavior."""

import asyncio
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile


import main as entrypoint
from converter import converter
from experiments import legacy_7tv as api
from experiments.legacy_downloader import download_file
from jobs.results import archive_part, plan
from jobs.scheduler import ItemResult, JobResult
from seven_tv.api import Target
from utils.filenames import safe_name


class BaselineTests(unittest.TestCase):
    def test_normal_links(self):
        self.assertEqual(api.extract_emote_id("https://7tv.app/emotes/01G6REDHHR00068806HB3KD81P"),
                         "01G6REDHHR00068806HB3KD81P")
        self.assertEqual(api.extract_set_id("https://7tv.app/emote-sets/01M5SXSSG9QE3YT2P21T4HVJGH"),
                         "01M5SXSSG9QE3YT2P21T4HVJGH")
        self.assertIsNone(api.extract_set_id("no link here"))

    def test_payload_wrappers(self):
        raw = {"id": "emote", "host": {"files": []}}
        for payload in (raw, {"data": raw}, {"emote": raw}):
            with self.subTest(payload=payload):
                self.assertEqual(api.unwrap_emote(payload), raw)
        self.assertIsNone(api.unwrap_emote(None))

    def test_legacy_variant_selection(self):
        small = {"name": "1x.webp", "format": "WEBP", "size": 1}
        large = {"name": "4x.webp", "format": "WEBP", "size": 4}
        avif = {"name": "4x.avif", "format": "AVIF", "size": 8}
        self.assertEqual(api.get_best_file_info([small, large, avif]), large)
        self.assertIsNone(api.get_best_file_info([avif]))

    def test_static_and_animated_have_the_same_legacy_entry(self):
        with patch.object(converter, "_convert_single_webp", return_value=(True, None)) as convert:
            self.assertEqual(converter.convert_webp_to_webm(Path("in.webp"), Path("out.webm")), (True, None))
            convert.assert_called_once()

    def test_stream_to_disk(self):
        with TemporaryDirectory() as temp:
            destination = Path(temp) / "job" / "image.webp"
            response = MagicMock()
            response.__enter__.return_value.iter_content.return_value = [b"first", b"", b"second"]
            with patch("experiments.legacy_downloader.requests.get", return_value=response):
                self.assertTrue(download_file("https://cdn.7tv.app/example", destination))
            self.assertEqual(destination.read_bytes(), b"firstsecond")

    def test_cancelled_archive_includes_completed_file(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "ready.webm").write_bytes(b"sample")
            (root / "empty.webm").touch()
            (root / "notes.txt").write_text("test", encoding="utf-8")
            target = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")
            result = JobResult("job", target, "cancelled", (
                ItemResult("ready", "success", filename="ready.webm"),
                ItemResult("empty", "unprocessed"),
            ))
            parts, info = plan(result, root, 5000)
            archive = asyncio.run(archive_part(result, root, parts[0], info, 1, 1, 5000))
            with ZipFile(io.BytesIO(archive.path.read_bytes())) as zipped:
                self.assertEqual(zipped.namelist(), ["manifest.txt", "ready.webm"])
                self.assertEqual(zipped.read("ready.webm"), b"sample")

    def test_filename_and_entrypoint(self):
        self.assertEqual(safe_name(" example: example? "), "example_ example_")
        self.assertEqual(safe_name(" "), "unnamed")
        self.assertTrue(callable(entrypoint.main))


if __name__ == "__main__":
    unittest.main()
