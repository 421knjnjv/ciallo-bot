# -*- coding: utf-8 -*-
"""新增插件热加载：plugins/ 下新出现的目录自动加载，并写进 plugins.enabled。

边界（有意为之）：
- 只处理「本插件启动之后新出现」的目录。启动时已存在的目录——包括刻意停用的
  demo / proactive / shadow——永不自动加载；
  目录被删掉再从 known 里去掉后才会重新成为候选。
- 改已有插件代码仍然需要 restart：teardown 一个跑了很久、带着线程和 SQLite 连接的
  插件是另一件事，不在本插件范围内。
- 兜底：touch <flag 文件>（默认 state/reload.flag，可配置）会让失败记录清零并立即重试。
"""
import importlib
import os
import time

from core import loader
from core.plugin import Plugin


class HotReloadPlugin(Plugin):
    name = 'hotreload'
    description = '新增插件热加载'
    version = '0.1'

    def setup(self):
        self.interval = float(self.cfg('hotreload.interval') or 3)
        self.settle = float(self.cfg('hotreload.settle') or 4)
        app = self.ctx.get('app')
        self.base = getattr(app, 'base', '') or ''
        self.flag = str(self.cfg('hotreload.flag') or 'state/reload.flag')
        self.root = app.plugins_root()
        # 基线：启动时已经存在的目录一律不放行，这是保护刻意停用插件的唯一办法。
        self.known = set(loader.discover(self.root))
        self.failures = {}   # name -> (mtime, message, ts)
        self.history = []    # [(name, ts, version)]
        self.scans = 0
        self.provide('hotreload', self)
        self.every('scan', self.interval, self.scan)
        self.logger.info('热加载已就绪：每 %.0f 秒扫 %s，基线 %d 个目录',
                         self.interval, self.root, len(self.known))

    # ---------- 对外状态 ----------
    def state(self):
        return {
            'interval': self.interval,
            'settle': self.settle,
            'scans': self.scans,
            'known': sorted(self.known),
            'loaded': [{'name': n, 'ts': t, 'version': v} for n, t, v in self.history[-20:]],
            'failures': [{'name': n, 'mtime': m, 'error': e, 'ts': t}
                         for n, (m, e, t) in sorted(self.failures.items())],
        }

    def force_retry(self):
        """清空失败记录，下一轮立即重试（不等 mtime 变化）。"""
        cleared = sorted(self.failures)
        self.failures.clear()
        self.logger.info('热加载：手动重试，清空失败记录 %s', cleared or '无')
        return cleared

    # ---------- 扫描 ----------
    def scan(self):
        try:
            self._check_flag()
            self._scan_once()
        except Exception:
            self.logger.warning('热加载：扫描异常', exc_info=True)

    def _flag_path(self):
        path = self.flag
        if not os.path.isabs(path):
            path = os.path.join(self.base, path)
        return path

    def _check_flag(self):
        path = self._flag_path()
        if not os.path.exists(path):
            return
        try:
            os.unlink(path)
        except OSError:
            pass
        self.force_retry()

    def _newest_mtime(self, name):
        folder = os.path.join(self.root, name)
        if not os.path.isdir(folder):
            path = folder + '.py'
            return os.path.getmtime(path) if os.path.exists(path) else 0.0
        newest = os.path.getmtime(folder)
        for dirpath, _dirs, files in os.walk(folder):
            for one in files:
                if one.endswith('.py'):
                    try:
                        newest = max(newest, os.path.getmtime(os.path.join(dirpath, one)))
                    except OSError:
                        continue
        return newest

    def _scan_once(self):
        self.scans += 1
        present = set(loader.discover(self.root))
        self.known &= present                      # 目录没了就不再是「已存在」
        disabled = set(self.cfg('plugins.disabled') or [])
        now = time.time()
        skip = self.known | set(self.ctx.plugins) | disabled
        candidates = sorted(present - skip)
        if candidates:
            # 新建的包目录可能落在 import 系统的目录缓存里，不看刷新就 ModuleNotFound。
            importlib.invalidate_caches()
        for name in candidates:
            try:
                mtime = self._newest_mtime(name)
            except OSError:
                continue
            if now - mtime < self.settle:
                continue                           # 可能还在写，下一轮再看
            last = self.failures.get(name)
            if last and abs(last[0] - mtime) < 1e-6:
                continue                           # 同一版源码失败过，不重复刷日志
            instance = loader.load_plugin(self.ctx, name, self.root)
            if instance is None:
                self.failures[name] = (mtime, '加载失败，详见上方日志', now)
                self.logger.warning('热加载：%s 加载失败，改文件后自动重试', name)
                continue
            self.failures.pop(name, None)
            self.known.add(name)
            self._enable(name)
            version = getattr(instance, 'version', '?')
            self.history.append((name, now, version))
            self.logger.info('热加载：新插件 %s %s 已上线', name, version)

    def _enable(self, name):
        enabled = self.cfg('plugins.enabled')
        if not isinstance(enabled, list) or not enabled:
            return                                  # 空名单是全开模式，无需登记
        if name in enabled:
            return
        # 配置写入走 Config.update：锁内基于最新配置读改写，避免与控制台保存互相覆盖。
        try:
            def add(candidate):
                current = candidate.get('plugins')
                if not isinstance(current, dict):
                    return False
                names = current.get('enabled')
                if not isinstance(names, list) or not names or name in names:
                    return False
                current['enabled'] = list(names) + [name]
                return True

            self.ctx.config.mutate(add, section='plugins')
        except Exception as error:
            self.logger.warning('热加载：%s 已加载但写 enabled 失败: %s', name, error)


PLUGIN = HotReloadPlugin
