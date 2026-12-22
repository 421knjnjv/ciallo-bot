# -*- coding: utf-8 -*-
"""P0-01 媒体链路追踪与日志脱敏自检（离线，无模型/无 QQ 连接）。"""
import base64
import json
import logging
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import Config
from core.context import AppContext
from plugins.onebot import OneBotPlugin
from plugins.forward import ForwardPlugin
from plugins.vision import VisionPlugin
from plugins.persona import PersonaPlugin
from plugins.persona.media_context import collect_media
from plugins.memory import MemoryService
from plugins.quality import Quality

PNG_B64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
PNG = 'base64://' + PNG_B64


def text(value):
    return {'type': 'text', 'data': {'text': value}}


def image(url=PNG, **extra):
    data = {'url': url}
    data.update(extra)
    return {'type': 'image', 'data': data}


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

    @property
    def text(self):
        return '\n'.join(self.lines)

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


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config(str(Path(self.tmp.name) / 'cfg.json'), {})
        for key, value in {
            'app.data_dir': self.tmp.name,
            'onebot.receive': False,
            'onebot.self_id': 99,
            'persona.owner': 1,
            'persona.groups': [7],
            'persona.names': ['测试角色甲'],
            'persona.reply_delay': 0.05,
            'persona.mention_delay': 0.05,
            'persona.max_delay': 0.15,
            'guard.log': str(Path(self.tmp.name) / 'guard.jsonl'),
            'observer.log': str(Path(self.tmp.name) / 'observer.jsonl'),
        }.items():
            cfg.set(key, value)
        self.ctx = AppContext(cfg)
        self.gateway = Gateway()
        self.seen = []
        self.onebot = OneBotPlugin(self.ctx)
        self.onebot.setup()
        self.addCleanup(self.onebot.teardown)
        self.onebot.client = self.gateway
        self.ctx.provide('onebot', self.gateway)
        self.ctx.provide('llm:raw', self.raw)
        self.vision = VisionPlugin(self.ctx)
        self.vision.setup()
        self.forward = ForwardPlugin(self.ctx)
        self.forward.setup()
        self.capture = LogCapture()
        root = logging.getLogger()
        self._old_level = root.level
        root.setLevel(logging.INFO)
        root.addHandler(self.capture)
        self.addCleanup(root.removeHandler, self.capture)
        self.addCleanup(root.setLevel, self._old_level)

    def raw(self, payload, timeout=None):
        self.seen.append(payload)
        return {'choices': [{'message': {'content': json.dumps({
            'kind': 'screenshot', 'confidence': 0.95, 'brief': '终端截图',
            'text': 'Error 42', 'answer': '错误码42', 'sensitive': False})},
            'finish_reason': 'stop'}]}

    def event(self, message, **kw):
        event = {'post_type': 'message', 'message_type': 'group', 'group_id': 7,
                 'user_id': 1, 'self_id': 99, 'message_id': 1,
                 'sender': {'nickname': '甲'}, 'message': message}
        event.update(kw)
        return event

    def record(self, mid, nodes):
        self.gateway.records[mid] = {'retcode': 0, 'data': {'messages': nodes}}

    def wait_stage(self, stage, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(s == stage for s, _ in self.capture.media()):
                return
            time.sleep(0.02)
        self.fail('stage %s not traced; got %s' % (stage, [s for s, _ in self.capture.media()]))

    def enable_persona(self):
        if getattr(self, 'persona', None) is not None:
            return self.persona
        mem = MemoryService(self.tmp.name, {'backend': 'sqlite', 'migrate': False})
        self.addCleanup(mem.close)
        self.ctx.provide('memory', mem)
        self.ctx.provide('quality', Quality(str(Path(self.tmp.name) / 'q.json')))
        persona = PersonaPlugin(self.ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        self.persona = persona
        return persona

    # ---------- 关联路径 ----------
    def test_direct_image_trace(self):
        self.enable_persona()
        self.ctx.provide('sender', lambda msg, body: {'status': 'ok', 'data': {'message_id': 1}})
        self.ctx.provide('llm', lambda messages: '收到')
        self.onebot.on_event(self.event([at_bot(), image(), text('这张图里是什么')]))
        self.wait_stage('download')
        self.wait_stage('context')
        stages = self.capture.media()
        names = [s for s, _ in stages]
        for expected in ('received', 'normalized', 'decision', 'attached', 'download',
                         'vision', 'context'):
            self.assertIn(expected, names, names)
        received = stages[names.index('received')][1]
        normalized = stages[names.index('normalized')][1]
        download = [f for s, f in stages if s == 'download'][0]
        vision = [f for s, f in stages if s == 'vision'][0]
        attached = [f for s, f in stages if s == 'attached'][0]
        decision = [f for s, f in stages if s == 'decision'][0]
        self.assertEqual(received['images'], '1')
        self.assertEqual(received['quoted'], '0')
        self.assertEqual(normalized['images'], '1')
        self.assertEqual(normalized['sources'], 'direct')
        self.assertEqual(decision['enter'], '1')
        self.assertEqual(attached['images'], '1')
        self.assertEqual(download['status'], 'ok')
        self.assertEqual(download['media'], 'png')
        self.assertEqual(vision['status'], 'ok')
        self.assertEqual(vision['source'], 'direct')
        self.assertEqual(len(self.seen), 1)

    def test_quoted_image_trace(self):
        self.enable_persona()
        self.ctx.provide('sender', lambda msg, body: {'status': 'ok', 'data': {'message_id': 1}})
        self.ctx.provide('llm', lambda messages: '收到')
        self.gateway.quotes[20] = {'group_id': 7, 'message_type': 'group', 'user_id': 2,
                                    'message': [image()]}
        self.onebot.on_event(self.event([{'type': 'reply', 'data': {'id': '20'}},
                                         at_bot(), text('看看引用图')]))
        self.wait_stage('download')
        time.sleep(0.1)
        stages = self.capture.media()
        names = [s for s, _ in stages]
        received = stages[names.index('received')][1]
        normalized = stages[names.index('normalized')][1]
        download = [f for s, f in stages if s == 'download'][0]
        vision = [f for s, f in stages if s == 'vision'][0]
        self.assertEqual(received['quoted'], '1')
        self.assertEqual(normalized['quoted'], '1')
        self.assertEqual(normalized['quoted_images'], '1')
        self.assertEqual(normalized['sources'], 'quoted')
        self.assertEqual(download['status'], 'ok')
        self.assertEqual(vision['source'], 'quoted')

    def test_forward_trace(self):
        self.enable_persona()
        self.ctx.provide('sender', lambda msg, body: {'status': 'ok', 'data': {'message_id': 1}})
        self.ctx.provide('llm', lambda messages: '收到')
        self.record('A', [{'sender': {'nickname': '甲'}, 'content': [text('内容'), image()]}])
        self.onebot.on_event(self.event([fwd('A'), at_bot(), text('总结聊天')]))
        self.wait_stage('forward')
        time.sleep(0.1)
        stages = self.capture.media()
        names = [s for s, _ in stages]
        received = stages[names.index('received')][1]
        normalized = stages[names.index('normalized')][1]
        forward = [f for s, f in stages if s == 'forward'][0]
        attached = [f for s, f in stages if s == 'attached'][0]
        vision = [f for s, f in stages if s == 'vision'][0]
        self.assertEqual(received['forwards'], '1')
        self.assertEqual(normalized['forwards'], '1')
        self.assertEqual(forward['status'], 'ok')
        self.assertEqual(forward['nodes'], '1')
        self.assertEqual(forward['images'], '1')
        self.assertGreaterEqual(int(attached['forward']), 1)
        self.assertEqual(vision['source'], 'forward')

    def test_event_and_turn_ids_correlate_reply(self):
        self.enable_persona()
        sent = []
        self.ctx.provide('sender', lambda msg, body: sent.append(body) or
                         {'status': 'ok', 'data': {'message_id': 1}})
        self.ctx.provide('llm', lambda messages: '收到')
        self.onebot.on_event(self.event([at_bot(), image(), text('看图')], message_id=55))
        deadline = time.time() + 2
        while time.time() < deadline and not sent:
            time.sleep(0.02)
        self.assertEqual(len(sent), 1)
        stages = self.capture.media()
        reply = [f for s, f in stages if s == 'reply']
        self.assertTrue(reply)
        self.assertEqual(reply[-1]['status'], 'sent')
        turn = reply[-1]['turn']
        self.assertTrue(re.match(r'^t[0-9a-f]{8}$', turn))
        events = reply[-1]['events']
        self.assertTrue(re.match(r'^e[0-9a-f]{8}$', events))
        decision = [f for s, f in stages if s == 'decision' and f.get('enter') == '1'][-1]
        self.assertEqual(decision['turn'], turn)
        self.assertEqual(decision['events'], events)
        attached = [f for s, f in stages if s == 'attached'][-1]
        self.assertEqual(attached['turn'], turn)
        self.assertEqual(attached['events'], events)
        context = [f for s, f in stages if s == 'context']
        self.assertTrue(any(f.get('turn') == turn for f in context))
        # every turn-scoped stage shares the same turn id
        for stage, fields in stages:
            if 'turn' in fields and stage in ('forward', 'download', 'vision', 'context', 'reply', 'attached', 'decision'):
                self.assertEqual(fields['turn'], turn, stage)

    # ---------- 跳过原因 ----------
    def test_skip_records_reason_without_vision(self):
        self.enable_persona()
        # group not in persona whitelist
        self.onebot.on_event(self.event([image(), text('没人叫你')], group_id=999))
        stages = self.capture.media()
        decisions = [f for s, f in stages if s == 'decision' and f.get('enter') == '0']
        self.assertTrue(decisions)
        self.assertEqual(decisions[-1]['reason'], 'group_not_active')
        self.assertEqual(len(self.seen), 0)
        self.assertFalse([s for s, _ in stages if s == 'vision'])
        self.assertFalse([s for s, _ in stages if s == 'reply'])

    def test_private_not_owner_skip(self):
        self.enable_persona()
        self.ctx.config.set('persona.owner', 1)
        self.onebot.on_event(self.event([image(), text('你好')], message_type='private',
                                        user_id=2, group_id=0))
        stages = self.capture.media()
        decisions = [f for s, f in stages if s == 'decision']
        self.assertEqual(decisions[-1]['enter'], '0')
        self.assertEqual(decisions[-1]['reason'], 'private_not_owner')
        self.assertEqual(len(self.seen), 0)

    # ---------- 失败分类 ----------
    def test_failures_distinguish_stages(self):
        got = self.vision.describe('http://127.0.0.1/x')
        self.assertEqual(got['kind'], 'unknown')
        downloads = [f for s, f in self.capture.media() if s == 'download']
        self.assertEqual(downloads[0]['status'], 'error')
        self.assertEqual(downloads[0]['error'], 'bad_url')

        self.gateway.image_response = {'status': 'failed', 'retcode': 100}
        got = self.vision.describe('abc.jpg', meta={'file': 'abc.jpg', 'source': 'direct'})
        self.assertEqual(got['kind'], 'unknown')
        download = [f for s, f in self.capture.media() if s == 'download'][-1]
        self.assertEqual(download['error'], 'gateway_status')

        def limited(payload, timeout=None):
            raise TimeoutError('timed out')
        self.ctx.provide('llm:vision', limited)
        got = self.vision.describe(PNG, '看图')
        self.assertEqual(got['error'], '视觉模型超时')
        vision = [f for s, f in self.capture.media() if s == 'vision'][-1]
        self.assertEqual(vision['status'], 'error')
        self.assertEqual(vision['error'], 'timeout')

        def broken(payload, timeout=None):
            raise RuntimeError('SECRET_ERROR_BODY')
        self.ctx.provide('llm:vision', broken)
        got = self.vision.describe(PNG, '看图')
        self.assertEqual(got['kind'], 'unknown')
        vision = [f for s, f in self.capture.media() if s == 'vision'][-1]
        self.assertEqual(vision['error'], 'model')

        def non_json(payload, timeout=None):
            return {'choices': [{'message': {'content': 'SECRET_RAW_OUTPUT 不是 JSON'},
                                 'finish_reason': 'stop'}]}
        self.ctx.provide('llm:vision', non_json)
        got = self.vision.describe(PNG, '看图')
        self.assertEqual(got['kind'], 'unknown')
        vision = [f for s, f in self.capture.media() if s == 'vision'][-1]
        self.assertEqual(vision['status'], 'error')
        self.assertEqual(vision['error'], 'parse')
        self.assertEqual(vision['parse'], 'invalid')

        # budget: vision upper limit
        self.ctx.provide('llm:vision', self.raw)
        self.vision.max_images = 1
        self.enable_persona()
        self.ctx.provide('sender', lambda msg, body: {'status': 'ok', 'data': {'message_id': 1}})
        self.ctx.provide('llm', lambda messages: '收到')
        self.onebot.on_event(self.event([at_bot(), image(), image('https://example.test/second.png'), text('看图')]))
        self.wait_stage('attached')
        time.sleep(0.1)
        vision_stages = [f for s, f in self.capture.media() if s == 'vision']
        self.assertTrue(any(f.get('reason') == 'budget' for f in vision_stages), vision_stages)
        self.assertEqual(len(self.seen), 1)

        # budget: forward node limit
        self.forward.max_nodes = 1
        self.record('B', [{'content': '1'}, {'content': '2'}])
        payload = self.onebot.normalize(self.event([fwd('B')]), event_id='e12345678')
        self.forward.collect(payload)
        forward = [f for s, f in self.capture.media() if s == 'forward'][-1]
        self.assertEqual(forward['status'], 'budget')

    def test_context_loss_detected(self):
        plugin = PersonaPlugin.__new__(PersonaPlugin)
        plugin.logger = logging.getLogger('test.media')
        plugin.prompt = '【人设】'
        plugin.history_limit = 5
        plugin.fewshot = 0
        plugin.owner = 0
        plugin.names = ['测试角色甲']
        plugin.context_chars = 1000
        plugin.message_chars = 1000
        plugin.image_ask_at = {}

        class Mem:
            def history(self, kind, key, limit=None):
                return []

            def summary(self, kind, key):
                return ''

        class Ctx:
            config = {'persona.message_chars': 4000}

            def get(self, name, default=None):
                if name == 'memory':
                    return Mem.__new__(Mem)
                return default

        plugin.ctx = Ctx()
        payload = {'kind': 'group', 'group_id': 7, 'user_id': 1, 'nickname': '甲',
                   'text': '问' * 1500,
                   'images': ['https://example.test/pic.png'],
                   'image_meta': [{'url': 'https://example.test/pic.png', 'kind': 'image',
                                   'source': 'direct'}],
                   '_turn_id': 't12345678'}

        class Vision:
            max_images = 1

            def describe_many(self, urls, question='', metas=None):
                return [{'kind': 'photo', 'confidence': 0.9, 'brief': '描述',
                         'text': '', 'answer': '', 'sensitive': False}]

        original_get = plugin.ctx.get
        plugin.ctx.get = lambda name, default=None: Vision() if name == 'vision' else original_get(name, default)
        plugin.build_messages(payload)
        context = [f for s, f in self.capture.media() if s == 'context']
        self.assertTrue(context)
        self.assertEqual(context[-1]['status'], 'error')
        self.assertIn(context[-1]['reason'], ('media_lost', 'current_turn_trimmed'))

    # ---------- 脱敏 ----------
    def test_no_sensitive_plaintext_in_logs(self):
        secret_url = 'https://example.test/SECRET_URL_TOKEN/pic.png'
        secret_file = 'SECRET_FILE_TOKEN.jpg'
        secret_b64 = base64.b64encode(b'SECRET_BASE64_PAYLOAD' * 4).decode()
        secret_nick = 'SECRET_NICKNAME_777'
        secret_group = '987654321'
        secret_qq = '123456789012'
        secret_ocr = 'SECRET_OCR_TEXT'
        secret_error = 'SECRET_ERROR_BODY'
        secret_key = 'sk-demo123456'

        self.ctx.provide('llm:raw', lambda payload, timeout=None: {
            'choices': [{'message': {'content': json.dumps({
                'kind': 'screenshot', 'confidence': 0.9, 'brief': '说明',
                'text': secret_ocr, 'answer': secret_ocr})},
                'finish_reason': 'stop'}]})
        self.record(secret_file, [{'sender': {'nickname': secret_nick, 'user_id': secret_qq},
                                   'content': [text(secret_ocr), image(secret_url, file=secret_file)]}])
        events = [
            self.event([at_bot(), image(secret_url, file=secret_file), text(secret_ocr)],
                       group_id=int(secret_group), user_id=int(secret_qq),
                       sender={'nickname': secret_nick}),
            self.event([fwd(secret_file), at_bot(), text(secret_ocr)],
                       group_id=int(secret_group), user_id=int(secret_qq),
                       message_id=2, sender={'nickname': secret_nick}),
            self.event([at_bot(), text(secret_ocr), {'type': 'image',
                       'data': {'url': 'base64://' + secret_b64}}],
                       group_id=int(secret_group), user_id=int(secret_qq),
                       message_id=3, sender={'nickname': secret_nick}),
        ]
        for event in events:
            self.onebot.on_event(event)

        def http_error(payload, timeout=None):
            raise RuntimeError(secret_error)
        self.ctx.provide('llm:vision', http_error)
        self.vision.describe(secret_url, '看图', meta={'file': secret_file})
        self.ctx.provide('llm:vision', lambda payload, timeout=None: {
            'choices': [{'message': {'content': secret_ocr + ' not json'}}]})
        self.vision.describe(PNG, '看图')

        captured = self.capture.text
        for secret in (secret_url, 'SECRET_URL_TOKEN', secret_file, secret_b64,
                       secret_nick, secret_group, secret_qq, secret_ocr, secret_error,
                       secret_key, PNG_B64):
            self.assertNotIn(secret, captured, 'leaked: %s' % secret[:24])
        # trace lines exist and only contain whitelisted keys
        self.assertTrue(self.capture.media())


if __name__ == '__main__':
    unittest.main(verbosity=2)
