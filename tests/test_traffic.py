from dataclasses import replace
from types import SimpleNamespace
import unittest

from telegram.ext import ApplicationHandlerStop

from bot.access import AccessPolicy
from jobs.traffic import Traffic, TrafficLimits
from seven_tv.api import Target


ONE = Target("emote", "01HFBXR8GG0003CV8WEE0DKACP")
OTHER = Target("emote", "01G6REDHHR00068806HB3KD81P")
SET = Target("set", "01GBR7BNWR0003SYPQPW4C8XPC")


class TrafficTests(unittest.TestCase):
    def setUp(self):
        self.now = 0

    def policy(self, **values):
        return Traffic(replace(TrafficLimits(), **values), lambda: self.now)

    def test_cancel_does_not_refund_submission_or_set_cooldown(self):
        gate = self.policy()
        self.assertIsNone(gate.submit(7, SET, 0))
        self.now = 15
        # Active set count already returned to zero on cancellation.
        self.assertEqual(gate.submit(7, SET, 0), "repeat_limited")
        self.assertEqual(gate.submit(7, ONE, 0), "rate_limited")
        self.now = 70
        self.assertIsNone(gate.submit(7, ONE, 0))
        self.now = 230
        self.assertEqual(gate.submit(7, SET, 0), "rate_limited")
        self.now = 301
        self.assertIsNone(gate.submit(7, SET, 0))

    def test_queue_flood_by_multiple_actors_and_reserved_set_slots(self):
        gate = self.policy(starts_burst=2, active_sets=1)
        self.assertEqual(gate.submit(1, SET, 1), "sets_busy")
        self.assertIsNone(gate.submit(1, SET, 0))
        self.assertIsNone(gate.submit(2, OTHER, 1))
        self.assertEqual(gate.submit(3, ONE, 1), "queue_full")
        self.now = 12
        self.assertIsNone(gate.submit(3, ONE, 1))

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
        for settings in ({"users": 0}, {"start_seconds": float("nan")}, {"active_sets": 500}):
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
