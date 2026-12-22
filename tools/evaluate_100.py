#!/usr/bin/env python3
"""Offline, deterministic host-pipeline evaluation. No network or real chat data by default."""
import argparse
import json
import logging
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent

def evaluate(cases, root):
    sys.path.insert(0, str(root))
    from core.config import Config
    from core.persona_card import load as load_persona
    from core.context import AppContext
    from plugins.persona import PersonaPlugin
    from plugins.memory import MemoryService
    from plugins.quality import Quality
    from plugins.groupctl import GroupControlPlugin
    from plugins.emotion import EmotionPlugin
    rows = []
    for case in cases:
        with tempfile.TemporaryDirectory(prefix='ciallo-eval-') as tmp:
            cfg = Config(str(Path(tmp)/'config.json'), {})
            for k,v in {'app.data_dir':tmp,'onebot.self_id':99,'persona.owner':7,'persona.groups':[9],
                        'persona.reply_cooldown':8,'persona.names':['测试角色甲'],
                        'persona.other_names':['测试角色乙'],'persona.behavior':case.get('behavior',{}),
                        'quality.defaults':{'threshold':case.get('threshold',.2)}}.items():
                cfg.set(k,v)
            card_path = Path(tmp) / 'evaluation.md'
            card_path.write_text('这是用来验证对话流程的模拟角色。', encoding='utf-8')
            cfg.set('persona.file', card_path.name)
            ctx = AppContext(cfg)
            ctx.provide('persona_card', load_persona(cfg))
            memory = MemoryService(tmp)
            ctx.provide('memory',memory)
            ctx.provide('quality',Quality(str(Path(tmp)/'quality.json'),defaults={'threshold':case.get('threshold',.2)}))
            p = PersonaPlugin(ctx); p.setup()
            emotion = EmotionPlugin(ctx); emotion.setup()
            ctl = None
            if case.get('mode') or case.get('frequency'):
                ctl = GroupControlPlugin(ctx);ctl.setup()
                ctl.set(9,mode=case.get('mode'),frequency=case.get('frequency'))
            calls, sent, queries = [], [], []
            def llm(messages, **kw):
                calls.append(messages)
                if case.get('model_error'): raise RuntimeError('simulated failure')
                outputs = case.get('model_outputs')
                if outputs:
                    return outputs[min(len(calls)-1, len(outputs)-1)]
                return case.get('model_output','这是测试回复。')
            def sender(payload, text):
                if case.get('send_failure'): return {'status':'failed','retcode':100}
                sent.append((str(payload.get('user_id')),text))
                return {'status':'ok','retcode':0}
            ctx.provide('llm',llm);ctx.provide('sender',sender)
            kind = case.get('kind','group')
            def msg(raw):
                return dict({'kind':kind,'group_id':9 if kind=='group' else None,'user_id':7,'self_id':99,'nickname':'甲'},**raw)
            key = p._conv_key(msg({}))
            def recall(*a,**kw):
                queries.append(kw.get('query') or '')
                return original(*a,**kw)
            original = memory.prompt_block
            try:
                now=time.time()
                if case.get('previous'):
                    prior=msg(case['previous']); prior['_memory_ts']=now-4
                    # Seed a known prior delivered reply; not a generated prediction.
                    p.cognition.finish(key,prior,{'topic':prior['text']},'sent',case.get('previous_answer','测试中的上一轮回答'))
                if case.get('cooldown'): p.last_reply[key]=now-1
                for event in case.get('history',[]):
                    h=msg(event); emotion.on_message(h); p.record_incoming(h)
                items=[msg(x) for x in case['messages']]
                for item in items:
                    emotion.on_message(item); p.record_incoming(item)
                before=p.cognition.stats(key)
                with patch.object(memory,'prompt_block',side_effect=recall), patch('plugins.groupctl.random.random',return_value=case.get('roll',0.0)):
                    start=time.perf_counter()
                    p._flush(key,{'items':items,'first':time.monotonic()})
                    elapsed=(time.perf_counter()-start)*1000
                after=p.cognition.stats(key)
                outcome=next((k for k,v in after.items() if v>before.get(k,0)),'not_recorded')
                prompt='\n'.join(m['content'] for batch in calls for m in batch)
                actual={'sent':bool(sent),'model_calls':len(calls),'outcome':outcome,
                        'target':sent[0][0] if sent else None,'query':queries[-1] if queries else '',
                        'prompt_chars':sum(len(m['content']) for batch in calls for m in batch),
                        'local_ms':round(elapsed,3), 'output':sent[0][1] if sent else None,
                        'emotion_observations':[x.get('_emotion_observation') for x in items],
                        'policy_prompt': next((m['content'] for b in calls for m in b if '【本轮行为策略】' in m['content']), ''),
                        'prompt_messages': calls[-1] if calls else []}
                expected=case['expect']; errors=[]
                for k,v in expected.items():
                    if k=='prompt_contains': ok=v in prompt
                    elif k=='prompt_excludes':ok=v not in prompt
                    elif k=='query_contains':ok=v in actual['query']
                    elif k=='output_contains':ok=bool(sent and v in sent[0][1])
                    else:ok=actual.get(k)==v
                    if not ok: errors.append(k)
                rows.append({'id':case['id'],'category':case['category'],'description':case.get('description',''),'pass':not errors,'failed_checks':errors,'expected':expected,'actual':actual})
            finally:
                p.teardown()
                emotion.teardown()
                if ctl:ctl.teardown()
                memory.close()
    return rows

