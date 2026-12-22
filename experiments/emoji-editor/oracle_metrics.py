"""Read the named preview cgroups and stop only those services on low host headroom."""
import json
from pathlib import Path
import subprocess
from time import monotonic, sleep, time

ROOT = Path("/sys/fs/cgroup/system.slice")
CGROUPS = {"app":"7tg-editor-preview.service","tunnel":"7tg-editor-preview-tunnel.service"}
FILES = ("memory.current","memory.peak","memory.events","memory.pressure","cpu.stat","io.stat","pids.current")


def sample():
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, value = line.split(":",1)
        if name == "MemAvailable":
            memory[name] = int(value.split()[0])
    record = {"timestamp":time(), "host_mem_available_kib":memory["MemAvailable"]}
    for role, name in CGROUPS.items():
        directory = ROOT / name
        values = {}
        for filename in FILES:
            try:
                values[filename] = (directory / filename).read_text().strip()
            except FileNotFoundError:
                pass
        record[role] = values
    data=Path("/var/lib/7tg-editor-preview")
    result=subprocess.run(["df","-B1","--output=size,used,avail",str(data)],capture_output=True,text=True,check=True)
    record["data_filesystem_bytes"] = list(map(int,result.stdout.splitlines()[-1].split()))
    print(json.dumps(record,sort_keys=True),flush=True)
    return memory["MemAvailable"]


def main():
    end=monotonic()+1200
    while monotonic()<end:
        if sample()<179200:
            subprocess.run(["sudo","-n","systemctl","stop","--no-block",*CGROUPS.values()],check=False)
            return 3
        sleep(1.2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
