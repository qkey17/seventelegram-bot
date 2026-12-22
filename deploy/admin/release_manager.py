"""Administrator-installed entry points. All application work runs as the deploy UID."""

from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
from tempfile import NamedTemporaryFile

if sys.platform == "linux":
    import fcntl

SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"[a-f0-9]{64}")
PIN = re.compile(r"[a-zA-Z0-9_-]+==[0-9][a-zA-Z0-9.]*"
                 r"(?: --hash=sha256:[a-f0-9]{64})+")
MAX_UPLOAD = 4 * 1024**2
MAX_TAR = 12 * 1024**2
MAX_MEDIA_BINARY = 3 * 1024**2
DIRECTORIES = {"bot", "converter", "deploy", "experiments", "jobs", "seven_tv",
               "editor", "editor/web", "editor/web/demo"}
PACKAGES = {"bot", "converter", "jobs", "seven_tv", "editor"}
FILES = {"REVISION", "main.py", "config.py", "deploy/runtime-lock.txt", "experiments/recover_spool.py"}
MEDIA_PIN = ".media/manifest.json"
MEDIA_BINARIES = {".media/bin/ffmpeg", ".media/bin/ffprobe"}
MEDIA_FILES = MEDIA_BINARIES | {MEDIA_PIN}
EDITOR_WEB = re.compile(r"editor/web/(?:[a-z][a-z0-9-]*\.(?:html|css|mjs|json|svg)|demo/[a-z0-9-]+\.(?:webp|webm))")
SAFE_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
            "HOME": "/var/lib/7tg-deploy", "PYTHONNOUSERSITE": "1", "PIP_CONFIG_FILE": "/dev/null"}
SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"


