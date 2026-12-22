import json
import os
import tempfile
import unittest

from emotion import Engine, Event
from emotion.store import Store, pseudonym


class StoreTests(unittest.TestCase):
    def test_atomic_write_mode_and_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            store = Store(path)
            snapshot = {"schema": 1, "S": 0.2, "states": {}}
            self.assertTrue(store.save(snapshot))
            self.assertTrue(os.path.exists(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            loaded = store.load()
            self.assertEqual(loaded["S"], 0.2)
            self.assertEqual(loaded["schema"], 1)
            leftovers = [name for name in os.listdir(directory) if name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_bad_file_returns_new_install(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not-json")
            self.assertIsNone(Store(path).load())

    def test_schema_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"S": 0.3, "W": 0.5, "J": 0.6, "clock": 1000}, handle)
            data = Store(path).load()
            self.assertEqual(data["schema"], 1)
            self.assertAlmostEqual(data["states"]["default"]["S"], 0.3)

    def test_ttl(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            store = Store(path, ttl_seconds=10)
            store.save({"schema": 1})
            os.utime(path, (0, 0))
            self.assertIsNone(store.load(now_ms=20_000))

    def test_hmac_pseudonyms_are_channel_scoped_and_not_plaintext(self):
        left = pseudonym("c1", "alice")
        right = pseudonym("c2", "alice")
        self.assertNotEqual(left, right)
        self.assertNotIn("alice", left)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            store = Store(path)
            snapshot = {
                "schema": 1,
                "relations": {store.pseudonym("c1", "alice"): {"last_seen": 1000}},
                "states": {},
            }
            store.save(snapshot)
            with open(path, encoding="utf-8") as handle:
                raw = handle.read()
            self.assertNotIn("alice", raw)

    def test_forget_removes_relation_events_and_revokes_render(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            engine = Engine(clock=lambda: 0, store_path=path)
            engine.seed_relation("c", "A", quota=1, permits={"irony": True})
            engine.observe(Event("c", "A", "你这旧梗真老", at=60_000, target="bot", topic="m"))
            engine.render(engine.last_observation)
            self.assertTrue(engine.forget("c", "A"))
            snapshot = engine.snapshot()
            self.assertEqual(snapshot["relations"], {})
            self.assertEqual(snapshot["recent"], [])
            self.assertFalse(engine.is_permitted("c", "A", "irony"))


if __name__ == "__main__":
    unittest.main()

