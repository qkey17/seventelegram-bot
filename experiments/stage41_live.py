"""Owner-confirmed, private Telegram acceptance without changing webhook or commands."""

import argparse
import asyncio
import hashlib
import json
import logging
import re
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from traceback import extract_tb
from zipfile import ZipFile

from telegram import InputFile
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, MessageHandler, filters

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.handlers import CANCEL_PATTERN, SCHEDULER_KEY, about_command, handle_cancel, handle_message
from jobs.scheduler import Limits, Scheduler
from converter.core import Options
from seven_tv.api import Page, SevenTV
from verify_telegram_receipts import send_fixture


def read_token(root):
    names = (".seventelegram_bot_token", "seventelegram_bot_token")
    files = [p for name in names if (root / name).is_dir()
             for p in (root / name).iterdir() if p.is_file() and p.name in names]
    if len(files) != 1:
        raise RuntimeError("Credential path ambiguous")
    value = files[0].read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid credential format")
    return value


def digest(content):
    return hashlib.sha256(content).hexdigest()


async def documents(bot, owner, token, root, receipts):
    fixtures = Path(__file__).with_name("stage4-acceptance")
    for name in ("paidchatter.webp", "maelle.png", "shto.webm"):
        path = fixtures / name
        try:
            payload = path.read_bytes()
            with path.open("rb") as stream:
                reply = await bot.send_document(owner, InputFile(stream, filename=path.name, read_file_handle=False),
                                                disable_content_type_detection=True)
            if reply.document is None:
                print("FAIL expected document field", path.suffix, flush=True)
                continue
            back = await (await bot.get_file(reply.document.file_id)).download_as_bytearray()
            print(f"{'PASS' if digest(back) == digest(payload) else 'FAIL'} bytes {path.suffix}", flush=True)
        except Exception as exc:
            print("FAIL document", path.suffix, type(exc).__name__,
                  [(p.name, p.lineno) for p in extract_tb(exc.__traceback__)][-4:], flush=True)
    try:
        sent = await send_fixture(receipts, token, owner)
        print(f"{'PASS' if sent else 'FAIL'} multipart send", flush=True)
        archive_rows = [json.loads(line) for line in receipts.read_text(encoding="utf-8").splitlines()]
        names = []
        for row in archive_rows:
            path = root / "readback.zip"
            await (await bot.get_file(row["file_id"])).download_to_drive(path)
            if digest(path.read_bytes()) != row["sha256"]:
                raise ValueError("ZIP hash mismatch")
            with ZipFile(path) as z:
                if z.testzip() is not None or "manifest.txt" not in z.namelist():
                    raise ValueError("ZIP integrity")
                names.extend(name for name in z.namelist() if name != "manifest.txt")
            path.unlink()
        if (len(archive_rows) != 2 or len(names) != 3 or len(set(names)) != 3
                or [row["name"].split("-")[-3:] for row in archive_rows] !=
                [["001", "of", "002.zip"], ["002", "of", "002.zip"]]):
            raise ValueError("ZIP membership or order")
        print("PASS two ZIPs byte-for-byte, manifest, order and unique membership", flush=True)
    except Exception as exc:
        print("FAIL multipart", type(exc).__name__, flush=True)
    try:
        big = root / "acceptance-large.zip"
        with ZipFile(big, "w") as archive, archive.open("test-data.bin", "w") as data:
            block = bytes(1024 * 1024)
            for _ in range(21):
                data.write(block)
        with big.open("rb") as stream:
            reply = await bot.send_document(owner, InputFile(stream, filename=big.name, read_file_handle=False),
                                            write_timeout=90, disable_content_type_detection=True)
        size = big.stat().st_size
        print(f"{'PASS' if reply.document.file_size == size else 'FAIL'} large document {size} bytes", flush=True)
        big.unlink()
    except Exception as exc:
        print("FAIL large document", type(exc).__name__,
              [(p.name, p.lineno) for p in extract_tb(exc.__traceback__)][-4:], flush=True)


class AcceptanceScheduler(Scheduler):
    def submit(self, *args, **kwargs):
        job = super().submit(*args, **kwargs)

        def done(future):
            result = future.result()
            formats = sorted({item.format for item in result.items if item.format})
            print("Job completed:", result.target.kind, result.status, dict(result.counts),
                  formats, "truncated", sum(item.truncated for item in result.items), result.delivery,
                  "directory cleaned", not job.directory.exists(), flush=True)

        job.result.add_done_callback(done)
        return job


class SampleClient(SevenTV):
    async def pages(self, target):
        from contextlib import aclosing

        async with aclosing(super().pages(target)) as pages:
            page = await anext(pages)
            # Bound the test even if the owner does not press Cancel.
            items = page.items[:8]
            yield Page(len(items), items)


async def run(args):
    token = read_token(args.secrets)
    with TemporaryDirectory(prefix="7tg-stage41-") as temp:
        root = Path(temp)
        receipts = root / "receipts.jsonl"
        app = ApplicationBuilder().token(token).build()
        app.add_handler(CommandHandler(["start", "about"], about_command))
        app.add_handler(CallbackQueryHandler(handle_cancel, pattern=CANCEL_PATTERN))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
        scheduler = AcceptanceScheduler(SampleClient(), root / "spool",
                                        Limits(max_archive_bytes=19_000_000), options=Options())
        app.bot_data[SCHEDULER_KEY] = scheduler
        app.bot_data["settings"] = SimpleNamespace(receipts=root / "owner-receipts.jsonl")
        auto = None
        try:
            async with app:
                if not app.bot.username or app.bot.username.lower() != "seventelegram_bot":
                    raise RuntimeError("Wrong bot")
                if (await app.bot.get_webhook_info()).url:
                    raise RuntimeError("Active webhook")
                scheduler.start()
                nonce = "7tg-" + secrets.token_hex(5)
                owner = None
                offset = None
                async with asyncio.timeout(args.seconds):
                    print("PAIR", nonce, flush=True)
                    while not args.stop.exists():
                        updates = await app.bot.get_updates(offset=offset, timeout=3, limit=20,
                                                            allowed_updates=["message", "callback_query"])
                        for update in updates:
                            offset = update.update_id + 1
                            user, chat, message = update.effective_user, update.effective_chat, update.message
                            if user is None or chat is None or chat.type != "private" or chat.id != user.id:
                                continue
                            if owner is None:
                                if message is not None and message.text == nonce:
                                    owner = user.id
                                    print("PASS owner paired by private nonce", flush=True)
                                    auto = asyncio.create_task(documents(app.bot, owner, token, root, receipts))
                                continue
                            if user.id != owner:
                                continue
                            if message is not None and message.text == "/done" and auto is not None:
                                await asyncio.shield(auto)
                                return
                            if message is not None and message.text in ("/start", "/about"):
                                print("PASS received owner", message.text, flush=True)
                            if update.callback_query:
                                print("PASS received owner callback", flush=True)
                            await app.process_update(update)
        except TimeoutError:
            print("Acceptance time limit reached", flush=True)
        finally:
            if auto is not None and not auto.done():
                auto.cancel()
                await asyncio.gather(auto, return_exceptions=True)
            await scheduler.close()
            print("PASS scheduler stopped", flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--secrets", type=Path, required=True)
    parser.add_argument("--stop", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=420, choices=range(30, 901))
    try:
        asyncio.run(run(parser.parse_args()))
    except BaseException as error:
        print("STOP", type(error).__name__, flush=True)
        sys.exit(1)
