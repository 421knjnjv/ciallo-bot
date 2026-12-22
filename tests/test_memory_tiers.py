# -*- coding: utf-8 -*-
"""衰减/打分纯函数自检：半衰期、同一天不重复加分、低保持率淡出。"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.memory import tiers  # noqa: E402

FAILS = []
DAY = 86400.0


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def entry(**kw):
    base = {'layer': 'DL1', 'created_at': time.time(), 'last_mentioned_at': time.time(),
            'heat': 1.0, 'repeat': 1.0, 'importance': 0.5}
    base.update(kw)
    return base


def main():
    now = time.time()
    fresh = entry(created_at=now, last_mentioned_at=now)
    old = entry(created_at=now - 10 * DAY, last_mentioned_at=now - 10 * DAY)

    check('新条目保持率高', tiers.retention(fresh, now) > 0.9, tiers.retention(fresh, now))
    check('十天前的保持率明显更低', tiers.retention(old, now) < tiers.retention(fresh, now))
    check('重复过的半衰期更长',
          tiers.half_life(entry(repeat=6, last_mentioned_at=now), now) >
          tiers.half_life(entry(repeat=1, last_mentioned_at=now), now))

    same = tiers.touch(entry(last_mentioned_at=now - 60), now)
    check('同一天不再加重复度', same.get('repeat', 1.0) == 1.0, same)
    later = tiers.touch(entry(last_mentioned_at=now - 3 * DAY), now)
    check('隔天再提会加重复度', later.get('repeat', 1.0) > 1.0, later)
    check('隔天再提会涨热度', later.get('heat', 0) > 1.0, later)

    check('间隔质量为 0（当天）', tiers.spacing_quality(0.0) == 0.0)
    check('间隔质量到 1（接近半衰期）', tiers.spacing_quality(0.5) == 1.0)

    gone, keep = tiers.should_forget(entry(layer='DL1', last_mentioned_at=now - 30 * DAY), now)
    check('很久没人提的 DL1 该淡出', gone, keep)
    gone2, _ = tiers.should_forget(entry(layer='DL3', last_mentioned_at=now - 30 * DAY), now)
    check('DL3 永不忘', not gone2)
    gone3, _ = tiers.should_forget(entry(layer='DL1', pinned=1, last_mentioned_at=now - 30 * DAY), now)
    check('pinned 不忘', not gone3)

    hot = tiers.score(entry(importance=0.9, heat=1.0), now)
    cold = tiers.score(entry(importance=0.3, heat=1.0), now)
    check('重要性参与排序', hot > cold, (hot, cold))
    aged = tiers.score(entry(importance=0.9, heat=1.0, last_mentioned_at=now - 60 * DAY), now)
    check('放久了会掉分', aged < hot * 0.9, (aged, hot))

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
