# -*- coding: utf-8 -*-
"""早报插件：每天固定时间给主人发一条汇总。"""
import json
import os
import shutil
import tempfile
import time
import urllib.request

from core.plugin import Plugin
from core.credentials import credential
from core.policy import outbound_check
from core import delivery


class MorningPlugin(Plugin):
    name = 'morning'
    description = '每日早报'
    version = '0.1'
    needs = ('sender',)

    def setup(self):
        conf = self.cfg('morning', {}) or {}
        self.enabled = bool(conf.get('enabled', True))
        self.at = conf.get('time') or '09:00'
        self.owner = int(conf.get('owner') or self.cfg('persona.owner') or 0)
        self.balance_url = conf.get('balance_url') or ''
        self.end = conf.get('end') or '12:00'     # 只在早上这个窗口发，过了就不补
        base = self.cfg('app.data_dir') or 'data'
        self.state_file = conf.get('state') or os.path.join(base, 'morning-state.json')
        self.done_day = self.load_state()
        flags = self._load_flags()
        self.simulated_day = flags.get('simulated') or ''
        self.unknown_day = flags.get('unknown') or ''
        attempts = flags.get('attempts') if isinstance(flags.get('attempts'), dict) else {}
        self.attempts = attempts if isinstance(attempts, dict) else {}
        self.provide('morning', self)
        self.every('check', 60, self.tick)
        if self.enabled:
            self.logger.info('早报已开：每天 %s', self.at)

    def load_state(self):
        try:
            with open(self.state_file, encoding='utf-8') as handle:
                return str(json.load(handle).get('day') or '')
        except (OSError, ValueError):
            return ''

    def _load_flags(self):
        try:
            with open(self.state_file, encoding='utf-8') as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, day, extra=None):
        data = {'day': day}
        if isinstance(extra, dict):
            data.update({k: v for k, v in extra.items()
                         if k in ('simulated', 'unknown', 'attempts')})
        try:
            os.makedirs(os.path.dirname(self.state_file) or '.', exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.state_file) or '.',
                                       prefix='.morning', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(data, handle)
            os.replace(tmp, self.state_file)
        except OSError as error:
            self.logger.warning('早报状态保存失败: %s', error)

    def should_send(self, now):
        """该不该发：只在 [at, end] 窗口内，且今天没发过。"""
        today = time.strftime('%Y-%m-%d', now)
        if self.done_day == today:
            return False
        if getattr(self, 'simulated_day', '') == today and delivery.is_shadow(getattr(self, 'ctx', None)):
            return False
        if getattr(self, 'unknown_day', '') == today:
            return False
        clock = time.strftime('%H:%M', now)
        return self.at <= clock <= self.end

    def tick(self):
        if not self.enabled or not self.owner:
            return
        now = time.localtime()
        today = time.strftime('%Y-%m-%d', now)
        if not self.should_send(now):
            return
        try:
            payload = {'kind': 'private', 'user_id': self.owner}
            text = self.build()
            ok, hits = outbound_check(self.ctx, payload, text)
            if not ok:
                self.logger.warning('早报命中安全策略，未发送: %s', hits)
                return
            result = delivery.send(self.ctx, payload, text)
        except Exception as error:
            self.logger.warning('早报发送失败: %s', error)
            return
        state = result.get('delivery')
        if state == 'simulated':
            # 影子模式：只记录模拟发送，不标记当天已完成
            self.simulated_day = today
            self.save_state(self.done_day, {'simulated': today})
            self.logger.info('影子模式：早报未真实发送')
            return
        if state == 'unknown' or state == 'queued':
            # 结果未知/异步不自动重发，也不记成当天已完成
            self.unknown_day = today
            self.save_state(self.done_day, {'unknown': today})
            self.logger.warning('早报发送结果未确认（%s），不自动重发', state)
            return
        if state != 'confirmed':
            # 明确拒绝：窗口内有限重试；用尽后转为未确认（不自动再发、不记完成）
            attempts = self.attempts if isinstance(getattr(self, 'attempts', None), dict) else {}
            if attempts.get('day') != today:
                attempts = {'day': today, 'n': 0}
            attempts['n'] = int(attempts.get('n') or 0) + 1
            self.attempts = attempts
            if attempts['n'] >= 3:
                self.unknown_day = today
                self.save_state(self.done_day, {'unknown': today, 'attempts': attempts})
                self.logger.warning('早报多次被拒绝（%s），今日不再自动重试',
                                    result.get('reason') or '')
            else:
                self.save_state(self.done_day, {'attempts': attempts})
                self.logger.warning('早报发送被拒绝（%s），下个周期重试（%d/3）',
                                    result.get('reason') or '', attempts['n'])
            return
        self.done_day = today
        self.attempts = {}
        self.save_state(today)
        self.logger.info('早报已发送')

    # ---------- 内容 ----------
    def build(self):
        lines = ['☀️ %s 早报' % time.strftime('%F %a')]
        balance = self.balance()
        if balance:
            lines.append(balance)
        summary = self.summary_text()
        if summary:
            lines.append('— 最近记得的事 —\n' + summary[:400])
        lines.append('— 服务器 —\n' + self.sysinfo())
        return '\n'.join(lines)[:1800]

    def balance(self):
        if not self.balance_url:
            return ''
        if delivery.is_shadow(getattr(self, 'ctx', None)):
            delivery.record_simulated(self.ctx, kind='external', action='balance_query',
                                      payload={}, text='')
            return '余额：影子模式未查询'
        try:
            key = credential(self.cfg('morning', {}) or {}, 'balance_key')
            if not key:
                return '余额接口缺少凭据'
            request = urllib.request.Request(self.balance_url,
                                             headers={'Authorization': 'Bearer ' + key})
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode('utf-8', 'replace'))
            infos = data.get('balance_infos') or []
            if not infos:
                return '余额：接口没返回'
            parts = ['%s %s' % (i.get('currency', '?'), i.get('total_balance', '?')) for i in infos]
            return '余额：' + ' / '.join(parts)
        except Exception as error:
            return '余额查询失败（%s）' % type(error).__name__

    def summary_text(self):
        memory = self.ctx.get('memory')
        if memory is None:
            return ''
        best = ''
        for bucket in ('groups', 'private'):
            for key, text in (memory.data.get('summaries') or {}).get(bucket, {}).items():
                if len(text) > len(best):
                    best = text
        return best

    @staticmethod
    def sysinfo():
        out = []
        try:
            usage = shutil.disk_usage('/')
            out.append('磁盘 %.0f%%（剩 %.0f GB）' % (usage.used / usage.total * 100, usage.free / 1024 ** 3))
        except Exception:
            pass
        try:
            info = open('/proc/meminfo', encoding='utf-8').read()
            total = int(info.split('MemTotal:')[1].split()[0]) // 1024
            avail = int(info.split('MemAvailable:')[1].split()[0]) // 1024
            out.append('内存 %d MB 可用 / %d MB' % (avail, total))
        except Exception:
            pass
        try:
            up = open('/proc/uptime', encoding='utf-8').read().split()[0]
            out.append('开机 %.0f 天' % (float(up) / 86400))
        except Exception:
            pass
        return '｜'.join(out) or '取不到'


PLUGIN = MorningPlugin
