"""Bounded, in-memory rate policy for the public bot."""

from collections import OrderedDict
from dataclasses import dataclass
from math import isfinite
from time import monotonic


@dataclass(frozen=True)
class TrafficLimits:
    users: int = 8192
    updates_per_user: int = 10
    update_user_seconds: float = 2
    update_burst: int = 32
    update_seconds: float = 0.2
    callback_burst: int = 12
    callback_seconds: float = 0.5
    starts_burst: int = 6
    start_seconds: float = 12
    set_burst: int = 2
    set_seconds: float = 90
    user_start_seconds: float = 60
    user_set_seconds: float = 300
    duplicate_seconds: float = 180
    active_sets: int = 2

    def __post_init__(self):
        for key, value in vars(self).items():
            if key.endswith("_seconds"):
                if not isfinite(value) or not 0.05 <= value <= 3600:
                    raise ValueError("Invalid public traffic interval")
            elif not isinstance(value, int) or not 1 <= value <= (32768 if key == "users" else 64):
                raise ValueError("Invalid public traffic capacity")


class Bucket:
    def __init__(self, capacity, seconds, now):
        self.capacity, self.seconds = capacity, seconds
        self.tokens, self.updated = capacity, now

    def available(self, now):
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) / self.seconds)
        self.updated = now
        return self.tokens >= 1


class Traffic:
    def __init__(self, settings, clock=monotonic):
        self.settings, self.clock = settings, clock
        now = clock()
        self.messages = Bucket(settings.update_burst, settings.update_seconds, now)
        self.callbacks = Bucket(settings.callback_burst, settings.callback_seconds, now)
        self.starts = Bucket(settings.starts_burst, settings.start_seconds, now)
        self.sets = Bucket(settings.set_burst, settings.set_seconds, now)
        self.incoming = OrderedDict()
        self.cancellations = OrderedDict()
        self.jobs = OrderedDict()
        self.job_ttl = max(settings.user_start_seconds, settings.user_set_seconds, settings.duplicate_seconds)

    def _expire(self, table, now, interval):
        while table and now - next(iter(table.values()))[0] >= interval:
            table.popitem(last=False)

    def update(self, owner, callback=False):
        now = self.clock()
        options = self.settings
        lane = self.callbacks if callback else self.messages
        users = self.cancellations if callback else self.incoming
        if not lane.available(now):
            return False
        self._expire(users, now, options.updates_per_user * options.update_user_seconds)
        entry = users.get(owner)
        if entry is None and len(users) >= options.users:
            return False
        bucket = entry[1] if entry else Bucket(options.updates_per_user, options.update_user_seconds, now)
        if not bucket.available(now):
            return False
        bucket.tokens -= 1
        lane.tokens -= 1
        users[owner] = (now, bucket)
        users.move_to_end(owner)
        return True

    def submit(self, owner, target, active_sets):
        """Return a stable rejection code or charge an accepted attempt."""
        now = self.clock()
        options = self.settings
        is_set = target.kind == "set"
        self._expire(self.jobs, now, self.job_ttl)
        entry = self.jobs.get(owner)
        last_set = float("-inf")
        if entry:
            previous, last_set, previous_target = entry
            if previous_target == target and now - previous < options.duplicate_seconds:
                return "repeat_limited"
            if now - previous < options.user_start_seconds or is_set and now - last_set < options.user_set_seconds:
                return "rate_limited"
        elif len(self.jobs) >= options.users:
            return "queue_full"
        if is_set and (active_sets >= options.active_sets or not self.sets.available(now)):
            return "sets_busy"
        if not self.starts.available(now):
            return "queue_full"
        self.starts.tokens -= 1
        if is_set:
            self.sets.tokens -= 1
        self.jobs[owner] = (now, now if is_set else last_set, target)
        self.jobs.move_to_end(owner)
        return None
