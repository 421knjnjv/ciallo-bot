# -*- coding: utf-8 -*-
"""ciallo-bot 入口：装配上下文 → 加载插件 → 启动调度。"""
import argparse
import logging
import os
import signal
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from core import health as healthmod       # noqa: E402
from core import loader                    # noqa: E402
from core import log as logmod             # noqa: E402
from core.config import Config             # noqa: E402
from core.persona_card import PersonaError, load as load_persona
from core.context import AppContext        # noqa: E402

DEFAULTS = {
    'app': {'name': 'ciallo-bot', 'log_file': 'data/app.log', 'log_level': 'INFO'},
    'plugins': {'enabled': [], 'disabled': []},
}


class App:
    def __init__(self, base=BASE, config_path=None):
        self.base = base
        self.config_path = config_path or os.path.join(base, 'data', 'config.json')
        self.config = Config(self.config_path, DEFAULTS).load()
        self.log = logging.getLogger('ciallo.app')
        self.state = 'STARTING'
        self.health = {}
        if not self.config.ok:
            # 配置损坏/无权限/字段不合法：明确报错并保持降级，不静默按默认全量插件启动。
            self.log.error('配置不可用（%s）: %s；不加载插件，保持降级',
                           self.config.status, '; '.join(self.config.errors))
        self.ctx = AppContext(self.config)
        self.ctx.provide('app', self)
        self.started_at = 0.0
        self._stopped = False

    def plugins_root(self):
        return os.path.join(self.base, 'plugins')

    def start(self):
        self.state = 'STARTING'
        self.health = healthmod.assess(self.ctx)
        if not self.config.ok:
            self.started_at = time.time()
            self.state = 'DEGRADED'
            self.log.error('配置异常，未进入就绪状态（%s）', self.state)
            return []
        try:
            service = load_persona(self.config)
        except PersonaError as error:
            self.state = 'DEGRADED'
            self.persona_error = error.code
            raise
        self.persona_error = None
        self.ctx.provide('persona_card', service)
        logmod.setup(os.path.join(self.base, self.config.get('app.log_file')),
                     getattr(logging, str(self.config.get('app.log_level', 'INFO')).upper(), logging.INFO))
        enabled = self.config.get('plugins.enabled') or []
        disabled = set(self.config.get('plugins.disabled') or [])
        only = set(enabled) if enabled else None
        loaded = loader.load_all(self.ctx, self.plugins_root(), only=only, disabled=disabled)
        self.ctx.scheduler.start()
        self.ctx.bus.emit('startup', self.ctx)
        self.started_at = time.time()
        self.health = self.readiness()
        if self.health['fully_ready']:
            self.state = 'READY'
            self.log.info('已启动，插件 %d 个: %s', len(loaded), ', '.join(p.name for p in loaded) or '无')
        else:
            self.state = 'DEGRADED'
            if self.health['ready']:
                self.log.warning('已启动但降级（可选能力不可用），插件 %d 个: %s；原因: %s',
                                 len(loaded), ', '.join(p.name for p in loaded) or '无',
                                 '; '.join(self.health['reasons']) or '未知')
            else:
                self.log.error('启动未就绪（关键入口不可用），插件 %d 个；原因: %s',
                               len(loaded), '; '.join(self.health['reasons']) or '未知')
        return loaded

    def readiness(self):
        return healthmod.assess(self.ctx)

    def diagnostics(self):
        return healthmod.diagnostics(self.ctx)

    @property
    def ready(self):
        return bool(self.health.get('ready')) and self.state in ('READY', 'DEGRADED')

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self.state = 'DRAINING'
        # 先停调度器，避免插件被拆掉时还有定时任务在跑
        self.ctx.scheduler.stop(wait=True)
        # 再停有界后台任务队列，避免插件卸载后仍有后台学习/评审调用模型
        try:
            self.ctx.tasks.close(wait=True)
        except Exception:
            self.log.warning('关闭后台任务队列异常', exc_info=True)
        self.ctx.bus.emit('shutdown', self.ctx)
        loader.unload_all(self.ctx)
        self.state = 'STOPPED'
        self.log.info('已停止')


def main(argv=None):
    parser = argparse.ArgumentParser(description='ciallo-bot 框架')
    parser.add_argument('--selftest', action='store_true', help='跑一遍自检后退出')
    parser.add_argument('--config', default=None, help='配置文件路径（影子实例用）')
    args = parser.parse_args(argv)
    app = App(config_path=args.config)
    try:
        app.start()
    except PersonaError as error:
        print(f'[{error.code}] 请创建有效人格卡并配置 persona.card，'
              '或配置 persona.cards_dir 和 persona.active。参见 examples/。', file=sys.stderr)
        app.stop()
        return 2
    if not app.config.ok:
        # 配置不可用时拒绝以“健康进程”常驻：明确报错并以非零码退出，交给进程管理器处理。
        app.log.error('配置不可用（%s），启动中止', app.config.status)
        app.stop()
        return 1
    if args.selftest:
        time.sleep(2.5)
        health = app.readiness()
        ok = bool(health.get('ready'))
        if not ok:
            app.log.error('自检未通过：%s', '; '.join(health.get('reasons') or []) or app.state)
        app.stop()
        return 0 if ok else 1
    stop = threading.Event()

    def _on_signal(signum, frame):
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass
    try:
        while not stop.wait(1):
            pass
    finally:
        app.stop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
