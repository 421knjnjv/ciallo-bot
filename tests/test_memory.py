# -*- coding: utf-8 -*-
"""记忆插件自检：窗口裁剪、归档、摘要触发、持久化。"""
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
SUMMARY_CALLS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp()
    config = Config(os.path.join(tmp, 'config.json'), {})
    config.set('app.data_dir', tmp)
    config.set('memory.file', 'memory.json')
    config.set('memory.journal_dir', 'journal')
    config.set('memory.live_max', 60)
    config.set('summary.every', 20)

    ctx = AppContext(config)
    # 假模型：只返回一段摘要文本，不联网
    def fake_llm(messages, temperature=None, max_tokens=None):
        SUMMARY_CALLS.append(messages[-1]['content'][:20])
        return '（假摘要）今天群里的记录被压缩成这样。'
    ctx.provide('llm', fake_llm)

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'summary'})
    check('加载 memory + summary', {p.name for p in loaded} == {'memory', 'summary'},
          [p.name for p in loaded])

    memory = ctx.get('memory')
    for i in range(65):
        memory.remember('group', 2000000005, 'user' if i % 2 == 0 else 'assistant',
                        '第%d条消息' % i, name='主人', uid=1000000002)
    check('窗口裁剪到 60', len(memory.history('group', 2000000005)) == 60,
          len(memory.history('group', 2000000005)))
    check('归档计数 5', memory.data['archived']['groups']['2000000005'] == 5,
          memory.data['archived'])
    journal = memory.journal_path('group', 2000000005)
    check('归档文件存在', os.path.exists(journal), journal)

    for i in range(65, 85):
        memory.remember('group', 2000000005, 'user', '第%d条消息' % i, name='主人')
    check('归档累计到 25', memory.data['archived']['groups']['2000000005'] == 25,
          memory.data['archived'])
    check('摘要被触发', SUMMARY_CALLS, SUMMARY_CALLS)
    check('摘要写入', '假摘要' in memory.summary('group', 2000000005), memory.summary('group', 2000000005))

    memory.save()
    path = os.path.join(tmp, 'memory.json')
    check('落盘文件存在', os.path.exists(path))
    raw = json.load(open(path, encoding='utf-8'))
    check('落盘内容完整', len(raw['groups']['2000000005']) == 60, len(raw['groups']['2000000005']))

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
