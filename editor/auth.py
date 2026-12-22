"""Owner binding for the optional hosted editor."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
from time import time
from urllib.parse import parse_qsl, urlsplit


TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
BOT_TOKEN = re.compile(r"[1-9][0-9]*:[A-Za-z0-9_-]+")
AUTH_AGE = 300
SESSION_AGE = 7200
FORM = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SOURCE = re.compile(r"(?:[a-f0-9]{24}|[0-7][0-9A-HJKMNP-TV-Z]{25})", re.I | re.ASCII)


class EditorError(ValueError):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.status = status


def credential(path: Path) -> str:
    value = path.read_text(encoding="ascii").strip()
    if not BOT_TOKEN.fullmatch(value):
        raise ValueError("Invalid Telegram editor credential")
    return value


def https_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment or not parsed.netloc.isascii()):
        raise ValueError("Expected a public HTTPS origin")
    if parsed.netloc != parsed.netloc.lower() or parsed.netloc.endswith(":443"):
        raise ValueError("Use the browser's canonical HTTPS origin")
    return "https://" + parsed.netloc


def init_data(raw, token, now, *, max_age=AUTH_AGE):
    denied = EditorError("auth_invalid", 401)
    if not isinstance(raw, str) or not 0 < len(raw) <= 8192:
        raise denied
    try:
        pairs = parse_qsl(raw, encoding="utf-8", errors="strict", strict_parsing=True, max_num_fields=24)
        fields = dict(pairs)
        if len(fields) != len(pairs) or any(not FORM.fullmatch(k) or "\n" in v or "\r" in v for k, v in pairs):
            raise denied
        signature = fields.pop("hash")
        if not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise denied
        message = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.digest(b"WebAppData", token.encode("ascii"), "sha256")
        expected = hmac.new(secret, message.encode("utf-8"), "sha256").hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise denied
        stamp = int(fields["auth_date"])
        if not now - max_age <= stamp <= now + 30:
            raise denied
        person = json.loads(fields["user"])
        owner = person["id"]
        if (type(owner) is not int or not 0 < owner < 2**52 or person.get("is_bot")
                or fields.get("chat_type", "private") not in {"private", "sender"}):
            raise denied
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise denied from exc
    return owner, signature, stamp


def hashed(value: str) -> str:
    return sha256(value.encode("ascii")).hexdigest()


class State:
    def __init__(self, directory, bot_token):
        directory = Path(directory).resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and (directory.stat().st_mode & 0o077 or directory.stat().st_uid != os.getuid()):
            raise ValueError("Editor state directory must be private to the service user")
        self.directory = directory
        self.database = directory / "editor.sqlite3"
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS identity (id TEXT PRIMARY KEY)")
            bot = bot_token.partition(":")[0]
            db.execute("INSERT OR IGNORE INTO identity SELECT ? WHERE NOT EXISTS (SELECT 1 FROM identity)", (bot,))
            if db.execute("SELECT id FROM identity").fetchall()[0]["id"] != bot:
                raise ValueError("Editor database belongs to a different Telegram bot")

    @contextmanager
    def transaction(self, *, write=True):
        db = sqlite3.connect(self.database, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


@dataclass(frozen=True)
class Person:
    owner: int
    source: str | None


class Authorization:
    def __init__(self, state, token, *, allowed=None, clock=time):
        self.state, self.token, self.allowed, self.clock = state, token, allowed, clock
        self.key = hmac.digest(token.encode("ascii"), b"7tg-editor-session-v1", "sha256")
        with state.transaction() as db:
            for schema in (
                """CREATE TABLE IF NOT EXISTS launches (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, source TEXT, expires INTEGER NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS pairing (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, source TEXT, proof TEXT NOT NULL,
                    approved INTEGER NOT NULL DEFAULT 0, expires INTEGER NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS used_init (id TEXT PRIMARY KEY, expires INTEGER NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, source TEXT, expires INTEGER NOT NULL)""",
            ):
                db.execute(schema)

    def permit(self, owner):
        if self.allowed is not None and owner not in self.allowed:
            raise EditorError("auth_invalid", 401)

    def prune(self, db, now):
        for table in ("launches", "pairing", "used_init", "sessions"):
            db.execute(f"DELETE FROM {table} WHERE expires <= ?", (now,))

    def launch(self, owner, source):
        self.permit(owner)
        if source is not None and (not isinstance(source, str) or not SOURCE.fullmatch(source)):
            raise EditorError("invalid_link")
        now = int(self.clock())
        ticket = token_urlsafe(24)
        with self.state.transaction() as db:
            self.prune(db, now)
            if (db.execute("SELECT count(*) FROM launches WHERE owner = ?", (owner,)).fetchone()[0] >= 12
                    or db.execute("SELECT count(*) FROM launches").fetchone()[0] >= 1000):
                raise EditorError("quota", 429)
            db.execute("INSERT INTO launches VALUES (?, ?, ?, ?)", (hashed(ticket), owner, source, now + AUTH_AGE))
        return ticket

    def _launch(self, db, ticket, now):
        row = None
        if isinstance(ticket, str) and TOKEN.fullmatch(ticket):
            row = db.execute("SELECT * FROM launches WHERE id = ? AND expires > ?", (hashed(ticket), now)).fetchone()
        if row is None:
            raise EditorError("link_expired", 401)
        return row

    def namespace(self, owner):
        return hmac.new(self.key, str(owner).encode(), "sha256").hexdigest()[:32]

    def _session(self, db, owner, source, now):
        token = token_urlsafe(24)
        # Keep a bounded number on this device/account without affecting an unrelated owner.
        db.execute("""DELETE FROM sessions WHERE id IN (
                      SELECT id FROM sessions WHERE owner=? ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET 7)""",
                   (owner,))
        if db.execute("SELECT count(*) FROM sessions").fetchone()[0] >= 1000:
            raise EditorError("quota", 429)
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (hashed(token), owner, source, now + SESSION_AGE))
        return {"session": token, **self.info(Person(owner, source))}

    def info(self, account):
        return {"workspace": self.namespace(account.owner), "source": account.source}

    def resume(self, authorization, signed=None):
        account = self.check(authorization)
        if signed is not None:
            owner, _, _ = init_data(signed, self.token, int(self.clock()), max_age=SESSION_AGE)
            if owner != account.owner:
                raise EditorError("auth_invalid", 401)
        return self.info(account)

    def mini(self, data, ticket=None):
        now = int(self.clock())
        owner, signature, stamp = init_data(data, self.token, now)
        self.permit(owner)
        with self.state.transaction() as db:
            self.prune(db, now)
            launch = self._launch(db, ticket, now) if ticket is not None else None
            if launch is not None and launch["owner"] != owner:
                raise EditorError("auth_invalid", 401)
            if db.execute("SELECT count(*) FROM used_init").fetchone()[0] >= 1500:
                raise EditorError("quota", 429)
            if not db.execute("INSERT OR IGNORE INTO used_init VALUES (?, ?)", (signature, stamp + AUTH_AGE + 1)).rowcount:
                raise EditorError("auth_replayed", 401)
            if launch is not None:
                db.execute("DELETE FROM launches WHERE id = ?", (launch["id"],))
            return self._session(db, owner, launch["source"] if launch else None, now)

    def browser(self, ticket):
        now = int(self.clock())
        challenge, proof = token_urlsafe(24), token_urlsafe(24)
        with self.state.transaction() as db:
            self.prune(db, now)
            launch = self._launch(db, ticket, now)
            self.permit(launch["owner"])
            if (db.execute("SELECT count(*) FROM pairing").fetchone()[0] >= 500 or
                    db.execute("SELECT count(*) FROM pairing WHERE owner=?", (launch["owner"],)).fetchone()[0] >= 8):
                raise EditorError("quota", 429)
            db.execute("INSERT INTO pairing (id,owner,source,proof,expires) VALUES (?,?,?,?,?)",
                       (challenge, launch["owner"], launch["source"], hashed(proof), now + AUTH_AGE))
            db.execute("DELETE FROM launches WHERE id = ?", (launch["id"],))
        return {"challenge": challenge, "proof": proof}

    def approve(self, owner, challenge):
        self.permit(owner)
        if not isinstance(challenge, str) or not TOKEN.fullmatch(challenge):
            return False
        with self.state.transaction() as db:
            return bool(db.execute("UPDATE pairing SET approved=1 WHERE id=? AND owner=? AND expires>?",
                                   (challenge, owner, int(self.clock()))).rowcount)

    def exchange(self, challenge, proof):
        if not all(isinstance(value, str) and TOKEN.fullmatch(value) for value in (challenge, proof)):
            raise EditorError("auth_invalid", 401)
        now = int(self.clock())
        with self.state.transaction() as db:
            self.prune(db, now)
            row = db.execute("SELECT * FROM pairing WHERE id = ?", (challenge,)).fetchone()
            if row is None or not hmac.compare_digest(row["proof"], hashed(proof)):
                raise EditorError("link_expired", 401)
            if not row["approved"]:
                return {"pending": True}
            self.permit(row["owner"])
            db.execute("DELETE FROM pairing WHERE id=?", (challenge,))
            return self._session(db, row["owner"], row["source"], now)

    def check(self, authorization):
        kind, _, bearer = (authorization or "").partition(" ")
        if kind != "Bearer" or not TOKEN.fullmatch(bearer):
            raise EditorError("auth_required", 401)
        with self.state.transaction(write=False) as db:
            row = db.execute("SELECT owner,source FROM sessions WHERE id=? AND expires>?",
                             (hashed(bearer), int(self.clock()))).fetchone()
        if row is None:
            raise EditorError("auth_required", 401)
        self.permit(row["owner"])
        return Person(row["owner"], row["source"])
