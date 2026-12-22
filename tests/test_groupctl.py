# -*- coding: utf-8 -*-
"""群聊控制自检：默认值、状态、频率、随机闸门、持久化。"""
import os
import stat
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


class FakeQuality:
    def __init__(self, threshold, bonus):
        self.threshold = threshold
        self.bonus = bonus

    def profile(self, gid):
        return {'threshold': self.threshold, 'bonus': self.bonus}


def build(tmp, quality):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    ctx = AppContext(cfg)
    ctx.provide('quality', quality)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'groupctl'})
    return ctx, ctx.get('groupctl')


def main():
    tmp = tempfile.mkdtemp()
    ctx, ctl = build(tmp, FakeQuality(0.15, 0.25))
    check('插件加载', ctl is not None)
    check('默认状态全开', ctl.mode('1001') == 'normal', ctl.mode('1001'))
    check('默认频率按旧阈值推断', ctl.frequency('1001') == 'very_high', ctl.frequency('1001'))
    check('默认 profile', ctl.profile('1001')['chance'] == 0.90, ctl.profile('1001'))

    entry = ctl.set('1001', 'mention', 'high')
    check('保存状态', entry['mode'] == 'mention', entry)
    check('保存频率', ctl.frequency('1001') == 'high', ctl.get('1001'))
    check('high 冷却', ctl.cooldown('1001') == 30, ctl.cooldown('1001'))

    check('高频率过闸', ctl.allow('1001', 0.08, roll=0.10) is True)
    check('随机率拒绝', ctl.allow('1001', 0.08, roll=0.90) is False)
    check('内容分不够拒绝', ctl.allow('1001', 0.05, roll=0.01) is False)

    ctl.set('1001', 'off', 'low')
    check('关闭状态', ctl.mode('1001') == 'off')
    check('低频率冷却', ctl.cooldown('1001') == 180)
    check('低频率随机率', ctl.profile('1001')['chance'] == 0.15)

    try:
        ctl.set('1001', 'bad')
        check('非法状态被拒', False)
    except ValueError:
        check('非法状态被拒', True)

    path = os.path.join(tmp, 'group-control.json')
    check('状态文件存在', os.path.exists(path))
    check('状态文件权限 600', stat.S_IMODE(os.stat(path).st_mode) == 0o600,
          oct(stat.S_IMODE(os.stat(path).st_mode)))

    loader.unload_all(ctx)
    ctx2, ctl2 = build(tmp, FakeQuality(0.5, 0.0))
    check('重启后状态保留', ctl2.mode('1001') == 'off' and ctl2.frequency('1001') == 'low',
          ctl2.get('1001'))

    loader.unload_all(ctx2)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
