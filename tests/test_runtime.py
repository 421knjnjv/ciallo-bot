"""内核回归测试，可直接执行。"""
import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import loader
from core.bus import EventBus
from core.context import AppContext
from core.scheduler import Scheduler


class RuntimeTests(unittest.TestCase):
    def test_filter(self):
        with patch.object(loader, 'discover', return_value=['a', 'b']), \
                patch.object(loader, 'load_plugin') as load:
            loader.load_all(None, '.', only=set())
            load.assert_not_called()
            loader.load_all(None, '.', only={'a'}, disabled={'a'})
            load.assert_not_called()
            loader.load_all(None, '.', disabled={'a'})
            load.assert_called_once_with(None, 'b', '.')

    def test_route(self):
        ctx = AppContext('unused')
        ctx.register_command('/a', str, 'old')
        ctx.register_command('/a b', str, 'new')
        self.assertEqual(ctx.match_command('/a b  c')[::2], ('/a b', 'c'))
        self.assertEqual(ctx.match_command('/ab')[0], None)
        ctx.register_command('/a', int, 'new')
        ctx.unregister_command('/a', plugin='old')
        self.assertIs(ctx.match_command('/a')[1]['handler'], int)
        ctx.unregister_plugin_commands('new')
        self.assertIsNone(ctx.match_command('/a b')[0])

    def test_snapshot(self):
        bus = EventBus()
        off = bus.on('e', str)
        bus.on('e', str)
        bus.on('e', lambda _: off(), priority=1)
        self.assertEqual(bus.emit('e', 1), ['1', '1'])
        self.assertEqual(bus.emit('e', 2), ['2'])

    def test_queue_and_restart(self):
        scheduler = Scheduler(workers=1)
        entered, release, done = (threading.Event() for _ in range(3))
        calls = []
        def block():
            entered.set()
            release.wait(3)
        scheduler.add('block', 60, block, True)
        scheduler.add('removed', 60, lambda: calls.append(1), True)
        scheduler.add('end', 60, done.set, True)
        scheduler.start()
        try:
            self.assertTrue(entered.wait(2))
            scheduler.remove('removed')
            release.set()
            self.assertTrue(done.wait(2))
            self.assertEqual(calls, [])
        finally:
            release.set()
            scheduler.stop(wait=True)
        done.clear()
        scheduler.add('new', 60, done.set, True)
        scheduler.start()
        try:
            self.assertTrue(done.wait(2))
        finally:
            scheduler.stop(wait=True)


if __name__ == '__main__':
    unittest.main()
