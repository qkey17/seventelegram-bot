"""Durable, owner-scoped publication plans and a single recovery worker."""
from hashlib import sha256
import hmac
import json
import logging
from pathlib import Path
import re
from threading import Event, Thread
from time import time
import unicodedata
from uuid import UUID, uuid4

from jobs.spool import Spool

from .auth import EditorError
from .telegram_publish import ApiFailure


PART = 200
MAX_ITEMS = PART
SHORT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*")
MAX_OWNER = 96 * 1024**2
MAX_GLOBAL = 192 * 1024**2
STAGING_AGE = 3600
RECORD_AGE = 30 * 86_400
SETTLE = (2, 5, 10)
FORMATS = {"png": 65_536, "webp": 65_536, "webm": 65_000}
ACTIVE = ("queued", "running")
DIGEST = re.compile(r"[a-f0-9]{64}")
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
LOG = logging.getLogger(__name__)


def opaque(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise EditorError("not_found", 404)
    return value


def set_name(base, username):
    suffix = "_by_" + username
    if (not isinstance(base, str) or len(base) + len(suffix) > 64
            or not SHORT_NAME.fullmatch(base) or "__" in suffix):
        raise EditorError("publication_name")
    return base + suffix


def decode_plan(payload, emoji):
    try:
        if isinstance(payload, dict) and isinstance(payload.get("items"), list) and len(payload["items"]) > MAX_ITEMS:
            raise EditorError("publication_limit")
        draft = payload["draft"]
        if not isinstance(draft, str) or str(UUID(draft)) != draft:
            raise ValueError
        revision, title, items = payload["revision"], payload["title"], payload["items"]
        if (type(revision) is not int or not 0 <= revision < 2**53
                or not isinstance(title, str) or not 1 <= len(title.strip()) <= 64
                or any(unicodedata.category(c) in {"Cc", "Cs"} for c in title)
                or not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS):
            raise ValueError
        title = title.strip()
        plan = []
        hashes = set()
        for row in items:
            digest, fmt, size, labels = row["sha256"], row["format"], row["size"], row["emojis"]
            if (not isinstance(fmt, str) or fmt not in FORMATS or type(size) is not int
                    or not 0 < size <= FORMATS[fmt] or not isinstance(digest, str)
                    or not DIGEST.fullmatch(digest) or not isinstance(labels, list) or not 1 <= len(labels) <= 20
                    or any(not isinstance(label, str) or label not in emoji for label in labels)
                    or len(set(labels)) != len(labels)):
                raise ValueError
            if digest in hashes:
                raise EditorError("duplicate_media")
            hashes.add(digest)
            plan.append((digest, fmt, size, labels))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        if isinstance(error, EditorError):
            raise
        raise EditorError("publication_plan") from None
    return draft, revision, title, plan


class Receipts:
    def __init__(self, token):
        self.key = hmac.digest(token.encode("ascii"), b"7tg-prepared-file-v1", "sha256")

    def issue(self, owner, digest, fmt):
        message = f"{owner}:{digest}:{fmt}".encode("ascii")
        return hmac.new(self.key, message, "sha256").hexdigest()

    def matches(self, value, owner, digest, fmt):
        return bool(isinstance(value, str) and DIGEST.fullmatch(value)
                    and hmac.compare_digest(value, self.issue(owner, digest, fmt)))


class Publications:
    def __init__(self, state, token, username, telegram, *, verify=None, clock=time, worker=True):
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            raise ValueError("Invalid publication bot name")
        self.state, self.telegram, self.username = state, telegram, username.lower()
        self.receipts = Receipts(token)
        self.verify = verify
        self.clock = clock
        self.emoji = set(json.loads(Path(__file__).with_name("web").joinpath("emoji.json").read_bytes())["items"])
        self.lock = Spool(state.directory / "publication-worker")
        self.stopping, self.wake = Event(), Event()
        self.thread = None
        self.lock.acquire()
        try:
            with state.transaction() as db:
                for statement in (
                    """CREATE TABLE IF NOT EXISTS publications (
                       id TEXT PRIMARY KEY, owner INTEGER NOT NULL, draft TEXT NOT NULL, revision INTEGER NOT NULL,
                       fingerprint TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL, total INTEGER NOT NULL,
                       reserved INTEGER NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
                       due REAL NOT NULL DEFAULT 0, stopped INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
                       reason TEXT, UNIQUE(owner,draft,revision))""",
                    """CREATE TABLE IF NOT EXISTS parts (
                       job TEXT NOT NULL REFERENCES publications(id) ON DELETE CASCADE, number INTEGER NOT NULL,
                       slug TEXT NOT NULL UNIQUE, title TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY(job,number))""",
                    """CREATE TABLE IF NOT EXISTS prepared_items (
                       job TEXT NOT NULL REFERENCES publications(id) ON DELETE CASCADE, pos INTEGER NOT NULL,
                       digest TEXT NOT NULL, format TEXT NOT NULL, size INTEGER NOT NULL, labels TEXT NOT NULL,
                       data BLOB, file_id TEXT, unique_id TEXT, custom_id TEXT,
                       phase TEXT NOT NULL DEFAULT 'ready', attempts INTEGER NOT NULL DEFAULT 0,
                       checks INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job,pos))""",
                    """CREATE TABLE IF NOT EXISTS publication_notices (
                       job TEXT PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
                       state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0,
                       attempts INTEGER NOT NULL DEFAULT 0)""",
                    "CREATE TABLE IF NOT EXISTS publication_rate (key TEXT PRIMARY KEY, due REAL NOT NULL)",
                ):
                    db.execute(statement)
                if "named" not in {row["name"] for row in db.execute("PRAGMA table_info(publications)")}:
                    db.execute("ALTER TABLE publications ADD COLUMN named INTEGER NOT NULL DEFAULT 0")
            if worker:
                self.thread = Thread(target=self.run, name="7tg-publication", daemon=True)
                self.thread.start()
        except BaseException:
            self.lock.release()
            raise

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join()
        self.lock.release()

    def _prune(self, db, now):
        db.execute("DELETE FROM publications WHERE status='staging' AND updated<?", (now - STAGING_AGE,))
        db.execute("""DELETE FROM publications WHERE status IN ('done','cancelled','review','failed') AND updated<?
                      AND NOT EXISTS (SELECT 1 FROM publication_notices
                                      WHERE job=publications.id AND state='pending')""",
                   (now - RECORD_AGE,))

    def _status(self, db, job):
        prepared, sent = db.execute("""SELECT count(data),count(custom_id) FROM prepared_items WHERE job=?""",
                                    (job["id"],)).fetchone()
        parts = db.execute("SELECT * FROM parts WHERE job=? ORDER BY number", (job["id"],))
        published = [{"title": part["title"], "count": part["count"],
                      "url": "https://t.me/addemoji/" + part["slug"]} for part in parts if part["count"]]
        return {"id": job["id"], "title": job["title"], "draft": job["draft"], "revision": job["revision"],
                "created": job["created"],
                "status": job["status"], "total": job["total"], "staged": prepared, "sent": sent,
                "parts": published, "reason": job["reason"], "stopped": bool(job["stopped"]),
                "waiting": job["due"] > self.clock()}

    def _owned(self, db, owner, job):
        result = db.execute("SELECT * FROM publications WHERE owner=? AND id=?", (owner, opaque(job))).fetchone()
        if result is None:
            raise EditorError("not_found", 404)
        return result

    def status(self, owner, job):
        with self.state.transaction(write=False) as db:
            return self._status(db, self._owned(db, owner, job))

    def list(self, owner):
        with self.state.transaction(write=False) as db:
            jobs = db.execute("""SELECT * FROM publications WHERE owner=?
                               AND status!='staging' ORDER BY created DESC, rowid DESC LIMIT 12""", (owner,))
            return {"jobs": [self._status(db, row) for row in jobs]}

    def stage(self, owner, payload):
        draft, revision, title, items = decode_plan(payload, self.emoji)
        slug = set_name(payload.get("name"), self.username)
        fingerprint = sha256(json.dumps([title, slug, items], ensure_ascii=False).encode()).hexdigest()
        now = int(self.clock())
        with self.state.transaction() as db:
            self._prune(db, now)
            existing = db.execute("SELECT * FROM publications WHERE owner=? AND draft=? AND revision=?",
                                  (owner, draft, revision)).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise EditorError("publication_exists", 409)
                return self._status(db, existing)
            # BEGIN IMMEDIATE serializes case-insensitive reservations across sessions.
            prior = db.execute("""SELECT p.* FROM parts JOIN publications p ON p.id=parts.job
                                  WHERE slug=? COLLATE NOCASE""", (slug,)).fetchone()
            if prior:
                if prior["owner"] != owner or prior["status"] != "staging":
                    raise EditorError("publication_taken", 409)
                # A new submission can replace only our own unconfirmed upload.
                db.execute("DELETE FROM publications WHERE id=?", (prior["id"],))
            reserved = sum(row[2] for row in items)
            count, active, owner_size = db.execute("""SELECT count(*),sum(status IN ('staging','queued','running')),
                 sum(reserved) FROM publications WHERE owner=? AND (created>? OR reserved>0)""",
                                                  (owner, now - 86_400)).fetchone()
            overall_rows, overall_size = db.execute("SELECT count(*),coalesce(sum(reserved),0) FROM publications").fetchone()
            if (count >= 8 or (active or 0) >= 2 or (owner_size or 0) + reserved > MAX_OWNER
                    or overall_rows >= 1000 or overall_size + reserved > MAX_GLOBAL):
                raise EditorError("quota", 429)
            job = uuid4().hex
            db.execute("""INSERT INTO publications
                       (id,owner,draft,revision,fingerprint,title,status,total,reserved,created,updated,named)
                       VALUES(?,?,?,?,?,?,'staging',?,?,?,?,1)""",
                       (job, owner, draft, revision, fingerprint, title, len(items), reserved, now, now))
            db.execute("INSERT INTO parts (job,number,slug,title) VALUES(?,0,?,?)", (job, slug, title))
            db.executemany("""INSERT INTO prepared_items (job,pos,digest,format,size,labels)
                           VALUES(?,?,?,?,?,?)""",
                           [(job, pos, digest, fmt, size, json.dumps(labels, ensure_ascii=False))
                            for pos, (digest, fmt, size, labels) in enumerate(items)])
            return self._status(db, self._owned(db, owner, job))

    def put(self, owner, job, pos, data, receipt):
        with self.state.transaction(write=False) as db:
            publication = self._owned(db, owner, job)
            item = db.execute("SELECT digest,format,size,data IS NOT NULL AS present FROM prepared_items WHERE job=? AND pos=?",
                              (job, pos)).fetchone()
        if item is None or publication["status"] != "staging":
            raise EditorError("not_found", 404)
        digest = sha256(data).hexdigest()
        if len(data) != item["size"] or not hmac.compare_digest(digest, item["digest"]):
            raise EditorError("publication_integrity")
        if item["present"]:
            return {"saved": True}
        if not self.receipts.matches(receipt, owner, digest, item["format"]):
            if self.verify is None or not self.verify(data, item["format"]):
                raise EditorError("publication_media")
        with self.state.transaction() as db:
            if self._owned(db, owner, job)["status"] != "staging":
                raise EditorError("publication_exists", 409)
            db.execute("UPDATE prepared_items SET data=? WHERE job=? AND pos=? AND data IS NULL", (data, job, pos))
            db.execute("UPDATE publications SET updated=? WHERE id=?", (int(self.clock()), job))
        return {"saved": True}

    def confirm(self, owner, job):
        with self.state.transaction() as db:
            row = self._owned(db, owner, job)
            if row["status"] == "staging":
                if not row["named"] or row["total"] > MAX_ITEMS:
                    raise EditorError("publication_plan")
                if db.execute("SELECT 1 FROM prepared_items WHERE job=? AND data IS NULL", (job,)).fetchone():
                    raise EditorError("publication_incomplete", 409)
                if db.execute("SELECT 1 FROM publications WHERE owner=? AND status IN ('queued','running')",
                              (owner,)).fetchone():
                    raise EditorError("busy", 429)
                db.execute("UPDATE publications SET status='queued',updated=? WHERE id=?", (int(self.clock()), job))
            result = self._status(db, self._owned(db, owner, job))
        self.wake.set()
        return result

    def cancel(self, owner, job):
        with self.state.transaction() as db:
            row = self._owned(db, owner, job)
            if row["status"] == "staging":
                db.execute("DELETE FROM publications WHERE id=?", (job,))
                return {"status": "cancelled", "parts": [], "sent": 0, "total": row["total"]}
            if row["status"] in ACTIVE:
                db.execute("UPDATE publications SET stopped=1,due=0 WHERE id=?", (job,))
                next_item = db.execute("""SELECT phase,attempts FROM prepared_items WHERE job=? AND custom_id IS NULL
                                       ORDER BY pos LIMIT 1""", (job,)).fetchone()
                if next_item is None:
                    self._terminal(db, job, "done")
                elif next_item["phase"] == "ready":
                    if next_item["attempts"]:
                        self._terminal(db, job, "review", "publication_uncertain")
                    else:
                        self._terminal(db, job, "cancelled")
            result = self._status(db, self._owned(db, owner, job))
        self.wake.set()
        return result

    def terminal(self, job, status, reason=None):
        with self.state.transaction() as db:
            self._terminal(db, job, status, reason)

    def _terminal(self, db, job, status, reason=None):
        changed = db.execute("""UPDATE publications SET status=?,reason=?,reserved=0,due=0,updated=?
                             WHERE id=? AND status IN ('queued','running')""",
                             (status, reason, int(self.clock()), job)).rowcount
        if changed:
            db.execute("INSERT INTO publication_notices (job) VALUES (?)", (job,))
            if status in ("failed", "cancelled"):
                db.execute("DELETE FROM parts WHERE job=? AND count=0", (job,))
            db.execute("UPDATE prepared_items SET data=NULL,file_id=NULL,unique_id=NULL WHERE job=?", (job,))

    def _wait(self, db, job, seconds):
        db.execute("UPDATE publications SET due=? WHERE id=?", (self.clock() + seconds, job))

    def tick(self):
        """Run one journal step. Read and write Bot API calls run outside SQLite transactions."""
        now = self.clock()
        with self.state.transaction() as db:
            self._prune(db, int(now))
            rate = db.execute("SELECT due FROM publication_rate WHERE key='telegram'").fetchone()
            if rate is not None and rate["due"] > now:
                return False
            job = db.execute("""SELECT * FROM publications WHERE status IN ('queued','running') AND due<=?
                             ORDER BY stopped DESC, updated, created, rowid LIMIT 1""", (now,)).fetchone()
            if job is None:
                return False
            entry = db.execute("SELECT * FROM prepared_items WHERE job=? AND custom_id IS NULL ORDER BY pos LIMIT 1",
                               (job["id"],)).fetchone()
            if entry is not None:
                part = db.execute("SELECT * FROM parts WHERE job=? AND number=?",
                                  (job["id"], entry["pos"] // PART)).fetchone()
                prefix = [row["custom_id"] for row in db.execute("""SELECT custom_id FROM prepared_items
                          WHERE job=? AND pos>=? AND pos<? ORDER BY pos""",
                                                                (job["id"], part["number"] * PART, entry["pos"]))]
            db.execute("UPDATE publications SET updated=?, status='running' WHERE id=?", (int(now), job["id"]))

        if entry is None:
            self.terminal(job["id"], "done")
        elif job["stopped"] and entry["phase"] == "ready":
            self.terminal(job["id"], "cancelled")
        else:
            self._step(job, part, dict(entry), prefix)
        return True

    def _read_prefix(self, part, prefix):
        actual = self.telegram.read(part["slug"])
        if actual is None:
            return [] if not prefix else None
        if (actual.get("sticker_type") != "custom_emoji" or actual.get("title") != part["title"]
                or not actual["stickers"]):
            return None
        stickers = actual["stickers"]
        if not all(isinstance(sticker, dict) and isinstance(sticker.get("custom_emoji_id"), str)
                   and 0 < len(sticker["custom_emoji_id"]) <= 160 for sticker in stickers):
            return None
        keys = [sticker["custom_emoji_id"] for sticker in stickers]
        if keys[:len(prefix)] != prefix or len(keys) != len(set(keys)):
            return None
        return stickers[len(prefix):]

    def _step(self, job, part, item, prefix):
        identifier, pos = job["id"], item["pos"]
        try:
            if item["phase"] != "ready":
                self._reconcile(job, part, item, self._read_prefix(part, prefix))
                return
            if item["file_id"] is None:
                file_id, unique = self.telegram.upload(job["owner"], item["format"], item["data"])
                with self.state.transaction() as db:
                    if db.execute("SELECT stopped FROM publications WHERE id=?", (identifier,)).fetchone()[0] == 0:
                        db.execute("UPDATE prepared_items SET file_id=?,unique_id=? WHERE job=? AND pos=?",
                                   (file_id, unique, identifier, pos))
                        db.execute("UPDATE publications SET errors=0 WHERE id=?", (identifier,))
                return
            if self._read_prefix(part, prefix) != []:
                if not prefix and not item["attempts"]:
                    self.terminal(identifier, "failed", "publication_taken")
                else:
                    self.terminal(identifier, "review", "publication_changed")
                return
            with self.state.transaction() as db:
                if db.execute("SELECT stopped FROM publications WHERE id=?", (identifier,)).fetchone()[0]:
                    return
                db.execute("UPDATE prepared_items SET phase='sent',attempts=attempts+1,checks=0 WHERE job=? AND pos=?",
                           (identifier, pos))
            item["labels"] = json.loads(item["labels"])
            try:
                self.telegram.write(job["owner"], part, item)
            except ApiFailure as error:
                if error.kind in ("publication_name", "publication_taken") and not item["attempts"]:
                    self.terminal(identifier, "failed", error.kind)
                    return
                if error.kind == "ambiguous":
                    with self.state.transaction() as db:
                        self._wait(db, identifier, SETTLE[0])
                    return
                if error.kind == "retry":
                    with self.state.transaction() as db:
                        db.execute("UPDATE prepared_items SET phase=?,attempts=attempts-1 WHERE job=? AND pos=?",
                                   ("sent" if item["attempts"] else "ready", identifier, pos))
                elif item["attempts"]:
                    self.terminal(identifier, "review", "publication_uncertain")
                    return
                raise
            with self.state.transaction() as db:
                db.execute("UPDATE prepared_items SET phase='ack' WHERE job=? AND pos=?", (identifier, pos))
                db.execute("UPDATE publications SET errors=0 WHERE id=?", (identifier,))
        except ApiFailure as error:
            self._api_failure(job, item, error)

    def _api_failure(self, job, item, error):
        identifier = job["id"]
        if error.kind == "retry":
            due = self.clock() + error.seconds
            with self.state.transaction() as db:
                db.execute("""INSERT INTO publication_rate VALUES('telegram',?)
                           ON CONFLICT(key) DO UPDATE SET due=max(due,excluded.due)""", (due,))
                db.execute("UPDATE publications SET due=? WHERE id=?", (due, identifier))
            return
        if error.kind == "rejected" or job["errors"] >= 2:
            uncertain = item["phase"] != "ready" or bool(item["attempts"])
            self.terminal(identifier, "review" if uncertain else "failed",
                          "publication_uncertain" if uncertain else "publication_telegram")
            return
        with self.state.transaction() as db:
            db.execute("UPDATE publications SET errors=errors+1 WHERE id=?", (identifier,))
            self._wait(db, identifier, SETTLE[job["errors"]])

    def _reconcile(self, job, part, item, extra):
        identifier, pos = job["id"], item["pos"]
        if extra is None or len(extra) > 1:
            self.terminal(identifier, "review", "publication_changed")
            return
        if extra:
            # Content alone cannot prove who created a user-selected name in a race.
            if job["named"] and part["count"] == 0 and item["phase"] != "ack":
                self.terminal(identifier, "review", "publication_uncertain")
                return
            observed = extra[0]
            expected_video = item["format"] == "webm"
            label = json.loads(item["labels"])[0]
            format_matches = bool(observed.get("is_video")) == expected_video and not observed.get("is_animated")
            actual_label = observed.get("emoji")
            label_matches = isinstance(actual_label, str) and actual_label.replace("\ufe0f", "") == label.replace("\ufe0f", "")
            identifiable = (item["phase"] == "ack" or observed.get("file_unique_id") == item["unique_id"]
                            or (expected_video and self.telegram.video_digest(observed) == item["digest"]))
            if not (format_matches and label_matches and identifiable):
                self.terminal(identifier, "review", "publication_uncertain")
                return
            with self.state.transaction() as db:
                db.execute("UPDATE prepared_items SET custom_id=?,data=NULL WHERE job=? AND pos=?",
                           (observed["custom_emoji_id"], identifier, pos))
                db.execute("UPDATE parts SET count=count+1 WHERE job=? AND number=?", (identifier, part["number"]))
                db.execute("UPDATE publications SET errors=0,due=0 WHERE id=?", (identifier,))
            return
        if item["checks"] >= len(SETTLE):
            if item["attempts"] >= 2 or item["phase"] == "ack" or job["stopped"]:
                self.terminal(identifier, "review", "publication_uncertain")
            else:
                with self.state.transaction() as db:
                    db.execute("UPDATE prepared_items SET phase='ready',checks=0 WHERE job=? AND pos=?",
                               (identifier, pos))
                    self._wait(db, identifier, 0)
            return
        with self.state.transaction() as db:
            db.execute("UPDATE prepared_items SET checks=checks+1 WHERE job=? AND pos=?", (identifier, pos))
            self._wait(db, identifier, SETTLE[item["checks"]])

    def deliver(self):
        """Single worker, at-least-once attempts. Never repeat a set mutation here."""
        now = self.clock()
        with self.state.transaction(write=False) as db:
            row = db.execute("""SELECT n.job,n.attempts,p.* FROM publication_notices n
                              JOIN publications p ON n.job=p.id
                              WHERE n.state='pending' AND n.due<=? AND NOT EXISTS (
                                SELECT 1 FROM publication_rate WHERE key='telegram' AND due>?)
                              ORDER BY n.due,n.rowid LIMIT 1""", (now, now)).fetchone()
            if row is None:
                return False
            result = self._status(db, row)
        message = notification(result)
        state, due, rate_limited = "sent", 0, False
        try:
            self.telegram.notify(row["owner"], message)
        except ApiFailure as error:
            if error.kind == "retry":
                rate_limited = True
                due = self.clock() + error.seconds
                state = "pending"
            elif error.kind == "ambiguous" and row["attempts"] < 4:
                due = self.clock() + 5 * 3 ** row["attempts"]
                state = "pending"
            else:
                state = "failed"
            if state == "failed":
                LOG.warning("publication_notice_failed")
        with self.state.transaction() as db:
            if rate_limited:
                db.execute("""INSERT INTO publication_rate VALUES('telegram',?)
                              ON CONFLICT(key) DO UPDATE SET due=max(due,excluded.due)""", (due,))
            db.execute("""UPDATE publication_notices SET state=?,due=?,attempts=attempts+?
                          WHERE job=?""", (state, due, int(not rate_limited), row["job"]))
        return True

    def run(self):
        while not self.stopping.is_set():
            try:
                delivered = self.deliver()
            except Exception as error:
                LOG.warning("publication_notice_step_failed type=%s", type(error).__name__)
                delivered = False
            try:
                worked = self.tick() or delivered
            except Exception as error:
                LOG.warning("telegram_publication_step_failed type=%s", type(error).__name__)
                worked = False
                self.stopping.wait(2)
            if worked:
                self.stopping.wait(0.15)
            else:
                self.wake.wait(0.8)
                self.wake.clear()


def notification(result):
    status = result["status"]
    heading = {
        "done": "Набор создан.",
        "review": "Требуется сверка с Telegram. Не запускайте создание повторно.",
        "failed": "Не удалось завершить создание набора.",
        "cancelled": "Создание набора остановлено.",
    }[status]
    if result["reason"] in ("publication_name", "publication_taken"):
        heading = "Имя занято или недопустимо. Выберите другое короткое имя в редакторе."
    lines = [heading, result["title"], f'Подтверждено: {result["sent"]} из {result["total"]}.']
    lines.extend(part["url"] for part in result["parts"])
    if status == "done":
        lines.append("Привязки эмодзи можно изменить через @Stickers.")
    return "\n".join(lines)
