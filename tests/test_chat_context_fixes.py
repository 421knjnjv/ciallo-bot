# -*- coding: utf-8 -*-
"""V10 聊天上下文修复回归：称呼、身份、受话人继承、纠错、记忆来源、引用回复、评测。"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.persona.context_builder import force_address, force_owner_name, short_nick
from plugins.persona.editor import identity
from plugins.persona.social import (audience_key, record_audience, inherited_elsewhere,
                                    worth_replying, related_to_me)
from plugins.persona.cognition import Cognition, detect_correction
from plugins.persona.behavior import Profile, TurnPolicy
from plugins.persona.style import audit
from plugins.memory import MemoryService
from plugins.memory import inject
from plugins.quality import Quality


class AddressTests(unittest.TestCase):
    OWNER, OTHER = 100, 200

    def test_clause_vocative_only(self):
        nick = '群友甲'
        self.assertEqual(force_address('主人，在呢', nick, self.OTHER, self.OWNER)[0], '群友甲，在呢')
        self.assertEqual(force_address('收到啦，主人～', nick, self.OTHER, self.OWNER)[0], '收到啦，群友甲～')
        # 第三人称事实 / 转述 / 引号 / 所有格一律保留
        for text in ('主人说不能改', '主人的账号', '主人这是笑而不答喵～',
                     '那个 😆 是主人发的，不是我啊', '主人自己先说的「示例原话」',
                     '主人这句“倒是测试角色乙经常叫错主人”', '“主人，在呢”'):
            self.assertEqual(force_address(text, nick, self.OTHER, self.OWNER), (text, False), text)
        # 主人本人仍可叫主人
        self.assertEqual(force_address('主人，我在', '主人', self.OWNER, self.OWNER)[0], '主人，我在')

    def test_owner_name_protects_quotes(self):
        out = force_owner_name('跟 测试管理员 说，他说“测试管理员 不是主人”', '测试管理员')
        self.assertEqual(out, '跟主人说，他说“测试管理员 不是主人”')


class IdentityTests(unittest.TestCase):
    def test_quoted_and_multi_question_not_overridden(self):
        reply = '我是测试角色甲呀～'
        q = '单看开头那句“你是谁”的钩子，抓人是够的'
        self.assertEqual(identity(q, reply, owner_name='测试管理员'), (reply, []))
        self.assertEqual(identity('小说开头写：你是谁？', reply, owner_name='测试管理员'), (reply, []))
        self.assertEqual(identity('你是谁？还有今天天气', reply, owner_name='测试管理员'), (reply, []))
        # 多问题回复不整条覆盖
        self.assertEqual(identity('你是谁', '我是测试角色甲。今天天气不错', owner_name='测试管理员'),
                         ('我是测试角色甲。今天天气不错', []))
        self.assertEqual(identity('你是谁', '我是测试角色乙', owner_name='测试管理员', self_name='测试角色甲')[0], '我是测试角色甲呀～')


class AudienceTests(unittest.TestCase):
    KEY = ('group', '9')

    def test_inherit_until_shift_or_timeout(self):
        store = {}
        t = 1000.0
        first = {'user_id': 1, 'text': '@群友甲 这个你试一下', 'at_other': True, 'mentions': [352]}
        record_audience(store, self.KEY, first, now=t)
        # 生产键类型：与 _conv_key() 的元组一致，不得写成字符串键
        self.assertIn(self.KEY, store)
        self.assertNotIn(str(self.KEY), store)
        follow = {'user_id': 1, 'text': '看看能不能用'}
        target, inherited = audience_key(dict(follow, _last_audience=store[self.KEY], _audience_now=t + 5))
        self.assertEqual(target, 'other:352')
        self.assertTrue(inherited)
        # 换题解除（只清当前发言者自己的状态）
        record_audience(store, self.KEY, {'user_id': 2, 'text': '对了，晚上吃什么'}, now=t + 6)
        self.assertIn(self.KEY, store)
        record_audience(store, self.KEY, {'user_id': 1, 'text': '对了，晚上吃什么'}, now=t + 7)
        self.assertNotIn(self.KEY, store)
        target2, inherited2 = audience_key(dict({'user_id': 1, 'text': '对了，晚上吃什么'},
                                                _last_audience=store.get(self.KEY, {}), _audience_now=t + 8))
        self.assertEqual((target2, inherited2), ('', False))
        # 点名新对象覆盖
        new = {'user_id': 1, 'text': '@测试角色甲 你来看看', 'at_me': True}
        target3, inherited3 = audience_key(dict(new, _last_audience={'uid': '1', 'target': 'other:352', 'ts': t},
                                               _audience_now=t + 7),
                                           names=['测试角色甲'])
        self.assertEqual((target3, inherited3), ('me', False))
        # 超时解除
        target4, inherited4 = audience_key(dict(follow, _last_audience={'uid': '1', 'target': 'other:352', 'ts': t},
                                               _audience_now=t + 999))
        self.assertEqual((target4, inherited4), ('', False))
        # 不同发言者不继承
        other = {'user_id': 2, 'text': '看看能不能用'}
        target5, _ = audience_key(dict(other, _last_audience={'uid': '1', 'target': 'other:352', 'ts': t},
                                       _audience_now=t + 5))
        self.assertEqual(target5, '')

    def test_real_path_record_merge_flush_inherits_other(self):
        """真实路径：record_incoming → merge_items → _flush_turn 受话人继承生效。"""
        from unittest.mock import patch
        from core.config import Config
        from core.context import AppContext
        from plugins.memory import MemoryService
        from plugins.persona import PersonaPlugin
        from plugins.persona.batching import merge_items
        tmp = tempfile.mkdtemp()
        cfg = Config(os.path.join(tmp, 'c.json'), {})
        cfg.set('app.data_dir', tmp)
        cfg.set('persona.groups', [9])
        cfg.set('persona.other_names', ['测试角色乙'])
        ctx = AppContext(cfg)
        mem = MemoryService(tmp, {'backend': 'sqlite', 'migrate': False})
        self.addCleanup(mem.close)
        ctx.provide('memory', mem)
        ctx.provide('quality', type('Q', (), {
            'guard': lambda *a: (True, ''),
            'gates': lambda self, p: (0.99, 'gates'),
            'profile': lambda self, g: {'threshold': 0.2, 'min_base': 0.0, 'bonus': 0.0},
        })())
        plugin = PersonaPlugin(ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        sent = []
        ctx.provide('llm', lambda *a, **k: '好的')
        ctx.provide('sender', lambda p, t: sent.append((p, t)) or
                    {'status': 'ok', 'retcode': 0, 'data': {'message_id': 50}})

        def msg(text, uid=1, **kw):
            m = {'kind': 'group', 'group_id': 9, 'user_id': uid, 'self_id': 99,
                 'nickname': '甲', 'text': text, 'message_id': str(time.time_ns())}
            m.update(kw)
            plugin.record_incoming(m)
            return m

        # 同一群同一发言人 A 连续向 B 说话，第二条继承 other:352
        first = msg('@群友甲 这个你试一下', at_other=True, mentions=[352])
        self.assertEqual(first.get('_audience'), 'other:352')
        self.assertFalse(first.get('_audience_elsewhere'))
        second = msg('你跑完告诉我')
        self.assertEqual(second.get('_audience'), 'other:352')
        self.assertTrue(second.get('_audience_elsewhere'))
        self.assertIn(plugin._conv_key(second), plugin.audience)

        merged = merge_items([second], plugin.mentioned, plugin._is_mention,
                             plugin._named_other, plugin.logger,
                             names=plugin.names, other_names=plugin.other_names, self_id='99')
        self.assertEqual(merged.get('_audience'), 'other:352')
        self.assertTrue(merged.get('_audience_elsewhere'))
        # 真实 _flush_turn 因继承受话人是别人而不抢答
        slot = {'items': [second], 'first': time.monotonic()}
        self.assertIsNone(plugin._flush_turn(plugin._conv_key(second), slot, [second], 't1'))
        self.assertEqual(sent, [])

        # 换题解除
        shifted = msg('对了，晚上吃什么')
        self.assertEqual(shifted.get('_audience') or '', '')
        self.assertFalse(shifted.get('_audience_elsewhere'))
        # 重新点名新对象（@测试角色甲）覆盖
        to_me = msg('@测试角色甲 你来看看', at_me=True)
        self.assertEqual(to_me.get('_audience'), 'me')
        self.assertFalse(to_me.get('_audience_elsewhere'))
        # 超时解除（把状态时间拨到 TTL 之前）
        stale = msg('接着刚才那句')
        key = plugin._conv_key(stale)
        with plugin._audience_lock:
            plugin.audience[key]['ts'] -= 1000
        stale['_audience_now'] = stale['_audience_now']
        fresh = msg('再补一句')
        self.assertEqual(fresh.get('_audience') or '', '')
        self.assertFalse(fresh.get('_audience_elsewhere'))
        # 另一个人发言不会清掉/误用甲的状态
        with plugin._audience_lock:
            plugin.audience[key] = {'uid': '1', 'target': 'other:352', 'ts': time.time()}
        other_user = msg('我随便说一句', uid=2)
        self.assertEqual(other_user.get('_audience') or '', '')
        with plugin._audience_lock:
            self.assertEqual(plugin.audience[key]['uid'], '1')

    def test_worth_and_related_split(self):
        self.assertFalse(worth_replying({'text': '嗯嗯'}, 0.1))
        self.assertTrue(worth_replying({'text': '这个怎么弄'}, 0.3))
        self.assertTrue(related_to_me({'at_me': True}))
        self.assertFalse(related_to_me({'at_me': False, 'text': '普通聊天'}, audience='other:1'))
        self.assertTrue(related_to_me({}, continuing=True))


class CognitionCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.c = Cognition(clock=lambda: self.now)
        self.key = ('group', '9')

    def p(self, text, uid=1, **kw):
        return dict({'text': text, 'user_id': uid, '_memory_ts': self.now}, **kw)

    def test_correction_detected_and_prioritized(self):
        corr = detect_correction('那个 😆 是主人发的，不是我啊', '2', '测试角色乙')
        self.assertEqual(corr['corrected'], '主人')
        self.assertEqual(corr['original'], '😆')
        p = self.p('那个 😆 是主人发的，不是我啊', uid=2, nickname='测试角色乙')
        self.c.observe(self.key, p)
        self.now += 1
        snap = self.c.snapshot(self.key, self.p('那到底是谁发的'))
        self.assertTrue(snap['corrections'])
        self.assertEqual(snap['corrections'][0]['corrected'], '主人')
        self.assertEqual(snap['corrections'][0]['source_name'], '测试角色乙')
        # 当前句本身是纠错：直接返回 correction，不延续旧回答
        own = self.c.snapshot(self.key, self.p('不对，是主人发的'))
        self.assertEqual(own['relation'], 'correction')

    def test_bystander_and_other_bot(self):
        self.c.observe(self.key, self.p('@主人 你这两天还要用吗', uid=2, at_other=True))
        self.now += 1
        snap = self.c.snapshot(self.key, self.p('周额度还剩17', uid=2, _audience_elsewhere=True))
        self.assertTrue(snap['bystander'])
        self.c.observe(self.key, self.p('我觉得可以', uid=3, _other_bot=True))
        self.now += 1
        snap2 = self.c.snapshot(self.key, self.p('那还有别的吗', uid=1))
        self.assertTrue(snap2['other_bot_answer'])


class BehaviorAndStyleTests(unittest.TestCase):
    def test_intent_strategies(self):
        t = TurnPolicy.build(Profile(), {'kind': 'group', 'text': '哈哈哈这梗笑死我了'}, 'gates')
        self.assertEqual(t.intent, 'joke')
        self.assertIn('只接一个点', t.prompt())
        t2 = TurnPolicy.build(Profile(), {'kind': 'group', 'text': '这个报错怎么解决，帮我看下'}, 'at')
        self.assertEqual(t2.intent, 'help')
        self.assertIn('别卖萌', t2.prompt())
        t3 = TurnPolicy.build(Profile(), {'kind': 'group', 'text': '我今天分手了，好难过'}, 'at')
        self.assertEqual(t3.intent, 'serious')
        self.assertIn('克制', t3.prompt())

    def test_low_value_followup_may_silence(self):
        p = {'kind': 'group', 'text': '嗯嗯', '_cognition': {'continuing': True, 'other_bot_answer': True}}
        self.assertTrue(TurnPolicy.build(Profile(), p, 'followup').may_silence)

    def test_style_detects_template(self):
        prev = '这速度确实有点离谱，纯吃算力也没办法'
        res = audit('对，这速度确实有点离谱，不过纯吃算力也没办法', prev)
        self.assertTrue(res['agree_turn'])
        self.assertTrue(res['no_new_info'] or res['summary'] or res['overlap'] > 0.5)
        rep = audit('我也觉得这个方案挺靠谱的', prev, recent=['我也觉得这个方案挺靠谱的呀'])
        self.assertTrue(rep['repeated'])


class MemorySourceTests(unittest.TestCase):
    def test_source_label_and_recent_order_and_supersede(self):
        tmp = tempfile.mkdtemp()
        svc = MemoryService(tmp, {'backend': 'sqlite', 'migrate': False})
        try:
            svc.remember('group', 9, 'user', '凌晨四点还在回消息', name='测试角色乙', uid=2)
            svc.remember('group', 9, 'assistant', '旧回答：服务器操作效率很高')
            store = svc.store
            store.insert('group', 9, '凌晨四点还在回消息', role='user', name='测试角色乙', layer='L2',
                         kind='raw', importance=0.9)
            store.insert('group', 9, '主人常熬夜', role='user', name='测试角色乙', layer='L2',
                         kind='raw', importance=0.9)
            store.insert('group', 9, '很久以前不重要的事', role='user', name='群友', layer='L2',
                         kind='raw', importance=0.1, ts=time.time() - 5 * 86400)
            svc.migrator.backfill_entries_origin(grant_safe_recall=True)
            # 被纠正后的旧事实不再被召回
            self.assertGreaterEqual(svc.supersede('group', 9, '凌晨四点'), 1)
            self.assertFalse(any('凌晨四点' in h['text'] for h in svc.search_hits('凌晨四点')))
            block = inject.stable_block(store, 'group', 9, {'total': 400, 'long': 0, 'cons': 34,
                                                            'recall': 100, 'line': 40})
            self.assertIn('测试角色乙：', block)
            self.assertIn('主人常熬夜', block)
            self.assertNotIn('很久以前', block)
            # 新写入一条再纠正
            svc.remember('group', 9, 'user', '群友甲问能不能付', name='群友甲', uid=3)
            self.assertEqual(svc.supersede('group', 9, '群友甲问能不能付'), 1)
            self.assertFalse(any('群友甲问能不能付' in h['text'] for h in svc.search_hits('群友甲问能不能付')))
        finally:
            svc.close()


class QualityShadowTests(unittest.TestCase):
    def test_shadow_counts_without_enforce(self):
        q = Quality(os.path.join(tempfile.mkdtemp(), 'q.json'), enforce=False)
        q.commit('g', '今天天气不错，一起摸鱼吧')
        ok, why = q.guard('g', '今天天气不错，一起摸鱼吧')
        self.assertTrue(ok)
        report = q.shadow_report()
        self.assertFalse(report['enforce'])
        self.assertGreaterEqual(report['total'], 1)
        self.assertIn(why, report['reasons'])


class EvalToolTests(unittest.TestCase):
    def test_offline_eval_tool(self):
        run = subprocess.run([sys.executable, os.path.join(BASE, 'tools', 'evaluate_chat_quality.py'),
                              '--json'], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout)
        self.assertEqual(data['total'], 2)
        self.assertIn('attribution_accuracy', data)
        self.assertIn('fact_source_accuracy', data)
        self.assertIn('proactive_reply_precision', data)
        self.assertIn('style_preferences', data)


class QuoteReplyTests(unittest.TestCase):
    def test_onebot_sends_native_reply_segment(self):
        from plugins.onebot import OneBotPlugin
        from core.context import AppContext
        from core.config import Config
        tmp = tempfile.mkdtemp()
        cfg = Config(os.path.join(tmp, 'c.json'), {})
        cfg.set('app.data_dir', tmp)
        cfg.set('onebot.receive', False)
        cfg.set('onebot.self_id', 1)
        ctx = AppContext(cfg)
        plugin = OneBotPlugin(ctx)
        plugin.setup()
        calls = []
        plugin.client.call = lambda action, payload=None: calls.append((action, payload)) or {'status': 'ok', 'retcode': 0, 'data': {'message_id': 5}}
        payload = {'kind': 'group', 'group_id': 9, '_quote_message_id': '12345'}
        result = plugin.send(payload, '收到')
        self.assertEqual(result['delivery'], 'confirmed')
        action, body = calls[-1]
        self.assertEqual(action, 'send_group_msg')
        self.assertEqual(body['message'][0], {'type': 'reply', 'data': {'id': '12345'}})
        self.assertEqual(body['message'][1]['data']['text'], '收到')



class CorrectionIsolationTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.c = Cognition(clock=lambda: self.now)
        self.key = ('group', '9')

    def p(self, text, uid=1, **kw):
        return dict({'text': text, 'user_id': uid, '_memory_ts': self.now}, **kw)

    def test_detect_correction_false_positives(self):
        self.assertIsNone(detect_correction('纠正我的是谁？', '1', '甲'))
        self.assertIsNone(detect_correction('我不是故意的，是手滑了', '1', '甲'))
        self.assertIsNone(detect_correction('这也不是不行，是太慢了', '1', '甲'))
        ok = detect_correction('那个 😆 是主人发的，不是我啊', '2', '测试角色乙')
        self.assertEqual((ok['original'], ok['corrected']), ('😆', '主人'))

    def _wrong_then_corrected(self):
        ask = self.p('那个😆是谁发的', uid=1, message_id='m1')
        self.c.observe(self.key, ask)
        self.now += 1
        ask2 = dict(ask, _delivered_message_id='m3')
        self.c.finish(self.key, ask2, {'topic': '那个😆是谁发的'}, 'sent', '是测试角色乙发的')
        self.now += 1
        corr = self.p('那个 😆 是主人发的，不是我啊', uid=2, nickname='测试角色乙',
                      message_id='c1', reply_message_id='m3')
        self.c.observe(self.key, corr)
        self.now += 1

    def test_same_thread_followup_marks_prior_corrected(self):
        self._wrong_then_corrected()
        snap = self.c.snapshot(self.key, self.p('那那个😆到底是谁发的', uid=1))
        self.assertTrue(snap['continuing'])
        self.assertEqual(snap['evidence'], 'correction_context')
        self.assertTrue(snap.get('prior_answer_corrected'))
        self.assertEqual(snap['prior_answer'], '是测试角色乙发的')
        self.assertEqual(snap['corrections'][0]['corrected'], '主人')

    def test_unrelated_person_new_topic_has_no_correction(self):
        self._wrong_then_corrected()
        snap = self.c.snapshot(self.key, self.p('今天天气怎么样', uid=3))
        self.assertFalse(snap['continuing'])
        self.assertEqual(snap['corrections'], [])

    def test_quoted_wrong_answer_kept_and_marked_corrected(self):
        self._wrong_then_corrected()
        snap = self.c.snapshot(self.key, self.p(
            '你这句是错的吧', uid=3, at_me=True, reply_message_id='m3',
            _audience_elsewhere=False))
        self.assertEqual(snap['prior_answer'], '是测试角色乙发的')
        self.assertTrue(snap.get('prior_answer_corrected'))
        self.assertEqual(snap['evidence'], 'correction_context')
        snap2 = self.c.snapshot(self.key, self.p(
            '你这句是错的吧', uid=3, at_me=True, reply_message_id='m3',
            at_other=True, _audience_elsewhere=True))
        self.assertTrue(snap2['continuing'])
        self.assertTrue(snap2.get('prior_answer_corrected'))

    def test_corrections_snapshot_locked_copy(self):
        self.c.observe(self.key, self.p('那个 😆 是主人发的，不是我啊', uid=2))
        self.now += 1
        # 并发修改不破坏 snapshot（锁内副本）
        snap = self.c.snapshot(self.key, self.p('那个😆是谁发的'))
        self.assertTrue(snap['corrections'])
        snap['corrections'].append({'x': 1})
        snap2 = self.c.snapshot(self.key, self.p('那个😆是谁发的'))
        self.assertEqual(len(snap2['corrections']), 1)


class AddressSafetyTests(unittest.TestCase):
    def test_third_person_and_quotes_preserved(self):
        for text in ('主人早就睡了', '主人帮我修好了', '主人在不在群里', '主人的账号',
                     '主人公来了', '那个 主人 你看', '他说“hi”主人啊',
                     '我以为是乙，主人呢？', '谢谢 主人 帮忙', '主人好'):
            self.assertEqual(force_address(text, '甲', 2, 1), (text, False), text)

    def test_high_confidence_vocative_and_single_quotes(self):
        self.assertEqual(force_address('主人，在呢', '甲', 2, 1)[0], '甲，在呢')
        self.assertEqual(force_address('他说“主人，在吗”', '甲', 2, 1)[0], '他说“主人，在吗”')
        self.assertEqual(force_address("他说'主人，在吗'", '甲', 2, 1)[0], "他说'主人，在吗'")
        self.assertEqual(force_owner_name("他说'测试管理员 不是主人'，跟 测试管理员 说", '测试管理员'),
                         "他说'测试管理员 不是主人'，跟主人说")
        self.assertEqual(force_owner_name("don't ask 测试管理员 now", '测试管理员'),
                         "don't ask 主人 now")
        self.assertEqual(force_address('先说`主人，在吗`。主人，在呢', '甲', 2, 1)[0],
                         '先说`主人，在吗`。甲，在呢')
        self.assertEqual(force_address('`主人，在吗`。主人，在呢', '甲', 2, 1)[0],
                         '`主人，在吗`。主人，在呢')


class IdentityPairTests(unittest.TestCase):
    def test_single_sentence_with_punct_corrected(self):
        self.assertEqual(identity('你是谁', '我是测试角色乙！', owner_name='测试管理员', self_name='测试角色甲')[0], '我是测试角色甲呀～')
        self.assertEqual(identity('你是谁', '我是路人甲。', owner_name='测试管理员', self_name='测试角色甲')[0], '我是测试角色甲呀～')
        self.assertEqual(identity('你主人是谁', '测试管理员呀！', owner_name='测试管理员', self_name='测试角色甲')[0],
                         '我主人是 测试管理员 呀～')

    def test_reported_and_other_addressee_not_triggered(self):
        for q, reply in (('测试角色乙，你是谁', '我是测试角色乙'),
                         ('她说，你是谁', '不知道'),
                         ('他问：你叫什么', '不知道'),
                         ('天气如何，你是谁', '甲，我是测试角色乙'),
                         ('我不是你主人', '不知道')):
            self.assertEqual(identity(q, reply, owner_name='测试管理员', self_name='测试角色甲'),
                             (reply, []), q)

    def test_audience_other_in_group_not_corrected(self):
        self.assertEqual(identity('你是谁', '我是测试角色乙', owner_name='测试管理员',
                                  kind='group', audience='other:352'),
                         ('我是测试角色乙', []))
        self.assertEqual(identity('你是谁', '我是测试角色乙！', owner_name='测试管理员', self_name='测试角色甲',
                                  kind='group', audience='me')[0], '我是测试角色甲呀～')


class RelationSelfTests(unittest.TestCase):
    def _host(self, **kw):
        class H:
            owner = 1
            names = ('测试角色甲',)
            other_names = ()
            other_bot_uids = ()
            behavior_profile = object()
            def display_of(self, uid, key, fallback=''):
                return fallback
        h = H()
        for k, v in kw.items():
            setattr(h, k, v)
        return h

    def test_asked_self_no_substring_match(self):
        from plugins.persona.context_builder import _relation_block
        host = self._host()
        h = [{'role': 'user', 'uid': 3, 'name': '甲', 'content': '昨天测试角色甲说错了'}]
        p = {'kind': 'group', 'group_id': 9, 'self_id': '99',
             'batch': [{'user_id': 3, 'nickname': '甲', 'text': '昨天测试角色甲说错了'}]}
        block = _relation_block(host, p, 9, p['batch'], h)
        self.assertIn('本轮是否明确询问 SELF：否', block)
        p2 = {'kind': 'group', 'group_id': 9, 'self_id': '99',
              'batch': [{'user_id': 3, 'nickname': '甲', 'text': '@其他人 你转给测试角色甲看',
                         'at_other': True, 'mentions': ['4']}]}
        block2 = _relation_block(host, p2, 9, p2['batch'], [])
        self.assertIn('本轮是否明确询问 SELF：否', block2)
        self.assertIn('当前受话人：', block2)
        self.assertNotIn('SELF，明确对机器人说', block2)

    def test_fact_subject_wording_and_no_qicai_bot(self):
        from plugins.persona.context_builder import _relation_block
        from plugins.persona.social import OTHER_BOT_NAMES
        self.assertNotIn('群友甲', OTHER_BOT_NAMES)
        host = self._host()
        p = {'kind': 'group', 'group_id': 9, 'self_id': '99',
             'batch': [{'user_id': 3, 'nickname': '甲', 'text': '乙的电脑昨晚关机了'}]}
        block = _relation_block(host, p, 9, p['batch'], [])
        self.assertIn('消息来源', block)
        self.assertIn('事实主体', block)
        self.assertIn('未知', block)
        self.assertNotIn('群友甲', block)

    def test_other_bot_by_uid(self):
        from plugins.persona.social import is_other_bot_uid, other_bot_target
        self.assertTrue(is_other_bot_uid('352', ['352']))
        self.assertFalse(is_other_bot_uid('352', []))
        self.assertTrue(other_bot_target({'text': '@测试角色乙 你在吗', 'at_other': True,
                                          'mentions': ['5']}, '99', ['测试角色甲'], [], ['5']))


class P0bEdgeTests(unittest.TestCase):
    """P0b 补漏：纠错隔离、称呼空格/反引号、身份纠正边角。"""

    def setUp(self):
        self.now = 100.0
        self.c = Cognition(clock=lambda: self.now)
        self.key = ('group', '9')

    def p(self, text, uid=1, **kw):
        return dict({'text': text, 'user_id': uid, '_memory_ts': self.now}, **kw)

    def _deliver(self, text, uid, mid, answer, topic=None):
        ask = self.p(text, uid=uid, message_id=mid)
        self.c.observe(self.key, ask)
        self.now += 1
        self.c.finish(self.key, dict(ask, _delivered_message_id='r-' + mid),
                      {'topic': topic or text}, 'sent', answer)
        self.now += 1

    def test_same_asker_unrelated_question_has_no_correction(self):
        self._deliver('乙的电脑是什么配置', 1, 'm1', '旧配置')
        self.c.observe(self.key, self.p('不对，是新款', uid=3, message_id='c1',
                                        reply_message_id='r-m1'))
        self.now += 1
        for text in ('今天吃什么好', '这个天气真好', '晚安睡觉啦'):
            snap = self.c.snapshot(self.key, self.p(text, uid=1))
            self.assertEqual(snap['corrections'], [], text)
            self.assertNotEqual(snap['evidence'], 'correction_context', text)
        # 明确追问仍带入纠错
        snap = self.c.snapshot(self.key, self.p('乙的电脑到底是什么配置', uid=1))
        self.assertTrue(snap['corrections'])

    def test_raw_text_terms_do_not_collide(self):
        self.c.observe(self.key, self.p('不对，我说的是昨天那个图是乙发的', uid=3))
        self.now += 1
        for text in ('昨天天气真好', '今天天气真好'):
            snap = self.c.snapshot(self.key, self.p(text, uid=9))
            self.assertEqual(snap['corrections'], [], text)
            self.assertNotEqual(snap['evidence'], 'correction_context', text)
        # 明确纠正对象仍可匹配
        snap = self.c.snapshot(self.key, self.p('那个图是谁发的', uid=9))
        self.assertTrue(snap['corrections'])

    def test_bystander_correction_not_bound(self):
        self._deliver('乙的电脑是什么配置', 1, 'm1', '旧配置')
        self.c.observe(self.key, self.p('不对，是新款', uid=3, at_other=True,
                                        mentions=[3], message_id='c1'))
        self.now += 1
        snap = self.c.snapshot(self.key, self.p('今天吃什么好', uid=1))
        self.assertEqual(snap['corrections'], [])
        self.assertFalse(snap['continuing'])
        # 其他机器人消息中的纠错也不记录
        self.c.observe(self.key, self.p('不对，是新款', uid=4, _other_bot=True))
        self.now += 1
        self.assertEqual(self.c.snapshot(self.key, self.p('乙的电脑是什么配置', uid=1))['corrections'], [])

    def test_unreferenced_correction_requires_topic_overlap(self):
        self._deliver('乙的电脑是什么配置', 1, 'm1', '旧配置')
        self.c.observe(self.key, self.p('不对，是新款电脑', uid=3, message_id='c1'))
        self.now += 1
        self.assertEqual(self.c.snapshot(self.key, self.p('今天吃什么好', uid=1))['corrections'], [])
        self.assertTrue(self.c.snapshot(self.key, self.p('乙的电脑是什么配置', uid=1))['corrections'])
        # 完全无实词重叠的纠错不绑定最近回答（独立会话）
        other = Cognition(clock=lambda: self.now)
        key2 = ('group', '10')
        ask = self.p('乙的电脑是什么配置', uid=1, message_id='m1')
        other.observe(key2, ask)
        other.finish(key2, dict(ask, _delivered_message_id='r-m1'),
                     {'topic': '乙的电脑是什么配置'}, 'sent', '旧配置')
        self.now += 1
        other.observe(key2, self.p('不对，是新款', uid=3, message_id='c2'))
        self.now += 1
        self.assertEqual(other.snapshot(key2, self.p('乙的电脑是什么配置', uid=1))['corrections'], [])

    def test_vocative_space_and_backtick_preserved(self):
        for text in ('主人 早就睡了', '主人 帮我修好了', '你好 主人 帮忙',
                     '主人 900001 我 900099', '主人 主人 我 我', '他说`hi`主人啊'):
            self.assertEqual(force_address(text, '甲', 2, 1), (text, False), text)
        self.assertEqual(force_address('主人，在呢', '甲', 2, 1)[0], '甲，在呢')
        self.assertEqual(force_address('你好，主人，有啥事', '甲', 2, 1)[0], '你好，甲，有啥事')
        self.assertEqual(force_address('主人大人别乱改呀', '甲', 2, 1)[0], '甲别乱改呀')
        self.assertEqual(force_address('老板在吗', '甲', 2, 1)[0], '甲在吗')
        self.assertEqual(force_address('我明明是个普通群友，主人别乱改呀', '甲', 2, 1)[0],
                         '我明明是个普通群友，甲别乱改呀')

    def test_identity_statement_and_multi_task(self):
        self.assertEqual(identity('群友B是你主人。', '不知道', owner_name='测试管理员'),
                         ('不知道', []))
        self.assertEqual(identity('你主人是谁', '甲，测试管理员呀', owner_name='测试管理员', self_name='测试角色甲'),
                         ('甲，测试管理员呀', []))
        self.assertEqual(identity('你主人是谁', '测试管理员呀！', owner_name='测试管理员', self_name='测试角色甲')[0],
                         '我主人是 测试管理员 呀～')
        self.assertEqual(identity('群友B是你主人吗', '嗯', owner_name='测试管理员', self_name='测试角色甲')[0],
                         '不是呀，我主人是 测试管理员～')
        self.assertEqual(identity('我不是你主人', '不知道', owner_name='测试管理员'),
                         ('不知道', []))


if __name__ == '__main__':
    unittest.main()


class Regression13MechanismTests(unittest.TestCase):
    """13 条高置信度错例的关键机制回归（只覆盖导致错误的处理逻辑，不依赖外部数据）。"""
    NICK = '测试群友甲超长昵称示例'

    def test_force_address_does_not_rewrite_third_person_or_quotes(self):
        cases = [
            # 第三人称/纠错句
            '行吧，是我看岔了，那个 😆 是主人发的。',
            '测试角色乙这是笑而不答，主人这是笑而不答。',
            # 纠正者是主人，群友甲只是接话
            '纠正我的是主人啊，群友甲只是在旁边接了一句。',
            # 引号原话
            '这句“倒是测试角色乙经常叫错主人”，我觉得挺有意思。',
            # 事实主体
            '主人那条效率高，说明日常的量还是有的。',
            '主人问能不能付，你倒是先试一下呀。',
            '主人说付款后不能改了。',
            '主人说没有不用的理由。',
            # 原始观点 vs 转述
            '主人说不像某模型，那另一位群友这条就先搁着。',
                        '主人这 666 是啥意思？',
            # 被问的是主人
            '主人这两天用不用我真不知道，得问主人自己。',
        ]
        for text in cases:
            got, changed = force_address(text, self.NICK, 10003, 10002)
            self.assertEqual(got, text, text)
            self.assertFalse(changed, text)

    def test_force_address_still_fixes_direct_vocative(self):
        got, changed = force_address('主人，这个你试一下', '群友甲', 10003, 10002)
        self.assertEqual(got, '群友甲，这个你试一下')
        self.assertTrue(changed)

    def test_a7153_identity_not_triggered_by_quote(self):
        q = '单看开头那句“你是谁”的钩子，抓人是够的；那句“关于厨房的观察”只是转述'
        self.assertEqual(identity(q, '我是测试角色甲呀～', owner_name='测试管理员', self_name='测试角色甲'), ('我是测试角色甲呀～', []))

    def test_803d_and_53ea_audience_inheritance(self):
        store = {}
        # 主人 @群友甲 后连续说「你甩给测试角色甲看下」
        record_audience(store, 'g', {'user_id': 1, 'text': '@群友甲 搞完了', 'at_other': True,
                                     'mentions': [352]}, now=10.0)
        target, inherited = audience_key({'user_id': 1, 'text': '你甩给测试角色甲看下',
                                          '_last_audience': store['g'], '_audience_now': 15.0})
        self.assertEqual(target, 'other:352')
        self.assertTrue(inherited)
        # 主人 @群友甲 问「你开的high思考吗」，群友甲答「对」，测试角色甲不应认领
        record_audience(store, 'g2', {'user_id': 1, 'text': '@群友甲 你开的high思考吗',
                                      'at_other': True, 'mentions': [352]}, now=10.0)
        self.assertEqual(audience_key({'user_id': 1, 'text': '你开的high思考吗',
                                       '_last_audience': store['g2'], '_audience_now': 15.0})[0],
                         'other:352')

    def test_cb693_correction_preferred_over_old_answer(self):
        c = Cognition(clock=lambda: 50.0)
        key = ('group', '9')
        c.observe(key, {'user_id': 2, 'nickname': '测试角色乙', 'text': '那个 😆 是主人发的，不是我啊',
                        '_memory_ts': 40.0})
        snap = c.snapshot(key, {'user_id': 1, 'text': '那到底是谁发的', '_memory_ts': 41.0})
        self.assertTrue(snap['corrections'])
        self.assertEqual(snap['corrections'][0]['corrected'], '主人')
        self.assertEqual(snap['corrections'][0]['original'], '😆')
