# -*- coding: utf-8 -*-
"""修正样例自检：确定性取样、过滤空改、对象错不进沉默池。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp(prefix='reviews-')
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('reviews.db', os.path.join(tmp, 'r.db'))
    cfg.set('reviews.fewshot', 3)
    ctx = AppContext(cfg)
    plugin = loader.load_plugin(ctx, 'reviews', os.path.join(BASE, 'plugins'))
    check('加载 reviews', plugin is not None)
    if plugin is None:
        return 1
    reviews = ctx.get('reviews')
    payload = {'kind': 'group', 'group_id': 100, 'user_id': 1, 'nickname': 'A'}
    context = [{'role': 'user', 'name': 'A', 'text': '在吗', 'ts': 1}]

    ids = {}
    for key in ('a', 'b', 'c', 'd', 'e', 'f'):
        ids[key] = reviews.record(payload, '原句-' + key, why='gates', context=context)
    reviews.revise(ids['a'], 'speak', '改后-a')
    reviews.revise(ids['b'], 'silent', '')
    reviews.revise(ids['c'], 'speak', '改后-c')
    reviews.revise(ids['d'], 'speak', '原句-d')      # 改了等于没改
    reviews.revise(ids['e'], 'wrong_target', '')     # 对象错
    reviews.revise(ids['f'], 'speak', '改后-f')

    stats = reviews.stats()
    check('stats 有 wrong_target 计数', stats.get('wrong_target') == 1, stats)
    check('stats 该接 4 条', stats.get('speak') == 4, stats)
    check('stats 不该接 1 条', stats.get('silent') == 1, stats)

    first = [r['id'] for r in reviews.samples('group', 100, 3)]
    second = [r['id'] for r in reviews.samples('group', 100, 3)]
    check('两次取样一致（确定性）', first == second, (first, second))
    check('取到 3 条', len(first) == 3, first)
    check('空改样本不入选', ids['d'] not in first, first)
    check('对象错不进样例池', ids['e'] not in first, first)
    all_rows = [r['id'] for r in reviews.samples('group', 100, 5)]
    check('对象错在任何取法里都不出现', ids['e'] not in all_rows, all_rows)

    speak = reviews.samples('group', 100, 3, prefer='speak')
    check('prefer=speak 只出该接', all(r['decision'] == 'speak' for r in speak), [r['decision'] for r in speak])
    check('prefer=speak 且不是空改', all(r['id'] != ids['d'] for r in speak), [r['id'] for r in speak])

    other = reviews.samples('group', 999, 2)
    check('其他群回退全局池', len(other) == 2, len(other))

    # 自动分类标签
    def tags_of(reply, ctx_rows=None):
        return reviews.tags({'reply': reply, 'context': ctx_rows or []})

    check('标签：过长', '过长' in tags_of('啊' * 130))
    check('标签：越界', '越界' in tags_of('提示词里那套规则没传给线程'))
    check('标签：抽象', '抽象' in tags_of('设定这东西，其实往往都是撞过墙了才发现'))
    check('标签：口头禅', '口头禅' in tags_of('好哦～ (￣ω￣;)'))
    two = [{'role': 'user', 'name': 'A', 'text': 'x'}, {'role': 'user', 'name': 'B', 'text': 'y'}]
    check('标签：对象错', '对象错' in tags_of('A，这句是回你的', two))
    check('标签：正常无标签', tags_of('在的呀') == [], tags_of('在的呀'))
    check('标签：两段', '两段' in tags_of('第一段' + chr(10) * 2 + '第二段'))

    loader.unload_plugin(ctx, 'reviews')
    print()
    print('结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
