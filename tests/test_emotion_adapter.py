# -*- coding: utf-8 -*-
import os
import tempfile
import unittest
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.bus import EventBus
from core.scheduler import Scheduler
from plugins.emotion import EmotionPlugin


class FakeContext:
    def __init__(self, data_dir):
        values = {
            'app.data_dir': data_dir,
            'emotion': {'enabled': True, 'file': 'emotion.json'},
            'onebot.self_id': 12345,
        }
        self.config = type('ConfigStub', (), {'get': lambda _self, key, default=None: values.get(key, default)})()
        self.bus = EventBus()
        self.scheduler = Scheduler()
        self.services = {}

    def provide(self, name, obj):
        self.services[name] = obj

    def unprovide(self, name):
        self.services.pop(name, None)

    def get(self, name, default=None):
        return self.services.get(name, default)


class EmotionAdapterTests(unittest.TestCase):
    def test_event_mapping_uses_scoped_channel_and_ms_timestamp(self):
        event = EmotionPlugin._event({
            'kind': 'group', 'group_id': 88, 'user_id': 7,
            'text': '你好', 'time': 1700000000,
            'at_me': True, 'message_id': 99,
        })
        self.assertEqual(event.channel, 'group:88')
        self.assertEqual(event.author, '7')
        self.assertEqual(event.at, 1700000000000.0)
        self.assertTrue(event.mention_bot)
        self.assertEqual(event.chain, '99')

    def test_observe_render_and_finish_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = FakeContext(tmp)
            plugin = EmotionPlugin(ctx)
            plugin.setup()
            payload = {
                'kind': 'private', 'user_id': 7, 'text': '今天好累啊',
                'time': 1700000000,
            }
            plugin.on_message(payload)
            prompt = plugin.prompt_block(payload)
            self.assertTrue(prompt)
            self.assertIn('以平常身份回应当前发言', prompt)
            self.assertIn('_emotion_plan_key', payload)
            plugin.finish_payload(payload, sent=True)
            self.assertNotIn('_emotion_plan_key', payload)
            self.assertIsNotNone(plugin.engine.last_record)
            plugin.teardown()
            self.assertTrue(os.path.exists(os.path.join(tmp, 'emotion.json')))


if __name__ == '__main__':
    unittest.main()
