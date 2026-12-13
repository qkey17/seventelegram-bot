"""Bound Telegram ingress and penalize repeated rapid cancellation."""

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
    rapid_cancel_burst: int = 4
    rapid_cancel_refill_seconds: float = 30
    rapid_cancel_age_seconds: float = 30

    def __post_init__(self):
        for key, value in vars(self).items():
            if key.endswith("_seconds"):
                if not isfinite(value) or not 0.05 <= value <= 3600:
                    raise ValueError("Invalid public traffic interval")
            elif type(value) is not int or not 1 <= value <= (32768 if key == "users" else 64):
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
        self.incoming = OrderedDict()
        self.callbacks_by_user = OrderedDict()
        self.rapid_cancels = OrderedDict()

    @staticmethod
    def _expire(table, now, interval):
        while table and now - next(iter(table.values()))[0] >= interval:
            table.popitem(last=False)

    def update(self, owner, callback=False):
        now = self.clock()
        options = self.settings
        lane = self.callbacks if callback else self.messages
        users = self.callbacks_by_user if callback else self.incoming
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
        users[owner] = now, bucket
        users.move_to_end(owner)
        return True

    def allows_start(self, owner):
        now = self.clock()
        options = self.settings
        self._expire(self.rapid_cancels, now, options.rapid_cancel_burst * options.rapid_cancel_refill_seconds)
        entry = self.rapid_cancels.get(owner)
        # If the abuse ledger is saturated, admit no new identities until an entry expires.
        return entry[1].available(now) if entry else len(self.rapid_cancels) < options.users

    def cancelled(self, owner, age):
        options = self.settings
        if age >= options.rapid_cancel_age_seconds:
            return
        now = self.clock()
        self._expire(self.rapid_cancels, now, options.rapid_cancel_burst * options.rapid_cancel_refill_seconds)
        entry = self.rapid_cancels.get(owner)
        if entry is None and len(self.rapid_cancels) >= options.users:
            # Preserve existing penalties while bounding memory.
            return
        bucket = entry[1] if entry else Bucket(options.rapid_cancel_burst, options.rapid_cancel_refill_seconds, now)
        bucket.available(now)
        bucket.tokens = max(0, bucket.tokens - 1)
        self.rapid_cancels[owner] = now, bucket
        self.rapid_cancels.move_to_end(owner)
