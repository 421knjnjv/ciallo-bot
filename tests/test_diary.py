# -*- coding: utf-8 -*-
"""日记插件自检：日期列表、群列表、按群/私聊读取、日期校验。"""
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


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def main():
    tmp = tempfile.mkdtemp()
    root = os.path.join(tmp, 'diary')
    write(os.path.join(root, 'group-1001', '2026-11-18.md'), '# 群日记\n\n群 A 昨天')
    write(os.path.join(root, 'group-1001', '2026-11-19.md'), '# 群日记\n\n群 A 今天')
    write(os.path.join(root, 'group-1002', '2026-11-19.md'), '# 群日记\n\n群 B 今天')
    write(os.path.join(root, 'private-2001', '2026-11-18.md'), '# 私聊日记\n\n私聊昨天')

    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('diary.dir', 'diary')
    cfg.set('diary.logs', 'logs')
    cfg.set('diary.read_only', True)
    cfg.set('diary.groups', [1001, 1002, 1003])
    cfg.set('persona.owner', 2001)
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda messages, **kw: '测试')
    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'diary'})
    check('日记插件加载', [p.name for p in loaded] == ['diary'], [p.name for p in loaded])
    service = ctx.get('diary')
    check('服务注册', service is not None)

    check('群日期列表', service.dates('group', 1001) == ['2026-11-18', '2026-11-19'],
          service.dates('group', 1001))
    check('私聊日期列表', service.dates('private', 2001) == ['2026-11-18'],
          service.dates('private', 2001))

    check('按群读指定日期', '群 A 昨天' in service.show('group', 1001, '2026-11-18'))
    check('按群读最新', '群 A 今天' in service.show('group', 1001, ''))
    check('按私聊读', '私聊昨天' in service.show('private', 2001, '2026-11-18'))
    check('不存在的日期返回空', service.show('group', 1001, '2026-11-17') == '')
    check('非法日期不穿越', service.show('group', 1001, '../private-2001/2026-11-18') == '')

    groups = service.group_list()
    ids = [item['gid'] for item in groups]
    check('群列表包含配置群', '1001' in ids and '1002' in ids, ids)
    check('群列表包含无日记的配置群', '1003' in ids and next(x for x in groups if x['gid'] == '1003')['count'] == 0)
    check('群列表按最新排序', groups[0]['latest'] == '2026-11-19', groups[:2])

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
