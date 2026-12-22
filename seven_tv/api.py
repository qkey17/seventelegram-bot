"""The read-only 7TV REST v3 and CDN adapter."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic
from typing import Literal

import httpx

API = "https://api.7tv.app/v3"
GRAPHQL = "https://api.7tv.app/v4/gql"
CDN = "https://cdn.7tv.app"
MAX_INPUT_BYTES = 12 * 1024 * 1024
PAGE_SIZE = 64
MAX_PAGE_BYTES = 512 * 1024
# GraphQL Int is signed 32-bit. This is a protocol bound, not a set limit.
GRAPHQL_INT_MAX = 2**31 - 1
SET_QUERY = """
query SetPage($id: Id!, $page: Int!, $size: Int!) {
  emoteSets { emoteSet(id: $id) {
    id updatedAt name
    emotes(page: $page, perPage: $size) {
      totalCount items { alias emote {
        id flags { animated private } deleted images { url mime width height frameCount size }
      } }
    }
  } }
}
"""
ID = re.compile(r"(?:[a-fA-F0-9]{24}|[0-7][0-9A-HJKMNP-TV-Z]{25})")
LINK = re.compile(r"https://7tv\.app/(emotes|emote-sets)/([^/?#]+)/?")
FILE = re.compile(r"[1-4]x\.(webp|png|avif|gif)")
TRANSIENT = {408, 429, 500, 502, 503, 504}
CHUNK_SIZE = 65536


class SevenTVError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Target:
    kind: Literal["emote", "set"]
    id: str

    def __post_init__(self):
        if self.kind not in ("emote", "set") or not ID.fullmatch(self.id):
            raise SevenTVError("invalid_link")


def parse_link(text: str) -> Target | None:
    if len(text) > 256:
        return None
    match = LINK.fullmatch(text.strip())
    if match is None or not ID.fullmatch(match[2]):
        return None
    return Target("set" if match[1] == "emote-sets" else "emote", match[2])


@dataclass(frozen=True)
class Variant:
    name: str
    format: str
    width: int
    height: int
    frames: int
    size: int


@dataclass(frozen=True)
class Emote:
    id: str | None
    name: str
    animated: bool | None  # Local inputs may defer classification until conversion.
    variants: tuple[Variant, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class Page:
    total: int
    items: tuple[Emote, ...]
    name: str | None = None


@dataclass(frozen=True)
class NetworkLimits:
    max_metadata_bytes: int = 4 * 1024 * 1024
    max_download_bytes: int = MAX_INPUT_BYTES
    connections: int = 2
    request_seconds: float = 15
    io_seconds: float = 5
    retries: int = 1

    def __post_init__(self):
        bounds = (
            (self.max_metadata_bytes, 1, 4 * 1024 * 1024),
            (self.max_download_bytes, 1, MAX_INPUT_BYTES), (self.connections, 1, 4), (self.retries, 0, 2),
        )
        if any(type(value) is not int or not minimum <= value <= maximum for value, minimum, maximum in bounds):
            raise ValueError("Invalid 7TV network limits")
        if not 0 < self.io_seconds <= self.request_seconds <= 60:
            raise ValueError("Invalid 7TV deadline")


def _variant(value, byte_limit: int) -> Variant | None:
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    match = FILE.fullmatch(name) if isinstance(name, str) and len(name) <= 12 else None
    if match is None or match[1].upper() != value.get("format"):
        return None
    width, height, frames, size = (value.get(field) for field in ("width", "height", "frame_count", "size"))
    if any(type(number) is not int for number in (width, height, frames, size)):
        return None
    pixels = width * height
    if (not 1 <= width <= 2048 or not 1 <= height <= 2048 or not 1 <= frames <= 1000
            or not 1 <= size <= byte_limit or pixels > 512 * 512 or pixels * frames > 32_000_000):
        return None
    return Variant(name, match[1], width, height, frames, size)


def _rank(variants: list[Variant], animated: bool) -> tuple[Variant, ...]:
    def geometry(file: Variant):
        return file.width * file.height, max(file.width, file.height)

    def by_quality(file: Variant):
        return *geometry(file), file.format == "png", -file.size

    if not animated:
        primary = sorted((f for f in variants if f.frames == 1 and f.format in ("png", "webp")),
                         key=by_quality, reverse=True)
        if len(primary) >= 2 and primary[0].format == "png":
            best_webp = next((f for f in primary if f.format == "webp" and geometry(f) == geometry(primary[0])
                              and f.size * 1.25 < primary[0].size), None)
            if best_webp is not None:
                primary.remove(best_webp)
                primary.insert(0, best_webp)
        return tuple(primary[:2])
    primary = sorted((f for f in variants if f.frames > 1 and f.format == "webp"), key=by_quality, reverse=True)
    if not primary:
        return tuple(sorted((f for f in variants if f.frames > 1 and f.format == "gif"),
                            key=by_quality, reverse=True)[:1])
    best = primary[0]
    avif = min((f for f in variants if f.format == "avif" and (f.width, f.height, f.frames) ==
                (best.width, best.height, best.frames) and f.size <= best.size * 0.65),
               key=lambda f: f.size, default=None)
    return (best, avif) if avif is not None else tuple(primary[:2])


def _safe_label(name) -> str:
    return name.strip()[:80] if isinstance(name, str) and name.strip() else "emote"


def _parse_emote(raw, byte_limit, expected=None, alias=None) -> Emote:
    if not isinstance(raw, dict):
        return Emote(None, "emote", False, error="invalid_metadata")
    data = raw.get("data", raw.get("emote", raw))
    if not isinstance(data, dict):
        return Emote(None, "emote", False, error="invalid_metadata")
    name = _safe_label(alias if isinstance(alias, str) else data.get("name"))
    emote_id, animated = data.get("id"), data.get("animated")
    if (not isinstance(emote_id, str) or not ID.fullmatch(emote_id) or type(animated) is not bool
            or (expected is not None and emote_id.lower() != expected.lower())):
        return Emote(None, name, False, error="invalid_metadata")
    host = data.get("host")
    valid_hosts = {f"{CDN}/emote/{emote_id}", f"//cdn.7tv.app/emote/{emote_id}"}
    if not isinstance(host, dict) or not isinstance(host.get("url"), str) or host["url"] not in valid_hosts:
        return Emote(emote_id, name, animated, error="invalid_metadata")
    files = host.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 32:
        return Emote(emote_id, name, animated, error="invalid_metadata")
    variants = {item.name: item for file in files if (item := _variant(file, byte_limit)) is not None}
    ranked = _rank(list(variants.values()), animated)
    return Emote(emote_id, name, animated, ranked, None if ranked else "no_source")


def _parse_set_item(raw, byte_limit: int) -> Emote:
    if not isinstance(raw, dict) or not isinstance(raw.get("emote"), dict):
        return Emote(None, "emote", False, error="invalid_metadata")
    data = raw["emote"]
    name = _safe_label(raw.get("alias"))
    emote_id, flags, images = data.get("id"), data.get("flags"), data.get("images")
    if (not isinstance(emote_id, str) or not ID.fullmatch(emote_id) or not isinstance(flags, dict)
            or type(flags.get("animated")) is not bool or type(flags.get("private")) is not bool
            or type(data.get("deleted")) is not bool or not isinstance(images, list) or len(images) > 32):
        return Emote(None, name, False, error="invalid_metadata")
    animated = flags["animated"]
    if flags["private"] or data["deleted"]:
        return Emote(emote_id, name, animated, error="not_found")
    prefix = f"{CDN}/emote/{emote_id}/"
    variants = {}
    for image in images:
        if not isinstance(image, dict):
            continue
        url, mime = image.get("url"), image.get("mime")
        if not isinstance(url, str) or not url.startswith(prefix) or not isinstance(mime, str):
            continue
        variant = _variant({"name": url[len(prefix):], "format": mime.removeprefix("image/").upper()
                            if mime.startswith("image/") else "", "width": image.get("width"),
                            "height": image.get("height"), "size": image.get("size"),
                            "frame_count": image.get("frameCount")}, byte_limit)
        if variant is not None:
            variants[variant.name] = variant
    ranked = _rank(list(variants.values()), animated)
    return Emote(emote_id, name, animated, ranked, None if ranked else "no_source")


def _retry_delay(value: str | None, fallback: float) -> float:
    if value:
        if len(value) <= 10 and value.isascii() and value.isdecimal():
            return float(value)
        try:
            timestamp = parsedate_to_datetime(value)
            if timestamp.tzinfo is not None:
                return max(0, (timestamp - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return fallback


def _matches_magic(header: bytes, format_: str) -> bool:
    if format_ == "webp":
        return header.startswith(b"RIFF") and header[8:12] == b"WEBP"
    if format_ == "png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if format_ == "gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    return format_ == "avif" and header[4:8] == b"ftyp" and header[8:12] in (b"avif", b"avis")


class SevenTV:
    def __init__(self, limits: NetworkLimits | None = None, *, transport: httpx.AsyncBaseTransport | None = None):
        self.limits = limits or NetworkLimits()
        self._http = httpx.AsyncClient(
            timeout=self.limits.io_seconds, limits=httpx.Limits(max_connections=self.limits.connections,
                                                               max_keepalive_connections=self.limits.connections),
            follow_redirects=False, trust_env=False, transport=transport,
            headers={"Accept-Encoding": "identity", "User-Agent": "7TG-Converter"},
        )
        self._network_slots = asyncio.Semaphore(self.limits.connections)
        self._cooldown: dict[str, float] = {}

    async def close(self) -> None:
        await self._http.aclose()

    @staticmethod
    def _json(raw):
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise SevenTVError("invalid_metadata") from exc

    async def fetch(self, target: Target) -> tuple[Emote, ...]:
        if target.kind != "emote":
            raise ValueError("Use pages() for a set")
        raw = await self._read(f"{API}/emotes/{target.id}", self.limits.max_metadata_bytes)
        return (_parse_emote(self._json(raw), self.limits.max_download_bytes, expected=target.id),)

    async def pages(self, target: Target) -> AsyncIterator[Page]:
        if target.kind == "emote":
            items = await self.fetch(target)
            yield Page(1, items, items[0].name if items[0].id is not None else None)
            return
        seen = empty = 0
        snapshot = previous = None
        for page in range(1, GRAPHQL_INT_MAX + 1):
            total, version, rows, name = await self._set_page(target, page)
            if snapshot is not None and snapshot != (total, version):
                raise SevenTVError("set_changed")
            snapshot = total, version
            if seen + len(rows) > total:
                raise SevenTVError("invalid_metadata")
            if rows:
                # Guard a server that ignores the page argument. Store only the previous page fingerprint.
                fingerprint = sha256(json.dumps(rows, sort_keys=True).encode()).digest()
                if fingerprint == previous:
                    raise SevenTVError("invalid_pagination")
                previous = fingerprint
                empty = 0
            elif seen < total:
                empty += 1
                if empty == 3:
                    raise SevenTVError("invalid_pagination")
            seen += len(rows)
            items = tuple(_parse_set_item(row, self.limits.max_download_bytes) for row in rows)
            del rows
            yield Page(total, items, name)
            if seen == total:
                return
        raise SevenTVError("invalid_pagination")

    async def _set_page(self, target: Target, page: int):
        payload = {"query": SET_QUERY, "variables": {"id": target.id, "page": page, "size": PAGE_SIZE}}
        body = self._json(await self._read(GRAPHQL, min(MAX_PAGE_BYTES, self.limits.max_metadata_bytes),
                                           query=payload))
        try:
            if body.get("errors"):
                raise SevenTVError("invalid_metadata")
            data = body["data"]["emoteSets"]["emoteSet"]
            if data is None:
                raise SevenTVError("not_found")
            if data["id"].lower() != target.id.lower():
                raise SevenTVError("invalid_metadata")
            version = data["updatedAt"]
            name = data.get("name")
            total, rows = data["emotes"]["totalCount"], data["emotes"]["items"]
        except (AttributeError, KeyError, TypeError) as exc:
            raise SevenTVError("invalid_metadata") from exc
        if (not isinstance(version, str) or not 1 <= len(version) <= 64
                or type(total) is not int or not 0 <= total <= GRAPHQL_INT_MAX
                or not isinstance(rows, list) or len(rows) > PAGE_SIZE):
            raise SevenTVError("invalid_metadata")
        return total, version, rows, _safe_label(name) if isinstance(name, str) and name.strip() else None

    async def download(self, emote: Emote, variant: Variant, destination: Path) -> int:
        if (emote.id is None or not ID.fullmatch(emote.id) or variant not in emote.variants
                or not FILE.fullmatch(variant.name) or variant.name.rsplit(".", 1)[1] != variant.format):
            raise SevenTVError("invalid_metadata")
        staging = destination.with_suffix(".part")
        try:
            await self._read(f"{CDN}/emote/{emote.id}/{variant.name}", self.limits.max_download_bytes, staging)
            with staging.open("rb") as stream:
                if not _matches_magic(stream.read(12), variant.format):
                    raise SevenTVError("invalid_media")
            size = staging.stat().st_size
            staging.replace(destination)
            return size
        finally:
            staging.unlink(missing_ok=True)

    async def _read(self, url: str, limit: int, output: Path | None = None, *, query=None) -> bytes:
        parsed = httpx.URL(url)
        origin = parsed.host
        if (parsed.scheme != "https" or origin not in {"api.7tv.app", "cdn.7tv.app"}
                or parsed.port is not None or parsed.userinfo):
            raise SevenTVError("invalid_origin")
        try:
            async with asyncio.timeout(self.limits.request_seconds):
                for attempt in range(self.limits.retries + 1):
                    delay = 0.25 * (2 ** attempt)
                    try:
                        async with self._stream(url, origin, query) as response:
                            status = response.status_code
                            if status == 200:
                                return await self._body(response, limit, output)
                            if 300 <= status < 400:
                                raise SevenTVError("redirect")
                            if status not in TRANSIENT:
                                raise SevenTVError("not_found" if status == 404 else "http_error")
                            delay = _retry_delay(response.headers.get("Retry-After"), delay)
                            if status == 429 or "Retry-After" in response.headers:
                                self._cooldown[origin] = max(self._cooldown.get(origin, 0), monotonic() + delay)
                            last_error = "rate_limited" if status == 429 else "http_error"
                    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                        last_error = "network_error"
                    if attempt == self.limits.retries:
                        raise SevenTVError(last_error)
                    if delay >= self.limits.request_seconds:
                        raise SevenTVError(last_error)
                    await asyncio.sleep(delay)
        except TimeoutError as exc:
            raise SevenTVError("network_deadline") from exc
        raise AssertionError("Retry loop exhausted")

    @asynccontextmanager
    async def _stream(self, url: str, origin: str, query):
        while True:
            wait = self._cooldown.get(origin, 0) - monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            await self._network_slots.acquire()
            if self._cooldown.get(origin, 0) <= monotonic():
                break
            self._network_slots.release()
        try:
            method = "GET" if query is None else "POST"
            async with self._http.stream(method, url, json=query) as response:
                yield response
        finally:
            self._network_slots.release()

    @staticmethod
    async def _body(response: httpx.Response, limit: int, output: Path | None) -> bytes:
        length = response.headers.get("Content-Length")
        if length is not None and (len(length) > 12 or not length.isascii() or not length.isdecimal()
                                   or int(length) > limit):
            raise SevenTVError("response_limit")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise SevenTVError("content_encoding")
        payload = bytearray()
        count = 0
        stream = output.open("wb") if output is not None else None
        try:
            async for chunk in response.aiter_raw(CHUNK_SIZE):
                count += len(chunk)
                if count > limit:
                    raise SevenTVError("response_limit")
                if stream is None:
                    payload.extend(chunk)
                else:
                    stream.write(chunk)
        finally:
            if stream is not None:
                stream.close()
        if not count or (length is not None and count != int(length)):
            raise SevenTVError("incomplete_body")
        return bytes(payload)
