"""Trusted service settings. Importing this module has no side effects."""

from dataclasses import dataclass, fields, replace
import os
from pathlib import Path

from converter.core import Options
from jobs.resource_slot import SlotSettings
from jobs.scheduler import Limits
from jobs.traffic import TrafficLimits
from seven_tv.api import NetworkLimits


def _getenv(name: str, default: str | None = None) -> str | None:
    # systemd requires variable names to start with a letter or underscore.
    return os.getenv(f"TG7_{name}", os.getenv(f"7TG_{name}", default))


def _from_env(model, prefix: str):
    defaults = model()
    overrides = {}
    for field in fields(model):
        name = prefix + field.name.upper()
        value = _getenv(name)
        if value is not None:
            try:
                parser = float if field.name.endswith("_seconds") else type(getattr(defaults, field.name))
                overrides[field.name] = parser(value)
            except ValueError as exc:
                raise ValueError(f"Invalid value for TG7_{name}") from exc
    return model(**overrides)


def conversion_settings(release: Path) -> Options:
    settings = _from_env(Options, "CONVERSION_")
    media = release / ".media"
    tools = media / "bin"
    ffmpeg, ffprobe = tools / "ffmpeg", tools / "ffprobe"
    if os.name == "posix" and settings.ffmpeg == "ffmpeg" and settings.ffprobe == "ffprobe":
        compact = (media / "manifest.json").is_file()
        if compact and not (ffmpeg.is_file() and ffprobe.is_file()):
            raise ValueError("Qualified compact media pair is incomplete")
        if not (ffmpeg.is_file() and ffprobe.is_file()):
            return settings
        profile = _getenv("CONVERSION_COLOR_SAMPLING", "420" if compact else "adaptive")
        if compact and profile != "420":
            raise ValueError("Qualified compact media pair requires Profile 0")
        return replace(settings, ffmpeg=str(ffmpeg), ffprobe=str(ffprobe),
                       color_sampling=profile)
    return settings


@dataclass(frozen=True)
class Settings:
    spool: Path
    jobs: Limits
    network: NetworkLimits
    conversion: Options
    update_buffer: int
    receipts: Path | None
    resource: SlotSettings
    traffic: TrafficLimits

    @classmethod
    def from_env(cls):
        update_buffer = int(_getenv("UPDATE_BUFFER", "64"))
        if not 1 <= update_buffer <= 256:
            raise ValueError("Invalid TG7_UPDATE_BUFFER")
        receipts = _getenv("ACCEPTANCE_RECEIPTS")
        return cls(Path(_getenv("SPOOL", "downloads/queue")),
                   _from_env(Limits, "JOBS_"), _from_env(NetworkLimits, "NETWORK_"),
                   conversion_settings(Path(__file__).resolve().parent),
                   update_buffer, Path(receipts) if receipts else None,
                   _from_env(SlotSettings, "RESOURCE_"), _from_env(TrafficLimits, "TRAFFIC_"))
