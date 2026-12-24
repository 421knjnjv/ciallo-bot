# -*- coding: utf-8 -*-
"""群聊开关与接话频率：只存运行时状态，不改 config，不重启。"""
import json
import os
import random
import threading
import time

from core.plugin import Plugin

_UNSET = ...  # 模块重载前后的默认参数保持同一身份
MODES = ('off', 'normal', 'mention')
FREQUENCIES = ('low', 'medium', 'high', 'very_high')

PRESETS = {
    'low': {'min_score': 0.30, 'chance': 0.15, 'cooldown': 180},
    'medium': {'min_score': 0.20, 'chance': 0.35, 'cooldown': 90},
    'high': {'min_score': 0.08, 'chance': 0.65, 'cooldown': 30},
    'very_high': {'min_score': 0.03, 'chance': 0.90, 'cooldown': 8},
}


class GroupControlPlugin(Plugin):
    name = 'groupctl'
    description = '群聊开关与接话频率'
    version = '0.1'

    def setup(self):
        base = self.cfg('app.data_dir') or 'data'
        self.file = os.path.join(base, self.cfg('groupctl.file') or 'group-control.json')
        self.lock = threading.RLock()
        defaults = self.cfg('bili.default_groups', [])
        if not isinstance(self.cfg('bili', {}), dict):
            defaults = []
        self.bili_defaults = set(defaults) if isinstance(defaults, list) and all(
            isinstance(g, str) and g.isdigit() for g in defaults) else set()
        self.state = self._load()
        self.provide('groupctl', self)
        self.logger.info('群聊控制：%d 个群有单独设置', len(self.state.get('groups') or {}))

    # ---------- 存取 ----------
    def _load(self):
        self.read_ok = True
        try:
            with open(self.file, encoding='utf-8') as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get('groups'), dict):
                return data
        except FileNotFoundError:
            if not os.path.lexists(self.file):
                return {'version': 1, 'groups': {}}
        except (OSError, ValueError, RecursionError):
            pass
        self.read_ok = False
        self.logger.warning('群控文件读取异常，B站解析已关闭')
        return {'version': 1, 'groups': {}}

    def _save(self):
        folder = os.path.dirname(self.file) or '.'
        os.makedirs(folder, exist_ok=True)
        tmp = self.file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(self.state, handle, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.file)

    def _entry(self, gid):
        with self.lock:
            entry = (self.state.get('groups') or {}).get(str(gid))
            return dict(entry) if isinstance(entry, dict) else {}

    # ---------- 读 ----------
    def mode(self, gid):
        mode = self._entry(gid).get('mode')
        return mode if mode in MODES else 'normal'

    def frequency(self, gid):
        freq = self._entry(gid).get('frequency')
        if freq in FREQUENCIES:
            return freq
        return self._infer_frequency(gid)

    def _infer_frequency(self, gid):
        quality = self.ctx.get('quality')
        if quality is None:
            return 'medium'
        try:
            prof = quality.profile(gid)
            cut = float(prof.get('threshold') or 0.5) - float(prof.get('bonus') or 0)
        except Exception:
            return 'medium'
        if cut <= 0.05:
            return 'very_high'
        if cut <= 0.15:
            return 'high'
        if cut <= 0.30:
            return 'medium'
        return 'low'

    def profile(self, gid):
        return dict(PRESETS[self.frequency(gid)])

    def cooldown(self, gid):
        return self.profile(gid)['cooldown']

    def allow(self, gid, score, roll=None):
        prof = self.profile(gid)
        try:
            score = float(score)
        except (TypeError, ValueError):
            return False
        if score < prof['min_score']:
            return False
        if roll is None:
            roll = random.random()
        return float(roll) < prof['chance']

    def bili_enabled(self, gid):
        with self.lock:
            entry = self.state['groups'].get(str(gid), {})
            if not self.read_ok or not isinstance(entry, dict):
                return False
            return entry.get('bili_enabled', str(gid) in self.bili_defaults) is True

    def get(self, gid):
        return {'mode': self.mode(gid), 'frequency': self.frequency(gid),
                'bili_enabled': self.bili_enabled(gid), 'profile': self.profile(gid)}

    def mode_allows(self, gid, mention=False):
        """统一解释三种群模式：返回 (是否放行, 模式)。observe=off，mention 仅点名放行。"""
        mode = self.mode(gid)
        if mode == 'off':
            return False, mode
        if mode == 'mention':
            return bool(mention), mode
        return True, mode

    def state_groups(self):
        with self.lock:
            return list((self.state.get('groups') or {}).keys())

    # ---------- 写 ----------
    def set(self, gid, mode=None, frequency=None, bili_enabled=_UNSET):
        gid = str(gid)
        with self.lock:
            entry = dict((self.state.get('groups') or {}).get(gid) or {})
            if mode is not None:
                if mode not in MODES:
                    raise ValueError('状态不对：%s' % mode)
                entry['mode'] = mode
            if frequency is not None:
                if frequency not in FREQUENCIES:
                    raise ValueError('频率不对：%s' % frequency)
                entry['frequency'] = frequency
            if bili_enabled is not _UNSET:
                if type(bili_enabled) is not bool or not self.read_ok:
                    raise ValueError('B站解析开关类型错误或群控文件异常')
                entry['bili_enabled'] = bili_enabled
            if not entry:
                raise ValueError('没有可保存的字段')
            entry['updated'] = int(time.time())
            groups = self.state.setdefault('groups', {})
            previous = groups.get(gid)
            groups[gid] = entry
            try:
                self._save()
            except Exception:
                # 保存失败恢复旧状态，避免内存与磁盘不一致。
                if previous is None:
                    groups.pop(gid, None)
                else:
                    groups[gid] = previous
                raise
        return self.get(gid)


PLUGIN = GroupControlPlugin
