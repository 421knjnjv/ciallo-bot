# -*- coding: utf-8 -*-
"""称呼表自检：主人恒为「主人」、群内覆盖 > 全局、非作用群不生效、持久化。"""
import json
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


class FakeApp:
    def __init__(self, base):
        self.base = base

    def plugins_root(self):
        return os.path.join(BASE, 'plugins')


def new_ctx(tmp):
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.owner', 1000000002)
    cfg.set('names.file', os.path.join(tmp, 'names.json'))
    ctx = AppContext(cfg)
    ctx.provide('app', FakeApp(tmp))
    return ctx


def main():
    tmp = tempfile.mkdtemp(prefix='names-')
    ctx = new_ctx(tmp)
    plugin = loader.load_plugin(ctx, 'names', os.path.join(BASE, 'plugins'))
    check('加载 names', plugin is not None)
    if plugin is None:
        return 1
    names = ctx.get('names')
    names.state['scoped_groups'] = [100, 200]
    names.save()

    # 主人：任何群都叫主人，包括非作用群
    check('主人恒为「主人」', names.display(1000000002, 100) == '主人', names.display(1000000002, 100))
    check('主人非作用群也叫主人', names.display(1000000002, 999) == '主人')

    # 群内覆盖 > 全局
    check('设置群内叫法', names.set('111', '阿甲', 100)['ok'] is True)
    check('设置全局叫法', names.set('111', '甲甲')['ok'] is True)
    check('群内覆盖优先', names.display(111, 100) == '阿甲', names.display(111, 100))
    check('另一个作用群回退全局', names.display(111, 200) == '甲甲', names.display(111, 200))
    check('非作用群不读表', names.display(111, 999, '群名片') == '群名片', names.display(111, 999, '群名片'))
    check('私聊不吃别名', names.display(111, None, '群名片') == '群名片')

    # 两个 QQ 同一个叫法（两个群友A都叫测试角色乙）
    names.set('222', '测试角色乙')
    names.set('333', '测试角色乙')
    check('两个 QQ 可同名', names.display(222, 100) == '测试角色乙' and names.display(333, 100) == '测试角色乙')

    # 删除
    names.remove('111', 100)
    check('删群内覆盖后回退全局', names.display(111, 100) == '甲甲', names.display(111, 100))
    names.remove('111')
    check('删全局后回退群名片', names.display(111, 100, '群名片') == '群名片')

    # 参数校验
    check('非数字 QQ 拒绝', names.set('abc', 'x').get('ok') is False)
    check('非数字群号拒绝', names.set('111', 'x', 'abc').get('ok') is False)

    # 持久化
    with open(os.path.join(tmp, 'names.json'), encoding='utf-8') as handle:
        on_disk = json.load(handle)
    check('落盘里有 222/333', '222' in on_disk['aliases'] and '333' in on_disk['aliases'], list(on_disk['aliases']))

    loader.unload_plugin(ctx, 'names')
    ctx2 = new_ctx(tmp)
    loader.load_plugin(ctx2, 'names', os.path.join(BASE, 'plugins'))
    names2 = ctx2.get('names')
    check('重载后数据还在', names2.display(222, 100) == '测试角色乙', names2.display(222, 100))
    check('作用群列表保留', names2.scope() == [100, 200], names2.scope())
    check('rows() 有两条测试角色乙', len([r for r in names2.rows() if r['name'] == '测试角色乙']) == 2, names2.rows())

    # 学习候选：只产候选，不自动生效
    bus = ctx2.bus
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 777,
                         'nickname': '甲甲', 'text': '在吗'})
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 778,
                         'nickname': 'B', 'text': '阿甲，等下'})
    check('候选攒一次不出现', names2.pending() == [], names2.pending())
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 778,
                         'nickname': 'B', 'text': '阿甲，走不走'})
    pend = names2.pending()
    check('候选攒够 2 次出现', len(pend) == 1 and pend[0]['name'] == '阿甲'
          and pend[0]['uid'] == '777', pend)
    check('候选不自动生效', names2.alias('777', 100) == '', names2.alias('777', 100))
    names2.confirm(pend[0]['key'])
    check('确认后写进群内叫法', names2.display('777', 100) == '阿甲', names2.display('777', 100))
    check('确认后候选消失', '阿甲' not in [p['name'] for p in names2.pending()], names2.pending())

    # 群名片改名 → 候选（但不进 pending，除非攒够次数）
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 888,
                         'nickname': '甲甲', 'text': 'hi'})
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 888,
                         'nickname': '阿甲甲', 'text': 'hi'})
    cands = names2.candidates()
    check('改名产生候选', any(c.get('name') == '阿甲甲' and c.get('uid') == '888'
                              and c.get('source') == 'card' for c in cands.values()), cands)
    check('候选未确认前不影响显示', names2.display('888', 100, '群名片') == '群名片')

    # 非作用群不学习
    before = len(names2.candidates())
    bus.emit('message', {'kind': 'group', 'group_id': 999, 'user_id': 777,
                         'nickname': 'X', 'text': '在吗'})
    bus.emit('message', {'kind': 'group', 'group_id': 999, 'user_id': 778,
                         'nickname': 'Y', 'text': '阿甲，x'})
    check('非作用群不学习', len(names2.candidates()) == before, len(names2.candidates()))

    # 主人不产生候选
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 1000000002,
                         'nickname': '测试管理员', 'text': '在吗'})
    bus.emit('message', {'kind': 'group', 'group_id': 100, 'user_id': 778,
                         'nickname': 'B', 'text': '主人，在不在'})
    check('主人不产生候选', not any(c.get('uid') == '1000000002'
                                  for c in names2.candidates().values()), names2.candidates())

    # 一次清空
    names2.dismiss()
    check('dismiss 清空候选', names2.candidates() == {})

    loader.unload_plugin(ctx2, 'names')
    print()
    print('结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
