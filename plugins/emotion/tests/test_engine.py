import unittest

import emotion.engine as engine_module
from emotion import Engine, Event, Observation
from emotion.config import HMAC_SECRET
from emotion.readout import select_readout


def direct(text, at, topic=None, author="A", channel="c", target="bot"):
    return Event(channel, author, text, at=at, target=target, topic=topic)


def seeded_engine():
    engine = Engine(clock=lambda: 0)
    engine.seed_relation(
        "c", "A", turns=8, quota=1, permits={"irony": True, "tsundere": True}
    )
    return engine


class TrajectoryTests(unittest.TestCase):
    def assert_state(self, state, expected):
        for key, value in zip(("S", "W", "J"), expected):
            self.assertAlmostEqual(state[key], value, delta=1e-3)

    def test_spec_7_3_four_trajectories(self):
        ordinary = seeded_engine()
        plan = ordinary.render(ordinary.observe(direct("你好", 60_000, "t")))
        self.assert_state(ordinary.snapshot(), (0.200, 0.450, 0.450))
        self.assertAlmostEqual(plan.g, 0.750, delta=1e-3)
        self.assertEqual(plan.d_t, "daily_plain")

        offense = seeded_engine()
        first = offense.render(offense.observe(direct("你真笨", 60_000, "t")))
        second_obs = offense.observe(direct("你真笨", 120_000, "t"))
        second = offense.render(second_obs)
        self.assertEqual(first.operator, "plain")
        self.assert_state(offense.snapshot(), (0.434, 0.450, 0.450))
        self.assertAlmostEqual(second.g, 0.516, delta=1e-3)
        self.assertEqual(second.operator, "restrained")

        meme = seeded_engine()
        meme.render(meme.observe(direct("你这旧梗真老", 60_000, "m")))
        plan = meme.render(meme.observe(direct("你这旧梗真老", 120_000, "m")))
        self.assert_state(meme.snapshot(), (0.267, 0.450, 0.450))
        self.assertAlmostEqual(plan.g, 0.683, delta=1e-3)
        self.assertEqual(plan.operator, "irony")

        tsundere = seeded_engine()
        observation = tsundere.observe(direct("谢谢，特意备了校对表", 60_000, "h"))
        tsundere.advance(120_000)
        plan = tsundere.render(observation, now=120_000)
        self.assert_state(tsundere.snapshot(), (0.238, 0.549, 0.450))
        self.assertAlmostEqual(plan.g, 0.712, delta=1e-3)
        self.assertEqual(plan.operator, "tsundere")

    def test_spec_7_4_repair_trajectory(self):
        engine = seeded_engine()
        engine.observe(direct("你真笨", 60_000, "t"))
        engine.observe(direct("你真笨", 120_000, "t"))
        mediator = engine.observe(direct("先别争", 180_000, "t", author="B", target=None))
        plan = engine.render(mediator)
        self.assert_state(engine.snapshot(), (0.324, 0.490, 0.530))
        self.assertAlmostEqual(plan.g, 0.706, delta=1e-3)

        plus_two = engine.observe(direct("第二条我看过了", 300_000, "t"))
        plan_two = engine.render(plus_two)
        self.assertAlmostEqual(engine.snapshot()["S"], 0.315, delta=1e-3)
        self.assertEqual(plan_two.d_t, "repair_plain")

        plus_four = engine.observe(direct("第三条我也看了", 420_000, "t"))
        plan_four = engine.render(plus_four)
        self.assertAlmostEqual(engine.snapshot()["S"], 0.306, delta=1e-3)
        self.assertEqual(plan_four.d_t, "repair_plain")

        third = engine.observe(direct("第四条我也看了", 540_000, "t"))
        self.assertEqual(engine.render(third).d_t, "daily_plain")

    def test_quota_not_spent_by_restrained(self):
        engine = seeded_engine()
        engine.observe(direct("你真笨", 60_000, "t"))
        plan = engine.render(engine.observe(direct("你真笨", 120_000, "t")))
        self.assertEqual(plan.operator, "restrained")
        relation = engine._relation("c", "A", create=False)
        self.assertEqual(relation.quota, 1)


