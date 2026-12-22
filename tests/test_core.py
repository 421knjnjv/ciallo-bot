# -*- coding: utf-8 -*-
"""框架自检：插件加载、命令路由、事件隔离、定时任务。"""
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


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp()
    sent = []
    config = Config(os.path.join(tmp, 'config.json'), {'plugins': {'enabled': []}}).load()
    config.set('app.data_dir', tmp)
    ctx = AppContext(config)
    ctx.provide('sender', lambda event, text: sent.append(text) or True)

    plugins = loader.load_all(ctx, os.path.join(BASE, 'plugins'))
    check('加载 demo 插件', any(p.name == 'demo' for p in plugins), [p.name for p in plugins])

    # 1) 命令路由 + 参数
    out = ctx.run_command('/echo 你好', {'text': '/echo 你好'})
    check('命令 /echo 返回', out == 'echo: 你好', out)

    # 2) 中文别名
    out = ctx.run_command('/回声 在', {'text': '/回声 在'})
    check('命令别名 /回声', out == 'echo: 在', out)

    # 3) 事件分发
    ctx.bus.emit('message', {'text': '普通消息'})
    check('事件分发不抛错', True)

    # 4) 异常隔离：一个插件抛错不影响别人
    ok = True
    try:
        ctx.bus.emit('message', {'text': '/boom'})
    except Exception:
        ok = False
    check('插件异常被隔离', ok)

    # 5) 定时任务
    ctx.provide('sender', lambda event, text: sent.append(text))
    ctx.scheduler.start()
    before = ctx.plugins['demo'].beats
    time.sleep(2.6)
    ctx.scheduler.stop()
    check('定时任务执行', ctx.plugins['demo'].beats > before,
          (before, ctx.plugins['demo'].beats))

    # 6) 配置点路径
    config.set('a.b.c', 1)
    check('配置点路径', config.get('a.b.c') == 1)

    # 7) 未知命令
    out = ctx.run_command('/不存在', {'text': '/不存在'})
    check('未知命令返回 None', out is None, out)

    # 8) 插件卸载
    loader.unload_all(ctx)
    check('插件全部卸载', len(ctx.plugins) == 0, len(ctx.plugins))

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
