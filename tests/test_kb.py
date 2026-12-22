# -*- coding: utf-8 -*-
"""知识库自检：切片入库、中文检索、工具调用。"""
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


def main():
    tmp = tempfile.mkdtemp()
    doc = os.path.join(tmp, 'doc.md')
    open(doc, 'w', encoding='utf-8').write(
        '周三的时候主人说要换 SSD，最后选了金士顿 NV3，1TB 949 元。\n'
        '群里还聊到影之刃零的预购量已经有 85 万了。\n')

    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('kb.file', 'kb.db')
    cfg.set('kb.sources', [doc])
    ctx = AppContext(cfg)

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'kb'})
    check('加载 kb 插件', [p.name for p in loaded] == ['kb'], [p.name for p in loaded])

    kb = ctx.get('kb')
    stats = kb.stats()
    check('入库有内容', stats['chunks'] >= 1, stats)

    hits = kb.search('金士顿')
    check('中文检索命中', hits and '金士顿' in hits[0]['text'], hits[:1])

    hits2 = kb.search('影之刃')
    check('另一个词也能搜到', hits2 and '影之刃' in hits2[0]['text'], hits2[:1])

    result = ctx.tools.call('knowledge_search', {'query': 'SSD'})
    check('工具调用返回内容', result.get('ok') and '金士顿' in str(result.get('result')), result)

    result2 = ctx.tools.call('knowledge_search', {'query': '不存在的词xyz'})
    check('查不到时不报错', result2.get('ok') is True, result2)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
