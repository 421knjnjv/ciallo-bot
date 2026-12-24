# -*- coding: utf-8 -*-
"""V10 M1-01 专项回归：脱敏媒体摘要的关联、幂等、隐私与归档行为（离线）。"""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import loader, media_journal, media_trace  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from plugins.onebot import OneBotPlugin  # noqa: E402
from plugins.forward import ForwardPlugin  # noqa: E402
from plugins.vision import VisionPlugin  # noqa: E402
from plugins.persona.media_context import collect_media  # noqa: E402
from plugins.memory import MemoryService  # noqa: E402
from plugins.diary import core as diary_core  # noqa: E402
from plugins.autoreview import AutoReviewPlugin  # noqa: E402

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


class Gateway:
    def __init__(self):
        self.records = {}

    def call(self, action, payload):
        if action == 'get_forward_msg':
            key = payload.get('message_id') or payload.get('id')
            value = self.records.get(key)
            return value if value is not None else {'status': 'failed', 'retcode': 100}
        if action == 'get_msg':
            return {'status': 'ok', 'data': {}}
        if action == 'get_image':
            return {'status': 'ok', 'data': {'url': PNG}}
        return {'status': 'ok', 'data': {'nickname': '测试角色甲'}}


class MediaJournalUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = media_journal.MediaJournal(self.tmp.name)

    def test_sanitize_strips_sensitive_patterns(self):
        raw = ('看看 https://example.test/SECRET_URL/pic.png 和 base64://%s '
               '[@123456789] token: abcdef123456 sk-demo123456 群号987654321' % PNG_B64)
        clean, sensitive = media_journal.sanitize_summary('[图片]\n↳ 识别摘要：' + raw)
        self.assertTrue(sensitive)
        for secret in ('https://', 'SECRET_URL', PNG_B64, '@123456789', 'abcdef123456',
                       'sk-demo123456', '987654321'):
            self.assertNotIn(secret, clean, secret)
        self.assertIn('[图片]', clean)

    def test_record_idempotent_and_links_events(self):
        event = {'ref': 'f1234567890abcdef', 'event_id': 'e11111111',
                 'session': 'a' * 16, 'kind': 'group', 'source': 'direct',
                 'media': 'forward', 'nodes': 2, 'participants': 2,
                 'images': 1, 'images_ok': 1,
                 'summary': '[合并转发]\n↳ 已读取 2 条，涉及 2 位参与者，含 1 张图片（成功 1 张）。',
                 'unread': False, 'archive': True, 'ts': time.time()}
        first, created = self.journal.record(event)
        self.assertTrue(created)
        again = dict(event, event_id='e22222222')
        second, created2 = self.journal.record(again)
        self.assertFalse(created2)
        self.assertEqual(second['ref'], first['ref'])
        self.assertIn('e11111111', second['events'])
        self.assertIn('e22222222', second['events'])
        rows = []
        for name in os.listdir(self.tmp.name):
            with open(os.path.join(self.tmp.name, name), encoding='utf-8') as handle:
                rows.extend(json.loads(x) for x in handle if x.strip())
        self.assertEqual(len(rows), 1)

    def test_sensitive_never_archived_even_if_raw_summary(self):
        rec, _ = self.journal.record({
            'ref': 'iabcdef1234567890', 'session': 'b' * 16, 'kind': 'group',
            'media': 'image', 'summary': '[图片]\n↳ 识别摘要：密码 password: hiddensecret123',
            'sensitive': False, 'archive': True, 'ts': time.time(),
        })
        self.assertTrue(rec['sensitive'])
        self.assertFalse(rec['archive'])
        self.assertNotIn('hiddensecret123', rec['summary'])
        self.assertEqual(self.journal.summary_lines('group', 1), [])

    def test_forward_summary_counts_and_unread(self):
        records = [
            {'path': '转发1.', 'speaker': '参与者1', 'speaker_id': '参与者1',
             'text': '程序报错了，log4j 启动失败怎么解决'},
            {'path': '转发1.2', 'speaker': '参与者2', 'speaker_id': '参与者2',
             'text': '先看异常堆栈'},
            {'path': '转发1.3', 'speaker': '', 'text': '[该条未读取或无关键内容]'},
        ]
        info = media_journal.forward_summary(records, images_total=2, images_ok=1)
        self.assertIn('已读取 2 条', info['summary'])
        self.assertIn('2 位参与者', info['summary'])
        self.assertIn('含 2 张图片（成功 1 张）', info['summary'])
        self.assertIn('未读取', info['summary'])
        self.assertIn('程序报错', info['summary'])
        self.assertTrue(info['unread'])
        self.assertTrue(info['archive'])
        self.assertNotIn('参与者1', info['summary'])


class MediaJournalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = os.path.join(self.tmp.name, 'logs')
        cfg = Config(os.path.join(self.tmp.name, 'cfg.json'), {})
        for key, value in {
            'app.data_dir': self.tmp.name,
            'chatlog.dir': self.logs,
            'onebot.receive': False,
            'onebot.self_id': 99,
            'persona.owner': 1,
            'persona.groups': [7],
            'persona.names': ['测试角色甲'],
        }.items():
            cfg.set(key, value)
        self.ctx = AppContext(cfg)
        self.gateway = Gateway()
        self.onebot = OneBotPlugin(self.ctx)
        self.onebot.setup()
        self.addCleanup(self.onebot.teardown)
        self.onebot.client = self.gateway
        self.ctx.provide('onebot', self.gateway)
        self.resolved = []
        self.ctx.bus.on('media/resolved', lambda event: self.resolved.append(event) or None)
        self.vision_obs = {'kind': 'screenshot', 'confidence': 0.95,
                           'brief': '终端截图，显示文件读取失败',
                           'text': 'Error 42 文件读取失败', 'answer': '读取失败',
                           'sensitive': False}
        self.ctx.provide('llm:raw', self.raw)
        self.vision = VisionPlugin(self.ctx)
        self.vision.setup()
        self.forward = ForwardPlugin(self.ctx)
        self.forward.setup()

    def raw(self, payload, timeout=None):
        return {'choices': [{'message': {'content': json.dumps(self.vision_obs)},
                             'finish_reason': 'stop'}]}

    def event(self, message, **kw):
        event = {'post_type': 'message', 'message_type': 'group', 'group_id': 7,
                 'user_id': 1, 'self_id': 99, 'message_id': 1,
                 'sender': {'nickname': '真实昵称甲'}, 'message': message}
        event.update(kw)
        return self.onebot.normalize(event, event_id=kw.get('_event_id', 'e12345678'))

    def record(self, mid, nodes):
        self.gateway.records[mid] = {'retcode': 0, 'data': {'messages': nodes}}

    def journal_files_text(self):
        out = []
        for name in os.listdir(self.logs):
            if name.startswith('media-'):
                with open(os.path.join(self.logs, name), encoding='utf-8') as handle:
                    out.append(handle.read())
        return ''.join(out)

    def test_forward_and_image_summaries_link_and_are_idempotent(self):
        self.record('A', [
            {'sender': {'nickname': '真实昵称甲', 'user_id': 1001},
             'content': [text('程序报错了怎么解决'), image()]},
            {'sender': {'nickname': '真实昵称乙', 'user_id': 1002},
             'content': [text('先看日志里的异常堆栈')]},
        ])
        msg = self.event([fwd('A'), image(), at_bot(), text('总结这段聊天')])
        msg['_memory_ts'] = 1700000000.0
        msg['_chat_ts'] = 1700000000.5
        collect_media(self.ctx, [msg], 0)
        self.assertTrue(self.resolved)
        forward_events = [e for e in self.resolved if e['media'] == 'forward']
        image_events = [e for e in self.resolved if e['media'] == 'image']
        self.assertEqual(len(forward_events), 1)
        self.assertGreaterEqual(len(image_events), 1)
        for event in self.resolved:
            for key in ('event_id', 'source', 'nodes', 'images', 'images_ok',
                        'summary', 'unread', 'archive', 'ref'):
                self.assertIn(key, event)
            self.assertEqual(event['event_id'], 'e12345678')
        text_all = self.journal_files_text()
        self.assertIn('[合并转发]', text_all)
        self.assertIn('已读取 2 条', text_all)
        self.assertIn('2 位参与者', text_all)
        self.assertIn('含 1 张图片（成功 1 张）', text_all)
        self.assertIn('[图片]', text_all)
        self.assertIn('识别摘要：截图，终端截图，显示文件读取失败', text_all)
        # 隐私：无 URL、base64、文件标识、真实昵称、群号/QQ、完整 OCR 原文
        for secret in (PNG, PNG_B64, '真实昵称甲', '真实昵称乙', '1001', '1002',
                       'Error 42 文件读取失败'):
            self.assertNotIn(secret, text_all, secret)
        # 幂等：同一消息重复处理不产生重复摘要
        before = len([line for line in text_all.splitlines() if line.strip()])
        collect_media(self.ctx, [msg], 0)
        after = len([line for line in self.journal_files_text().splitlines() if line.strip()])
        self.assertEqual(before, after)

    def test_sensitive_image_only_records_status(self):
        self.vision_obs = {'kind': 'screenshot', 'confidence': 0.95,
                           'brief': '截图里有密码', 'text': 'sk-demo123456',
                           'answer': '', 'sensitive': True}
        msg = self.event([at_bot(), image(), text('看图')])
        msg['_chat_ts'] = 1700000100.0
        collect_media(self.ctx, [msg], 0)
        events = [e for e in self.resolved if e['media'] == 'image']
        self.assertTrue(events)
        self.assertTrue(all(e['sensitive'] and not e['archive'] for e in events))
        content = self.journal_files_text()
        self.assertNotIn('sk-demo123456', content)
        self.assertNotIn('截图里有密码', content)
        self.assertIn('敏感素材，仅记录已读取', content)
        self.assertEqual(media_journal.MediaJournal(self.logs).summary_lines(
            'group', 7, date=time.strftime('%Y-%m-%d', time.localtime(1700000100.0))), [])

    def test_trace_whitelist_and_no_plaintext(self):
        import logging
        lines = []

        class Capture(logging.Handler):
            def emit(self, record):
                lines.append(record.getMessage())

        handler = Capture()
        logger = logging.getLogger(media_trace.LOGGER_NAME)
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(logger.setLevel, old_level)
        self.addCleanup(logger.removeHandler, handler)
        self.record('A', [{'sender': {'nickname': '真实昵称甲'},
                           'content': [text('程序报错了'), image()]}])
        msg = self.event([fwd('A'), image(), at_bot(), text('总结')])
        msg['_chat_ts'] = 1700000200.0
        collect_media(self.ctx, [msg], 0)
        resolved_lines = [line for line in lines if line.startswith('media.resolved')]
        self.assertTrue(resolved_lines)
        joined = '\n'.join(lines)
        for secret in (PNG, PNG_B64, '真实昵称甲', '程序报错了'):
            self.assertNotIn(secret, joined, secret)
        allowed = set(media_trace.STAGE_FIELDS['resolved'])
        for line in resolved_lines:
            for part in line.split()[1:]:
                self.assertIn(part.split('=', 1)[0], allowed, part)

    def test_chatlog_review_view_keeps_original_message(self):
        loader.load_all(self.ctx, os.path.join(ROOT, 'plugins'), only={'chatlog'})
        self.addCleanup(loader.unload_all, self.ctx)
        chatlog = self.ctx.get('service') if self.ctx.get('service') else self.ctx.plugins['chatlog']
        self.record('A', [{'sender': {'nickname': '甲'},
                           'content': [text('程序报错了怎么解决'), image()]}])
        payload = self.event([fwd('A'), image(), at_bot(), text('帮我看看')])
        payload['_memory_ts'] = time.time()
        self.ctx.bus.emit('message', payload)
        collect_media(self.ctx, [payload], 0)
        rows = chatlog.records(date=time.strftime('%Y-%m-%d'), kind='group', key=7)
        users = [r for r in rows if r.get('role') == 'user']
        self.assertEqual(len(users), 1)
        self.assertIn('帮我看看', users[0]['text'])
        self.assertIn('[图片]', users[0]['text'])
        self.assertTrue(users[0]['media'])
        joined = '\n'.join(users[0]['media'])
        self.assertIn('[合并转发]', joined)
        self.assertIn('已读取 1 条', joined)
        # 群记录原始行只有一条，摘要没有作为新发言写入 chat jsonl
        chat_files = [n for n in os.listdir(self.logs)
                      if n.startswith('chat-') and n.endswith('.jsonl')]
        self.assertEqual(len(chat_files), 1)
        with open(os.path.join(self.logs, chat_files[0]), encoding='utf-8') as handle:
            self.assertEqual(len([x for x in handle if x.strip()]), 1)

    def test_memory_archive_and_diary_include_media_without_counting(self):
        self.record('A', [{'sender': {'nickname': '甲'},
                           'content': [text('程序报错了怎么解决'), image()]}])
        payload = self.event([fwd('A'), image(), at_bot(), text('帮我看看')])
        base_ts = time.time() - 30
        payload['_memory_ts'] = base_ts
        payload['_chat_ts'] = base_ts + 0.25
        collect_media(self.ctx, [payload], 0)
        # 拷贝一份 chat 日志 + 记忆归档（sqlite，live_max=1 迫使第一条溢出归档）
        self.ctx.config.set('memory.backend', 'sqlite')
        self.ctx.config.set('memory.db', 'memory.db')
        self.ctx.config.set('memory.journal_dir', 'journal')
        self.ctx.config.set('memory.live_max', 1)
        self.ctx.config.set('memory.migrate', False)
        loader.load_all(self.ctx, os.path.join(ROOT, 'plugins'), only={'memory'})
        self.addCleanup(loader.unload_all, self.ctx)
        memory = self.ctx.get('memory')
        from plugins.memory.eligibility import SourcePermit, PERM_ARCHIVE, PERM_RECALL, POLICY_VERSION
        memory.remember('group', 7, 'user', '帮我看看', name='甲', uid=1, ts=base_ts + 0.25,
                        permit=SourcePermit('mj:1', 'group', '7', '1', 'chat', POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL))
        memory.remember('group', 7, 'user', '第二条真实发言', name='甲', uid=1, ts=base_ts + 100.0,
                        permit=SourcePermit('mj:2', 'group', '7', '1', 'chat', POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL))
        self.assertEqual(len(memory.history('group', 7)), 1)
        journal_path = memory.journal_path('group', 7)
        with open(journal_path, encoding='utf-8') as handle:
            archived = handle.read()
        self.assertIn('帮我看看', archived)
        self.assertIn('[合并转发]', archived)
        self.assertIn('已读取 1 条', archived)
        # 普通记忆条目仍是 2 条（摘要不翻倍计数）
        counts = memory.store.counts()
        total = sum(v.get('n', 0) for v in counts.values())
        self.assertEqual(total, 2)
        # 日记素材读取：按 chat 行时间戳关联摘要，敏感素材不会进入
        items = [{'ts': base_ts + 0.25, 'role': 'user', 'name': '甲', 'text': '帮我看看'},
                 {'ts': base_ts + 200.0, 'role': 'user', 'name': '乙', 'text': '别的消息'},
                 {'ts': base_ts + 300.0, 'role': 'user', 'name': '丙', 'text': '第三条'}]
        date = time.strftime('%Y-%m-%d', time.localtime(base_ts))
        old_log_dir = diary_core.LOG_DIR
        diary_core.LOG_DIR = self.logs
        self.addCleanup(setattr, diary_core, 'LOG_DIR', old_log_dir)
        records = diary_core.day_media_records(date, 'group', 7)
        body = diary_core.material(items, media_records=records)
        self.assertIn('[合并转发]', body)
        self.assertIn('已读取 1 条', body)
        lines = body.splitlines()
        self.assertEqual(len([x for x in lines if not x.startswith('  ')]), 3)

    def test_autoreview_messages_attach_media_without_extra_rows(self):
        self.record('A', [{'sender': {'nickname': '甲'},
                           'content': [text('程序报错了怎么解决'), image()]}])
        payload = self.event([fwd('A'), at_bot(), text('帮我看看')])
        ts = time.time() - 20
        payload['_memory_ts'] = ts
        payload['_chat_ts'] = ts + 0.1
        collect_media(self.ctx, [payload], 0)
        # 写入一条真实群发言到 chat 日志，时间对齐
        os.makedirs(self.logs, exist_ok=True)
        date = time.strftime('%Y-%m-%d', time.localtime(ts))
        with open(os.path.join(self.logs, 'chat-%s.jsonl' % date), 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'ts': ts + 0.1, 'kind': 'group', 'key': '7',
                                     'role': 'user', 'name': '甲', 'uid': 1,
                                     'text': '帮我看看'}, ensure_ascii=False) + '\n')
        plugin = AutoReviewPlugin.__new__(AutoReviewPlugin)
        plugin.chat_dir = self.logs
        plugin.groups = {'7'}
        plugin.max_msgs = 50
        rows = plugin._messages(ts - 60, ts + 60)
        self.assertEqual(len(rows), 1)
        self.assertIn('帮我看看', rows[0]['text'])
        self.assertIn('[合并转发]', rows[0]['text'])

    def test_json_backend_archive_appends_media(self):
        self.record('A', [{'sender': {'nickname': '甲'},
                           'content': [text('程序报错了怎么解决')]}])
        payload = self.event([fwd('A'), at_bot(), text('帮我看看')])
        base_ts = time.time() - 30
        payload['_memory_ts'] = base_ts
        payload['_chat_ts'] = base_ts + 0.2
        collect_media(self.ctx, [payload], 0)
        self.ctx.config.set('memory.backend', 'json')
        self.ctx.config.set('memory.file', 'memory.json')
        self.ctx.config.set('memory.journal_dir', 'journal')
        self.ctx.config.set('memory.live_max', 1)
        loader.load_all(self.ctx, os.path.join(ROOT, 'plugins'), only={'memory'})
        self.addCleanup(loader.unload_all, self.ctx)
        memory = self.ctx.get('memory')
        memory.remember('group', 7, 'user', '帮我看看', name='甲', ts=base_ts + 0.2)
        memory.remember('group', 7, 'user', '第二条', name='甲', ts=base_ts + 100.0)
        with open(memory.journal_path('group', 7), encoding='utf-8') as handle:
            archived = handle.read()
        self.assertIn('帮我看看', archived)
        self.assertIn('[合并转发]', archived)
        self.assertEqual(len(memory.history('group', 7)), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
