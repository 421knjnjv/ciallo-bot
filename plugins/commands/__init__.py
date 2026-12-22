# -*- coding: utf-8 -*-
"""命令插件：/帮助 /状态 /日记 /记忆 /提醒。只认主人私聊。"""
import json
import os
import shutil
import subprocess
import tempfile
import time

from core.plugin import Plugin
from core.policy import (is_consumed, mark_handled, mark_sensitive, outbound_check,
                         sensitive_text)
from core.redact import redact
from core import delivery


# ---------------------------------------------------------------- 菜单
MENU_SECTIONS = [
    ('聊天', [
        ('私聊随便说', '一直在线'),
        ('群里 @机器人', '只在开了群聊的群里'),
        ('发一张图', '会看图；私聊发图会顺手存进表情库'),
    ]),
    ('干活', [
        ('/dsh <任务>', '重的活：真去服务器上做，需要权限时会跟你要令牌'),
        ('/agent <任务>', '轻的活：查余额、看状态、翻旧事、出早报'),
    ]),
    ('表情', [
        ('/表情', '随机丢一张'),
        ('/表情 列表', '看分类和数量'),
        ('/表情 存 <标签>', '把刚发的图存起来'),
        ('/表情 删 <关键词>', '删掉匹配的表情'),
    ]),
    ('记忆', [
        ('/记忆', '看记住了多少东西'),
        ('/记忆 搜 <词>', '翻旧事'),
        ('/早报', '现在生成一份早报'),
        ('/日记', '看当天日记'),
    ]),
    ('提醒', [
        ('/提醒 30m 喝水', 'N 分钟后提醒'),
        ('/提醒 每天 9:00 吃药', '每天固定时间'),
        ('/提醒 列表', '还有哪些待办'),
    ]),
    ('设置', [
        ('/群聊 开|关', '群里要不要说话'),
        ('/用量 [天]', '花了多少钱'),
        ('/状态', '我还好吗'),
        ('/菜单', '这份清单'),
    ]),
    ('我自己的事', [
        ('/成长', '现在复盘一次'),
        ('/人设', '看现在多出来的规矩'),
        ('/撤销人设', '把最近追加的规矩撤掉'),
        ('/注入', '看最近的注入尝试（观察者已无视）'),
        ('/拉黑 <QQ号>', '这个人说什么都不再处理'),
        ('/黑名单', '看名单，用 /解黑 <QQ号> 解除'),
    ]),
]


def render_menu(section=''):
    lines = ['🐟 ciallo-bot 功能菜单']
    for name, items in MENU_SECTIONS:
        if section and section not in name:
            continue
        lines.append('')
        lines.append('【%s】' % name)
        for cmd, desc in items:
            lines.append('· %s' % cmd)
            lines.append('    %s' % desc)
    lines.append('')
    lines.append('发 /菜单 <分类> 只看一类，比如 /菜单 表情')
    return chr(10).join(lines)