class ReadoutTests(unittest.TestCase):
    def test_six_tiers_and_short_circuit_order(self):
        baseline = {"S": 0.20, "W": 0.45, "J": 0.45, "protect_until": 0.0}
        self.assertEqual(
            select_readout(baseline, Observation(attributed_to="unknown")).d_t,
            "serious_plain",
        )
        self.assertEqual(
            select_readout(
                baseline,
                Observation(attributed_to="self", repair=True),
            ).d_t,
            "repair_plain",
        )
        restrained_obs = Observation(
            attributed_to="self", current_offense=True, offense_cluster=True
        )
        self.assertEqual(
            select_readout({"S": .40, "W": .45, "J": .45}, restrained_obs).d_t,
            "restrained",
        )
        tease_obs = Observation(
            attributed_to="self",
            signals=[{"signal": "tease", "strength": 1.0}],
            tease_cluster=True,
            meme_confirmed=True,
        )
        self.assertEqual(
            select_readout(
                baseline,
                tease_obs,
                permits={"irony": True, "tsundere": False},
                familiar=.632,
                quota=1,
            ).d_t,
            "irony",
        )
        self.assertEqual(
            select_readout(
                {"S": .20, "W": .55, "J": .45},
                Observation(
                    attributed_to="self",
                    signals=[{"signal": "tease", "strength": 1.0}],
                    help_available=True,
                ),
                permits={"irony": False, "tsundere": True},
                familiar=.632,
                quota=1,
            ).d_t,
            "tsundere",
        )
        self.assertEqual(select_readout(baseline, Observation(attributed_to="self")).d_t, "daily_plain")

        both = Observation(
            attributed_to="self", repair=True, current_offense=True, offense_cluster=True
        )
        self.assertEqual(select_readout({"S": .5, "W": .45, "J": .45}, both).d_t, "repair_plain")
        distressed = Observation(
            attributed_to="self", distress=True, current_offense=True, offense_cluster=True
        )
        self.assertEqual(select_readout({"S": .5, "W": .45, "J": .45}, distressed).d_t, "serious_plain")

    def test_revoke_takes_effect_on_next_render_and_finish(self):
        engine = seeded_engine()
        engine.observe(direct("你这旧梗真老", 60_000, "m"))
        plan = engine.render(engine.observe(direct("你这旧梗真老", 120_000, "m")))
        self.assertEqual(plan.operator, "irony")
        engine.revoke_permit("c", "A", "irony")
        self.assertEqual(engine.render(engine.last_observation).d_t, "daily_plain")
        queued = engine.render(engine.last_observation)
        self.assertEqual(engine.finish(queued).operator, "plain")

    def test_warmth_only_affects_daily_micro_light(self):
        engine = Engine(clock=lambda: 0)
        engine.observe(direct("接梗", 60_000, "g2", channel="g2"))
        engine.observe(direct("你好", 60_000, "g1", channel="g1"))
        plan = engine.render(engine.last_observation)
        self.assertTrue(plan.micro)
        self.assertFalse(plan.light)
        self.assertEqual(plan.tone, "micro_light")

    def test_p_is_bounded_and_weekly_snapshot_contains_only_p(self):
        engine = Engine(clock=lambda: 0)
        self.assertEqual(engine.set_p(0.5), 0.03)
        self.assertEqual(engine.set_p(-0.5), -0.03)
        self.assertEqual(engine.weekly_snapshot(), {"p": -0.03})


class ReliabilityTests(unittest.TestCase):
    def test_appraisal_failure_degrades_to_serious_plain(self):
        engine = Engine(clock=lambda: 0)
        original = engine_module.rules.evaluate
        try:
            engine_module.rules.evaluate = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom"))
            observation = engine.observe(direct("谢谢", 60_000, "t"))
        finally:
            engine_module.rules.evaluate = original
        self.assertTrue(observation.failed)
        plan = engine.render(observation)
        self.assertEqual(plan.d_t, "serious_plain")
        self.assertEqual(plan.operator, "plain")

    def test_write_failure_keeps_memory_and_counts_errors(self):
        class BrokenStore:
            secret = HMAC_SECRET

            def load(self, now_ms=None):
                return None

            def pseudonym(self, channel, user):
                from emotion.store import pseudonym
                return pseudonym(channel, user, self.secret)

            def save(self, snapshot):
                raise OSError("disk full")

        engine = Engine(clock=lambda: 0, store=BrokenStore())
        observation = engine.observe(direct("你真笨", 60_000, "t"))
        plan = engine.render(observation)
        self.assertFalse(observation.failed)
        self.assertAlmostEqual(engine.snapshot()["S"], 0.34, places=6)
        self.assertEqual(plan.d_t, "daily_plain")
        self.assertGreaterEqual(engine.snapshot()["counters"]["errors"], 1)
        engine.finish(plan)
        self.assertGreaterEqual(engine.snapshot()["counters"]["errors"], 2)

    def test_replay_nineteen_events_three_identical_hashes(self):
        events = []
        texts = ["你好", "谢谢", "你真笨", "你对得起我", "接梗", "今天怎么样", "抱歉"]
        for index in range(19):
            text = texts[index % len(texts)]
            events.append(
                direct(
                    text,
                    (index + 1) * 60_000,
                    "topic-%d" % (index % 3),
                    author="U%d" % (index % 2),
                    channel="c" if index % 4 else "d",
                )
            )
        result = Engine(clock=lambda: 0).replay(events, seed=7, runs=3)
        self.assertTrue(result["identical"])
        self.assertEqual(len(result["hashes"]), 3)
        self.assertEqual(len(set(result["hashes"])), 1)


if __name__ == "__main__":
    unittest.main()

