#!/usr/bin/env python3
"""Run multi-turn conversation fixtures through the real host pipeline.
The semantic decision and generated text are stubbed, not judged model outputs.
"""
import argparse, json, logging, sys, tempfile, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]


def evaluate(cases, root):
    sys.path.insert(0,str(root))
    from core.config import Config
    from core.context import AppContext
    from core.persona_card import load as load_persona
    from plugins.persona import PersonaPlugin
    from plugins.memory import MemoryService
    from plugins.quality import Quality
    from plugins.groupctl import GroupControlPlugin
    rows=[]
    for case in cases:
        with tempfile.TemporaryDirectory(prefix='ciallo-parallel-') as tmp:
            cfg=Config(str(Path(tmp)/'config.json'),{})
            for k,v in {'app.data_dir':tmp,'persona.groups':[7,8],'persona.history_limit':1,'persona.other_names':['测试角色乙'],'quality.defaults':{'threshold':.2}}.items():cfg.set(k,v)
            card = Path(tmp) / 'evaluation.json'
            card.write_text(json.dumps({'schema_version': '1.0', 'id': 'evaluation',
                                        'name': '测试调度员', 'description': '模拟多轮会话。'}),
                            encoding='utf-8')
            cfg.set('persona.card', card.name)
            ctx = AppContext(cfg)
            ctx.provide('persona_card', load_persona(cfg))
            mem=MemoryService(tmp,{'backend':'sqlite','migrate':False});ctx.provide('memory',mem)
            ctx.provide('quality',Quality(str(Path(tmp)/'quality.json'),defaults={'threshold':.2}))
            ctl=GroupControlPlugin(ctx);ctl.setup();p=PersonaPlugin(ctx);p.setup();sent=[];routes=[];generation=[]
            def sender(payload,text):
                sent.append({'uid':payload.get('user_id'),'topic':(payload.get('_cognition') or {}).get('topic'),'text':text})
                return {'status':'ok','retcode':0,'data':{'message_id':100+len(sent)}}
            def llm(messages):
                generation.append(messages);return '这是模拟回答。'
            def route(messages,**kwargs):
                routes.append(json.loads(messages[-1]['content']))
                if case.get('route_error'):raise TimeoutError('injected timeout')
                return case.get('route_result','{"thread":0}')
            ctx.provide('sender',sender);ctx.provide('llm',llm);ctx.provide('llm:semantic',route)
            def flush(raw):
                time.sleep(.004)
                m=dict({'kind':'group','group_id':7,'user_id':1,'self_id':99,'nickname':'甲'},**raw)
                p.record_incoming(m);return p._flush(p._conv_key(m),{'items':[m],'first':time.monotonic()})
            try:
                for turn in case['seed']:
                    if not flush(turn):raise RuntimeError('seed turn was not delivered: '+case['id'])
                if case.get('mode'):ctl.set(7,mode=case['mode'])
                before=len(sent);calls_before=len(generation);routes_before=len(routes)
                flush(case['current'])
                result=sent[-1] if len(sent)>before else {}
                actual={'sent':bool(result),'target':result.get('uid'),'topic':result.get('topic'),
                        'semantic_calls':len(routes)-routes_before,'generation_calls':len(generation)-calls_before}
                failed=[k for k,v in case['expect'].items() if actual.get(k)!=v]
                rows.append({'id':case['id'],'description':case['description'],'pass':not failed,'behavior_pass':not [k for k in failed if k not in ('semantic_calls','generation_calls')],'failed':failed,'expected':case['expect'],'actual':actual})
            finally:p.teardown();ctl.teardown();mem.close()
    return rows


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--root',type=Path,default=ROOT);ap.add_argument('--cases',type=Path,default=ROOT/'examples'/'parallel_cases.example.json');ap.add_argument('--output',type=Path);args=ap.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    rows=evaluate(json.loads(args.cases.read_text(encoding='utf-8')),args.root.resolve())
    summary={'passed':sum(x['pass'] for x in rows),'total':len(rows),'behavior_passed':sum(x['behavior_pass'] for x in rows),'semantic_calls':sum(x['actual']['semantic_calls'] for x in rows),'generation_calls':sum(x['actual']['generation_calls'] for x in rows)}
    for x in rows:print('PASS' if x['pass'] else 'FAIL',x['id'],','.join(x['failed']),x['actual'])
    print(json.dumps(summary,ensure_ascii=False))
    if args.output:args.output.write_text(json.dumps({'summary':summary,'cases':rows},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return int(summary['passed']!=summary['total'])

if __name__=='__main__':raise SystemExit(main())
