# -*- coding: utf-8 -*-
"""分层记忆自检：窗口溢出 → 待整理 → 摘要进 DL3 → 注入块 → 检索 → 关节。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402

FAILS = []
CALLS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def fake_llm(messages, temperature=None, max_tokens=None):
    CALLS.append(messages[-1]['content'][:40])
    return '★ 主人喜欢美式咖啡，说以后都按这个来《1,2》\n+ 3'


def main():
    tmp = tempfile.mkdtemp()
    config = Config(os.path.join(tmp, 'config.json'), {})
    config.set('app.data_dir', tmp)
    config.set('memory.backend', 'sqlite')
    config.set('memory.db', 'memory.db')
    config.set('memory.journal_dir', 'journal')
    config.set('memory.live_max', 10)
    config.set('memory.migrate', False)
    config.set('memory.digest_min_batch', 8)

    ctx = AppContext(config)
    ctx.provide('llm', fake_llm)
    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory'})
    check('加载 memory', [p.name for p in loaded] == ['memory'], [p.name for p in loaded])

    memory = ctx.get('memory')
    check('后端是 sqlite', memory.backend == 'sqlite', memory.backend)

    from plugins.memory.eligibility import SourcePermit, PERM_ARCHIVE, PERM_RECALL, PERM_FACT, POLICY_VERSION
    for i in range(25):
        p = SourcePermit('t:%d' % i, 'group', '2000000005', '1000000002', 'chat',
                         POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL | PERM_FACT)
        memory.remember('group', 2000000005, 'user' if i % 3 else 'assistant',
                        '第%d条消息，聊到咖啡机和周末的安排' % i, name='主人', uid=1000000002, permit=p)

    counts = memory.store.counts()
    check('窗口只剩 10 条', counts.get('L1', {}).get('n') == 10, counts)
    check('挤出去的进了 DL1', counts.get('DL1', {}).get('n') == 15, counts)
    check('待整理被记下', memory.store.pending_batches(min_batch=8),
          memory.store.pending_batches(min_batch=8))

    result = memory.digest_once('group', 2000000005, fake_llm)
    check('整理成功', result.get('ok'), result)
    check('真的调了模型', CALLS, CALLS)

    after = memory.store.counts()
    check('摘要进了 DL3', after.get('DL3', {}).get('n') == 1, after)
    check('被引用的原文进 DL2', after.get('DL2', {}).get('n') >= 1, after)

    block = memory.prompt_block('group', 2000000005)
    check('注入块有长期段', '【群里聊过的事】' in block, block[:120])
    check('长期段标明是群友的话', '别当成你自己的事' in block, block[:200])
    check('注入块带摘要正文', '美式咖啡' in block, block[:120])

    hits = memory.search_hits('美式咖啡', limit=3)
    check('能检索到摘要', any(h['layer'] == 'DL3' for h in hits), hits)
    if hits:
        check('检索结果带 id', all(h['id'] for h in hits), hits[0])
        before = len([h for h in hits])
        check('attend 生效', memory.attend([hits[0]['id']]) == 1)

    # 解析器容忍格式噪音
    from plugins.memory.digest import parse_digest
    parsed = parse_digest('\x60\x60\x60\n★ 主人要求：回答前先确认问的是什么《2-3》\n+ 1, 5\n\x60\x60\x60', 10)
    check('解析 ★ 和区间出处', parsed and parsed['summaries'] and parsed['summaries'][0]['sources'] == [2, 3], parsed)
    check('解析 + 保留行', parsed and parsed['keep'] == [1, 5], parsed)
    check('空输出判失败', parse_digest('抱歉，我无法完成这个任务。', 5) is None)
    check('越界编号被丢掉', parse_digest('★ 正文《99》', 5) is None)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
