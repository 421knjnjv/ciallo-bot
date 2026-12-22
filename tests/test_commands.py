# -*- coding: utf-8 -*-
"""命令插件自检：帮助/状态/记忆/提醒。"""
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
PROMPTS = []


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


def send(payload, text):
    SENT.append(text)
    return True


def main():
    tmp = tempfile.mkdtemp()
    open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8').write('你是测试角色甲。')
    config = Config(os.path.join(tmp, 'config.json'), {})
    config.set('app.data_dir', tmp)
    config.set('persona.file', 'persona.md')
    config.set('persona.owner', 1000000002)
    config.set('persona.groups', [2000000005])
    config.set('persona.reply_delay', 0.05)
    config.set('persona.mention_delay', 0.05)
    config.set('persona.max_delay', 0.05)
    ctx = AppContext(config)
    ctx.provide('llm', lambda messages, **kw: PROMPTS.append(messages) or '模型回复')
    ctx.provide('sender', send)

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                             only={'memory', 'quality', 'persona', 'commands'})
    check('插件全部加载', {p.name for p in loaded} == {'memory', 'quality', 'persona', 'commands'},
          [p.name for p in loaded])

    owner = {'kind': 'private', 'user_id': 1000000002, 'text': '/帮助', 'nickname': '主人'}

    ctx.bus.emit('message', dict(owner))
    check('/帮助 有输出', SENT and '功能菜单' in SENT[-1], SENT)
    check('/帮助 不触发模型', len(PROMPTS) == 0, len(PROMPTS))

    ctx.bus.emit('message', dict(owner, text='/状态'))
    check('/状态 有输出', SENT and ('一切正常' in SENT[-1] or '运行' in SENT[-1]), SENT[-1:])

    ctx.bus.emit('message', dict(owner, text='/记忆'))
    check('/记忆 有输出', SENT and ('记忆' in SENT[-1]), SENT[-1:])

    ctx.bus.emit('message', dict(owner, text='/提醒 30m 喝水'))
    check('/提醒 添加', '30' in SENT[-1] or '小时' in SENT[-1] or '分钟' in SENT[-1], SENT[-1:])

    ctx.bus.emit('message', dict(owner, text='/提醒 列表'))
    check('/提醒 列表', '喝水' in SENT[-1], SENT[-1:])

    ctx.bus.emit('message', dict(owner, text='/提醒 删 1'))
    check('/提醒 删除', '删掉' in SENT[-1], SENT[-1:])

    # 非主人发命令 -> 忽略
    before = len(SENT)
    ctx.bus.emit('message', {'kind': 'private', 'user_id': 123, 'text': '/帮助'})
    check('陌生人命令被忽略', len(SENT) == before, len(SENT) - before)

    # 普通私聊仍然走模型
    ctx.bus.emit('message', dict(owner, text='今天好困'))
    check('普通消息仍走模型', wait_for(lambda: len(PROMPTS) == 1), len(PROMPTS))

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
