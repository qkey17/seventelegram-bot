"""Allowlist, metadata and bounded HTTP behavior against an in-memory transport."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx

from seven_tv.api import (MAX_PAGE_BYTES, PAGE_SIZE, Emote, NetworkLimits, SevenTV, SevenTVError,
                           Target, Variant, parse_link)

EMOTE = "01G6REDHHR00068806HB3KD81P"
SET = "01M5SXSSG9QE3YT2P21T4HVJGH"


class Body(httpx.AsyncByteStream):
    def __init__(self, *chunks, pause=None):
        self.chunks = chunks
        self.pause = pause
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.pause is not None:
            await self.pause.wait()

    async def aclose(self):
        self.closed = True


def response(data, **kwargs):
    return httpx.Response(200, stream=Body(json.dumps(data).encode()), **kwargs)


def variant(name="4x.webp", width=128, frames=2, size=5000):
    return {"name": name, "format": name.split(".")[-1].upper(),
            "width": width, "height": 128, "frame_count": frames, "size": size}


def emote(files, *, animated=True, id_=EMOTE, name="sample"):
    return {"id": id_, "name": name, "animated": animated,
            "host": {"url": f"//cdn.7tv.app/emote/{id_}", "files": files}}


def gql_item(alias, *, private=False, host="cdn.7tv.app"):
    return {"alias": alias, "emote": {"id": EMOTE, "deleted": False,
            "flags": {"animated": True, "private": private},
            "images": [{"url": f"https://{host}/emote/{EMOTE}/4x.webp", "mime": "image/webp",
                        "width": 128, "height": 128, "size": 5000, "frameCount": 2}]}}


def gql_response(rows, total, version="set-version"):
    return response({"data": {"emoteSets": {"emoteSet": {
        "id": SET, "updatedAt": version, "name": "Sample Set",
        "emotes": {"items": rows, "totalCount": total}}}}})


class LinkTests(unittest.TestCase):
    def test_exact_urls_and_legacy_id(self):
        self.assertEqual(parse_link(f" https://7tv.app/emotes/{EMOTE}/ "), Target("emote", EMOTE))
        self.assertEqual(parse_link(f"https://7tv.app/emote-sets/{SET}"), Target("set", SET))
        self.assertIsNotNone(parse_link("https://7tv.app/emotes/60ae8d9ff39a7552b658b60d"))

    def test_rejects_other_origins_and_noncanonical_paths(self):
        cases = [
            f"https://example.invalid/emotes/{EMOTE}", f"http://7tv.app/emotes/{EMOTE}",
            f"https://7tv.app.example.invalid/emotes/{EMOTE}", f"https://7tv.app:443/emotes/{EMOTE}",
            f"https://user@7tv.app/emotes/{EMOTE}", f"https://7tv.app/emotes/{EMOTE}?redirect=other",
            f"https://7tv.app/emotes/{EMOTE}/extra", f"https://7tv.app/emotes/{EMOTE}#extra",
            "https://7tv.app/emotes/%2f", "https://7tv.app/emotes/xyz", "https://7tv.app/emotes/../set",
        ]
        for link in cases:
            with self.subTest(link=link):
                self.assertIsNone(parse_link(link))


class SevenTVTests(unittest.IsolatedAsyncioTestCase):
    def client(self, handler, **limits):
        client = SevenTV(NetworkLimits(**limits), transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_animated_source_prefers_resolution_and_beneficial_avif(self):
        raw = emote([variant("3x.webp", 96, size=9000), variant("4x.webp"),
                     variant("4x.avif", size=2000), variant("4x.gif", size=1500)])
        client = self.client(lambda req: response(raw))
        (item,) = await client.fetch(Target("emote", EMOTE))
        self.assertEqual([file.name for file in item.variants], ["4x.webp", "4x.avif"])

    async def test_static_rank_and_large_files_skip_before_download(self):
        raw = emote([variant("4x.png", frames=1, size=4001), variant("4x.webp", frames=1, size=800),
                     variant("3x.png", width=96, frames=1, size=900)], animated=False)
        client = self.client(lambda req: response(raw), max_download_bytes=1200)
        (item,) = await client.fetch(Target("emote", EMOTE))
        self.assertEqual([file.name for file in item.variants], ["4x.webp", "3x.png"])

    async def test_invalid_member_is_preserved_as_a_failure(self):
        valid = gql_item("alias")
        bad = gql_item("../path", host="example.invalid")
        client = self.client(lambda req: gql_response([valid, bad, "invalid entry", gql_item("private", private=True)],
                                                       4))
        pages = [page async for page in client.pages(Target("set", SET))]
        self.assertEqual(pages[0].name, "Sample Set")
        good, unknown, malformed, private = pages[0].items
        self.assertEqual(good.name, "alias")
        self.assertEqual([item.name for item in good.variants], ["4x.webp"])
        self.assertEqual(unknown.error, "no_source")
        self.assertEqual(malformed.error, "invalid_metadata")
        self.assertEqual(private.error, "not_found")

    async def test_page_shape_is_bounded(self):
        for items, total in (([None] * (PAGE_SIZE + 1), 100000),
                             ({}, 0), ([], True), ([None], 0)):
            client = self.client(lambda req: gql_response(items, total))
            with self.assertRaises(SevenTVError) as exc:
                await anext(client.pages(Target("set", SET)))
            self.assertEqual(exc.exception.code, "invalid_metadata")

    async def test_set_page_enforces_its_own_byte_limit_and_closes_stream(self):
        body = Body(b"x" * (MAX_PAGE_BYTES + 1))
        client = self.client(lambda req: httpx.Response(200, stream=body))
        with self.assertRaises(SevenTVError) as error:
            await anext(client.pages(Target("set", SET)))
        self.assertEqual(error.exception.code, "response_limit")
        self.assertTrue(body.closed)

    async def test_pages_are_lazy_and_count_available_entries(self):
        requests = []

        def handler(req):
            self.assertEqual((req.method, str(req.url)), ("POST", "https://api.7tv.app/v4/gql"))
            variables = json.loads(req.content)["variables"]
            requests.append(variables["page"])
            self.assertEqual((variables["id"], variables["size"]), (SET, PAGE_SIZE))
            return gql_response([gql_item("first")] if requests[-1] == 1 else
                                [] if requests[-1] == 2 else [gql_item("last")], 2)

        client = self.client(handler)
        pages = client.pages(Target("set", SET))
        self.assertEqual((await anext(pages)).items[0].name, "first")
        self.assertEqual(requests, [1])
        self.assertFalse((await anext(pages)).items)
        self.assertEqual((await anext(pages)).items[0].name, "last")
        self.assertIsNone(await anext(pages, None))
        self.assertEqual(requests, [1, 2, 3])

    async def test_aborts_empty_repeated_and_edited_pagination(self):
        for kind in ("empty", "same", "edited"):
            calls = []

            def handler(req):
                calls.append(req)
                return gql_response([] if kind == "empty" else [gql_item("same")], 100000,
                                    str(len(calls)) if kind == "edited" else "v1")

            client = self.client(handler)
            with self.assertRaises(SevenTVError) as error:
                async for _ in client.pages(Target("set", SET)):
                    pass
            self.assertEqual(error.exception.code, "set_changed" if kind == "edited" else "invalid_pagination")
            self.assertEqual(len(calls), 3 if kind == "empty" else 2)

    async def test_redirect_is_never_followed(self):
        paths = []

        def redirect(req):
            paths.append(str(req.url))
            return httpx.Response(302, headers={"Location": "https://example.invalid/media"})

        client = self.client(redirect)
        with self.assertRaises(SevenTVError) as exc:
            await client.fetch(Target("emote", EMOTE))
        self.assertEqual(exc.exception.code, "redirect")
        self.assertEqual(paths, [f"https://api.7tv.app/v3/emotes/{EMOTE}"])

    async def test_retry_after_zero_retries_and_long_delay_is_respected_across_calls(self):
        calls = []

        def rate_limit(req):
            calls.append(req.url)
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            if len(calls) == 2:
                return response(emote([variant()]))
            return httpx.Response(429, headers={"Retry-After": "45"})

        client = self.client(rate_limit, request_seconds=0.3, io_seconds=0.2)
        self.assertEqual((await client.fetch(Target("emote", EMOTE)))[0].id, EMOTE)
        for code, count in (("rate_limited", 3), ("network_deadline", 3)):
            with self.assertRaises(SevenTVError) as exc:
                await client.fetch(Target("emote", EMOTE))
            self.assertEqual(exc.exception.code, code)
            self.assertEqual(len(calls), count)

    async def test_connection_failure_retries_are_bounded(self):
        calls = []

        def broken(req):
            calls.append(req.url)
            raise httpx.ConnectError("fixture error")

        client = self.client(broken, retries=1)
        with self.assertRaises(SevenTVError) as exc:
            await client.fetch(Target("emote", EMOTE))
        self.assertEqual(exc.exception.code, "network_error")
        self.assertEqual(len(calls), 2)

    async def test_rejects_declared_and_actual_metadata_size_and_encoded_body(self):
        for headers, size, code in (
            ({"Content-Length": "50"}, 5, "response_limit"),
            ({}, 40, "response_limit"),
            ({"Content-Encoding": "gzip"}, 5, "content_encoding"),
        ):
            body = Body(b"x" * size)
            client = self.client(lambda req: httpx.Response(200, headers=headers, stream=body),
                                 max_metadata_bytes=20)
            with self.assertRaises(SevenTVError) as exc:
                await client.fetch(Target("emote", EMOTE))
            self.assertEqual(exc.exception.code, code)
            self.assertTrue(body.closed)

    async def test_media_download_magic_length_cap_and_clean_cancellation(self):
        valid = b"RIFF" + b"\x04\x00\x00\x00" + b"WEBP" + b"fixture"
        source = Variant("4x.webp", "webp", 100, 100, 2, len(valid))
        item = Emote(EMOTE, "../example", True, (source,))
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "source"
            for data, headers, code in ((b"\x00" * 12, {}, "invalid_media"),
                                        (valid * 3, {}, "response_limit"),
                                        (valid, {"Content-Length": "20"}, "incomplete_body")):
                client = self.client(lambda req: httpx.Response(200, headers=headers, stream=Body(data)),
                                     max_download_bytes=40)
                with self.assertRaises(SevenTVError) as exc:
                    await client.download(item, source, output)
                self.assertEqual(exc.exception.code, code)
                self.assertEqual(list(root.iterdir()), [])
            pause = asyncio.Event()
            body = Body(valid, pause=pause)
            client = self.client(lambda req: httpx.Response(200, stream=body))
            task = asyncio.create_task(client.download(item, source, output))
            async with asyncio.timeout(2):
                while not output.with_suffix(".part").exists():
                    await asyncio.sleep(0.001)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(body.closed)
            self.assertEqual(list(root.iterdir()), [])
            client = self.client(lambda req: httpx.Response(200, stream=Body(valid)))
            self.assertEqual(await client.download(item, source, output), len(valid))
            self.assertEqual(output.read_bytes(), valid)

    async def test_connection_slots_include_concurrent_metadata(self):
        entered, peak = 0, 0
        gated = asyncio.Event()

        async def limited(req):
            nonlocal entered, peak
            entered += 1
            peak = max(peak, entered)
            await gated.wait()
            entered -= 1
            return response(emote([variant()]))

        client = self.client(limited, connections=1)
        tasks = [asyncio.create_task(client.fetch(Target("emote", EMOTE))) for _ in range(4)]
        await asyncio.sleep(0.05)
        self.assertEqual(peak, 1)
        gated.set()
        await asyncio.gather(*tasks)
        self.assertEqual(peak, 1)

    async def test_waiting_connection_rechecks_retry_after(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def rate_limit(req):
            calls.append(req.url)
            entered.set()
            await release.wait()
            return httpx.Response(429, headers={"Retry-After": "45"})

        client = self.client(rate_limit, connections=1, retries=0, request_seconds=0.25, io_seconds=0.2)
        first = asyncio.create_task(client.fetch(Target("emote", EMOTE)))
        await entered.wait()
        second = asyncio.create_task(client.fetch(Target("emote", EMOTE)))
        await asyncio.sleep(0.01)
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertEqual([error.code for error in results], ["rate_limited", "network_deadline"])
        self.assertEqual(len(calls), 1)
