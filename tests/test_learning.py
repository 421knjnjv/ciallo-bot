# -*- coding: utf-8 -*-
"""早报 / 表达学习 / 转发解析 自检。"""
import json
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


class FakeOneBot:
    def call(self, action, payload=None):
        if action == 'get_forward_msg':
            return {'data': {'messages': [
                {'sender': {'nickname': '带师'}, 'content': [{'type': 'text', 'data': {'text': '九张图评一下'}}]},
                {'sender': {'nickname': '群友甲'}, 'content': [{'type': 'image', 'data': {'url': 'x'}}]},
            ]}}
        return {'status': 'ok'}


def main():
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('morning.enabled', True)
    cfg.set('morning.owner', 1000000002)
    cfg.set('expressions.every', 3)
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: '["行吧那就这样","确实有点离谱","绷不住了"]')
    ctx.provide('onebot', FakeOneBot())
    ctx.provide('sender', lambda p, t: None)

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                             only={'morning', 'expressions', 'forward'})
    check('三个插件加载', {p.name for p in loaded} == {'morning', 'expressions', 'forward'},
          [p.name for p in loaded])

    # 早报内容
    morning = ctx.plugins['morning']
    text = morning.build()
    check('早报含标题', '早报' in text, text[:40])
    check('早报含服务器', '服务器' in text, text[-80:])

    # 表达学习（F1-01 后学习走有界后台队列，等待异步完成再断言）
    exprs = ctx.get('expressions')
    for i in range(3):
        ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '第%d句随便说说' % i})
    end = time.time() + 2.0
    while time.time() < end and '行吧那就这样' not in exprs.prompt_block('group', 100):
        time.sleep(0.01)
    block = exprs.prompt_block('group', 100)
    check('学到表达', '行吧那就这样' in block, block)
    check('按群隔离', exprs.prompt_block('group', 999) == '', exprs.prompt_block('group', 999))

    # 转发解析
    fwd = ctx.get('forward')
    payload = {'kind': 'group', 'group_id': 100, 'raw': {'message': [
        {'type': 'forward', 'data': {'id': 'abc'}}]}}
    expanded = fwd.expand(payload)
    check('展开转发', '合并转发' in expanded, expanded)
    check('转发里有人名', '带师' in expanded, expanded)
    check('转发里图片占位', '[图片]' in expanded, expanded)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
