"""Fail-closed access policy for all Telegram updates."""

from dataclasses import dataclass
import os
import re

from telegram.ext import ApplicationHandlerStop

@dataclass(frozen=True)
class AccessPolicy:
    mode: str
    user_ids: frozenset[int]

    @classmethod
    def from_env(cls):
        mode = os.getenv("TG7_ACCESS_MODE", "allowlist")
        raw = os.getenv("TG7_ALLOWED_USER_IDS", "")
        if mode == "public" and not raw:
            return cls(mode, frozenset())
        if mode != "allowlist" or not re.fullmatch(r"[1-9][0-9]{0,15}(?:,[1-9][0-9]{0,15}){0,63}", raw):
            raise ValueError("Configure TG7_ACCESS_MODE and a valid TG7_ALLOWED_USER_IDS")
        ids = [int(value) for value in raw.split(",")]
        if len(ids) != len(set(ids)) or any(value >= 2**52 for value in ids):
            raise ValueError("Invalid TG7_ALLOWED_USER_IDS")
        return cls(mode, frozenset(ids))

    async def guard(self, update, _context):
        user, chat = update.effective_user, update.effective_chat
        if (user is None or user.is_bot or chat is None or chat.type != "private"
                or chat.id != user.id or (self.mode != "public" and user.id not in self.user_ids)):
            raise ApplicationHandlerStop