def summarize(rows):
    categories={}
    tp=tn=fp=fn=0
    for r in rows:
        c=categories.setdefault(r['category'],{'passed':0,'total':0});c['total']+=1;c['passed']+=int(r['pass'])
        if 'sent' in r['expected']:
            e,a=r['expected']['sent'],r['actual']['sent']
            tp+=int(e and a);tn+=int(not e and not a);fp+=int(not e and a);fn+=int(e and not a)
    return {'passed':sum(r['pass'] for r in rows),'total':len(rows),'categories':categories,
            'delivery_confusion':{'tp':tp,'tn':tn,'fp':fp,'fn':fn},
            'model_calls':sum(r['actual']['model_calls'] for r in rows),
            'prompt_chars':sum(r['actual']['prompt_chars'] for r in rows)}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root',type=Path,default=HERE.parent,help='source tree to evaluate (fresh process)')
    ap.add_argument('--cases',type=Path,default=HERE.parent/'examples'/'dialogue_100.example.json')
    ap.add_argument('--output',type=Path,help='optional JSON report (contains test query text)')
    ap.add_argument('--threshold',type=float,help='override quality threshold (does not override groupctl presets)')
    args=ap.parse_args();logging.basicConfig(level=logging.CRITICAL)
    cases=json.loads(args.cases.read_text(encoding='utf-8'))
    if not isinstance(cases,list) or not cases:
        ap.error('cases must be a nonempty JSON array')
    fields={'sent','model_calls','outcome','target','query','prompt_contains','prompt_excludes','query_contains','output_contains'}
    ids=set()
    for c in cases:
        if (not isinstance(c,dict) or not isinstance(c.get('id'),str) or c['id'] in ids
                or not isinstance(c.get('category'),str) or not isinstance(c.get('messages'),list)
                or not c['messages'] or not all(isinstance(m,dict) for m in c['messages'])
                or not isinstance(c.get('expect'),dict) or not c['expect'] or set(c['expect'])-fields):
            ap.error('invalid case, duplicate id or unknown expectation: '+str(c))
        ids.add(c['id'])
    if args.threshold is not None:
        if not 0 < args.threshold <= 1:ap.error('threshold must be in (0,1]')
        cases=[dict(c,threshold=args.threshold) for c in cases]
    rows=evaluate(cases,args.root.resolve());summary=summarize(rows)
    for row in rows:print(('PASS' if row['pass'] else 'FAIL'),row['id'],','.join(row['failed_checks']))
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    if args.output:args.output.write_text(json.dumps({'summary':summary,'cases':rows},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return int(summary['passed']!=summary['total'])

if __name__=='__main__':raise SystemExit(main())
