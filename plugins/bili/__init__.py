"""已接管群的 B 站视频自动摘要。"""
import os
import re
import time

from core import policy, secure
from core.plugin import Plugin
from .inspector import extract
from .worker import Worker


class BiliPlugin(Plugin):
    name = 'bili'
    version = '0.1'
    description = '按群解析 B 站视频链接，基于公开元信息与字幕生成文本摘要'
    requires = ('onebot', 'groupctl', 'persona')

    def setup(self):
        self.provide('bili', self)
        self.notice_path = os.path.join(self.cfg('app.data_dir') or 'data', 'bili-notices.json')
        self.notices = secure.read_json(self.notice_path, {})
        if not isinstance(self.notices, dict):
            self.notices = {}
        self.worker = Worker(self)
        self.register_cleanup(self.worker.stop)
        self.on('message', self.on_message, priority=55)

    def allowed(self, gid):
        try:
            ctl = self.ctx.get('groupctl')
            return (self.cfg('bili.enabled', True) is True and ctl.bili_enabled(gid) is True
                    and ctl.mode(gid) in ('normal', 'mention')
                    and str(gid) in {str(g) for g in self.ctx.get('persona').active_groups()})
        except Exception:
            return False

    def on_message(self, payload):
        if (not isinstance(payload, dict) or payload.get('kind') != 'group'
                or policy.is_consumed(payload) or policy.is_sensitive(payload)
                or policy.is_injection(payload)):
            return
        gid, uid, mid = (str(payload.get(k)) for k in ('group_id', 'user_id', 'message_id'))
        if (not re.fullmatch('[1-9][0-9]{0,19}', gid) or not re.fullmatch('[1-9][0-9]{0,19}', uid)
                or not re.fullmatch('-?[1-9][0-9]{0,19}', mid)
                or uid == str(payload.get('self_id') or self.cfg('onebot.self_id'))
                or not self.allowed(gid)):
            return
        value = extract(payload)
        if value:
            event = dict(kind='group', group_id=payload['group_id'], user_id=payload['user_id'],
                         message_id=payload['message_id'], _quote_message_id=mid)
            if self.worker.submit(event, value):
                policy.mark_handled(payload)
                return True

    def send_group(self, event, text):
        if not self.worker.closed and self.allowed(event['group_id']):
            self.reply(event, text)  # unknown 也只投递一次

    def notify(self, reason):
        owner = self.cfg('persona.owner')
        if not re.fullmatch('[1-9][0-9]{0,19}', str(owner)) or self.worker.closed:
            return
        day = time.strftime('%Y-%m-%d')
        if self.notices.get(reason) == day:
            return
        self.notices[reason] = day
        try:
            secure.atomic_write_json(self.notice_path, self.notices)
            self.reply({'kind': 'private', 'user_id': int(owner)},
                       'B站解析' + reason + '，部分字幕可能不可用。如需登录，请在服务器运行 '
                       'python3 tools/bili-login.py login 并扫码。')
        except Exception:
            self.logger.warning('B站登录提醒未完成')


PLUGIN = BiliPlugin
