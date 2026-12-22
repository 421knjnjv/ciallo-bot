"""Topic, feedback and proactive coordination regressions."""
import os, sys, unittest, tempfile, time
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from plugins.persona.cognition import Cognition
from plugins.persona import PersonaPlugin
from plugins.memory import MemoryService
from plugins.memory import inject
from plugins.proactive import ProactivePlugin
from core.context import AppContext
from core.config import Config


class CognitionTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.c = Cognition(max_sessions=2, ttl=60, clock=lambda: self.now)
        self.key = ('group', '7')

    def p(self, text, uid=1, **kw):
        return dict({'text': text, 'user_id': uid, '_memory_ts': self.now}, **kw)

    def sent(self):
        p = self.p('SQLite 数据库怎么备份')
        self.c.observe(self.key, p)
        self.now += 1
        self.c.finish(self.key, p, self.c.snapshot(self.key, p), 'sent', '用 SQLite 在线备份接口')
        self.now += 1

    def test_elliptical_query_and_topic(self):
        self.sent()
        result = self.c.snapshot(self.key, self.p('那为什么呢？'))
        self.assertTrue(result['continuing'])
        self.assertTrue(result['query'].startswith('SQLite'))
        self.assertIn('SQLite', result['topic'])

    def test_unrelated_question_not_followup(self):
        self.sent()
        for text in ('怎么做蛋糕？', '对了，SQLite 怎么升级？', '嗯嗯'):
            self.assertFalse(self.c.snapshot(self.key, self.p(text))['continuing'], text)

    def test_scope_and_address(self):
        self.sent()
        for key, p in [(('private', '7'), self.p('那为什么呢')), (self.key, self.p('那为什么呢', 2)),
                       (self.key, self.p('那为什么呢', reply_user_id=2))]:
            self.assertFalse(self.c.snapshot(key, p)['continuing'])

    def test_expiry_and_lru(self):
        self.sent()
        self.now += 61
        self.assertFalse(self.c.snapshot(self.key, self.p('那为什么呢'))['continuing'])
        self.c.observe(('group','8'), self.p('a'))
        self.c.observe(('group','9'), self.p('b'))
        self.assertEqual(self.c.stats(self.key), {})

    def test_interruption(self):
        self.sent()
        self.c.observe(self.key, self.p('打游戏', 2))
        self.now += 1
        self.c.observe(self.key, self.p('好啊', 3))
        self.now += 1
        self.assertFalse(self.c.snapshot(self.key, self.p('那为什么呢'))['continuing'])

    def test_topic_shift_between_turns(self):
        self.sent()
        self.c.observe(self.key, self.p('对了，今晚打游戏'))
        self.now += 1
        result = self.c.snapshot(self.key, self.p('那为什么呢'))
        self.assertFalse(result['continuing'])
        self.assertIn('打游戏',result['query'])
        self.assertNotIn('SQLite',result['query'])

    def test_future_exclusion(self):
        self.sent()
        p = self.p('那为什么呢')
        self.now += 1
        self.c.observe(self.key, self.p('后来发的消息', 2))
        self.now += 1
        self.c.observe(self.key, self.p('后来另一条', 3))
        self.assertTrue(self.c.snapshot(self.key, p)['continuing'])

    def test_failed_reply_not_anchor(self):
        p = self.p('SQLite 怎么备份')
        self.c.finish(self.key, p, {}, 'send_failed', '假回答')
        self.now += 1
        self.assertFalse(self.c.snapshot(self.key, self.p('那为什么呢'))['continuing'])
        self.assertEqual(self.c.stats(self.key), {'send_failed':1})

    def test_proactive_breaks_continuation(self):
        self.sent()
        self.c.finish(self.key, {}, {}, 'proactive', '自言自语')
        self.now += 1
        self.assertFalse(self.c.snapshot(self.key, self.p('那为什么呢'))['continuing'])

    def test_same_speaker_unsent_topic_can_recall_not_bypass(self):
        self.c.observe(self.key, self.p('SQLite 数据库备份'))
        self.now += 1
        result = self.c.snapshot(self.key, self.p('那为什么呢'))
        self.assertFalse(result['continuing'])
        self.assertIn('SQLite', result['query'])
        self.assertIn('SQLite', result['topic'])


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = self.ctx = AppContext(Config(os.path.join(tmp.name,'config.json'), {}))
        ctx.config.set('app.data_dir', tmp.name)
        ctx.config.set('persona.groups', [7])
        ctx.config.set('persona.names', ['测试角色甲'])
        ctx.config.set('persona.reply_delay', 60)
        ctx.config.set('persona.max_delay', 60)
        mem = MemoryService(tmp.name)
        self.addCleanup(mem.close)
        ctx.provide('memory', mem)
        ctx.provide('quality', type('Quality', (), {'guard':lambda *a: (True,'')})())
        self.persona = PersonaPlugin(ctx)
        self.persona.setup()
        self.addCleanup(self.persona.teardown)
        self.key = ('group','7')

    def p(self, text, **kw):
        return dict({'kind':'group','group_id':7,'user_id':1,'self_id':99,'nickname':'甲','text':text}, **kw)

    def test_real_reply_feedback_and_recall(self):
        p = self.persona
        self.ctx.provide('llm', lambda *a,**k:'用 SQLite 在线备份接口')
        self.ctx.provide('sender', lambda *a: {'status':'ok','retcode':0})
        a = self.p('SQLite 数据库怎么备份', at_me=True)
        p.record_incoming(a)
        self.assertTrue(p.reply(a,'at'))
        b = self.p('那为什么呢？')
        p.record_incoming(b)
        mem = self.ctx.get('memory')
        with patch.object(mem,'prompt_block', wraps=mem.prompt_block) as recall:
            p.build_messages(b)
            self.assertIn('SQLite',recall.call_args.kwargs['query'])
        self.assertTrue(b['_cognition']['continuing'])
        self.assertEqual(p.cognition.stats(self.key)['sent'],1)

    def test_silent_never_sent_even_if_mentioned(self):
        self.ctx.provide('llm',lambda *a,**k:'<SILENT>')
        self.ctx.provide('sender',lambda *a: self.fail('silence leaked'))
        self.assertIsNone(self.persona.reply(self.p('测试角色甲',at_me=True),'at'))
        self.assertEqual(self.persona.cognition.stats(self.key)['silent'],1)

    def test_anchor_not_hijacked_by_other_address(self):
        a=self.p('测试角色甲在吗',at_me=True)
        b=self.p('你吃了没',reply_user_id=2)
        self.assertEqual(self.persona._merge([a,b])['_reply_anchor'],0)

    def test_proactive_reservation_and_new_message(self):
        p=self.persona
        plugin=ProactivePlugin(self.ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        def llm(*a,**k):
            self.assertIn(self.key,p._inflight)
            p.on_message(self.p('新消息',at_me=True))
            return '主动冒泡'
        self.ctx.provide('llm',llm)
        self.ctx.provide('sender',lambda *a: self.fail('stale proactive sent'))
        self.assertFalse(plugin.speak(7))
        self.assertNotIn(self.key,p._inflight)
        self.assertIn(self.key,p._timers)

    def test_recall_budget(self):
        store=self.ctx.get('memory').store
        with patch.object(inject,'stable_block',return_value='旧事\n'+'甲'*300), patch.object(inject,'recall_block',return_value='【和这句话有关的旧事】\nSQLite备份'):
            result=inject.build(store,'group',7,{'total':100},query='SQLite',now=1)
        self.assertLessEqual(len(result),100)
        self.assertIn('SQLite备份',result)

if __name__=='__main__': unittest.main()
