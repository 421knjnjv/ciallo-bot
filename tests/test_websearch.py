# -*- coding: utf-8 -*-
"""搜索自检：问句预算、显式搜索触发、额度。"""
import logging
import os
import sys
import threading

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.websearch import WebSearchPlugin, is_question  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def fake_plugin():
    p = WebSearchPlugin.__new__(WebSearchPlugin)
    p.logger = logging.getLogger('test.websearch')
    p.enabled = True
    p.groups = set()
    p.brief_chars = 60
    p.wide_chars = 180
    p.cache = {}
    p.hits = {}
    p.hourly_cap = 12
    p.daily_cap = 60
    p._active = threading.local()
    p.block_for = lambda text, payload, wide=False: 'BLOCK:' + text
    return p


def main():
    # 1) 问句判定只决定注入预算，不再决定搜不搜
    for text, want in [
        ('今天北京天气怎么样', True),
        ('这电影什么时候上映', True),
        ('在吗', True),
        ('现在几点', False),
        ('今天几号', False),
    ]:
        got = is_question(text)
        check('is_question %s → %s' % (text, want), got == want, got)

    # 2) 只有明确说“搜一下/查一下”才预搜，且不占额度
    p = fake_plugin()
    for text, want in [
        ('帮我查一下明天的航班', True),
        ('搜一下 dsh', True),
        ('在吗', False),
        ('今天几号', False),
        ('/菜单', False),
        ('嗯嗯', False),
    ]:
        payload = {'kind': 'group', 'group_id': 1, 'user_id': 2, 'text': text}
        got = bool(p.note_block(payload))
        check('%s → %s' % (text, '搜' if want else '不搜'), got == want, got)
    check('预搜不占额度', p.hits == {}, p.hits)

    # 3) 工具调用才额度计数：每小时上限
    p.hourly_cap = 1
    p.daily_cap = 10
    payload = {'kind': 'group', 'group_id': 1, 'user_id': 2}
    check('第一次工具搜索额度通过', p._allow(payload) is True)
    check('第二次工具搜索额度拒绝', p._allow(payload) is False)
    check('额度按群隔离', p._allow({'kind': 'group', 'group_id': 2}) is True)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
