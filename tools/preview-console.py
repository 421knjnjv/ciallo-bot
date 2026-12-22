# -*- coding: utf-8 -*-
"""预览控制台 v2：临时目录 + 演示数据，不碰线上 config.json / data/。

用法：
    PORT=5720 PASSWORD=demo-preview python3 tools/preview-console.py
"""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from core import loader                      # noqa: E402
from core.config import Config               # noqa: E402
from core.persona_card import load as load_persona
from core.context import AppContext          # noqa: E402


def main():
    parser = argparse.ArgumentParser(description='使用临时数据预览控制台')
    parser.add_argument('--card', type=Path, help='用于预览的本地人格卡')
    args = parser.parse_args()
    if not os.environ.get('PASSWORD'):
        raise SystemExit('设置 PASSWORD 环境变量后启动控制台预览')
    with tempfile.TemporaryDirectory(prefix='console-preview-') as tmp:
        preview(tmp, args.card)


def preview(tmp, card):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.name', 'ciallo-bot')
    cfg.set('app.data_dir', tmp)
    cfg.set('app.log_file', 'app.log')
    cfg.set('console.port', int(os.environ.get('PORT', '5719')))
    cfg.set('console.password_env', 'PASSWORD')
    cfg.set('memory.backend', 'sqlite')
    cfg.set('memory.db', 'memory.db')

    ctx = AppContext(cfg)
    if card:
        cfg.set('persona.card', str(card.resolve()))
        ctx.provide('persona_card', load_persona(cfg))
    ctx.provide('llm', lambda m, **k: 'hi')
    ctx.provide('sender', lambda p, t: True)
    # 只加载控制台需要的数据插件，避免碰真实的群、模型和密钥
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'console'})

    with open(os.path.join(tmp, 'app.log'), 'w', encoding='utf-8') as handle:
        for line in (
            '2026-11-08 15:20:01 INFO  ciallo.app: 预览实例已启动',
            '2026-11-08 15:20:02 INFO  ciallo.plugin.memory: 记忆后端 sqlite 就绪',
            '2026-11-08 15:21:10 WARNING ciallo.plugin.quality: 回复被判为太短',
            '2026-11-08 15:22:33 ERROR ciallo.app: 演示用的错误行',
        ):
            handle.write(line + '\n')

    print('预览数据目录：%s' % tmp)
    print('控制台：http://127.0.0.1:%s' % cfg.get('console.port'))
    print('Ctrl-C 退出（不会影响正在运行的机器人）')
    try:
        while True:
            time.sleep(3)
    except KeyboardInterrupt:
        pass
    finally:
        loader.unload_all(ctx)


if __name__ == '__main__':
    main()
