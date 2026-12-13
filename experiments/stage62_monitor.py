"""Oracle observation for the owner's 7TG and normal TCD Mini App scenario."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from time import monotonic, sleep


MIB = 1024**2
UNITS = {"7tg": "7tg.service", "tcd": "tdb.service", "local_api": "tdb-local-bot-api.service"}
SYS = Path("/sys/fs/cgroup")
PROC = Path("/proc")
LOCK = Path("/run/tcd-7tg/resource.lock")


def group_path(unit):
    name = subprocess.check_output(["systemctl", "show", "-p", "ControlGroup", "--value", unit],
                                   text=True).strip()
    if not name.startswith("/"):
        raise RuntimeError("Expected active scopes for all measured services")
    return SYS / name.lstrip("/")


def numbers(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def available():
    return next(int(line.split()[1]) * 1024 for line in (PROC / "meminfo").read_text().splitlines()
                if line.startswith("MemAvailable:"))


class Observer:
    def __init__(self, *, watch_network):
        if os.geteuid() != 0:
            raise PermissionError("Process and lock attribution needs root on Oracle")
        self.groups = {key: group_path(unit) for key, unit in UNITS.items()}
        info = LOCK.stat()
        self.lock_identity = os.major(info.st_dev), os.minor(info.st_dev), info.st_ino
        self.positions = {}
        self.watch_network = watch_network
        self.tcp = {}
        self.last_network_sample = None

    def network(self, pids, elapsed):
        if not self.watch_network or (self.last_network_sample is not None
                                      and elapsed - self.last_network_sample < 0.55):
            return None
        snapshot = subprocess.check_output(["ss", "-Htinp", "state", "established"], text=True, timeout=0.8)
        records = snapshot.splitlines()
        peers = {}
        for index, line in enumerate(records[:-1]):
            if not any(int(pid) in pids for pid in re.findall(r"\bpid=(\d+)\b", line)):
                continue
            endpoints = line.split()
            if len(endpoints) < 4 or endpoints[3].startswith(("127.", "[::1]", "[::ffff:127.")):
                continue
            info = records[index + 1]
            tx = re.search(r"\bbytes_acked:(\d+)", info)
            if tx:
                peers[tuple(endpoints[2:4])] = int(tx[1])
        delta = sum(max(0, count - self.tcp.get(peer, count)) for peer, count in peers.items())
        start = self.last_network_sample
        self.last_network_sample = elapsed
        self.tcp = peers
        return {"from": start, "acked": delta}

    def groups_sample(self):
        pids, rows = {}, {}
        for name, path in self.groups.items():
            pids[name] = {int(pid) for pid in (path / "cgroup.procs").read_text().split()}
            rows[name] = {"current": int((path / "memory.current").read_text()),
                          "peak": int((path / "memory.peak").read_text()),
                          "events": numbers(path / "memory.events"),
                          "cpu_us": numbers(path / "cpu.stat")["usage_usec"],
                          "pids": len(pids[name])}
        return pids, rows

    def lock_owner(self, pids):
        for line in (PROC / "locks").read_text().splitlines():
            fields = line.split()
            if len(fields) != 8 or fields[1] != "FLOCK" or fields[3] != "WRITE":
                continue
            major, minor, ino = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(ino)) == self.lock_identity:
                return next((name for name, values in pids.items() if int(fields[4]) in values), "other")
        return None

    @staticmethod
    def is_core_media(pid):
        try:
            folder = PROC / str(pid)
            tool = (folder / "comm").read_text().strip()
            return tool in {"ffmpeg", "ffprobe"} or b"converter._render" in (folder / "cmdline").read_bytes().split(b"\0")
        except (OSError, UnicodeError):
            return False

    def local_mp4(self, pids):
        positions, biggest, advanced = {}, 0, False
        for pid in pids:
            folder = PROC / str(pid)
            try:
                entries = list((folder / "fd").iterdir())
            except OSError:
                continue
            for entry in entries:
                try:
                    if not os.readlink(entry).removesuffix(" (deleted)").lower().endswith(".mp4"):
                        continue
                    info = entry.stat()
                    if not stat.S_ISREG(info.st_mode) or info.st_size < 20 * MIB:
                        continue
                    data = (folder / "fdinfo" / entry.name).read_text().splitlines()
                    pos = int(next(line.split()[1] for line in data if line.startswith("pos:")))
                    key = (pid, entry.name, info.st_dev, info.st_ino)
                    biggest = max(biggest, info.st_size)
                    advanced |= pos > self.positions.get(key, pos)
                    positions[key] = pos
                except (OSError, StopIteration, ValueError):
                    continue
        self.positions = positions
        return biggest, advanced

    def read(self, elapsed):
        pids, rows = self.groups_sample()
        mp4_bytes, fd_progress = self.local_mp4(pids["local_api"])
        disk = shutil.disk_usage("/var/lib/7tg").free
        scratch = 0
        for root, _, files in os.walk("/var/lib/7tg/queue"):
            for file in files:
                try:
                    scratch += (Path(root) / file).stat().st_size
                except FileNotFoundError:
                    continue
        sample = {"elapsed": round(elapsed, 3), "ram_available": available(), "disk_available": disk,
                "7tg_spool_bytes": scratch, "memory_pressure": (PROC / "pressure/memory").read_text().splitlines(),
                "lock_owner": self.lock_owner(pids), "7tg_media": any(map(self.is_core_media, pids["7tg"])),
                "local_mp4_bytes": mp4_bytes, "local_mp4_read_progress": fd_progress, "groups": rows}
        if self.watch_network:
            try:
                sample["local_tcp"] = self.network(pids["local_api"], elapsed)
            except (OSError, subprocess.SubprocessError):
                sample["local_tcp"] = None
        return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=480)
    parser.add_argument("--observe-network", action="store_true")
    parser.add_argument("--mp4-ceiling", type=int)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 900:
        parser.error("Invalid observation window")
    observe = Observer(watch_network=args.observe_network)
    started = monotonic()
    window = []
    initial_oom = None
    initial_max = None
    while (elapsed := monotonic() - started) < args.seconds:
        try:
            sample = observe.read(elapsed)
        except (OSError, ValueError):
            stop = "observability_lost"
            break
        print(json.dumps(sample), flush=True)
        ram = sample["ram_available"]
        window = [(stamp, old) for stamp, old in window if elapsed - stamp < 5]
        rapid_drop = bool(window and max(old for _, old in window) - ram >= 40 * MIB)
        window.append((elapsed, ram))
        oom = sum(row["events"]["oom"] + row["events"]["oom_kill"] for row in sample["groups"].values())
        maximum = sum(row["events"]["max"] for row in sample["groups"].values())
        if initial_oom is None:
            initial_oom = oom
            initial_max = maximum
        if ram < 225 * MIB or (ram < 275 * MIB and rapid_drop) or oom > initial_oom or maximum > initial_max:
            stop = "memory_guard"
            break
        full = float(sample["memory_pressure"][1].split()[1].split("=")[1])
        if ram < 325 * MIB and full >= 10:
            stop = "memory_pressure_guard"
            break
        if args.mp4_ceiling is not None and sample["local_mp4_bytes"] > args.mp4_ceiling:
            stop = "mp4_size_guard"
            break
        if sample["disk_available"] < 2 * 1024**3:
            stop = "disk_guard"
            break
        sleep(0.25)
    else:
        return
    # This script only has one emergency stop target.
    subprocess.run(["systemctl", "stop", UNITS["7tg"]], check=True, timeout=50)
    print(json.dumps({"guard": stop}), flush=True)


if __name__ == "__main__":
    main()
