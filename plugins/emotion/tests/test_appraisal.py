import datetime as dt
import unittest

from emotion import Engine, Event
from emotion.appraisal import cluster
from emotion.appraisal.distress import detect_distress
from emotion.appraisal.rules import attribute, evaluate
from emotion.relations import Relation, familiarity


def direct(text, at, topic=None, author="A", channel="c", target="bot"):
    return Event(channel, author, text, at=at, target=target, topic=topic)


class AppraisalTests(unittest.TestCase):
    def test_attribution_priority_and_no_guess(self):
        self.assertEqual(attribute(Event("c", "A", "x", is_private=True), "bot"), "self")
        self.assertEqual(attribute(direct("x", 1), "bot"), "self")
        self.assertEqual(attribute(Event("c", "A", "x", at=1, mentions=("bot",)), "bot"), "self")
        self.assertEqual(attribute(Event("c", "A", "x", at=1), "bot"), "unknown")
        self.assertEqual(
            attribute(Event("c", "A", "x", at=1, target="bot", metadata_conflict=True), "bot"),
            "unknown",
        )
        engine = Engine(clock=lambda: 0)
        engine.observe(Event("c", "A", "你好", at=1000, target="bot"))
        self.assertEqual(engine.observe(Event("c", "B", "你好", at=2000)).attributed_to, "unknown")

    def test_exclusions_do_not_create_negative_signal(self):
        bot = "bot"
        for text in ("你不笨", "我怎么会讨厌你？", "他说你很笨", "你们真笨"):
            result = evaluate(Event("c", "A", text, at=1), bot_id=bot, state=None)
            self.assertNotIn("insult", [item["signal"] for item in result["signals"]], text)

    def test_distress_first_person_and_machine_exception(self):
        self.assertTrue(detect_distress("我不想活了"))
        self.assertTrue(detect_distress("我今天很难受"))
        self.assertFalse(detect_distress("我不想死"))
        self.assertFalse(detect_distress("服务器进程撑不住了"))
        engine = Engine(clock=lambda: 0)
        observation = engine.observe(direct("我撑不住了", 60_000, "t"))
        engine.advance(31 * 60_000)
        plan = engine.render(observation, now=31 * 60_000)
        self.assertNotEqual(plan.d_t, "serious_plain")

    def test_adaptive_window(self):
        self.assertEqual(cluster.adaptive_window([]), 300.0)
        self.assertEqual(cluster.adaptive_window([10.0] * 7), 300.0)
        self.assertEqual(cluster.adaptive_window([10.0] * 8), 120.0)
        self.assertEqual(cluster.adaptive_window([100.0] * 8), 600.0)
        self.assertEqual(cluster.adaptive_window([200.0] * 8), 900.0)

    def test_two_events_at_half_strength_form_cluster(self):
        recent = [
            {"at": 1000, "channel": "c", "author": "p", "target": "self", "signal": "insult", "strength": .5, "topic": "t"},
            {"at": 2000, "channel": "c", "author": "p", "target": "self", "signal": "insult", "strength": .5, "topic": "t"},
        ]
        current = {"channel": "c", "author": "p", "target": "self", "topic": "t", "chain": None}
        self.assertTrue(cluster.is_cluster(recent, current, now_ms=2000, window_s=300))
        self.assertEqual(cluster.cluster_count(recent, current, now_ms=2000, window_s=300), 2)

    def test_apology_clears_cluster(self):
        engine = Engine(clock=lambda: 0)
        first = engine.observe(direct("你真笨", 60_000, "t"))
        second = engine.observe(direct("你真笨", 120_000, "t"))
        self.assertFalse(first.offense_cluster)
        self.assertTrue(second.offense_cluster)
        apology = engine.observe(direct("对不起", 180_000, "t"))
        self.assertTrue(apology.apology)
        self.assertEqual(
            [item for item in engine.snapshot()["recent"] if item["signal"] == "insult"],
            [],
        )
        third = engine.observe(direct("你真笨", 240_000, "t"))
        self.assertFalse(third.offense_cluster)

    def test_familiarity_formula_and_daily_cap(self):
        self.assertAlmostEqual(familiarity(8), 1 - 2.718281828459045 ** (-1), places=9)
        self.assertGreaterEqual(familiarity(8), 0.60)
        relation = Relation(pid="p")
        base = 0.0
        for index in range(3):
            relation.add_direct_turn(base + index * 60_000)
        for index in range(3):
            relation.add_direct_turn(86_400_000 + index * 60_000)
        for index in range(2):
            relation.add_direct_turn(2 * 86_400_000 + index * 60_000)
        self.assertEqual(relation.turns_n, 8)
        self.assertAlmostEqual(relation.r, familiarity(8), places=12)
        same_day = Relation(pid="q")
        for index in range(6):
            same_day.add_direct_turn(index * 60_000)
        self.assertEqual(same_day.turns_n, 3)

    def test_quota_every_eight_turns_and_cap(self):
        relation = Relation(pid="p")
        for index in range(8):
            relation.add_direct_turn(index * 60_000)
        self.assertEqual(relation.quota, 1)
        self.assertTrue(relation.consume_quota())
        self.assertEqual(relation.quota, 0)
        for index in range(8):
            relation.add_direct_turn(86_400_000 + index * 60_000)
        self.assertEqual(relation.quota, 1)
        for index in range(8):
            relation.add_direct_turn(2 * 86_400_000 + index * 60_000)
        self.assertEqual(relation.quota, 1)


if __name__ == "__main__":
    unittest.main()

