# -*- coding: utf-8 -*-
"""热加载自检：新目录自动上线、基线停用目录不动、坏插件隔离且修好会重试。"""
import json
import os
import shutil
import sys
import tempfile
import time
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader   # noqa: E402
from core.config import Config      # noqa: E402
from core.context import AppContext  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name
          + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


GOOD = """# -*- coding: utf-8 -*-
from core.plugin import Plugin

class Probe(Plugin):
    name = %r
    version = '0.1'
    def setup(self):
        self.ctx.provide(%r, 'ok')

PLUGIN = Probe
"""

BROKEN = """# -*- coding: utf-8 -*-
def broken(:
    pass
"""

OLD_OFF = """# -*- coding: utf-8 -*-
from core.plugin import Plugin

class OldOff(Plugin):
    name = 'oldoff'
    version = '0.1'

PLUGIN = OldOff
"""


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def age(path, seconds=30):
    """把文件 mtime 往前推，模拟「已经写完」。"""
    stamp = time.time() - seconds
    for dirpath, _dirs, files in os.walk(path):
        for one in files:
            full = os.path.join(dirpath, one)
            os.utime(full, (stamp, stamp))
    os.utime(path, (stamp, stamp))


class FakeApp:
    def __init__(self, base):
        self.base = base

    def plugins_root(self):
        return os.path.join(self.base, 'plugins')


def new_ctx(base, enabled):
    config = Config(os.path.join(base, 'config.json'),
                    {'plugins': {'enabled': [], 'disabled': []}})
    config.set('plugins.enabled', list(enabled))
    config.save()
    ctx = AppContext(config)
    ctx.provide('app', FakeApp(base))
    return ctx


def install_hotreload(ctx, tmp):
    """让 plugins.* 指向临时根目录，再从那里加载 hotreload 自己。"""
    shutil.copytree(os.path.join(BASE, 'plugins', 'hotreload'),
                    os.path.join(tmp, 'plugins', 'hotreload'),
                    dirs_exist_ok=True)
    pkg = types.ModuleType('plugins')
    pkg.__path__ = [os.path.join(tmp, 'plugins')]
    sys.modules['plugins'] = pkg
    return loader.load_plugin(ctx, 'hotreload', os.path.join(tmp, 'plugins'))


def main():
    tmp = tempfile.mkdtemp(prefix='hotreload-')
    plugins = os.path.join(tmp, 'plugins')
    os.makedirs(plugins, exist_ok=True)
    write(os.path.join(plugins, '__init__.py'), '')
    write(os.path.join(plugins, 'oldoff', '__init__.py'), OLD_OFF)
    age(os.path.join(plugins, 'oldoff'))

    ctx = new_ctx(tmp, ['hotreload'])
    hot = install_hotreload(ctx, tmp)
    check('加载 hotreload 自己', hot is not None)
    if hot is None:
        return 1
    hot.settle = 0
    hot.interval = 0.01

    hot.scan()
    check('基线里未启用的 oldoff 不被加载', 'oldoff' not in ctx.plugins, list(ctx.plugins))

    # 新插件自动上线 + 写进 enabled
    write(os.path.join(plugins, 'probe1', '__init__.py'), GOOD % ('probe1', 'probe1'))
    hot.scan()
    check('新目录 probe1 被加载', 'probe1' in ctx.plugins, list(ctx.plugins))
    enabled = ctx.config.get('plugins.enabled') or []
    check('probe1 写进 plugins.enabled', 'probe1' in enabled, enabled)
    with open(os.path.join(tmp, 'config.json'), encoding='utf-8') as handle:
        on_disk = json.load(handle).get('plugins', {}).get('enabled') or []
    check('enabled 已落盘', 'probe1' in on_disk, on_disk)
    check('服务已 provide', ctx.get('probe1') == 'ok', ctx.get('probe1'))

    # settle 未到不出手
    write(os.path.join(plugins, 'probe2', '__init__.py'), GOOD % ('probe2', 'probe2'))
    hot.settle = 30
    hot.scan()
    check('刚写完的 probe2 不被加载', 'probe2' not in ctx.plugins, list(ctx.plugins))
    hot.settle = 0
    age(os.path.join(plugins, 'probe2'))
    hot.scan()
    check('写完后 probe2 正常上线', 'probe2' in ctx.plugins, list(ctx.plugins))

    # 坏插件不影响同批好插件
    write(os.path.join(plugins, 'broken', '__init__.py'), BROKEN)
    write(os.path.join(plugins, 'probe3', '__init__.py'), GOOD % ('probe3', 'probe3'))
    age(os.path.join(plugins, 'broken'))
    age(os.path.join(plugins, 'probe3'))
    hot.scan()
    check('坏插件 broken 未加载', 'broken' not in ctx.plugins)
    check('同批好插件 probe3 照常上线', 'probe3' in ctx.plugins, list(ctx.plugins))
    check('broken 进入失败态', 'broken' in hot.failures, list(hot.failures))
    first = hot.failures.get('broken')

    # 修好文件后自动重试成功
    write(os.path.join(plugins, 'broken', '__init__.py'), GOOD % ('broken', 'broken'))
    age(os.path.join(plugins, 'broken'), seconds=0)
    hot.scan()
    check('修好后 broken 自动上线', 'broken' in ctx.plugins, list(ctx.plugins))
    check('失败记录被清掉', 'broken' not in hot.failures, list(hot.failures))
    check('失败记录里有原 mtime', first is not None)

    # flag 文件触发手动重试并自我删除
    write(os.path.join(plugins, 'probe4', '__init__.py'), BROKEN)
    age(os.path.join(plugins, 'probe4'))
    hot.scan()
    check('probe4 失败', 'probe4' in hot.failures)
    flag = os.path.join(tmp, 'state', 'reload.flag')
    write(flag, '1')
    hot._check_flag()
    check('flag 被消费删除', not os.path.exists(flag))
    check('flag 清空失败记录', 'probe4' not in hot.failures, list(hot.failures))
    write(os.path.join(plugins, 'probe4', '__init__.py'), GOOD % ('probe4', 'probe4'))
    age(os.path.join(plugins, 'probe4'), seconds=0)
    hot.scan()
    check('probe4 修好后上线', 'probe4' in ctx.plugins, list(ctx.plugins))

    # state()
    st = hot.state()
    check('state 有 loaded / failures / known', {'loaded', 'failures', 'known'} <= set(st))
    check('state.loaded 记了上线历史', len(st['loaded']) >= 4, st['loaded'])

    loader.unload_all(ctx)
    sys.modules.pop('plugins', None)
    for name in [n for n in sys.modules if n.startswith('plugins.')]:
        sys.modules.pop(name, None)
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print('失败 %d 项: %s' % (len(FAILS), ', '.join(FAILS)))
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
