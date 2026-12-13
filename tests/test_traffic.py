from dataclasses import replace
from types import SimpleNamespace
import unittest

from telegram.ext import ApplicationHandlerStop

from bot.access import AccessPolicy
from jobs.traffic import Traffic, TrafficLimits


class TrafficTests(unittest.TestCase):
    def setUp(self):
        self.now = 0

    def policy(self, **values):
        return Traffic(replace(TrafficLimits(), **values), lambda: self.now)

    def test_only_repeated_rapid_cancellations_trigger_start_limit(self):
        gate = self.policy()
        for _ in range(12):
            self.assertTrue(gate.allows_start(7))
            gate.cancelled(7, 30)
        for _ in range(4):
            self.assertTrue(gate.allows_start(7))
            gate.cancelled(7, 1)
        self.assertFalse(gate.allows_start(7))
        self.assertTrue(gate.allows_start(8))
        self.now = 30
        self.assertTrue(gate.allows_start(7))

    def test_cancel_identity_memory_is_bounded(self):
        gate = self.policy(users=2)
        for owner in range(10):
            gate.cancelled(owner, 1)
        self.assertEqual(len(gate.rapid_cancels), 2)
        self.assertFalse(gate.allows_start(3))
        self.now = 121
        self.assertTrue(gate.allows_start(3))

    def test_bounded_identity_tables_and_separate_callback_capacity(self):
        gate = self.policy(users=2, updates_per_user=2)
        self.assertTrue(gate.update(1))
        self.assertTrue(gate.update(1))
        self.assertFalse(gate.update(1))
        self.assertTrue(gate.update(2))
        self.assertFalse(gate.update(3))
        self.assertTrue(gate.update(1, callback=True))
        self.now = 5
        self.assertTrue(gate.update(3))
        self.assertLessEqual(len(gate.incoming), 2)

    def test_invalid_configuration(self):
        for settings in ({"users": 0}, {"rapid_cancel_refill_seconds": float("nan")}, {"rapid_cancel_burst": 500}):
            with self.assertRaises(ValueError):
                self.policy(**settings)


class PublicPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_guard_refuses_all_nonprivate_updates(self):
        access = AccessPolicy("public", frozenset())
        user = SimpleNamespace(id=7, is_bot=False)
        for chat_type in ("group", "supergroup", "channel"):
            for callback in (None, object()):
                update = SimpleNamespace(effective_user=user,
                                         effective_chat=SimpleNamespace(id=7, type=chat_type),
                                         callback_query=callback)
                with self.assertRaises(ApplicationHandlerStop):
                    await access.guard(update, None)
        with self.assertRaises(ApplicationHandlerStop):
            await access.guard(SimpleNamespace(effective_user=user,
                                               effective_chat=SimpleNamespace(id=8, type="private")), None)
        await access.guard(SimpleNamespace(effective_user=user,
                                          effective_chat=SimpleNamespace(id=7, type="private")), None)
