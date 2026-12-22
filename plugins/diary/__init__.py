# -*- coding: utf-8 -*-
"""日记插件：每天 23:50 写当天日记，并提供读取。"""
import json
import os
import re
import tempfile
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.tasks import TaskBusy


class DiaryPlugin(Plugin):
    name = 'diary'
    description = '第一人称日记'
    version = '0.1'
    needs = ('llm',)

    def setup(self):
        from plugins.diary import core as diary_core  # 见同目录 core.py
        self.core = diary_core
        self.diary_dir = state_path(self.ctx, self.cfg('diary.dir'), 'diary')
        self.log_dir = state_path(self.ctx, self.cfg('chatlog.dir') if self.ctx.get('persona_card')
                                       else self.cfg('diary.logs'), 'logs')
        self.scoped_paths = bool(self.ctx.get('persona_card'))
        if not self.scoped_paths:
            self.core.DIARY_DIR, self.core.LOG_DIR = self.diary_dir, self.log_dir
        self.done_day = ''
        self._diary_busy = 0
        self._diary_deferred = 0
        self._diary_expired = 0
        self._diary_retry_day = ''
        self._diary_pending = set()
        # 按天持久化生成状态：重启后可继续未完成目标，已完成目标不重复生成。
        self.state_file = state_path(self.ctx, self.cfg('diary.state'), 'diary-state.json', legacy=self.cfg('diary.state'))
        self._diary_done = set()
        self._diary_state_day = ''
        self._load_state()
        # 数据目录若属于旧版只读数据，这里必须只读：
        # 23:50 两个进程会抢写同一批日记文件，先写者赢，后写者被 exists 静默跳过。
        self.read_only = bool(self.cfg('diary.read_only'))
        if self.read_only:
            self.logger.info('日记插件只读：不写文件，只提供读取')
        self.every('nightly', 60, self.tick)
        self.provide('diary', self)

    @staticmethod
    def _target_key(item):
        try:
            return (str(item[0]), str(item[1]))
        except (TypeError, IndexError):
            return None

    def _load_state(self):
        try:
            with open(self.state_file, encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        day = str(data.get('day') or '')
        if not day:
            return
        if day == self.done_day:
            return
        pending = data.get('pending') if isinstance(data.get('pending'), list) else []
        done = data.get('done') if isinstance(data.get('done'), list) else []

        def _canonical(items):
            targets = {}
            try:
                for kind, key in self._diary_targets():
                    targets[(str(kind), str(key))] = (kind, key)
            except Exception:
                pass
            out = set()
            for item in items:
                if isinstance(item, list) and len(item) == 2:
                    pair = (str(item[0]), str(item[1]))
                    out.add(targets.get(pair, pair))
            return out

        pending_set = _canonical(pending)
        done_set = _canonical(done)
        # 只恢复当天的状态：前一天的 pending/done 不得参与新一天的目标差集。
        if day == time.strftime('%Y-%m-%d', time.localtime()):
            self._diary_retry_day = day if pending_set else ''
            self._diary_pending = pending_set
            self._diary_done = done_set
            self._diary_state_day = day

    def _save_state(self, day, pending=None, done=None):
        if self.read_only:
            return
        data = {'day': str(day or ''),
                'pending': sorted([[str(v) for v in x] for x in (
                    pending if pending is not None else self._diary_pending)]),
                'done': sorted([[str(v) for v in x] for x in (
                    done if done is not None else self._diary_done)])}
        try:
            folder = os.path.dirname(self.state_file) or '.'
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, prefix='.diary', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(data, handle, ensure_ascii=False)
            os.replace(tmp, self.state_file)
        except OSError as error:
            self.logger.warning('日记状态保存失败: %s', error)

    def api(self, prompt):
        return self.model_request(self.ctx.get('llm'),
                                  [{'role': 'system', 'content': '你在写自己的日记，写给自己看。'},
                                   {'role': 'user', 'content': prompt}],
                                  temperature=0.85, max_tokens=700, kind='diary')

    def _diary_targets(self):
        groups = self.cfg('diary.groups') or []
        owner = int(self.cfg('persona.owner') or 0)
        targets = [('group', gid) for gid in groups]
        if owner:
            targets.append(('private', owner))
        return targets

    def tick(self):
        if self.read_only:
            return
        now = time.localtime()
        today = time.strftime('%Y-%m-%d', now)
        if self._diary_retry_day and self._diary_retry_day != today:
            if self._diary_pending:
                self._diary_expired += len(self._diary_pending)
                self.logger.warning('日记繁忙重试窗口结束')
            self._diary_pending.clear()
            self._diary_retry_day = ''
        if self._diary_state_day and self._diary_state_day != today:
            # 跨天：清空前一天已完成目标，避免新一天被旧 done 排除而漏写。
            self._diary_done = set()
            self._diary_state_day = ''
        if now.tm_hour != 23 or now.tm_min < 50:
            return
        if self.done_day == today:
            return
        targets = self._diary_targets()
        valid = set(targets)
        if self._diary_retry_day != today or not self._diary_pending:
            # 首次进入当天窗口：初始化全部目标（排除当天已持久化完成的目标）。
            self._diary_retry_day = today
            self._diary_state_day = today
            self._diary_pending = set(targets) - self._diary_done
        else:
            # 后续调度：仅重试仍待处理且配置仍有效的目标。
            self._diary_pending &= valid
        for kind, key in tuple(self._diary_pending):
            try:
                paths = {'diary_dir': self.diary_dir, 'log_dir': self.log_dir} if self.scoped_paths else {}
                text = self.core.write_day(self.api, kind, key, today, **paths)
            except TaskBusy:
                self._diary_busy += 1
                self.logger.warning('日记模型繁忙，等待下轮调度')
                continue
            self._diary_pending.discard((kind, key))
            self._diary_done.add((kind, key))
            if text:
                self.logger.info('日记写完（%d 字）', len(text))
        if self._diary_pending:
            self._diary_deferred += 1
            self._save_state(today)
        else:
            self.done_day = today
            self._diary_retry_day = ''
            self._diary_pending.clear()
            self._diary_state_day = today
            # 只保存当天实际完成的目标。
            self._save_state(today, pending=set(), done=self._diary_done)

    # ---------- 对外 ----------
    def latest(self, kind, key, within_days=7):
        return self.core.latest(kind, key, within_days, diary_dir=self.diary_dir)

    def prompt_block(self, kind, key, within_days=7):
        return self.core.prompt_block(kind, key, within_days, diary_dir=self.diary_dir)

    def dates(self, kind, key):
        """返回某个会话已有的日记日期，升序。"""
        folder = os.path.join(self.diary_dir, '%s-%s' % (kind, key))
        try:
            names = os.listdir(folder)
        except OSError:
            return []
        out = []
        for name in names:
            if not name.endswith('.md'):
                continue
            day = name[:-3]
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
                out.append(day)
        return sorted(out)

    def group_list(self):
        """控制台用：配置里的群 + 已有群日记目录，合并去重。"""
        root = self.diary_dir
        ids = []
        for gid in (self.cfg('diary.groups') or []):
            ids.append(str(gid))
        try:
            for name in os.listdir(root):
                if name.startswith('group-'):
                    ids.append(name[len('group-'):])
        except OSError:
            pass
        out = []
        seen = set()
        for gid in ids:
            if gid in seen or not gid.isdigit():
                continue
            seen.add(gid)
            days = self.dates('group', gid)
            out.append({'gid': gid, 'latest': days[-1] if days else '', 'count': len(days)})
        out.sort(key=lambda item: (item['latest'], item['count']), reverse=True)
        return out

    def show(self, kind, key, date=''):
        kind = 'group' if str(kind) == 'group' else 'private'
        try:
            key = str(int(key))
        except (TypeError, ValueError):
            return ''
        days = self.dates(kind, key)
        if not date:
            date = days[-1] if days else ''
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(date or '')):
            return ''
        folder = os.path.join(self.diary_dir, '%s-%s' % (kind, key))
        path = os.path.join(folder, '%s.md' % date)
        if os.path.exists(path):
            return open(path, encoding='utf-8').read()
        return ''


PLUGIN = DiaryPlugin
