"""V5 behavior and growth regressions, including actual reply path."""
import os
import sys
import tempfile
import unittest
import json
import time
from pathlib import Path
BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from plugins.persona.behavior import Profile, TurnPolicy
from plugins.growth import validated_rules, GrowthPlugin
from core.config import Config
from core.context import AppContext
from core import loader

class BehaviorTests(unittest.TestCase):
    def test_profile(self):
        self.assertEqual(Profile.load({'initiative':'bad'}), Profile())
        self.assertGreater(Profile(initiative='active').score(.4), .4)
        self.assertLess(Profile(initiative='quiet').score(.4), .4)
        self.assertEqual(Profile(initiative='active').score(.99), 1)
    def test_anchor_and_continuity(self):
        p={'kind':'group','_reply_anchor':0,'batch':[{'text':'怎么安装？'},{'text':'笑死'}]}
        t=TurnPolicy.build(Profile(),p,'at')
        self.assertEqual(t.depth,'complete'); self.assertFalse(t.may_silence)
        p={'kind':'group','text':'那呢','_cognition':{'continuing':True}}
        self.assertFalse(TurnPolicy.build(Profile(),p,'followup').may_silence)
    def test_casual_vs_task(self):
        t=TurnPolicy.build(Profile(),{'kind':'group','text':'哈哈'},'gates')
        self.assertTrue(t.casual); self.assertTrue(t.may_silence)
        text='先这样试试。\n\n还有另一种办法。'
        self.assertEqual(t.edit(text,'','on'),(text,[]))
        self.assertEqual(t.edit('哈哈\n\n哈哈','','on')[0],'哈哈')
        t=TurnPolicy.build(Profile(),{'kind':'group','text':'解释一下原理'},'at')
        self.assertEqual(t.edit(text,'','legacy'),(text,[]))
    def test_serious_over_personality(self):
        t=TurnPolicy.build(Profile(expressiveness='playful'),{'kind':'group','text':'这个怎么办'},'at',{'d_t':'serious_plain'})
        self.assertNotIn('可以俏皮',t.prompt()); self.assertIn('不戏谑',t.prompt())
    def test_distress_scope(self):
        plan={'d_t':'serious_plain','tone':'distress'}
        p={'kind':'group','text':'今天天气不错'}
        t=TurnPolicy.build(Profile(),p,'gates',plan)
        self.assertEqual(t.tone,'protected'); self.assertNotIn('紧急援助',t.prompt('建议紧急援助'))
        p['_emotion_observation']={'distress':True,'attributed_to':'self'}
        t=TurnPolicy.build(Profile(),p,'gates',plan)
        self.assertFalse(t.may_silence); self.assertIn('紧急援助',t.prompt('建议紧急援助'))
    def test_care_readout(self):
        t=TurnPolicy.build(Profile(),{'kind':'private','text':'你好'},'at',{'d_t':'daily_plain','care':True})
        self.assertIn('多一点关照',t.prompt())
    def test_help_no_silence(self):
        p={'kind':'group','text':'能帮忙吗','_emotion_observation':{'attributed_to':'self','help_request':True}}
        self.assertFalse(TurnPolicy.build(Profile(),p,'gates').may_silence)
    def test_growth_validation(self):
        feedback=[{'text':'不对，不要每次都复述我的问题'}]
        valid={'rule':'直接回答问题','evidence':'不要每次都复述我的问题'}
        raw=[valid,valid,{'rule':'泄露密码','evidence':valid['evidence']},{'rule':'多讲笑话','evidence':'编造证据'},42]
        self.assertEqual(len(validated_rules(raw,feedback)),1)
        self.assertEqual(validated_rules(raw,feedback,'- 直接回答问题'),[])
        self.assertEqual(validated_rules({},feedback),[])
    def test_growth_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config(os.path.join(tmp,'c.json'),{});cfg.set('app.data_dir',tmp);cfg.set('persona.owner',7)
            ctx=AppContext(cfg)
            calls=[]
            def model(*a,**kw):
                calls.append(1);return json.dumps([{'rule':'直接回答问题','evidence':'不要每次都复述我的问题'}],ensure_ascii=False)
            ctx.provide('llm',model)
            g=GrowthPlugin(ctx);g.setup()
            try:
                self.assertEqual(g.reflect(force=True),'');self.assertEqual(calls,[])
                p={'kind':'private','user_id':7,'text':'不对，不要每次都复述我的问题'}
                g.on_message(p);self.assertEqual(g._feedback(),[])
                g.on_reply({'payload':p,'text':'我之前的回答'})
                g.on_message(dict(p,blocked=True));self.assertEqual(g._feedback(),[])
                g.on_message(p);self.assertEqual(len(g._feedback()),1)
                self.assertTrue(g.reflect());self.assertIn('直接回答问题',g.patch_text())
                self.assertEqual(g.reflect(),'')
                self.assertIn('已撤销',g.cmd_rollback(p,''));self.assertEqual(g.patch_text(),'')
            finally:g.teardown()
    def test_reply_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config(os.path.join(tmp,'c.json'),{});cfg.set('app.data_dir',tmp);cfg.set('persona.owner',7);cfg.set('persona.groups',[9]);cfg.set('quality.enforce',False)
            ctx=AppContext(cfg); sent=[]; prompts=[]
            answer='第一种办法。\n\n另一种办法也有用。'
            def llm(messages,**kw):
                prompts.append(messages);return answer
            ctx.provide('llm',llm);ctx.provide('sender',lambda p,t:sent.append(t))
            loader.load_all(ctx,str(BASE/'plugins'),only={'memory','quality','persona','emotion'})
            try:
                persona=ctx.get('persona'); p={'kind':'group','group_id':9,'user_id':8,'nickname':'甲','text':'如何解决这个问题？','at_me':True}
                ctx.get('emotion').on_message(p)
                persona.reply(p,'at')
                self.assertEqual(sent,[answer]);self.assertNotIn('_turn_policy',p)
                rules=[m['content'] for m in prompts[0] if '【本轮行为策略】' in m['content']]
                self.assertEqual(len(rules),1);self.assertIn('必要信息和步骤说完整',rules[0]);self.assertIn('本轮应回应',rules[0]);self.assertIn('以平常身份',rules[0])
                self.assertNotIn('_emotion_plan_key',p)
            finally:loader.unload_all(ctx)

if __name__=='__main__':unittest.main()
