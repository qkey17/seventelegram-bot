"""Offline tests of the public converter and its resource boundaries."""

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageCms, ImageDraw

from converter._process import Deadline
from converter._timing import grids, select_window
from converter._vp9 import alpha_matches, probe
from converter.core import ConversionError, Options, VIDEO_BUDGET, VIDEO_EMOJI_MAX_BYTES, convert

SOURCES = Path(__file__).resolve().parents[1] / "experiments" / "artifacts" / "sources"
HAS_VIDEO_TOOLS = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
RESCUE_SOURCES = tuple(SOURCES.parent / "budget-incident" / f"{n}-4x.webp" for n in (97, 283))
if os.environ.get("TG7_REQUIRE_RESCUE_FIXTURES") == "1":
    if not HAS_VIDEO_TOOLS or not all(path.is_file() for path in RESCUE_SOURCES):
        raise RuntimeError("VP9 rescue regression requires both pinned media fixtures and FFmpeg/FFprobe")


class Files(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "output"

    def save_still(self, size=(160, 60)):
        path = self.root / "still.png"
        image = Image.new("RGBA", size, (230, 30, 40, 128))
        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        image.save(path, icc_profile=icc)
        return path

    def save_animation(self, delays, *, name="source.webp", poster=False):
        frames = []
        for index in range(len(delays)):
            frame = Image.new("RGBA", (124, 70))
            draw = ImageDraw.Draw(frame)
            x = index * 13 % 83
            draw.rectangle((x, 2, x + 36, 67), fill=(40 + index * 17 % 180, 150, 235, 140))
            draw.rectangle((x + 10, 12, x + 28, 40), fill=(239, 37, 70, 255))
            frames.append(frame)
        path = self.root / name
        if poster:
            default = Image.new("RGBA", frames[0].size, (255, 0, 0, 255))
            default.save(path, save_all=True, append_images=frames, duration=delays, default_image=True, loop=0)
        else:
            frames[0].save(path, save_all=True, append_images=frames[1:], duration=delays, loop=0, lossless=True)
        return path

    def assert_clean(self, *expected):
        actual = {path.name for path in self.output.iterdir()} if self.output.exists() else set()
        self.assertEqual(actual, {path.name for path in expected})


class StaticTests(Files):
    def test_cli_produces_structured_output(self):
        source = self.save_still()
        cli = subprocess.run(
            [sys.executable, "-m", "converter.core", str(source), str(self.output)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        self.assertEqual(json.loads(cli.stdout)["validation"], "local")

    def test_lossless_letterbox_preserves_semialpha_and_color(self):
        result = convert(self.save_still(), self.output)
        self.assertEqual((result.format, result.width, result.height), ("webp", 100, 100))
        self.assertEqual(result.source.format, "PNG")
        self.assertTrue(result.has_alpha)
        with Image.open(result.path) as im:
            self.assertEqual(im.getchannel("A").getbbox(), (0, 31, 100, 69))
            self.assertEqual(im.getpixel((0, 50)), (230, 30, 40, 128))
            self.assertEqual(im.getpixel((99, 50)), (230, 30, 40, 128))
        self.assert_clean(result.path)

    def test_alpha_aware_resizing_does_not_mix_hidden_green_into_red(self):
        source = self.root / "edge.png"
        image = Image.new("RGBA", (200, 100), (0, 255, 0, 0))
        ImageDraw.Draw(image).rectangle((18, 18, 110, 82), fill=(255, 0, 0, 128))
        image.save(source)
        result = convert(source, self.output, Options(static_format="png"))
        with Image.open(result.path) as actual:
            edge_pixels = [pixel for pixel in actual.get_flattened_data() if 4 < pixel[3] < 128]
        self.assertTrue(edge_pixels)
        self.assertTrue(all(green == blue == 0 and red >= 253 for red, green, blue, _ in edge_pixels))

    def test_same_source_concurrently_has_unique_atomic_results(self):
        source = self.save_still()
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(lambda _: convert(source, self.output), range(2)))
        self.assertNotEqual(a.path, b.path)
        self.assertEqual(a.path.read_bytes(), b.path.read_bytes())
        self.assert_clean(a.path, b.path)

    def test_corrupt_unsupported_missing_and_non_regular_inputs(self):
        corrupt = self.root / "broken.webp"
        corrupt.write_bytes(b"RIFF" + bytes(20))
        for path in (corrupt, self.root / "missing", self.root):
            with self.subTest(path=path.name), self.assertRaises(ConversionError) as ctx:
                convert(path, self.output)
            self.assertEqual(ctx.exception.code, "invalid_input")
            self.assert_clean()

    def test_file_and_pixel_limits(self):
        source = self.save_still()
        for options in (Options(max_input_bytes=10), Options(max_pixels=9000), Options(max_side=120)):
            with self.subTest(options=options), self.assertRaises(ConversionError) as ctx:
                convert(source, self.output, options)
            self.assertEqual(ctx.exception.code, "input_limit")
            self.assert_clean()

    def test_cancellation_before_work_and_hard_timeout(self):
        event = Event()
        event.set()
        for code, options, cancel in (
            ("cancelled", Options(), event), ("timeout", Options(timeout_seconds=0.01), None),
        ):
            with self.subTest(code=code), self.assertRaises(ConversionError) as ctx:
                convert(self.save_still(), self.output, options, cancel=cancel)
            self.assertEqual(ctx.exception.code, code)
            self.assert_clean()

    def test_tiny_original_is_fitted_with_exact_aspect_ratio(self):
        result = convert(self.save_still((1, 3)), self.output)
        with Image.open(result.path) as image:
            self.assertEqual(image.getchannel("A").getbbox(), (33, 0, 66, 100))

    def test_cancel_between_staging_and_publication_leaves_no_result(self):
        event = Event()
        replace = Path.replace

        def stage_and_cancel(path, target):
            result = replace(path, target)
            if Path(target).suffix == ".part":
                event.set()
            return result

        with patch.object(Path, "replace", stage_and_cancel), self.assertRaises(ConversionError) as ctx:
            convert(self.save_still(), self.output, cancel=event)
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assert_clean()


class ResourceTests(Files):
    def test_stage_limits_frames_decoded_pixels_duration_and_scratch(self):
        source = self.save_animation([80] * 8)
        cases = (
            Options(max_frames=7), Options(max_decode_pixels=50_000), Options(max_source_duration_ms=300),
            Options(max_frame_bytes=40_000),
        )
        for options in cases:
            with self.subTest(options=options), self.assertRaises(ConversionError) as ctx:
                convert(source, self.output, options)
            self.assertEqual(ctx.exception.code, "input_limit")
            self.assert_clean()

    def test_running_subprocess_is_killed_and_reaped_on_cancel(self):
        event = Event()
        observed = self.root / "running"
        child_code = f"from pathlib import Path; import time; Path({str(observed)!r}).touch(); time.sleep(30)"
        children = []
        original = subprocess.Popen

        def observe(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            return child

        def cancel_when_running():
            stop = monotonic() + 4
            while monotonic() < stop and not observed.exists():
                sleep(0.01)
            event.set()

        waiter = Thread(target=cancel_when_running)
        waiter.start()
        try:
            with patch("converter._process.subprocess.Popen", side_effect=observe):
                with self.assertRaises(ConversionError) as ctx:
                    Deadline(5, event).run([sys.executable, "-c", child_code])
            self.assertEqual(ctx.exception.code, "cancelled")
            self.assertTrue(observed.exists())
            self.assertIsNotNone(children[0].poll())
        finally:
            waiter.join()

    def test_option_ceilings_cannot_be_relaxed(self):
        self.assertEqual((Options().video_budget, VIDEO_EMOJI_MAX_BYTES), (65_000, 65_536))
        for kwargs in ({"max_attempts": 6}, {"video_budget": VIDEO_BUDGET + 1},
                       {"video_budget": VIDEO_EMOJI_MAX_BYTES}, {"timeout_seconds": float("nan")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ConversionError) as ctx:
                Options(**kwargs)
            self.assertEqual(ctx.exception.code, "invalid_options")

    def test_deadline_covers_a_child_that_does_not_read_input(self):
        source = self.root / "input"
        source.write_bytes(b"x" * (1024 * 1024))
        with self.assertRaises(ConversionError) as ctx:
            Deadline(0.4, None).run([sys.executable, "-c", "import time; time.sleep(10)"],
                                    stdin=source)
        self.assertEqual(ctx.exception.code, "timeout")


class TimelineTests(unittest.TestCase):
    def test_encoded_byte_boundary_before_decode(self):
        from converter import _vp9

        rgba = np.zeros((1, 100, 100, 4), dtype=np.uint8)
        for size, expected in ((65_000, "eligible"), (65_001, "over_budget"),
                               (65_536, "over_budget"), (65_537, "over_budget")):
            with (self.subTest(size=size), patch.object(_vp9, "encode", return_value=size),
                  patch.object(_vp9, "decode", return_value=rgba) as decoded):
                trial = _vp9._trial(None, None, Fraction(20), 18, rgba, rgba, True,
                                    VIDEO_BUDGET, "ffmpeg", Deadline(1, None))
                self.assertEqual(trial.status, expected)
                self.assertEqual(decoded.call_count, int(expected == "eligible"))

    def test_adaptive_interpolation_does_not_repeat_a_boundary(self):
        from converter._vp9 import EncodeAttempt, _between

        over = EncodeAttempt(8, "20", 70_590, "over_budget")
        fit = EncodeAttempt(18, "20", 35_468, "eligible")
        self.assertEqual(_between(over, fit, VIDEO_BUDGET), 10)
        self.assertIsNone(_between(over, EncodeAttempt(9, "20", 64_955, "eligible"), VIDEO_BUDGET))

    def test_exact_uniform_and_variable_delays(self):
        uniform = [80] * 9
        plan = grids(uniform, select_window(sum(uniform)))[0]
        self.assertEqual(plan.rate, Fraction(25, 2))
        self.assertEqual(plan.indices, tuple(range(9)))
        irregular = [21, 59, 150, 44, 113, 210]
        plan = grids(irregular, select_window(sum(irregular)))[0]
        self.assertLessEqual(plan.rate, 30)
        self.assertEqual(Fraction(plan.count * 1000, sum(irregular)), plan.rate)
        self.assertEqual(tuple(sorted(plan.indices)), plan.indices)
        self.assertGreater(len(set(plan.indices)), 3)

    def test_actual_alpha_validation_rejects_a_flattened_candidate(self):
        rgba = np.full((2, 100, 100, 4), 255, dtype=np.uint8)
        reference = rgba.copy()
        reference[:, :20, :, 3] = 128
        self.assertFalse(alpha_matches(reference, rgba, Deadline(1, None)))
        self.assertTrue(alpha_matches(reference, reference, Deadline(1, None)))


@unittest.skipUnless(HAS_VIDEO_TOOLS, "FFmpeg and ffprobe are needed for these local integration tests")
class VideoTests(Files):
    @unittest.skipUnless(all(path.is_file() for path in RESCUE_SOURCES), "Incident public fixtures not present")
    def test_bounded_rescue_fits_hard_animations_without_relaxing_alpha(self):
        for source in RESCUE_SOURCES:
            with self.subTest(source=source.name):
                result = convert(source, self.output)
                self.assertLessEqual(result.bytes, VIDEO_BUDGET)
                self.assertLessEqual(len(result.attempts), 5)
                self.assertTrue(result.has_alpha)
                self.assertGreaterEqual(result.duration_ms, 2998)
                self.assertLessEqual(result.duration_ms, 3000)
                self.assertEqual(result.validation, "local")
                self.assert_clean(result.path)
                result.path.unlink()

    def test_refinement_timeout_returns_first_fully_verified_file(self):
        from converter import _vp9

        source = self.save_animation([80] * 9)
        first = convert(source, self.output, Options(max_attempts=1))
        successful_encode = _vp9.encode
        child_processes = []
        popen = subprocess.Popen

        def record_child(command, **kwargs):
            process = popen(command, **kwargs)
            if command[-1] == "import time; time.sleep(30)":
                child_processes.append(process)
            return process

        def short_refinement(limit, reserve):
            return Deadline(min(0.30, limit.check() - reserve), limit.cancel)

        def timeout_on_refinement(path, raw, rate, crf, alpha, ffmpeg, limit, **kwargs):
            if crf != 18:
                path.write_bytes(b"partial")
                limit.run([sys.executable, "-c", "import time; time.sleep(30)"])
            return successful_encode(path, raw, rate, crf, alpha, ffmpeg, limit, **kwargs)

        with (patch("converter._vp9.encode", side_effect=timeout_on_refinement),
              patch("converter._vp9.quality", return_value=_vp9.Quality(5, 5, 0)),
              patch.object(Deadline, "before_cleanup", short_refinement),
              patch("converter._process.subprocess.Popen", side_effect=record_child),
              patch("converter._vp9.probe", wraps=_vp9.probe) as probe):
            result = convert(source, self.output)
        self.assertEqual(result.path.read_bytes(), first.path.read_bytes())
        self.assertEqual(result.stop_reason, "refinement_timeout")
        self.assertEqual((result.attempts[-1].stage, result.attempts[-1].code), ("vp9_encode", "timeout"))
        probe.assert_called_once()
        self.assertEqual(len(child_processes), 1)
        self.assertIsNotNone(child_processes[0].poll())
        self.assert_clean(first.path, result.path)

    def test_refinement_cancellation_does_not_return_first_file(self):
        from converter import _vp9

        source = self.save_animation([80] * 9)
        cancelled = Event()
        successful_encode = _vp9.encode

        def cancel_on_refinement(path, raw, rate, crf, alpha, ffmpeg, limit, **kwargs):
            if crf != 18:
                cancelled.set()
                limit.check()
            return successful_encode(path, raw, rate, crf, alpha, ffmpeg, limit, **kwargs)

        with (patch("converter._vp9.encode", side_effect=cancel_on_refinement),
              patch("converter._vp9.quality", return_value=_vp9.Quality(5, 5, 0)),
              self.assertRaises(ConversionError) as ctx):
            convert(source, self.output, cancel=cancelled)
        self.assertEqual((ctx.exception.code, ctx.exception.stage), ("cancelled", "vp9_encode"))
        self.assert_clean()

    def test_invalid_refinement_probe_does_not_replace_verified_baseline(self):
        from converter import _vp9

        source = self.save_animation([80] * 9)
        first = convert(source, self.output, Options(max_attempts=1))
        valid_probe = _vp9.probe

        def refuse_refinement(path, *args, **kwargs):
            if path.name != "trial-0.webm":
                raise ConversionError("invalid_output", "test")
            return valid_probe(path, *args, **kwargs)

        with (patch("converter._vp9.probe", side_effect=refuse_refinement),
              patch("converter._vp9.quality", side_effect=(_vp9.Quality(5, 5, 0), _vp9.Quality(3, 3, 0)))):
            result = convert(source, self.output)
        self.assertEqual(result.path.read_bytes(), first.path.read_bytes())
        self.assertEqual(result.stop_reason, "refinement_invalid")
        self.assertEqual(result.attempts[-1].stage, "output_validation")
        self.assert_clean(first.path, result.path)

    def test_native_cadence_alpha_and_reproducible_output(self):
        source = self.save_animation([80] * 9)
        first = convert(source, self.output)
        second = convert(source, self.output)
        self.assertEqual((first.frames, first.duration_ms, Fraction(first.fps)), (9, 720, Fraction(25, 2)))
        self.assertTrue(first.has_alpha)
        self.assertEqual(first.attempts, second.attempts)
        self.assertEqual(sha256(first.path.read_bytes()).digest(), sha256(second.path.read_bytes()).digest())
        self.assert_clean(first.path, second.path)

    def test_variable_rate_and_first_three_seconds(self):
        delays = [25, 60, 100, 35, 250] * 8
        result = convert(self.save_animation(delays), self.output)
        self.assertEqual(result.source.duration_ms, sum(delays))
        self.assertEqual(result.window_ms, (0, 3000))
        self.assertTrue(result.truncated)
        self.assertGreaterEqual(result.duration_ms, 2998)
        self.assertLessEqual(result.duration_ms, 3000)
        self.assertLessEqual(Fraction(result.fps), 30)
        self.assertTrue(result.has_alpha)

    def test_apng_poster_excluded_and_fractional_rate(self):
        source = self.save_animation([125, 200, 370], name="poster.png", poster=True)
        result = convert(source, self.output)
        self.assertEqual(result.source.frames, 3)
        self.assertEqual(result.source.duration_ms, 695)
        self.assertTrue(result.has_alpha)
        self.assertLessEqual(abs(result.duration_ms - 695), 2)

    def test_tiny_duration_respects_frame_rate_cap(self):
        result = convert(self.save_animation([5, 5]), self.output)
        self.assertLessEqual(Fraction(result.fps), 30)
        self.assertEqual(result.frames, 1)
        self.assertGreater(result.duration_ms, 30)

    def test_fractional_cadence_does_not_overrun_three_seconds(self):
        result = convert(self.save_animation([37, 38] * 40), self.output)
        self.assertFalse(result.truncated)
        self.assertEqual(result.window_ms, (0, 3000))
        self.assertLess(Fraction(result.fps), 30)
        self.assertTrue(2998 <= result.duration_ms <= 3000)

    def test_missing_tool_and_too_small_budget_are_clean_failures(self):
        source = self.save_animation([100] * 4)
        cases = ((Options(ffprobe="unavailable-7tg-ffprobe"), "dependency_missing"),
                 (Options(video_budget=200, max_attempts=2), "budget_exhausted"))
        for options, code in cases:
            with self.subTest(code=code), self.assertRaises(ConversionError) as ctx:
                convert(source, self.output, options)
            self.assertEqual(ctx.exception.code, code)
            if code == "budget_exhausted":
                self.assertEqual(len(ctx.exception.details["attempts"]), 2)
            self.assert_clean()

    def test_cancel_during_encode_cleans_scratch(self):
        source = self.save_animation([50] * 10)
        event = Event()
        original = subprocess.Popen
        children = []

        def cancel_after_encoder(command, **kwargs):
            process = original(command, **kwargs)
            if "-crf" in command:
                children.append(process)
                event.set()
            return process

        with patch("converter._process.subprocess.Popen", side_effect=cancel_after_encoder):
            with self.assertRaises(ConversionError) as ctx:
                convert(source, self.output, cancel=event)
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertTrue(children and children[0].poll() is not None)
        self.assert_clean()

    def test_probe_rejects_video_with_audio(self):
        video = self.root / "audio.webm"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=100x100:r=10",
            "-f", "lavfi", "-i", "anullsrc", "-t", "0.5", "-c:v", "libvpx-vp9",
            "-threads", "1", "-c:a", "libopus", str(video),
        ], check=True, timeout=15)
        with self.assertRaises(ConversionError) as ctx:
            probe(video, Fraction(10), 5, False, 500, "ffprobe", Deadline(5, None))
        self.assertEqual(ctx.exception.code, "invalid_output")

    def test_probe_distinguishes_vp9_profiles(self):
        video = self.root / "profile1.webm"
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=100x100:r=10",
            "-frames:v", "5", "-c:v", "libvpx-vp9", "-pix_fmt", "yuv444p", "-threads", "1", str(video),
        ], check=True, timeout=15)
        args = video, Fraction(10), 5, False, 500, "ffprobe", Deadline(5, None)
        with self.assertRaises(ConversionError) as ctx:
            probe(*args)
        self.assertEqual(ctx.exception.code, "invalid_output")
        self.assertEqual(probe(*args, expected_profile="Profile 1"), (500, "10"))

    @unittest.skipUnless((SOURCES / "shto-4x.webp").is_file(), "Stage 1 public fixture not present")
    def test_adaptive_color_uses_verified_profile_or_keeps_the_baseline(self):
        from converter import _vp9

        source = SOURCES / "shto-4x.webp"
        baseline = convert(source, self.output, Options(max_attempts=1))
        encoder = _vp9.encode

        def fail_profile(*args, **kwargs):
            if kwargs["sampling"] == "444":
                raise ConversionError(failure, "fixture")
            return encoder(*args, **kwargs)

        published = [baseline.path]
        for failure, reason in (("encode_failed", "refinement_invalid"), ("timeout", "refinement_timeout")):
            with self.subTest(failure=failure), patch.object(_vp9, "encode", side_effect=fail_profile):
                fallback = convert(source, self.output, Options(color_sampling="adaptive"))
            self.assertEqual((fallback.profile, fallback.stop_reason), ("Profile 0", reason))
            self.assertEqual(fallback.path.read_bytes(), baseline.path.read_bytes())
            published.append(fallback.path)

        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-h", "encoder=libvpx-vp9"], timeout=10)
        if b"yuva444p " in encoders:
            promoted = convert(source, self.output, Options(color_sampling="adaptive"))
            self.assertEqual(promoted.profile, "Profile 1")
            self.assertTrue(promoted.has_alpha)
            self.assertLessEqual(promoted.bytes, VIDEO_BUDGET)
            self.assertLessEqual(len(promoted.attempts), Options().max_attempts)
            published.append(promoted.path)
        self.assert_clean(*published)

    @unittest.skipUnless((SOURCES / "dance-4x.webp").is_file(), "Stage 1 public fixtures not present")
    def test_real_stress_sample_uses_bounded_adaptive_selection(self):
        result = convert(SOURCES / "dance-4x.webp", self.output)
        self.assertEqual((result.format, result.window_ms), ("webm", (0, 3000)))
        self.assertTrue(result.truncated and result.has_alpha)
        self.assertLessEqual(result.bytes, VIDEO_BUDGET)
        self.assertTrue(2 <= len(result.attempts) <= Options().max_attempts)
        self.assertIn(result.crf, {attempt.crf for attempt in result.attempts if attempt.quality is not None})
        self.assert_clean(result.path)

    @unittest.skipUnless((SOURCES / "shto-4x.avif").is_file(), "Stage 1 public fixtures not present")
    def test_real_avif_and_webp_have_same_cadence(self):
        result = convert(SOURCES / "shto-4x.avif", self.output)
        self.assertEqual((result.source.format, result.source.frames, result.duration_ms), ("AVIF", 55, 2750))
        self.assertEqual(Fraction(result.fps), 20)
        self.assertTrue(result.has_alpha)
