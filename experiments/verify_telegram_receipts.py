"""Owner-approved Bot API acceptance check. Run only with a separate test bot."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace

from telegram import Bot

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.handlers import TelegramJob
from jobs.results import Batch, DeliveryFile
from jobs.scheduler import blocking

DOWNLOAD_LIMIT = 20_000_000


async def verify(path: Path, token: str) -> bool:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        print("Нет записей подтверждённой отправки.")
        return False
    passed = True
    async with Bot(token) as bot:
        with TemporaryDirectory() as scratch:
            download = Path(scratch) / "document"
            for index, row in enumerate(rows, 1):
                if not 0 < row["size"] <= DOWNLOAD_LIMIT:
                    print(f"{index}. Пропущено: документ превышает предел облачного getFile.")
                    passed = False
                    continue
                try:
                    file = await bot.get_file(row["file_id"])
                    await file.download_to_drive(download)
                    with download.open("rb") as stream:
                        same = hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"]
                    same &= download.stat().st_size == row["size"]
                    print(f"{index}. {'Совпадает' if same else 'Байты отличаются'}")
                    passed &= same
                except Exception as exc:
                    print(f"{index}. Проверка не завершена ({type(exc).__name__})")
                    passed = False
                finally:
                    download.unlink(missing_ok=True)
    return passed


async def send_fixture(path: Path, token: str, chat_id: int) -> bool:
    fixtures = Path(__file__).with_name("stage4-acceptance")
    with TemporaryDirectory() as scratch:
        directory = Path(scratch)
        rows = []
        media = sorted(file for file in fixtures.glob("*.*") if file.suffix in (".webp", ".png", ".webm"))
        for index, original in enumerate(media, 1):
            name = f"{index:04}-{original.name}"
            shutil.copyfile(original, directory / name)
            size = original.stat().st_size
            rows.append(DeliveryFile(directory / name, name, size))
        if len(rows) < 2:
            raise ValueError("Missing acceptance media")
        async with Bot(token) as bot:
            async def text(message, **kwargs):
                return await bot.send_message(chat_id, message, **kwargs)

            async def document(upload, **kwargs):
                return await bot.send_document(chat_id, upload, **kwargs)

            origin = SimpleNamespace(reply_text=text, reply_document=document)
            presenter = TelegramJob(origin, receipts=path)
            for part, file in enumerate(rows, 1):
                batch = Batch("000000000000000000000000", part, 19_000_000)
                if not batch.add(file, False):
                    raise ValueError("Acceptance fixture exceeds the readback limit")
                stop = Event()
                package = await blocking(batch.write, directory, stop, stop=stop)
                try:
                    await presenter.send(package, part, False)
                finally:
                    package.path.unlink()
            return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--send-fixture-to", type=int, metavar="TEST_CHAT_ID")
    args = parser.parse_args()
    if not args.confirm_live:
        parser.error("Use --confirm-live only after the owner approves the test.")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        parser.error("Set the separate test bot token in the local environment.")
    try:
        if args.send_fixture_to is not None:
            return 0 if asyncio.run(send_fixture(args.receipts, token, args.send_fixture_to)) else 1
        return 0 if asyncio.run(verify(args.receipts, token)) else 1
    except Exception as exc:
        print(f"Проверка не завершена ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
