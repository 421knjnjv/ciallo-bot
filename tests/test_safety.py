# -*- coding: utf-8 -*-
"""卸载与安全自检：卸载后命令/任务清空、识图拒绝内网地址。"""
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


def main():
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: 'x')
    ctx.provide('llm:raw', lambda p: {'choices': [{'message': {'content': '图'}}]})
    ctx.provide('sender', lambda p, t: True)

    loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                    only={'memory', 'quality', 'persona', 'commands', 'vision'})
    before_cmd = len(ctx.commands)
    before_job = len(ctx.scheduler.jobs)
    check('有命令和任务', before_cmd > 0 and before_job > 0, (before_cmd, before_job))

    loader.unload_all(ctx)
    check('卸载后插件清空', len(ctx.plugins) == 0, len(ctx.plugins))
    check('卸载后命令清空', len(ctx.commands) == 0, len(ctx.commands))
    check('卸载后任务清空', len(ctx.scheduler.jobs) == 0, len(ctx.scheduler.jobs))

    # 识图：内网地址必须拒绝
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'vision'})
    vision = ctx.get('vision')
    check('拒绝 127.0.0.1', vision.safe_url('http://127.0.0.1/x.png') is False)
    check('拒绝 169.254.169.254', vision.safe_url('http://169.254.169.254/x') is False)
    check('拒绝 file 协议', vision.safe_url('file:///etc/passwd') is False)
    check('拒绝 localhost', vision.safe_url('http://localhost/x.png') is False)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
