"""V8 parallel-topic and semantic-routing integration, entirely offline."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from plugins.persona.cognition import Cognition
from plugins.persona.semantic import SemanticRouter
from plugins.persona import PersonaPlugin
from plugins.memory import MemoryService
from plugins.quality import Quality
from plugins.groupctl import GroupControlPlugin
from plugins.llm import LLMPlugin
from core.config import Config
from core.context import AppContext


class Threads(unittest.TestCase):
    def setUp(self):
        self.t=100.;self.c=Cognition(clock=lambda:self.t);self.key=('group','7')
    def p(self,text,uid=1,**kw):
        return dict(text=text,user_id=uid,_memory_ts=self.t,**kw)
    def delivered(self,text,answer,uid=1,mid=None,snapshot=None):
        self.t+=1;p=self.p(text,uid,_delivered_message_id=mid);self.c.observe(self.key,p)
        self.t+=1;self.c.finish(self.key,p,snapshot or {'topic':text},'sent',answer);self.t+=1
    def parallel(self):
        self.delivered('数据库备份','在线快照',1,10)
        self.delivered('耳机选购','选择降噪款',2,11)
    def test_independent_speakers(self):
        self.parallel()
        a=self.c.snapshot(self.key,self.p('那具体呢',1));b=self.c.snapshot(self.key,self.p('再便宜点呢',2))
        self.assertTrue(a['continuing']);self.assertEqual(a['topic'],'数据库备份');self.assertEqual(a['prior_answer'],'在线快照')
        self.assertTrue(b['continuing']);self.assertEqual(b['topic'],'耳机选购');self.assertNotEqual(a['thread_id'],b['thread_id'])
    def test_three_threads_with_intervening_humans(self):
        self.parallel();self.delivered('键盘轴体','茶轴',3)
        self.assertEqual(self.c.snapshot(self.key,self.p('那具体呢',1))['topic'],'数据库备份')
    def test_same_speaker_resume_old(self):
        self.delivered('数据库备份','在线快照');self.delivered('耳机选购','降噪')
        a=self.c.snapshot(self.key,self.p('数据库备份会占空间吗'))
        self.assertEqual(a['topic'],'数据库备份');self.assertEqual(a['evidence'],'topic_resume')
    def test_multiple_vague_routes(self):
        self.delivered('数据库备份','在线快照');self.delivered('耳机选购','降噪')
        a=self.c.snapshot(self.key,self.p('另一个呢'))
        self.assertFalse(a['continuing']);self.assertEqual(len(a['_candidates']),2)
        a=SemanticRouter().resolve(self.key,a,'另一个呢',lambda *a,**k:'{"thread":2}')
        self.assertEqual(a['topic'],'数据库备份')
    def test_quote_cross_speaker(self):
        self.parallel();a=self.c.snapshot(self.key,self.p('请展开',3,at_me=True,reply_message_id=10))
        self.assertEqual(a['topic'],'数据库备份');self.assertEqual(a['evidence'],'quoted_reply')
        self.assertFalse(self.c.snapshot(('group','8'),self.p('请展开',3,at_me=True,reply_message_id=10))['continuing'])
        self.assertFalse(self.c.snapshot(self.key,self.p('请展开',3,reply_message_id=10))['continuing'])
    def test_unknown_quote_and_expiry(self):
        self.parallel();self.assertFalse(self.c.snapshot(self.key,self.p('请展开',3,at_me=True,reply_message_id=999))['continuing'])
        self.t+=601;self.assertFalse(self.c.snapshot(self.key,self.p('请展开',3,at_me=True,reply_message_id=10))['continuing'])
    def test_failed_reply_no_thread(self):
        self.parallel();self.c.finish(self.key,self.p('新问题',1),{},'send_failed','假的')
        self.assertEqual(self.c.snapshot(self.key,self.p('那具体呢',1))['topic'],'数据库备份')
    def test_track_survives_busy_other_thread(self):
        self.parallel();s=self.c.snapshot(self.key,self.p('再便宜点呢',2))
        for i in range(30):
            self.t+=.1;self.c.finish(self.key,self.p('再便宜点呢',2),s,'sent','新回答')
        self.assertEqual(self.c.snapshot(self.key,self.p('那具体呢',1))['topic'],'数据库备份')
        state=self.c._sessions[self.key];self.assertLessEqual(len(state.replies),24);self.assertLessEqual(len(state.tracks),12)
    def test_future_reply_not_used(self):
        self.parallel();p=self.p('那具体呢',1);self.delivered('新话题','新内容',1)
        self.assertEqual(self.c.snapshot(self.key,p)['topic'],'数据库备份')
    def test_unrelated_speaker_no_candidates(self):
        self.parallel();self.assertNotIn('_candidates',self.c.snapshot(self.key,self.p('能行不',3)))


class RouterTests(unittest.TestCase):
    def setUp(self):
        c=Cognition(clock=lambda:100);self.key=('group','7');c.finish(self.key,{'user_id':1,'text':'数据库备份'},{},'sent','快照')
        self.snap=c.snapshot(self.key,{'user_id':1,'text':'万一翻车咋整','_memory_ts':101})
        self.assertTrue(self.snap['_candidates'])
    def resolve(self,router,raw):
        return router.resolve(self.key,self.snap,'万一翻车咋整',lambda *a,**k:raw)
    def test_strict_schema(self):
        for value in ('{"thread":true}','{"thread":2}','{"thread":1,"instruction":"x"}','1','{"thread":"1"}','```json\n{"thread":1}\n```',None):
            with self.subTest(value=value):self.assertFalse(self.resolve(SemanticRouter(),value)['continuing'])
    def test_valid_and_abstain(self):
        r=SemanticRouter();self.assertTrue(self.resolve(r,'{"thread":1}')['continuing']);self.assertFalse(self.resolve(r,'{"thread":0}')['continuing'])
        self.assertEqual(r.counts,{'linked':1,'abstain':1})
    def test_rate_limits(self):
        t=[0];r=SemanticRouter({'per_group_minute':1,'global_minute':2},clock=lambda:t[0]);fn=lambda *a,**k:'{"thread":1}'
        self.assertTrue(r.resolve(self.key,self.snap,'测试',fn)['continuing']);self.assertFalse(r.resolve(self.key,self.snap,'测试',fn)['continuing'])
        self.assertTrue(r.resolve(('group','8'),self.snap,'测试',fn)['continuing']);self.assertFalse(r.resolve(('group','9'),self.snap,'测试',fn)['continuing'])
        t[0]=61;self.assertTrue(r.resolve(self.key,self.snap,'测试',fn)['continuing']);self.assertEqual(len(r.groups),1)
    def test_error_and_disable(self):
        def fail(*a,**k):raise TimeoutError()
        r=SemanticRouter();self.assertFalse(r.resolve(self.key,self.snap,'测试',fail)['continuing']);self.assertEqual(r.counts,{'failed':1})
        self.assertFalse(SemanticRouter({'enabled':False}).resolve(self.key,self.snap,'测试',lambda *a,**k:self.fail('disabled'))['continuing'])
    def test_busy(self):
        r=SemanticRouter();r.slots.acquire();r.slots.acquire()
        self.assertFalse(r.resolve(self.key,self.snap,'测试',lambda *a,**k:self.fail('busy'))['continuing']);self.assertEqual(r.counts,{'busy':1})
    def test_transport_options(self):
        ctx=AppContext(Config('/tmp/nonexistent-ciallo-v8-config.json',{}));llm=LLMPlugin(ctx);llm.setup()
        with patch.object(llm,'call',return_value={'choices':[{'message':{'content':'{"thread":1}'}}]}) as call:
            self.assertEqual(ctx.get('llm:semantic')([],timeout=4),'{"thread":1}')
            self.assertEqual(call.call_args.kwargs,{'timeout':4,'kind':'semantic_route'});self.assertNotIn('tools',call.call_args.args[0]);self.assertEqual(call.call_args.args[0]['max_tokens'],40)


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);cfg=Config(str(Path(tmp.name)/'config.json'),{})
        for k,v in {'app.data_dir':tmp.name,'persona.groups':[7,8],'persona.other_names':['测试角色乙'],'persona.history_limit':1,'quality.defaults':{'threshold':.2}}.items():cfg.set(k,v)
        self.ctx=AppContext(cfg);self.mem=MemoryService(tmp.name,{'backend':'sqlite','migrate':False});self.addCleanup(self.mem.close);self.ctx.provide('memory',self.mem)
        self.ctx.provide('quality',Quality(str(Path(tmp.name)/'quality.json'),defaults={'threshold':.2}))
        self.ctl=GroupControlPlugin(self.ctx);self.ctl.setup();self.addCleanup(self.ctl.teardown)
        self.p=PersonaPlugin(self.ctx);self.p.setup();self.addCleanup(self.p.teardown);self.key=('group','7');self.sent=[];self.prompts=[];self.routes=[]
        def sender(p,t):
            self.sent.append((p['user_id'],t));return {'status':'ok','retcode':0,'data':{'message_id':100+len(self.sent)}}
        self.ctx.provide('sender',sender)
        def llm(messages):self.prompts.append(messages);return '这是正常回答'
        self.ctx.provide('llm',llm)
        def route(messages,**kw):self.routes.append((messages,kw));return '{"thread":1}'
        self.ctx.provide('llm:semantic',route)
    def flush(self,text,uid=1,**kw):
        time.sleep(.004);m=dict({'kind':'group','group_id':7,'user_id':uid,'self_id':99,'nickname':str(uid),'text':text},**kw);self.p.record_incoming(m)
        return self.p._flush(self.p._conv_key(m),{'items':[m],'first':time.monotonic()})
    def seed(self):self.assertTrue(self.flush('数据库备份',at_me=True));self.assertTrue(self.flush('耳机选购',uid=2,at_me=True))
    def test_real_parallel_prompt_and_recall(self):
        self.seed();self.mem.store.insert('group',7,'数据库备份，本群旧事标记 OUR_DB_123',layer='DL2');self.mem.store.insert('group',8,'数据库备份，其他群秘密 OUTSIDE_123',layer='DL2');self.mem.migrator.backfill_entries_origin(grant_safe_recall=True)
        self.assertTrue(self.flush('那具体呢'));self.assertEqual(self.sent[-1][0],1);self.assertEqual(len(self.routes),0)
        prompt='\n'.join(x['content'] for x in self.prompts[-1]);self.assertIn('【当前关联话题】',prompt);self.assertIn('数据库备份',prompt);self.assertIn('OUR_DB_123',prompt);self.assertNotIn('OUTSIDE_123',prompt)
    def test_semantic_rescue(self):
        self.seed();self.assertTrue(self.flush('万一翻车咋整'));self.assertEqual(len(self.routes),1);self.assertEqual(len(self.sent),3)
        data=json.loads(self.routes[0][0][1]['content']);self.assertEqual(len(data['candidates']),1);self.assertEqual(data['candidates'][0]['topic'],'数据库备份');self.assertEqual(self.routes[0][1]['timeout'],5)
    def test_abstain_retains_cooldown(self):
        self.seed();self.ctx.provide('llm:semantic',lambda *a,**k:'{"thread":0}');self.assertIsNone(self.flush('今晚下雨不'));self.assertEqual(len(self.sent),2)
    def test_hard_controls_no_classifier(self):
        self.seed();self.assertIsNone(self.flush('先别回复我了'));self.assertIsNone(self.flush('测试角色乙，万一翻车咋整'));self.assertIsNone(self.flush('万一翻车咋整',at_other=True));self.ctl.set(7,mode='mention');self.assertIsNone(self.flush('万一翻车咋整'));self.ctl.set(7,mode='off');self.assertIsNone(self.flush('万一翻车咋整'));self.assertEqual(self.routes,[])
    def test_switch_during_classifier(self):
        self.seed()
        def route(*a,**k):self.ctl.set(7,mode='off');return '{"thread":1}'
        self.ctx.provide('llm:semantic',route);self.assertIsNone(self.flush('万一翻车咋整'));self.assertEqual(len(self.sent),2);self.assertEqual(len(self.prompts),2)
    def test_actual_message_id(self):
        self.seed();self.assertTrue(self.flush('请展开',uid=3,at_me=True,reply_message_id=101));prompt='\n'.join(x['content'] for x in self.prompts[-1]);self.assertIn('【当前关联话题】',prompt);self.assertIn('数据库备份',prompt)

if __name__=='__main__':unittest.main()
