# -*- coding: utf-8 -*-
"""示例插件：验证事件、命令、定时任务三条链路。"""
from core.plugin import Plugin


class Demo(Plugin):
    name = 'demo'
    description = '框架自检用的示例插件'
    version = '0.1'

    def setup(self):
        self.beats = 0
        self.on('message', self.on_message)
        self.command(['/echo', '/回声'], self.cmd_echo)
        self.every('beat', 2, self.tick, immediate=True)

    def on_message(self, payload):
        text = (payload or {}).get('text', '')
        if text.startswith('/boom'):
            raise RuntimeError('故意抛错，验证异常隔离')
        return None

    def cmd_echo(self, payload, rest):
        return 'echo: %s' % (rest or '(空)')

    def tick(self):
        self.beats += 1
