"""Fixed launcher installed by an administrator, executed as seventg."""

import os
from pathlib import Path
import re


if __name__ == "__main__":
    if os.geteuid() == 0:
        raise SystemExit("7TG cannot run as root")
    app = Path("/opt/7tg/app")
    selected = os.readlink(app / "current")
    if not re.fullmatch(r"releases/[a-f0-9]{40}", selected):
        raise SystemExit("Invalid 7TG release selector")
    directory = app / selected
    if directory.is_symlink() or directory.name != (directory / "REVISION").read_text(encoding="ascii").strip():
        raise SystemExit("Invalid 7TG release directory")
    os.chdir(directory)
    python = str(directory / ".venv/bin/python")
    os.execv(python, [python, "-E", "-s", "-u", "-B", str(directory / "main.py")])