class CommandsPlugin(Plugin):
    name = 'commands'
    description = '文本命令集'
    version = '0.1'
    needs = ('sender',)

    def setup(self):
        conf = self.cfg('commands', {}) or {}
        self.owner = int(conf.get('owner') or self.cfg('persona.owner') or 0)
        base = self.cfg('app.data_dir') or 'data'
        self.group_file = conf.get('group_file') or self.cfg('persona.groups_file') \
            or './data/group-chat.json'
        self.reminder_file = os.path.join(base, conf.get('reminder_file') or 'reminders.json')
        self.reminders = self._load_reminders()
        # 40：在黑名单(15)/内容安全(16)/观察者(20)/注入防护(30)之后、聊天归档(50)之前
        self.on('message', self.dispatch, priority=40)
        self.every('reminder', 60, self.check_reminders)
        self.registry = [
            ('/菜单', '功能菜单', self.cmd_help),
            ('/帮助', '功能菜单', self.cmd_help),
            ('/状态', '服务器与机器人状态', self.cmd_status),
            ('/日记', '看日记：/日记 [日期|群号]', self.cmd_diary),
            ('/记忆', '记忆统计', self.cmd_memory),
            ('/提醒', '提醒：/提醒 30m 喝水｜/提醒 列表｜/提醒 删 1', self.cmd_reminder),
            ('/群聊', '群聊总开关：/群聊 开|关', self.cmd_group),
            ('/早报', '现在生成一份早报', self.cmd_brief),
        ]
        for triggers, _desc, handler in self.registry:
            # /群聊 会改全局开关，按管理命令要求可信入口；其余普通私聊命令保持兼容。
            authority = triggers == '/群聊' or triggers == ('/群聊',)
            self.command(triggers, handler, scope='private', authority=authority,
                         sensitive=authority)

    # ---------- 分发 ----------
    def dispatch(self, payload):
        if not payload or is_consumed(payload):
            return None
        text = (payload.get('text') or '').strip()
        if not text.startswith('/'):
            return None
        if sensitive_text(text):
            mark_sensitive(payload)
        trigger, meta, _rest = self.ctx.match_command(text)
        if not meta:
            if sensitive_text(text):
                mark_handled(payload)
            return None
        # 管理命令在解析入口即标记敏感：无论是否授权，参数都不进归档/学习/日志。
        if meta.get('sensitive') or sensitive_text(text):
            mark_sensitive(payload)
        # 已知命令：无论是否授权都算已消费，命令参数不进入普通聊天归档/回复。
        if not self.owner or int(payload.get('user_id') or 0) != self.owner:
            self.logger.info('拒绝命令 %s：非主人或主人身份未配置', trigger)
            mark_handled(payload)
            return None
        if payload.get('kind') != 'private':
            mark_handled(payload)
            return None
        out = self.ctx.run_command(text, payload)
        if out is None:
            mark_handled(payload)
            return None
        mark_handled(payload)
        if meta.get('sensitive') or sensitive_text(text):
            self.logger.info('命令 %s 已执行（%d 字，内容已脱敏）', trigger, len(str(out or '')))
        else:
            self.logger.info('命令 %s → %s', trigger, redact(str(out))[:60].replace(chr(10), ' / '))
        self.reply(payload, out)
        return out

    # ---------- 命令 ----------
    def cmd_help(self, payload, rest):
        return render_menu((rest or '').strip())


    def cmd_status(self, payload, rest):
        lines = ['我在的，一切正常。']
        try:
            uptime = int(time.time() - self.ctx.get('app').started_at)
            lines.append('已经连续运行 %d 天 %d 小时' % (uptime // 86400, uptime % 86400 // 3600))
        except Exception:
            pass
        lines.append('连接：%s' % ('正常' if self.ctx.get('onebot') else '看不到'))
        lines.append('群聊：%s' % self.group_state_text())
        return chr(10).join(lines)

    def group_state_text(self):
        data = self._read_group()
        n = len(data.get('groups') or [])
        return ('开着（%d 个群）' % n) if data.get('enabled') else '关着'

    # ---------- 群聊开关 ----------
    def _read_group(self):
        try:
            with open(self.group_file, encoding='utf-8') as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError('bad')
            return {'enabled': bool(data.get('enabled')), 'groups': data.get('groups') or []}
        except Exception:
            return {'enabled': False, 'groups': []}

    def _write_group(self, data):
        os.makedirs(os.path.dirname(self.group_file) or '.', exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.group_file) or '.',
                                   prefix='.gc', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, self.group_file)

    def cmd_group(self, payload, rest):
        arg = (rest or '').strip()
        data = self._read_group()
        if arg in ('开', 'on', '启用', '打开'):
            data['enabled'] = True
        elif arg in ('关', 'off', '停用', '关闭'):
            data['enabled'] = False
        elif arg:
            return '用法：/群聊 开 或 /群聊 关'
        else:
            return '群聊现在%s，共 %d 个群' % (
                '开着' if data.get('enabled') else '关着', len(data.get('groups') or []))
        self._write_group(data)
        return '群聊已%s（%d 个群）' % ('开启' if data.get('enabled') else '关闭',
                                   len(data.get('groups') or []))

    def cmd_diary(self, payload, rest):
        diary = self.ctx.get('diary')
        if diary is None:
            return '日记插件没启用'
        kind, key, date = 'private', self.owner, ''
        for token in (rest or '').split():
            if len(token) == 10 and token[4] == '-':
                date = token
            elif token.isdigit() and len(token) >= 6:
                kind, key = 'group', int(token)
        body = diary.show(kind, key, date)
        return body[:1200] if body else '那天没写日记'

    def cmd_memory(self, payload, rest):
        memory = self.ctx.get('memory')
        if memory is None:
            return '记忆插件没启用'
        arg = (rest or '').strip()
        if arg.startswith('搜'):
            query = arg[1:].strip()
            if not query:
                return '用法：/记忆 搜 <关键词>'
            return memory.search_text(query, 8)
        if arg.startswith('忘'):
            target = arg[1:].strip()
            if not target.isdigit():
                return '用法：/记忆 忘 <id>（id 从 /记忆 搜 的结果里拿）'
            ok = memory.forget(int(target), reason='主人手动忘掉')
            return '忘掉了 #%s' % target if ok else '没找到 #%s' % target
        if hasattr(memory, 'stats_text'):
            return memory.stats_text()
        data = memory.data
        lines = []
        for bucket in ('private', 'groups'):
            for key, items in (data.get(bucket) or {}).items():
                lines.append('%s %s：窗口 %d 条' % (
                    '私聊' if bucket == 'private' else '群', key, len(items)))
        return '记忆：' + chr(10) + (chr(10).join(lines) if lines else '还空着')

    def cmd_brief(self, payload, rest):
        morning = self.ctx.get('morning')
        if morning is None:
            return '早报插件没启用'
        return morning.build()

    # ---------- 提醒 ----------
    def _load_reminders(self):
        try:
            with open(self.reminder_file, encoding='utf-8') as handle:
                return json.load(handle)
        except Exception:
            return []

    def _save_reminders(self):
        os.makedirs(os.path.dirname(self.reminder_file) or '.', exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.reminder_file) or '.', prefix='.rm', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(self.reminders, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, self.reminder_file)

    def cmd_reminder(self, payload, rest):
        rest = (rest or '').strip()
        if not rest or rest in ('列表', 'list', 'ls'):
            if not self.reminders:
                return '没有待提醒的事'
            lines = []
            for idx, item in enumerate(self.reminders, 1):
                lines.append('%d. %s（%s）' % (idx, item.get('body'),
                                              time.strftime('%m-%d %H:%M', time.localtime(item.get('at', 0)))))
            return '提醒：\n' + '\n'.join(lines)
        if rest.startswith('删') or rest.startswith('del'):
            parts = rest.split()
            if len(parts) < 2 or not parts[1].isdigit():
                return '用法：/提醒 删 1'
            idx = int(parts[1]) - 1
            if 0 <= idx < len(self.reminders):
                item = self.reminders.pop(idx)
                self._save_reminders()
                return '删掉了：%s' % item.get('body')
            return '没有第 %d 条' % (idx + 1)
        parts = rest.split(None, 1)
        when, body = parts[0], (parts[1] if len(parts) > 1 else '')
        seconds = self.parse_when(when)
        if not seconds or not body:
            return '用法：/提醒 30m 喝水｜/提醒 1h30m 开会｜/提醒 每天 9:00 吃药'
        item = {'at': time.time() + seconds, 'body': body, 'created': time.time()}
        self.reminders.append(item)
        self._save_reminders()
        return '好的，%s 后提醒你：%s' % (self.human(seconds), body)

    @staticmethod
    def parse_when(text):
        units = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}
        total, num = 0, ''
        for char in text:
            if char.isdigit():
                num += char
            elif char in units and num:
                total += int(num) * units[char]
                num = ''
            else:
                return 0
        return total if total and not num else 0

    @staticmethod
    def human(seconds):
        if seconds >= 3600:
            return '%d 小时 %d 分' % (seconds // 3600, seconds % 3600 // 60)
        return '%d 分钟' % (seconds // 60 or 1)

    MAX_REMINDER_RETRIES = 5

    def check_reminders(self):
        now = time.time()
        shadow = delivery.is_shadow(self.ctx)
        due = []
        for item in self.reminders:
            if item.get('at', 0) > now:
                continue
            state = item.get('delivery')
            if state in ('unknown', 'queued', 'failed'):
                continue
            if state == 'simulated' and shadow:
                continue
            due.append(item)
        if not due:
            return
        changed = False
        for item in due:
            try:
                payload = {'kind': 'private', 'user_id': self.owner}
                text = '⏰ 提醒：%s' % item.get('body')
                ok, hits = outbound_check(self.ctx, payload, text)
                if not ok:
                    # 命中安全策略：不发送，但保留提醒（不静默丢弃）
                    self.logger.warning('提醒命中安全策略，未发送（保留待重试）: %s', hits)
                    continue
                result = delivery.send(self.ctx, payload, text)
            except Exception as error:
                self.logger.warning('提醒发送失败（保留待重试）: %s', error)
                continue
            state = result.get('delivery')
            if state == 'simulated':
                # 影子模式：保留提醒并标记模拟（不算已送达），避免重复模拟
                item['delivery'] = 'simulated'
                changed = True
                self.logger.info('影子模式：提醒未真实发送（保留）')
                continue
            if state in ('unknown', 'queued'):
                # 结果未知/异步：不自动重发（避免重复消息），但保留提醒不静默丢失
                self.logger.warning('提醒发送结果未确认（%s），保留不自动重发', state)
                item['delivery'] = state
                item['delivery_reason'] = result.get('reason') or ''
                changed = True
                continue
            if state != 'confirmed':
                # 明确拒绝：有限重试，保留提醒不静默丢失
                item['attempts'] = int(item.get('attempts') or 0) + 1
                changed = True
                if item['attempts'] >= self.MAX_REMINDER_RETRIES:
                    item['delivery'] = 'failed'
                    self.logger.warning('提醒多次被拒绝（%s），保留不自动重试: %s',
                                        result.get('reason') or '', hits)
                else:
                    self.logger.warning('提醒发送被拒绝（%s），保留待重试（%d/%d）',
                                        result.get('reason') or '', item['attempts'],
                                        self.MAX_REMINDER_RETRIES)
                continue
            item['delivery'] = 'confirmed'
            self.reminders.remove(item)
            changed = True
        if changed:
            self._save_reminders()


PLUGIN = CommandsPlugin
