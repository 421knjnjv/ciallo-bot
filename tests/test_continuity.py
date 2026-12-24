"""Regression coverage for the host integration, context and delivery pipeline."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.agent import Agent
from core.config import Config
from core.context import AppContext
from core.tools import Tool, ToolRegistry
from core.turn import conversation
from plugins.emotion import EmotionPlugin
from plugins.memory import MemoryPlugin, MemoryService
from plugins.onebot import OneBotPlugin
from plugins.persona import PersonaPlugin, strip_batch_tail
from plugins.persona.context_budget import fit_messages


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = AppContext(Config(os.path.join(self.tmp.name, 'config.json'), {}))
        self.ctx.config.set('app.data_dir', self.tmp.name)
        self.ctx.config.set('onebot.receive', False)
        self.ctx.config.set('onebot.self_id', 99)
        self.ctx.config.set('persona.owner', 7)
        self.ctx.config.set('persona.groups', [7, 8])
        self.ctx.config.set('persona.reply_delay', 60)
        self.ctx.config.set('persona.mention_delay', 60)
        self.ctx.config.set('persona.max_delay', 60)

    def message(self, text='你好', **kwargs):
        return dict({'kind': 'group', 'group_id': 7, 'user_id': 7,
                     'self_id': 99, 'text': text, 'nickname': '甲'}, **kwargs)

    def plugin(self, cls):
        plugin = cls(self.ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        return plugin

    def persona(self):
        mem = MemoryService(self.tmp.name)
        self.addCleanup(mem.close)
        self.ctx.provide('memory', mem)
        return self.plugin(PersonaPlugin)

    def test_emotion_observations_are_message_local_and_render_idempotent(self):
        emotion = self.plugin(EmotionPlugin)
        a = self.message('第一条', at_me=True)
        b = self.message('第二条', at_me=True)
        emotion.on_message(a)
        emotion.on_message(b)
        with patch.object(emotion.engine, 'render', wraps=emotion.engine.render) as render:
            self.assertTrue(emotion.prompt_block(a))
            self.assertTrue(emotion.prompt_block(a))
            self.assertEqual(render.call_count, 1)
            self.assertEqual(render.call_args.args[0], a['_emotion_observation'])
            self.assertNotEqual(a['_emotion_observation']['at'], b['_emotion_observation']['at'])
        emotion.finish_payload(a, sent=False)
        self.assertNotIn('_emotion_plan_key', a)
        size = len(emotion.engine.history)
        emotion.finish_payload(a, sent=False)
        self.assertEqual(len(emotion.engine.history), size)
        self.assertFalse(emotion.prompt_block(self.message('未观察')))

    def test_emotion_reply_message_id_is_not_user_id(self):
        a = EmotionPlugin._event(self.message(reply_to='99', reply_user_id=4, mentions=['8']))
        self.assertEqual(a.target, '4')
        self.assertEqual(a.chain, '99')
        self.assertEqual(a.mentions, ('8',))
        self.assertIsNone(EmotionPlugin._event(self.message(reply_to='99')).target)

    def test_persona_anchor_and_same_number_scope(self):
        p = self.persona()
        group = self.message('测试角色甲在吗', at_me=True)
        ambient = self.message('我在聊天', user_id=8, nickname='乙')
        private = self.message('私聊', kind='private', group_id=None)
        self.assertNotEqual(p._conv_key(group), p._conv_key(private))
        merged = p._merge([group, ambient])
        self.assertEqual(merged['user_id'], 7)
        self.assertEqual(p._prev_user_text(merged), '测试角色甲在吗')
        self.assertIn('本轮回复对象', p.build_messages(merged)[-2]['content'])
        p._schedule(group)
        p._schedule(private)
        self.assertEqual(len(p.pending), 2)

    def test_stale_timer_and_single_inflight(self):
        p = self.persona()
        a = self.message('a')
        key = p._conv_key(a)
        p._schedule(a)
        old = p.pending[key]['token']
        p._schedule(self.message('b'))
        new = p.pending[key]['token']
        with patch.object(p, '_flush') as flush:
            p._flush_safe(key, old)
            flush.assert_not_called()
            self.assertEqual(len(p.pending[key]['items']), 2)
            def during_flush(*args):
                self.assertIn(key, p._inflight)
                p._schedule(self.message('c'))
                self.assertNotIn(key, p._timers)
            flush.side_effect = during_flush
            p._flush_safe(key, new)
            self.assertEqual(flush.call_count, 1)
            self.assertEqual(len(p.pending[key]['items']), 1)
            self.assertIn(key, p._timers)
        p.teardown()
        self.assertFalse(p.pending)
        self.assertNotIn(p.on_message, self.ctx.bus.handlers('message'))

    def test_context_dedup_same_text_different_user_and_later_arrival(self):
        p = self.persona()
        a = self.message('一样', user_id=8, nickname='乙')
        b = self.message('一样')
        c = self.message('未来消息')
        for item in (a, b, c):
            p.record_incoming(item)
        messages = p.build_messages(b)
        texts = [m['content'] for m in messages if m['role'] == 'user']
        self.assertEqual(texts, ['乙：一样', '主人：一样'])
        self.assertFalse(any('未来消息' in m['content'] for m in messages))
        self.assertEqual(strip_batch_tail([{'role':'user','content':'一样','uid':8}], [b])[1], 0)

    def test_failed_generation_cleans_emotion_plan_and_scope(self):
        p = self.persona()
        emotion = self.plugin(EmotionPlugin)
        a = self.message('你好', at_me=True)
        emotion.on_message(a)
        self.ctx.provide('llm', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('mock error')))
        self.assertIsNone(p.reply(a))
        self.assertNotIn('_emotion_plan_key', a)
        self.assertIsNone(conversation.get())

    def test_failed_delivery_does_not_record_assistant(self):
        p = self.persona()
        emotion = self.plugin(EmotionPlugin)
        a = self.message('你好', at_me=True)
        emotion.on_message(a)
        self.ctx.provide('llm', lambda *args, **kwargs: '测试回复')
        self.ctx.provide('quality', type('Quality', (), {'guard': lambda *args: (True, '')})())
        self.ctx.provide('sender', lambda *args: {'status': 'failed', 'retcode': 100})
        self.assertIsNone(p.reply(a))
        self.assertNotIn('_emotion_plan_key', a)
        self.assertFalse(p.last_reply)
        self.assertFalse(self.ctx.get('memory').history('group', 7))

    def test_onebot_metadata_and_duplicate_event(self):
        onebot = self.plugin(OneBotPlugin)
        received = []
        self.ctx.bus.on('message', received.append)
        event = {'post_type': 'message', 'message_type': 'group', 'group_id': 7,
                 'self_id': 99, 'user_id': 7, 'message_id': 1, 'time': 1700000000,
                 'message': [{'type':'reply','data':{'id':'123'}},
                             {'type':'text','data':{'text':'你好'}}]}
        onebot.client.call = lambda *args: {'data': {'sender': {'user_id': 99}, 'message': []}}
        self.assertTrue(onebot.on_event(event)['ok'])
        self.assertTrue(onebot.on_event(event)['duplicate'])
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]['reply_user_id'], 99)
        self.assertEqual(received[0]['time'], 1700000000)
        self.assertTrue(received[0]['at_me'])
        onebot.on_event(dict(event, group_id=8))
        self.assertEqual(len(received), 2)
        onebot.on_event(dict(event, user_id=99, message_id=2))
        self.assertEqual(len(received), 2)

    def test_memory_recall_and_tools_do_not_cross_sessions(self):
        memory = self.plugin(MemoryPlugin)  # JSON backend by default
        memory.service.remember('group', 7, 'user', '秘密甲')
        memory.service.remember('private', 7, 'user', '秘密乙')
        self.assertFalse(memory.tool_search('秘密')['ok'])
        token = conversation.set(('group', '7'))
        try:
            result = memory.tool_search('秘密')['result']
            self.assertIn('秘密甲', result)
            self.assertNotIn('秘密乙', result)
        finally:
            conversation.reset(token)
        mem_a = MemoryService(os.path.join(self.tmp.name, 'a'), {'backend':'sqlite', 'migrate':False})
        mem_b = MemoryService(os.path.join(self.tmp.name, 'b'), {'backend':'sqlite', 'migrate':False})
        self.addCleanup(mem_a.close)
        self.addCleanup(mem_b.close)
        row = mem_a.store.insert('group', 7, '火星基地建设方案', layer='DL3')
        other = mem_a.store.insert('private', 7, '火星基地私聊秘密', layer='DL3')
        mem_b.store.insert('group', 7, '木星基地', layer='DL3')
        mem_a.migrator.backfill_entries_origin(grant_safe_recall=True)
        mem_b.migrator.backfill_entries_origin(grant_safe_recall=True)
        self.assertIn('火星基地', mem_a.prompt_block('group', 7, '火星基地进度如何'))
        self.assertNotIn('私聊秘密', mem_a.prompt_block('group', 7, '火星基地'))
        self.assertIn('木星基地', mem_b.prompt_block('group', 7))
        self.assertNotIn('火星基地', mem_b.prompt_block('group', 7))
        self.assertEqual(mem_a.attend([row, other], kind='group', key=7), 1)

    def test_budget_preserves_focus_and_persona(self):
        messages = [{'role':'system','content':'人设'}, {'role':'system','content':'素材'*500},
                    {'role':'user','content':'历史'*100}, {'role':'user','content':'甲（本轮回复对象）：问题'},
                    {'role':'user','content':'乙：'+'后续'*500}]
        out = fit_messages(messages, 2, 400, 300, anchor=0)
        self.assertEqual(out[0], messages[0])
        self.assertIn(messages[-2], out)
        self.assertLessEqual(sum(len(x['content']) for x in out), 400)

    def test_agent_rejects_invalid_json_without_executing(self):
        registry = ToolRegistry()
        ran = []
        registry.register(Tool('echo', 'echo', {}, lambda: ran.append(True)))
        def fake(messages, specs, **kwargs):
            if messages[-1]['role'] == 'tool':
                self.assertFalse(json.loads(messages[-1]['content'])['ok'])
                return {'content': 'done'}
            return {'tool_calls':[{'id':'1','function':{'name':'echo','arguments':'broken'}}]}
        text, _ = Agent(fake, registry).run([{'role':'user','content':'test'}])
        self.assertEqual(text, 'done')
        self.assertFalse(ran)
        self.assertTrue(json.loads(Agent._tool_content({'data':'x'*10000}))['truncated'])


if __name__ == '__main__':
    unittest.main()
