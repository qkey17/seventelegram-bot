"""Bounded planning and writing of independent ZIP_STORED parts."""

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
from threading import Event
from zipfile import ZIP_STORED, ZipFile, ZipInfo

MANIFEST = "manifest.txt"
PART_ITEMS = 200
MAX_ARCHIVE_BYTES = 49_000_000
NAME = re.compile(r"[A-Za-z0-9_-]{1,60}\.(?:webp|png|webm)")


class DeliveryLimit(Exception):
    pass


@dataclass(frozen=True)
class DeliveryFile:
    path: Path
    name: str
    size: int


def entry_size(name: str, size: int) -> int:
    return size + 76 + 2 * len(name.encode("ascii"))


@dataclass
class Batch:
    set_id: str
    index: int
    maximum: int
    files: list[DeliveryFile] = field(default_factory=list, init=False)
    lines: list[bytes] = field(default_factory=list, init=False)
    skipped: int = 0
    _entries_bytes: int = field(default=0, init=False)

    def _header(self) -> bytes:
        # The count has fixed width so failures after the last success
        # do not invalidate the computed archive size.
        return (f"7TG | Набор 7TV {self.set_id} | Часть {self.index}\n"
                f"Пропущено при подготовке части: {self.skipped:10}\n"
                "Этот ZIP открывается отдельно. Номера файлов — позиции в наборе.\n\n").encode()

    @property
    def info(self) -> bytes:
        return self._header() + b"".join(self.lines)

    def full(self) -> bool:
        return (len(self.files) == PART_ITEMS or
                22 + entry_size(MANIFEST, len(self._header())) + self._entries_bytes == self.maximum)

    def add(self, file: DeliveryFile, truncated: bool) -> bool:
        if not NAME.fullmatch(file.name) or any(old.name.casefold() == file.name.casefold() for old in self.files):
            raise ValueError("Invalid or duplicate result filename")
        line = (file.name + (" — первые 3 секунды" if truncated else "") + "\n").encode()
        added = entry_size(file.name, file.size) + len(line)
        if (self.full() or
                22 + entry_size(MANIFEST, len(self._header())) + self._entries_bytes + added > self.maximum):
            return False
        self.files.append(file)
        self.lines.append(line)
        self._entries_bytes += added
        return True

    def take(self):
        part = Batch(self.set_id, self.index, self.maximum, skipped=self.skipped)
        part.files, part.lines = self.files, self.lines
        self.files, self.lines = [], []
        self.index += 1
        self.skipped = self._entries_bytes = 0
        return part

    def write(self, directory: Path, cancelled: Event) -> DeliveryFile:
        path = directory / "delivery.zip"
        info = self.info
        expected = 22 + entry_size(MANIFEST, len(info)) + sum(entry_size(f.name, f.size) for f in self.files)
        if not self.files or expected > self.maximum:
            raise DeliveryLimit
        stream = path.open("xb")
        try:
            with stream, ZipFile(stream, "w", compression=ZIP_STORED, allowZip64=False) as archive:
                archive.writestr(ZipInfo(MANIFEST), info)
                for file in self.files:
                    if cancelled.is_set():
                        raise InterruptedError
                    if file.path.is_symlink():
                        raise ValueError("Invalid result path")
                    member = ZipInfo(file.name)
                    member.file_size = file.size
                    with file.path.open("rb") as source, archive.open(member, "w") as target:
                        shutil.copyfileobj(source, target, 65536)
            if path.stat().st_size != expected:
                raise DeliveryLimit
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return DeliveryFile(path, f"{self.set_id}-part-{self.index:03}.zip", expected)
