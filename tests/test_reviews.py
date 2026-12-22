# -*- coding: utf-8 -*-
"""回复记录与修正自检。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.config import Config
from core.context import AppContext
from core import loader

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp()
    config = Config(os.path.join(tmp, 'cfg.json'), {})
    config.set('app.data_dir', tmp)
    config.set('reviews.db', os.path.join(tmp, 'reviews.db'))
    ctx = AppContext(config)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'reviews'})
    service = ctx.get('reviews')
    check('加载 reviews 插件', service is not None)

    rid = service.record(
        {'kind': 'group', 'group_id': 2000000001, 'nickname': '测试管理员'},
        '嗯，确实', why='at',
        context=[{'role': 'user', 'name': '测试管理员', 'text': '这个好好笑'}])
    check('记录一条回复', bool(rid), rid)
    data = service.list(status='pending')
    check('待修正列表', data['total'] == 1 and data['items'][0]['reply'] == '嗯，确实', data)
    check('上下文已保存', data['items'][0]['context'][0]['text'] == '这个好好笑', data['items'][0].get('context'))

    check('标成该接并修正', service.revise(rid, 'speak', '笑死，这也太真实了'))
    data = service.list(status='speak')
    check('该接状态', data['total'] == 1 and data['items'][0]['correction'] == '笑死，这也太真实了', data)
    exported = service.export()
    check('导出配对语料', len(exported) == 1 and exported[0]['approved'] == '笑死，这也太真实了', exported)
    samples = service.samples('group', 2000000001)
    check('样例库取已判', len(samples) == 1 and samples[0]['decision'] == 'speak', samples)

    check('标成不该接', service.revise(rid, 'silent', ''))
    data = service.list(status='silent')
    check('不该接状态', data['total'] == 1 and data['items'][0]['decision'] == 'silent', data)

    check('清空判定回到待判', service.revise(rid, '', ''))
    check('回到 pending', service.list(status='pending')['total'] == 1, service.stats())
    check('样例库只取已判', len(service.samples('group', 2000000001)) == 0, service.samples('group', 2000000001))

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