class Refused(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def command(args, *, timeout=65):
    subprocess.run(args, env=SAFE_ENV, cwd="/", check=True, timeout=timeout,
                   stdin=subprocess.DEVNULL)


def control(verb):
    if verb == "status":
        command([SYSTEMCTL, "is-active", "--quiet", "7tg.service"], timeout=6)
        return
    require(verb in {"start", "stop", "reset-failed"}, "service operation refused")
    command([SUDO, "-n", "--", SYSTEMCTL, verb, "7tg.service"])


def preflight(releases):
    lines = Path("/proc/meminfo").read_text().splitlines()
    free_kib = int(next(line for line in lines if line.startswith("MemAvailable:")).split()[1])
    require(free_kib >= 358400 and shutil.disk_usage(releases).free >= 2 * 1024**3,
            "insufficient update headroom")
    for neighbor in ("tdb.service", "tdb-local-bot-api.service"):
        command([SYSTEMCTL, "is-active", "--quiet", neighbor], timeout=6)


def names(payload):
    """Read only small plain-file snapshots, with no tar extraction machinery."""
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
        raw = compressed.read(MAX_TAR + 1)
    require(len(raw) <= MAX_TAR, "expanded archive exceeds limit")
    files = {}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            name = member.name
            path = PurePosixPath(name)
            require(name == path.as_posix() and not path.is_absolute() and ".." not in path.parts
                    and name not in seen and len(seen) < 100, "invalid or duplicate archive path")
            seen.add(name)
            if member.isdir():
                require(name in DIRECTORIES, "unexpected release directory")
                continue
            module = (len(path.parts) == 2 and path.parts[0] in PACKAGES
                      and re.fullmatch(r"[a-z_][a-z_0-9]*\.py", path.name))
            require(member.type in {tarfile.REGTYPE, tarfile.AREGTYPE} and not member.issparse()
                    and (name in FILES or name in MEDIA_FILES or module or EDITOR_WEB.fullmatch(name)),
                    "unexpected release entry")
            if EDITOR_WEB.fullmatch(name):
                require(0 < member.size <= 256 * 1024, "invalid editor web entry size")
            if name in MEDIA_FILES:
                require(0 < member.size <= (MAX_MEDIA_BINARY if name in MEDIA_BINARIES else 4096),
                        "invalid compact media entry size")
            data = archive.extractfile(member).read()
            require(len(data) == member.size, "incomplete archive entry")
            files[name] = data
    require(FILES <= files.keys(), "incomplete application snapshot")
    return files


def compact_manifest(files):
    present = MEDIA_FILES.intersection(files)
    if not present:
        return None
    require(present == MEDIA_FILES, "incomplete compact media pair")
    try:
        pin = json.loads(files[MEDIA_PIN].decode("ascii"))
        require(pin["architecture"] == "x86_64" and type(pin["profile"]) is int and pin["profile"] == 0
                and set(pin["tools"]) == {"ffmpeg", "ffprobe"}, "invalid compact media profile")
        for dependency in ("libvpx9", "libc6"):
            require(re.fullmatch(r"[0-9][0-9a-zA-Z.+:~-]{0,79}", pin[dependency]),
                    "invalid compact media dependency version")
        for name, record in pin["tools"].items():
            data = files[f".media/bin/{name}"]
            require(type(record["size"]) is int and len(data) == record["size"]
                    and DIGEST.fullmatch(record["sha256"])
                    and hashlib.sha256(data).hexdigest() == record["sha256"], "compact media hash mismatch")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Refused("invalid compact media manifest") from exc
    return pin


def validate(payload, sha, checksum):
    require(SHA.fullmatch(sha) and DIGEST.fullmatch(checksum), "invalid release identifier")
    require(0 < len(payload) <= MAX_UPLOAD and hashlib.sha256(payload).hexdigest() == checksum,
            "archive hash mismatch or size invalid")
    files = names(payload)
    require(files["REVISION"] == (sha + "\n").encode(), "archive revision mismatch")
    pins = files["deploy/runtime-lock.txt"].decode("ascii").splitlines()
    require(0 < len(pins) <= 64 and all(PIN.fullmatch(pin) for pin in pins), "invalid wheel lock")
    require(len({p.split("==", 1)[0].lower().replace("_", "-") for p in pins}) == len(pins),
            "duplicate wheel pin")
    compact_manifest(files)
    return files


def verify_compact_runtime(release, pin):
    require(os.uname().machine == pin["architecture"], "compact media architecture mismatch")
    for dependency in ("libvpx9", "libc6"):
        installed = subprocess.run(
            ["/usr/bin/dpkg-query", "-W", "-f=${Version}", dependency], env=SAFE_ENV, cwd="/",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, check=True, timeout=5,
        ).stdout
        require(installed == pin[dependency], "compact media dependency version mismatch")
    for name in sorted(MEDIA_BINARIES):
        command([str(release / name), "-version"], timeout=8)


def install(release):
    command(["/usr/bin/python3", "-I", "-m", "venv", str(release / ".venv")])
    python = str(release / ".venv/bin/python")
    command([python, "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
             "--no-input", "--no-cache-dir", "--only-binary=:all:", "--require-hashes", "--no-deps",
             "--index-url", "https://pypi.org/simple", "--timeout", "10", "--retries", "1",
             "-r", str(release / "deploy/runtime-lock.txt")], timeout=120)
    command([python, "-I", "-m", "pip", "--isolated", "check"])


class Releases:
    def __init__(self, app, inbox):
        self.app, self.inbox = app, inbox
        self.releases = app / "releases"
        self.pending = inbox / "pending"
        self.transaction = inbox / "transaction"

    @contextmanager
    def locked(self, name="lock"):
        fd = os.open(self.inbox / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "wb") as handle:
            require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode), "invalid update lock")
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def atomic_file(self, path, payload):
        with NamedTemporaryFile(dir=self.inbox, delete=False) as handle:
            temp = Path(handle.name)
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)

    def receive(self, request, stream):
        match = re.fullmatch(r"release ([a-f0-9]{40}) ([a-f0-9]{64})", request)
        require(match, "unsupported SSH request")
        sha, checksum = match.groups()
        with self.locked():
            require(not self.pending.exists() and not self.pending.is_symlink(), "update already queued")
            payload = stream.read(MAX_UPLOAD + 1)
            validate(payload, sha, checksum)
            self.atomic_file(self.pending, f"{sha} {checksum}\n".encode() + payload)
        return sha

    def read_pending(self):
        fd = os.open(self.pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode), "invalid incoming upload")
            header = handle.readline(108).decode("ascii").rstrip("\n")
            require(re.fullmatch(r"[a-f0-9]{40} [a-f0-9]{64}", header), "invalid incoming header")
            return (*header.split(), handle.read(MAX_UPLOAD + 1))

    def selected(self, name="current"):
        value = os.readlink(self.app / name)
        require(re.fullmatch(r"releases/[a-f0-9]{40}", value), "invalid release selector")
        sha = value.split("/")[1]
        self.check_release(sha)
        return sha

    def check_release(self, sha):
        require(isinstance(sha, str) and SHA.fullmatch(sha), "invalid local release identifier")
        directory = self.releases / sha
        require(not directory.is_symlink() and directory.is_dir() and
                (directory / "REVISION").read_text(encoding="ascii").strip() == sha,
                "local release integrity check failed")

    def select(self, name, sha):
        self.check_release(sha)
        with NamedTemporaryFile(dir=self.app) as marker:
            temp = Path(marker.name).with_suffix(".link")
            try:
                temp.symlink_to(f"releases/{sha}")
                temp.replace(self.app / name)
            finally:
                temp.unlink(missing_ok=True)

    def restore(self, service):
        try:
            fd = os.open(self.transaction, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return
        with os.fdopen(fd, "rb") as handle:
            require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode), "invalid recovery state")
            old, discarded = json.loads(handle.read(256))
        self.check_release(old)
        require(isinstance(discarded, str) and SHA.fullmatch(discarded) and discarded != old,
                "invalid rollback pair")
        service("stop")
        self.select("current", old)
        service("reset-failed")
        service("start")
        self.transaction.unlink()
        self.remove(discarded)

    def remove(self, sha):
        require(SHA.fullmatch(sha), "invalid removal target")
        target = self.releases / sha
        if target.is_symlink():
            raise Refused("unexpected release symlink")
        if target.exists():
            require(shutil.rmtree.avoids_symlink_attacks, "unsafe cleanup platform")
            shutil.rmtree(target)

    def prepare(self, sha, checksum, files, installer):
        target = self.releases / sha
        target.mkdir(mode=0o700)
        try:
            for name, value in sorted(files.items()):
                path = target / name
                path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(value)
                if name in MEDIA_BINARIES:
                    path.chmod(0o755)
            pin = compact_manifest(files)
            if pin is not None:
                verify_compact_runtime(target, pin)
            installer(target)
            (target / ".bundle-sha256").write_text(checksum + "\n", encoding="ascii")
            target.chmod(0o755)
        except BaseException:
            self.remove(sha)
            raise

    def seed(self, sha, checksum, stream, installer=install, inspect=preflight):
        with self.locked():
            require(not (self.app / "current").exists() and not (self.app / "current").is_symlink(),
                    "bootstrap requires an empty selector")
            snapshot = validate(stream.read(MAX_UPLOAD + 1), sha, checksum)
            inspect(self.releases)
            self.prepare(sha, checksum, snapshot, installer)
            self.select("current", sha)

    def update(self, service=control, installer=install, inspect=preflight):
        with self.locked():
            self.restore(service)
            try:
                sha, checksum, payload = self.read_pending()
                files = validate(payload, sha, checksum)
            finally:
                self.pending.unlink(missing_ok=True)
            old = self.selected()
            inspect(self.releases)
            if old == sha:
                installed = self.releases / old / ".bundle-sha256"
                require(installed.read_text(encoding="ascii").strip() == checksum,
                        "different archive for current revision")
                service("status")
                return sha
            self.prepare(sha, checksum, files, installer)
            try:
                inspect(self.releases)
                self.atomic_file(self.transaction, json.dumps([old, sha]).encode())
            except BaseException:
                self.remove(sha)
                raise
            try:
                service("stop")
                self.select("current", sha)
                service("reset-failed")
                service("start")  # Type=notify, including successful getUpdates.
                self.select("previous", old)
            except (OSError, Refused, subprocess.SubprocessError):
                self.restore(service)
                raise Refused("old release restored after failed activation") from None
            self.transaction.unlink()
            for entry in self.releases.iterdir():
                if SHA.fullmatch(entry.name) and entry.name not in {old, sha}:
                    try:
                        self.remove(entry.name)
                    except (OSError, Refused):
                        print("Obsolete 7TG release retained after cleanup failure", file=sys.stderr)
            return sha


def main():
    require(os.geteuid() != 0 and os.getuid() == os.geteuid(), "deploy entry point requires a non-root UID")
    os.umask(0o022)
    manager = Releases(Path("/opt/7tg/app"), Path("/var/lib/7tg-deploy/inbox"))
    if sys.argv[1:] == ["receive"]:
        with manager.locked("submission"):
            signal.alarm(90)
            sha = manager.receive(os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer)
            signal.alarm(0)
            command([SUDO, "-n", "--", SYSTEMCTL, "start", "7tg-update.service"], timeout=720)
            require(manager.selected() == sha, "queued release was not activated")
    elif sys.argv[1:] == ["update"]:
        print("Release ready:", manager.update())
    elif sys.argv[1:] == ["recover"]:
        with manager.locked():
            manager.restore(control)
    elif len(sys.argv) == 4 and sys.argv[1] == "seed":
        manager.seed(*sys.argv[2:], sys.stdin.buffer)
    else:
        raise Refused("unsupported administrative entry point")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print("7TG update refused:", str(error) if isinstance(error, Refused) else type(error).__name__,
              file=sys.stderr)
        raise SystemExit(1)
