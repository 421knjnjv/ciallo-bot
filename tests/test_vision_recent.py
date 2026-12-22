# -*- coding: utf-8 -*-
"""识图素材补挂回归：handled 图片缓存、无关键词追问补挂、gate_rejected 缓存、不同用户隔离。"""
import json
import logging
import os
import re
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.config import Config
from core.context import AppContext
from plugins.onebot import OneBotPlugin
from plugins.forward import ForwardPlugin
from plugins.vision import VisionPlugin
from plugins.persona import PersonaPlugin
from plugins.meme import MemePlugin
from plugins.memory import MemoryService
from plugins.quality import Quality

PNG = 'base64://iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
PNG2 = 'base64://iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGP8z8DAwMDAxMDAwMDAAAANHQEDasKb6QAAAABJRU5ErkJggg=='
PNG3 = 'base64://iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGNk+M/AwMDAxMDAwMDAAAAMHgEDBINhkwAAAABJRU5ErkJggg=='


def text(value):
    return {'type': 'text', 'data': {'text': value}}


def image(url=PNG, **extra):
    data = {'url': url}
    data.update(extra)
    return {'type': 'image', 'data': data}


def sticker(url=PNG):
    return {'type': 'image', 'data': {'url': url, 'sub_type': 1, 'summary': '[动画表情]'}}


def fwd(mid):
    return {'type': 'forward', 'data': {'id': mid}}


def at_bot():
    return {'type': 'at', 'data': {'qq': '99'}}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append('%s %s' % (record.name, self.format(record)))

    def media(self, stage=None):
        out = []
        for line in self.lines:
            match = re.match(r'^ciallo\.media media\.([a-z]+)(?: (.*))?$', line)
            if not match:
                continue
            if stage and match.group(1) != stage:
                continue
            fields = {}
            for part in (match.group(2) or '').split(' '):
                if '=' in part:
                    key, value = part.split('=', 1)
                    fields[key] = value
            out.append((match.group(1), fields))
        return out


class Gateway:
    def __init__(self):
        self.calls = []
        self.records = {}
        self.quotes = {}
        self.image_response = {'status': 'ok', 'data': {'url': PNG}}

    def call(self, action, payload):
        self.calls.append((action, payload))
        if action == 'get_forward_msg':
            key = payload.get('message_id') or payload.get('id')
            value = self.records.get(key)
            return value if value is not None else {'status': 'failed', 'retcode': 100}
        if action == 'get_msg':
            return {'status': 'ok', 'data': self.quotes.get(payload['message_id'], {})}
        if action == 'get_image':
            return self.image_response
        return {'status': 'ok', 'data': {'nickname': '测试角色甲'}}


class RecentMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        memes = os.path.join(self.tmp.name, 'memes', '开心')
        os.makedirs(memes)
        with open(os.path.join(memes, 'a.jpg'), 'wb') as handle:
            handle.write(b'\xff\xd8\xff\xd9')
        cfg = Config(os.path.join(self.tmp.name, 'cfg.json'), {})
        for key, value in {
            'app.data_dir': self.tmp.name,
            'onebot.receive': False,
            'onebot.self_id': 99,
            'persona.owner': 1,
            'persona.groups': [7],
            'persona.names': ['测试角色甲'],
            'persona.reply_delay': 0.02,
            'persona.mention_delay': 0.02,
            'persona.max_delay': 0.05,
            'persona.media_window': 180,
            'quality.groups': {'7': {'threshold': 0.05, 'bonus': 0.0, 'cooldown': 0}},
            'meme.dir': os.path.join(self.tmp.name, 'memes'),
            'meme.group_sticker_chance': 1.0,
            'meme.group_cooldown': 0,
            'guard.log': os.path.join(self.tmp.name, 'guard.jsonl'),
            'observer.log': os.path.join(self.tmp.name, 'observer.jsonl'),
        }.items():
            cfg.set(key, value)
        self.ctx = AppContext(cfg)
        self.gateway = Gateway()
        self.seen = []
        self.prompts = []
        self.sent = []
        self.ctx.provide('llm:raw', self.raw)
        self.onebot = OneBotPlugin(self.ctx)
        self.onebot.setup()
        self.addCleanup(self.onebot.teardown)
        self.onebot.client = self.gateway
        self.ctx.provide('onebot', self.gateway)
        self.ctx.provide('llm', lambda messages, **kw: self.prompts.append(messages) or '看到了')
        self.ctx.provide('sender', lambda payload, body: self.sent.append(body) or
                         {'status': 'ok', 'data': {'message_id': 1}})
        self.vision = VisionPlugin(self.ctx)
        self.vision.setup()
        self.forward = ForwardPlugin(self.ctx)
        self.forward.setup()
        self.memory = MemoryService(self.tmp.name)
        self.addCleanup(self.memory.close)
        self.ctx.provide('memory', self.memory)
        quality = Quality(os.path.join(self.tmp.name, 'q.json'),
                          profiles={'7': {'threshold': 0.05, 'bonus': 0.0, 'cooldown': 0}})
        self.ctx.provide('quality', quality)
        self.persona = PersonaPlugin(self.ctx)
        self.persona.setup()
        self.addCleanup(self.persona.teardown)
        self.meme = MemePlugin(self.ctx)
        self.meme.setup()
        self.addCleanup(self.meme.teardown)
        self.capture = LogCapture()
        root = logging.getLogger()
        self._old_level = root.level
        root.setLevel(logging.INFO)
        root.addHandler(self.capture)
        self.addCleanup(root.removeHandler, self.capture)
        self.addCleanup(root.setLevel, self._old_level)
        self._mid = 100

    def raw(self, payload, timeout=None):
        self.seen.append(payload)
        return {'choices': [{'message': {'content': json.dumps({
            'kind': 'screenshot', 'confidence': 0.95, 'brief': '一张测试图里的内容',
            'text': '关键文字', 'answer': '看到了', 'sensitive': False})},
            'finish_reason': 'stop'}]}

    def event(self, message, **kw):
        self._mid += 1
        event = {'post_type': 'message', 'message_type': 'group', 'group_id': 7,
                 'user_id': 1, 'self_id': 99, 'message_id': self._mid,
                 'sender': {'nickname': '甲'}, 'message': message}
        event.update(kw)
        return event

    def record(self, mid, nodes):
        self.gateway.records[mid] = {'retcode': 0, 'data': {'messages': nodes}}

    def wait_for(self, predicate, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def prompt_text(self):
        return json.dumps(self.prompts[-1], ensure_ascii=False)

    def test_gate_rejected_image_cached_and_attached_to_plain_followup(self):
        # 图片单独成批被闸门拒绝：不调用视觉模型，但必须进缓存
        self.onebot.on_event(self.event([image()]))
        self.assertFalse(self.wait_for(lambda: any(s == 'download' for s, _ in self.capture.media()),
                                       timeout=0.3))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.3))
        self.assertEqual(len(self.seen), 0)
        decisions = [f for s, f in self.capture.media() if s == 'decision' and f.get('reason') == 'gate_rejected']
        self.assertTrue(decisions)
        self.assertTrue(self.persona.recent_media.get(('group', '7')))

        # 180 秒内同一用户普通文字追问（不带任何识图关键词）也要补挂并调用 vision
        self.onebot.on_event(self.event([text('氢基米享年多少天')]))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1), self.capture.lines[-10:])
        self.assertEqual(len(self.seen), 1)
        self.assertIn('一张测试图里的内容', self.prompt_text())
        stages = self.capture.media()
        attached = [f for s, f in stages if s == 'attached' and f.get('recent', '0') != '0']
        self.assertTrue(attached, stages)
        self.assertGreaterEqual(int(attached[-1]['images']), 1)
        self.assertGreaterEqual(int(attached[-1]['recent']), 1)
        self.assertGreaterEqual(int(attached[-1]['total']), 1)
        self.assertTrue(any(s == 'download' and f.get('source') == 'recent' and f.get('status') == 'ok'
                            for s, f in stages), stages)
        self.assertTrue(any(s == 'vision' and f.get('source') == 'recent' and f.get('status') == 'ok'
                            for s, f in stages), stages)

    def test_mention_without_keyword_attaches_recent_image(self):
        self.onebot.on_event(self.event([image()]))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.onebot.on_event(self.event([at_bot(), text('这是啥')]))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 1)
        self.assertIn('一张测试图里的内容', self.prompt_text())
        decision = [f for s, f in self.capture.media() if s == 'decision' and f.get('enter') == '1'][-1]
        self.assertEqual(decision['why'], 'at')

    def test_handled_sticker_still_cached_in_memory_and_recent(self):
        self.onebot.on_event(self.event([sticker()]))
        self.assertTrue(self.wait_for(lambda: bool(self.persona.recent_media.get(('group', '7')))))
        memory_texts = [row.get('content') for row in self.memory.history('group', 7)]
        self.assertIn('[图片]', memory_texts)
        # meme 接管后不触发文字回复，也不调用视觉模型
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.assertEqual(len(self.seen), 0)
        handled = [f for s, f in self.capture.media() if s == 'decision' and f.get('reason') == 'handled']
        self.assertTrue(handled)
        # 后续普通追问：补挂 handled 的图并实际调用 vision
        self.onebot.on_event(self.event([text('这个表情什么意思')]))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 1)
        self.assertIn('一张测试图里的内容', self.prompt_text())
        attached = [f for s, f in self.capture.media() if s == 'attached' and f.get('recent', '0') != '0']
        self.assertTrue(attached)

    def test_multiple_images_then_followup_attaches_within_budget(self):
        self.onebot.on_event(self.event([image(PNG2)]))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.onebot.on_event(self.event([image(PNG3)]))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.assertEqual(len(self.seen), 0)
        self.onebot.on_event(self.event([text('氢基米享年多少天')]))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 2)
        attached = [f for s, f in self.capture.media() if s == 'attached' and f.get('recent', '0') != '0'][-1]
        self.assertEqual(attached['images'], '2')
        self.assertEqual(attached['recent'], '2')

    def test_same_batch_image_and_text_not_double_attached(self):
        self.onebot.on_event(self.event([image(), text('看看这张图里写了什么')],
                                        message_id=500))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 1)
        attached = [f for s, f in self.capture.media() if s == 'attached' and 'recent' in f]
        self.assertTrue(attached)
        self.assertEqual(attached[-1]['images'], '1')
        self.assertEqual(attached[-1]['recent'], '0')
        self.assertTrue(any(s == 'vision' and f.get('source') == 'direct'
                            for s, f in self.capture.media()))

    def test_quoted_and_forward_images_do_not_regress(self):
        self.gateway.quotes[20] = {'group_id': 7, 'message_type': 'group', 'user_id': 2,
                                    'message': [image()]}
        self.onebot.on_event(self.event([
            {'type': 'reply', 'data': {'id': '20'}}, at_bot(), text('看看引用图')],
            message_id=501))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertTrue(any(s == 'vision' and f.get('source') == 'quoted'
                            for s, f in self.capture.media()))
        self.record('A', [{'sender': {'nickname': '甲'}, 'content': [text('内容'), image()]}])
        self.onebot.on_event(self.event([fwd('A'), at_bot(), text('总结聊天')], message_id=502))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 2))
        self.assertTrue(any(s == 'vision' and f.get('source') == 'forward'
                            for s, f in self.capture.media()))

    def test_other_user_image_not_attached(self):
        self.onebot.on_event(self.event([image()], user_id=2))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.onebot.on_event(self.event([at_bot(), text('我刚才发了什么')], user_id=1))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 0)
        self.assertNotIn('一张测试图里的内容', self.prompt_text())

    def test_recent_media_window_and_row_limit(self):
        for _ in range(10):
            self.persona._remember_media({
                'kind': 'group', 'group_id': 7, 'user_id': 1,
                'images': [PNG], 'image_meta': [{'kind': 'image', 'source': 'direct'}]})
        self.assertLessEqual(len(self.persona.recent_media[('group', '7')]), 8)
        self.persona.recent_media[('group', '7')][0] = (
            time.time() - 999, '1', [PNG], [], [])
        self.persona._prune_recent_media(time.time())
        self.assertTrue(all(time.time() - row[0] <= 180
                            for row in self.persona.recent_media.get(('group', '7'), [])))

    def test_media_hints_still_work(self):
        self.onebot.on_event(self.event([image()]))
        self.assertFalse(self.wait_for(lambda: self.sent, timeout=0.25))
        self.onebot.on_event(self.event([text('帮我翻译这张图')]))
        self.assertTrue(self.wait_for(lambda: len(self.sent) == 1))
        self.assertEqual(len(self.seen), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
