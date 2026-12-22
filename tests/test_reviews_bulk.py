# -*- coding: utf-8 -*-
"""reviews 新能力自检：bulk、pending_since、带 trigger 的 samples、统计字段。"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.reviews import ReplyReviews

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp()
    reviews = ReplyReviews.__new__(ReplyReviews)
    reviews.path = os.path.join(tmp, 'reviews.db')
    reviews._init()
    payload = {'kind': 'group', 'group_id': 2000000001, 'nickname': '测试管理员'}
    ids = []
    for i in range(3):
        ids.append(reviews.record(payload, '回复 %d' % i, why='gates',
                                  context=[{'role': 'user', 'name': '测试管理员', 'text': '问 %d' % i}]))
    check('记录三条', len(ids) == 3 and reviews.stats()['pending'] == 3, reviews.stats())
    check('pending_since 返回三条', len(reviews.pending_since(0)) == 3)

    reviews.revise(ids[0], 'speak', '改后的回复', '删第二段')
    reviews.revise(ids[1], 'silent', '', '纯附和')
    reviews.revise(ids[2], 'wrong_target', '', '对象错')
    stats = reviews.stats()
    check('统计新增两段/改写字段', 'two_para' in stats and 'rewrites' in stats, stats)
    check('决策计数', stats['speak'] == 1 and stats['silent'] == 1 and stats['wrong_target'] == 1, stats)

    samples = reviews.samples('group', '2000000001', 5, trigger='gates')
    check('samples 带 trigger 过滤', len(samples) >= 1, samples)
    check('samples 不含 wrong_target', all(x['decision'] != 'wrong_target' for x in samples))

    more = [reviews.record(payload, '批量 %d' % i, why='batch',
                           context=[{'role': 'user', 'name': '测试管理员', 'text': '批量 %d' % i}])
            for i in range(4)]
    count = reviews.bulk(more, 'silent', '批量静默')
    check('bulk 批量写 4 条', count == 4, count)
    check('bulk 后无待判', reviews.stats()['pending'] == 0, reviews.stats())

    check('非法 decision 不写入', reviews.bulk(more, 'xxx') == 0)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
