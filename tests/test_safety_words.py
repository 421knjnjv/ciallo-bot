# -*- coding: utf-8 -*-
"""敏感词自检：语境豁免、变体、入站出站。"""
import json
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def build(tmp, words, allow):
    path = os.path.join(tmp, 'sensitive.json')
    json.dump({'words': [{'w': w} for w in words], 'allow': allow},
              open(path, 'w', encoding='utf-8'), ensure_ascii=False)
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('safety.file', 'sensitive.json')
    ctx = AppContext(cfg)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'safety'})
    return ctx, ctx.plugins.get('safety')


def main():
    tmp = tempfile.mkdtemp()
    # 场景一：库里只有「你妈逼」，不应因为出现「你妈」就拦
    ctx, safety = build(tmp, ['你妈逼'], ['你妈妈', '你妈贵姓'])
    check('干净句子不拦', safety.scan('你妈妈今天做什么') == [])
    check('「你妈」单独不拦', safety.scan('你妈呢') == [])
    check('精确命中要拦', bool(safety.scan('你妈逼')))
    check('中间插空格也拦', bool(safety.scan('你 妈 逼')))
    check('标点隔开也拦', bool(safety.scan('你，妈。逼')))
    check('豁免短语内不拦', safety.scan('你妈妈') == [])

    # 场景二：库里真有「你妈」这种短词时，靠豁免避免误伤
    tmp2 = tempfile.mkdtemp()
    ctx2, safety2 = build(tmp2, ['你妈'], ['你妈妈', '你妈贵姓'])
    check('短词在豁免里不拦', safety2.scan('你妈妈做饭') == [])
    check('短词脱离豁免要拦', bool(safety2.scan('你妈')))
    check('短词在别处出现也拦', bool(safety2.scan('我说你妈怎么了')))

    # 入站：标记 blocked
    payload = {'kind': 'group', 'group_id': 1, 'text': '你妈逼'}
    ctx.bus.emit('message', payload)
    check('入站被标记', payload.get('blocked') is True, payload)
    payload2 = {'kind': 'group', 'group_id': 1, 'text': '你妈妈今天做什么'}
    ctx.bus.emit('message', payload2)
    check('正常句子不标记', not payload2.get('blocked'), payload2)

    # 出站检查
    ok, hits = safety.check_out('好的，马上办')
    check('出站干净放行', ok, hits)
    ok2, hits2 = safety.check_out('你妈逼')
    check('出站脏话拦截', not ok2 and hits2, hits2)

    loader.unload_all(ctx)
    loader.unload_all(ctx2)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
