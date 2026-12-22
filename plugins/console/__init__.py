# -*- coding: utf-8 -*-
"""控制台（V10 F2-02 拆分后入口）。

按职责拆分为同包模块，保持原有 API、页面功能与鉴权行为兼容：
- pages.py：登录/密钥/动态码/链接失效页面模板；
- resources.py：静态资源、PWA otp 资源与插件面板资源读取；
- auth.py：凭据加载、TOTP、签名令牌、一次性链接、会话与会话审计；
- settings.py：插件配置读取（脱敏）/保存（版本冲突保护、校验、生效状态）；
- ops.py：健康/诊断/总览、记忆、日志、敏感词、提权、词库、群聊、称呼、回复记录、表情、日记；
- server.py：HTTP 服务、请求处理与路由分发。

和旧 webui 的关系：
- 两个插件互不依赖，端口不同（默认 5711 / 旧 8743），可以同时开、对着看；
- 旧的 PAGE 字符串原样保留，出问题切回旧控制台即可；
- 数据来源仍然是内存里的 ctx.services，不新增业务逻辑，只把「能用的接口」
  整理成前端好消费的形状（结构化记忆统计、日志分级、插件任务数）。

安全约定沿用旧控制台：口令 + HMAC cookie + 失败锁定 + 审计日志；
额外补了 CSP / X-Frame-Options / nosniff 三个响应头。
"""
import os
import threading
import time

from core import secure  # noqa: F401  兼容 patch('plugins.console.secure.*')
from core.plugin import Plugin
from core.credentials import credential
from core.redact import AUTH_MODES, redact

from .auth import AuthMixin
from .ops import OperationsMixin
from .pages import AUTH_FAIL, KEY_LOGIN, LOGIN, TOTP_LOGIN, TOTP_PASSWORD_LOGIN  # noqa: F401
from .resources import ASSETS, BASE, MIME, ResourceMixin  # noqa: F401
from .server import ServerMixin
from .settings import ConfigMixin


class ConsolePlugin(ConfigMixin, ResourceMixin, AuthMixin, OperationsMixin, ServerMixin, Plugin):
    name = 'console'
    description = '控制台 v2：工作台布局 + JSON API'
    version = '0.4'

    def setup(self):
        conf = self.cfg('console', {}) or {}
        legacy = self.cfg('webui', {}) or {}
        self.host = conf.get('host') or legacy.get('host') or '127.0.0.1'
        self.port = int(conf.get('port') or 5711)
        self.password = credential({**legacy, **conf}, 'password')
        self.tls_cert = conf.get('tls_cert') or legacy.get('tls_cert') or ''
        self.tls_key = conf.get('tls_key') or legacy.get('tls_key') or ''
        data_dir = self.cfg('app.data_dir') or 'data'
        self.pending_file = conf.get('pending_file') or os.path.join(data_dir, 'dsh-pending.json')
        self.token_file = conf.get('token_file') or os.path.join(data_dir, 'dsh-elevate.token')
        self.token_ttl = int(conf.get('token_ttl') or 600)
        self.keep_alive = bool(conf.get('keep_alive', True))
        self.max_body = max(1024, int(conf.get('max_body_bytes') or 12 * 1024 * 1024))
        self.auth = str(conf.get('auth') or legacy.get('auth') or 'password').lower()
        self.session_days = int(conf.get('session_days') or 30)
        self.link_ttl = int(conf.get('link_ttl') or 600)
        self.used_links = {}
        self.key = ''
        self.audit_file = os.path.join(data_dir, 'console-v2-access.log')
        self.elevate_history = os.path.join(data_dir, 'elevate-history.jsonl')
        self.sensitive_file = os.path.join(data_dir, self.cfg('safety.file') or 'sensitive.json')
        self.log_file = os.path.join(data_dir, self.cfg('app.log_file') or 'app.log')
        key_file = conf.get('key_file') or 'console.key'
        self.key_path = key_file if os.path.isabs(key_file) else os.path.join(data_dir, key_file)
        totp_file = conf.get('totp_file') or 'console.totp'
        self.totp_path = totp_file if os.path.isabs(totp_file) else os.path.join(data_dir, totp_file)
        self.totp_secret = ''
        self.totp_last_step = 0
        if self.auth == 'key':
            self.key = self._load_key()
        elif self.auth in ('totp', 'password+totp'):
            self.totp_secret = self._load_totp()
            self.key = self.totp_secret
        self.sessions = set()
        self._link_lock = threading.Lock()
        self._totp_lock = threading.Lock()
        self._elevate_lock = threading.Lock()
        self.fails = {}
        # 身份/凭据配置缺失或认证模式未知时控制台保持关闭（fail closed）。
        if self.auth not in AUTH_MODES:
            self.auth = 'password'
            self.closed = True
        else:
            self.closed = self.auth in ('password', 'password+totp') and not self.password
        if self.closed:
            self.logger.warning('控制台未配置口令，已关闭访问')
        self.server = None
        self._server_thread = None
        self.enabled = bool(conf.get('enabled', True))
        self.listen_error = ''
        self.closed = bool(getattr(self, 'closed', False))
        # 管理诊断：只记录字段名/插件名/生效状态/失败类别，不含任何配置值（V10 F1-06）。
        self._diag_lock = threading.Lock()
        self.recent_config_changes = []
        self.recent_denials = []
        if self.enabled:
            self.start()

    def _diag_note_config(self, key, apply_status, mode):
        entry = {'plugin': str(key), 'fields': [], 'apply_status': str(apply_status),
                 'needs_restart': apply_status == 'restart_required',
                 'at': int(time.time())}
        with self._diag_lock:
            self.recent_config_changes.append(entry)
            del self.recent_config_changes[:-20]
        return entry

    def _diag_note_denial(self, category, detail=''):
        entry = {'category': redact(str(category))[:60],
                 'detail': redact(str(detail))[:80], 'at': int(time.time())}
        with self._diag_lock:
            self.recent_denials.append(entry)
            del self.recent_denials[:-20]
        return entry


PLUGIN = ConsolePlugin
