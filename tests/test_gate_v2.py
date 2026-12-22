# -*- coding: utf-8 -*-
"""quality 闸门 v2 自检：叫的是别人 / 别人在对聊 -> 不接。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.quality import Quality

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    q = Quality(os.path.join(tempfile.mkdtemp(), 'state.json'))
    payload = {'kind': 'group', 'group_id': 1, 'text': '测试角色乙你说呢'}
    score, why = q.gates(payload, named_other=True)
    check('叫别人不接', score <= 0.01 and why == '叫的是别人', (score, why))

    score, why = q.gates({'kind': 'group', 'group_id': 1, 'text': '你们在聊啥'}, thread_others=True)
    check('别人对聊不接', score <= 0.01 and why == '别人在对聊', (score, why))

    score, why = q.gates({'kind': 'group', 'group_id': 1, 'text': '测试角色甲你觉得呢'}, named=True)
    check('点名优先级最高', score == 1.0 and why == '点名', (score, why))

    score, why = q.gates({'kind': 'group', 'group_id': 1, 'text': '这是什么？'})
    check('普通提问仍有分', score >= 0.2, (score, why))

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
