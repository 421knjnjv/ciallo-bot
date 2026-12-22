# -*- coding: utf-8 -*-
"""群聊开关接入 persona 自检：观察模式、只回点名、频率闸门。"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []
SENT = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def wait_for(pred, timeout=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def group(text, at_me=False):
    return {'kind': 'group', 'group_id': 1001, 'user_id': 42,
            'nickname': '路人', 'self_id': 1, 'text': text, 'at_me': at_me}


def main():
    tmp = tempfile.mkdtemp()
    open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8').write('你是测试角色甲，测试用。')
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.file', 'persona.md')
    cfg.set('persona.owner', 999)
    cfg.set('persona.groups', [1001])
    cfg.set('persona.names', ['测试角色甲'])
    cfg.set('memory.live_max', 60)
    cfg.set('quality.enforce', False)
    cfg.set('persona.reply_delay', 0.05)
    cfg.set('persona.mention_delay', 0.05)
    cfg.set('persona.max_delay', 0.05)
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda messages, **kw: SENT.append('prompt') or '收到')
    ctx.provide('sender', lambda payload, text: SENT.append((payload.get('kind'), text)))
    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                             only={'memory', 'quality', 'groupctl', 'persona'})
    check('四个插件加载', {p.name for p in loaded} == {'memory', 'quality', 'groupctl', 'persona'},
          [p.name for p in loaded])
    ctl = ctx.get('groupctl')
    memory = ctx.get('memory')
    ctl.set('1001', 'off', 'high')

    ctx.bus.emit('message', group('@测试角色甲 在吗', at_me=True))
    time.sleep(0.3)
    check('观察模式不回复', not [x for x in SENT if isinstance(x, tuple)], SENT)
    check('观察模式仍写记忆', len(memory.history('group', 1001)) >= 1,
          len(memory.history('group', 1001)))

    ctl.set('1001', 'normal', 'high')
    ctl.allow = lambda gid, score, roll=None: True
    before = len([x for x in SENT if isinstance(x, tuple)])
    ctx.bus.emit('message', group('@测试角色甲 在吗', at_me=True))
    check('全开时 @ 会回', wait_for(lambda: len([x for x in SENT if isinstance(x, tuple)]) == before + 1), SENT)

    ctl.set('1001', 'mention', 'high')
    before = len([x for x in SENT if isinstance(x, tuple)])
    ctx.bus.emit('message', group('测试角色甲在吗', at_me=False))
    check('只回点名时叫名字会回', wait_for(lambda: len([x for x in SENT if isinstance(x, tuple)]) == before + 1), SENT)

    before = len([x for x in SENT if isinstance(x, tuple)])
    ctx.bus.emit('message', group('今天天气不错', at_me=False))
    time.sleep(0.25)
    check('只回点名时普通消息不回', len([x for x in SENT if isinstance(x, tuple)]) == before, SENT)

    ctl.set('1001', 'normal', 'low')
    ctx.get('persona').last_reply.clear()
    ctl.allow = lambda gid, score, roll=None: False
    before = len([x for x in SENT if isinstance(x, tuple)])
    ctx.bus.emit('message', group('今天天气不错', at_me=False))
    time.sleep(0.25)
    check('频率闸门拒绝普通消息', len([x for x in SENT if isinstance(x, tuple)]) == before, SENT)

    ctl.allow = lambda gid, score, roll=None: True
    ctx.bus.emit('message', group('今天天气不错', at_me=False))
    check('频率闸门通过普通消息', wait_for(lambda: len([x for x in SENT if isinstance(x, tuple)]) == before + 1), SENT)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
