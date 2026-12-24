"""V7 social-routing and bounded recovery regressions."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from plugins.persona.social import direct_name, requests_space, current_distress
from plugins.persona.cognition import Cognition
from plugins.persona.behavior import TurnPolicy, Profile
from test_cognition import IntegrationTests as BaseIntegration
from plugins.memory import MemoryService
import tempfile


class RoutingTests(unittest.TestCase):
    def test_direct_name_not_mention(self):
        for text in ('测试角色甲你在吗', '在吗，测试角色甲', '喂，测试角色甲帮我看看'):
            self.assertTrue(direct_name(text, ['测试角色甲']), text)
        for text in ('我看到测试角色甲', '测试角色甲的作者', '测试角色甲是个机器人', '“测试角色甲帮我”是例句'):
            self.assertFalse(direct_name(text, ['测试角色甲']), text)

    def test_stop_is_not_partial_task(self):
        self.assertTrue(requests_space('测试角色甲，先别回我了', ['测试角色甲']))
        self.assertFalse(requests_space('别理我之前说的方案，重新写一个'))
        self.assertFalse(requests_space('不用回复我的旧问题，看看新的'))

    def test_distress_current_not_stale_or_reported(self):
        p = {'text':'我真的撑不住了', '_emotion_observation':{'distress':True,'attributed_to':'unknown'}}
        self.assertTrue(current_distress(p))
        self.assertFalse(current_distress(dict(p, at_other=True)))
        self.assertFalse(current_distress(dict(p, text='我朋友说他撑不住了')))
        self.assertFalse(current_distress(dict(p, text='我说的是服务器撑不住了')))
        self.assertFalse(current_distress(dict(p, _emotion_observation={'distress':True,'out_of_order':True})))
        self.assertFalse(TurnPolicy.build(Profile(),dict(p,kind='group'),'gates').may_silence)

    def test_fallback_never_becomes_answer_anchor(self):
        clock=[100.]
        c=Cognition(clock=lambda:clock[0]); key=('group','9')
        c.finish(key,{'user_id':8,'text':'解释一下 Python'}, {}, 'fallback_sent','刚才没能给出有效回答')
        clock[0]+=1
        self.assertFalse(c.snapshot(key,{'user_id':8,'text':'再解释一遍'})['continuing'])
        self.assertEqual(c.stats(key),{'fallback_sent':1})


class RecoveryTests(BaseIntegration):
    # These are additional integration checks; inherited regressions also run.
    def test_real_sqlite_recall_and_scope(self):
        p=self.persona
        with tempfile.TemporaryDirectory() as tmp:
            memory=MemoryService(tmp, {'backend':'sqlite','migrate':False})
            try:
                self.ctx.provide('memory',memory)
                memory.store.insert('group',7,'SQLite 数据库怎么备份：本群项目约定每周留存快照。',layer='DL2')
                memory.store.insert('group',8,'SQLite 数据库怎么备份：其他群机密标记 CROSS_GROUP_123。',layer='DL2')
                memory.migrator.backfill_entries_origin(grant_safe_recall=True)
                self.ctx.provide('llm',lambda *a,**k:'使用在线备份接口。')
                self.ctx.provide('sender',lambda *a: {'status':'ok','retcode':0})
                a=self.p('SQLite 数据库怎么备份',at_me=True)
                p.record_incoming(a)
                self.assertTrue(p.reply(a,'at'))
                b=self.p('再简单点呢')
                p.record_incoming(b)
                prompt='\n'.join(m['content'] for m in p.build_messages(b))
                self.assertTrue(b['_cognition']['continuing'])
                self.assertIn('【和这句话有关的旧事】',prompt)
                self.assertIn('本群项目约定每周留存快照',prompt)
                self.assertNotIn('CROSS_GROUP_123',prompt)
            finally:
                memory.close()

    def test_agent_trace_never_reexecuted(self):
        p=self.persona; sent=[]
        self.ctx.provide('llm',lambda *a,**k:self.fail('unexpected second model call'))
        self.ctx.provide('sender',lambda _,text:sent.append(text))
        with patch.object(p,'generate',return_value=('<SILENT>',[{'tool':'test','result':{'ok':True}}])) as gen:
            self.assertTrue(p.reply(self.p('帮我执行这个任务',at_me=True),'at'))
            self.assertEqual(gen.call_count,1)
        self.assertIn('没能给出有效回答',sent[0]);self.assertEqual(p.cognition.stats(self.key)['fallback_sent'],1)

    def test_recovery_runs_output_safety(self):
        p=self.persona; sent=[]
        self.ctx.provide('sender',lambda _,text:sent.append(text))
        class Safety:
            def check_out(self,text):return (False,['test'])
        self.ctx.provide('safety',Safety())
        with patch.object(p,'generate',return_value=('<SILENT>',[])), patch.object(self.ctx,'get',wraps=self.ctx.get):
            self.ctx.provide('llm',lambda *a,**k:'有效回答但被安全模块阻止')
            self.assertIsNone(p.reply(self.p('帮我解释这个函数',at_me=True),'at'))
        self.assertEqual(sent,[])

    def test_user_space_beats_model(self):
        self.ctx.provide('llm',lambda *a,**k:self.fail('should not call model'))
        self.ctx.provide('sender',lambda *a:self.fail('should not send'))
        self.assertIsNone(self.persona.reply(self.p('测试角色甲，先别回我了',at_me=True),'at'))
        self.assertEqual(self.persona.cognition.stats(self.key)['user_space'],1)

    def test_model_safety_refusal_is_not_retried(self):
        p=self.persona; sent=[]; calls=[]
        def model(*a,**k):calls.append(1);return '这项请求我不能协助。'
        self.ctx.provide('llm',model);self.ctx.provide('sender',lambda _,text:sent.append(text))
        self.assertTrue(p.reply(self.p('帮我做这个操作',at_me=True),'at'))
        self.assertEqual(len(calls),1);self.assertEqual(sent,['这项请求我不能协助。'])

class CorpusTests(unittest.TestCase):
    def test_corpora(self):
        for name in ('dialogue_100.example.json','contrast_cases.example.json'):
            with self.subTest(name=name):
                run=subprocess.run([sys.executable,str(ROOT/'tools'/'evaluate_100.py'),'--cases',str(ROOT/'examples'/name)],capture_output=True,text=True,timeout=90)
                self.assertEqual(run.returncode,0,run.stdout+run.stderr)

if __name__=='__main__':unittest.main()
