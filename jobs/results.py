"""Deterministic ZIP_STORED planning, one temporary archive per delivery."""

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
from threading import Event
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from jobs.scheduler import JobResult, blocking

MANIFEST = "manifest.txt"
ITEM_ERRORS = {
    "not_found": "исходник отсутствует", "no_source": "нет подходящего исходника",
    "invalid_metadata": "ошибка данных 7TV", "invalid_media": "исходник не читается",
    "network_error": "сетевая ошибка", "network_deadline": "истекло время загрузки",
    "input_limit": "исходник превышает лимиты", "response_limit": "исходник слишком велик",
    "budget_exhausted": "результат превышает лимит размера",
}


class DeliveryLimit(Exception):
    pass


@dataclass(frozen=True)
class DeliveryFile:
    path: Path
    name: str
    size: int


def manifest(result: JobResult) -> bytes:
    counts = result.counts
    lines = [f"7TG | Набор 7TV {result.target.id}",
             f"Готово {counts['success']}, ошибок {counts['failed']}, "
             f"отменено {counts['cancelled']}, не обработано {counts['unprocessed']}.",
             "Список относится ко всему набору. Каждый ZIP открывается отдельно.", ""]
    for index, item in enumerate(result.items, 1):
        label = item.name if re.fullmatch(r"[A-Za-z0-9_-]{1,48}", item.name) else "эмоут"
        if item.state == "success":
            text = item.filename
            if item.truncated:
                text += " — первые 3 секунды"
        else:
            reason = (ITEM_ERRORS.get(item.code, "ошибка обработки") if item.state == "failed"
                      else "отменено" if item.state == "cancelled" else "не обработано")
            text = f"{label} — {reason}"
        lines.append(f"{index:04}  {text}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def entry_size(name: str, size: int) -> int:
    return size + 76 + 2 * len(name.encode("ascii"))


def plan(result: JobResult, directory: Path, maximum: int) -> tuple[list[list[DeliveryFile]], bytes]:
    files = []
    names = set()
    for item in result.items:
        if item.state != "success":
            continue
        name = item.filename
        if (name is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}\.(?:webp|png|webm)", name)
                or name.casefold() in names):
            raise ValueError("Invalid or duplicate result filename")
        names.add(name.casefold())
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Invalid result path")
        files.append(DeliveryFile(path, name, path.stat().st_size))
    if not files or result.target.kind == "emote":
        return ([files] if files else []), b""
    info = manifest(result)
    base = 22 + entry_size(MANIFEST, len(info))
    parts = []
    for file in files:
        size = entry_size(file.name, file.size)
        if base + size > maximum:
            raise DeliveryLimit
        if not parts or used + size > maximum:
            parts.append([])
            used = base
        parts[-1].append(file)
        used += size
    return parts, info


def _write(path, files, info, maximum, cancelled):
    stream = path.open("xb")
    try:
        with stream, ZipFile(stream, "w", compression=ZIP_STORED, allowZip64=False) as archive:
            archive.writestr(ZipInfo(MANIFEST), info)
            for file in files:
                if cancelled.is_set():
                    raise InterruptedError
                member = ZipInfo(file.name)
                member.file_size = file.size
                with file.path.open("rb") as source, archive.open(member, "w") as target:
                    shutil.copyfileobj(source, target, 65536)
        expected = 22 + entry_size(MANIFEST, len(info)) + sum(entry_size(f.name, f.size) for f in files)
        if path.stat().st_size != expected or expected > maximum:
            raise DeliveryLimit
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def archive_part(result, directory, files, info, index, total, maximum) -> DeliveryFile:
    path = directory / "delivery.zip"
    cancelled = Event()
    await blocking(_write, path, files, info, maximum, cancelled, stop=cancelled)
    suffix = f"-{index:03}-of-{total:03}" if total > 1 else ""
    return DeliveryFile(path, f"{result.target.id}{suffix}.zip", path.stat().st_size)
