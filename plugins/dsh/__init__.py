# -*- coding: utf-8 -*-
"""DSH 执行体：/dsh 把活交给服务器上的 DSH 跑，支持会话复用与项目检索。

两条路：
  · 作为工具（run_on_server）给模型在对话里自己调用；
  · 作为命令（/dsh <任务>）由主人直接使唤，结果分条发回来。

会话策略：
  · 无关任务默认新开 session；
  · 带「继续/刚才/之前/上次」等续接词时，按项目关键词匹配历史会话；
  · 匹配到唯一一个就续上，匹配到多个就列出来让主人选，匹配不到就新开并说明；
  · /dsh 列表、/dsh 搜 <关键词> 可以查看会话名称和最近进度。
"""
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time

from core.plugin import Plugin
from core.credentials import credential
from core.persona_card.state import state_path
from core.policy import is_trusted_actor, trusted_actor
from core.redact import redact
from core.secure import atomic_write_json, audit_append, file_lock, read_json
from core.tools import Tool
from core import turn
from core import delivery

def task_prefix(user='', workspace=''):
    who = user or '受限用户'
    where = workspace or '当前工作区'
    return (
        '（运行环境规则：\n'
        '1) 你以 %s 身份运行，只可读写工作区 %s；需要保存文件就放在工作区内。\n'
        '2) 动手前先真实运行命令验证，不要凭印象说「我没权限」。\n'
        '3) 只有「删除或修改已存在、你没有权限的文件」「需要 root 的系统操作」才请求提权；'
        '单纯的保存/下载/新建文件不要提权。\n'
        '4) 确实需要提权时不要反复重试，在最终回答最后单独输出一行：ELEVATE: <完整命令>。\n'
        '5) 不需要提权就不要输出这一行。）' % (who, where)
    )

CONTINUE_RE = re.compile(r'(继续|接着|然后|刚才|上次|之前|前面|还没完|接着弄|继续搞|续上)')
INDEX_RE = re.compile(r'^#?(\d+)\s+(.+)$', re.S)
SESSION_RE = re.compile(r'^(session-[A-Za-z0-9-]+)\s+(.+)$', re.S)
STOP_WORDS = (
    '继续', '接着', '然后', '刚才', '上次', '之前', '前面', '那个', '这个',
    '项目', '会话', '任务', '帮我', '麻烦', '一下', '把', '的', '了',
)


class DSHPlugin(Plugin):
    name = 'dsh'
    description = '服务器任务执行（DSH headless）'
    version = '0.3'
    needs = ('sender',)

    def setup(self):
        conf = self.cfg('dsh', {}) or {}
        self.enabled = bool(conf.get('enabled'))
        data_dir = self.cfg('app.data_dir') or 'data'
        self.bin = conf.get('bin') or ''
        self.user = conf.get('user') or ''
        self.workspace = conf.get('workspace') or ''
        self.timeout = int(conf.get('timeout') or 240)
        self.credential_config = conf if any(conf.get(key) for key in ('key_env', 'key_file', 'key')) else {
            'key_file': self.cfg('llm.key_file')}
        self.token_file = conf.get('token_file') or os.path.join(data_dir, 'dsh-elevate.token')
        self.pending_file = conf.get('pending_file') or os.path.join(data_dir, 'dsh-pending.json')
        self.token_ttl = int(conf.get('token_ttl') or 600)
        self.audit_file = os.path.join(self.cfg('app.data_dir') or 'data',
                                       'elevate-history.jsonl')
        self.session_days = int(conf.get('session_days') or 7)
        self.session_limit = int(conf.get('session_limit') or 20)
        self.state_path = state_path(self.ctx, conf.get('session_file'), 'dsh-sessions.json')
        self.state = self._load_sessions()
        self._lock = threading.Lock()
        self._state_lock = threading.RLock()
        if self.enabled:
            self.register_tool(Tool(
                name='run_on_server',
                description='在服务器上执行一个具体任务（查文件、跑命令、看服务状态）。'
                            '只有确实需要动手时才用；闲聊不要用。',
                parameters={'type': 'object', 'properties': {
                    'task': {'type': 'string', 'description': '要完成的任务，写清楚目标'}},
                    'required': ['task']},
                handler=self.tool_run, danger='high'))
            self.command(['/dsh'], self.cmd_dsh, scope='private', sensitive=True,
                         authority=True)
            self.command(['/令牌'], self.cmd_token, scope='private', sensitive=True,
                         authority=True)
            self.logger.info('DSH 已启用（user=%s）', self.user)
        else:
            self.logger.info('DSH 未启用（dsh.enabled=false）')

    # ---------- 会话索引 ----------
    def _load_sessions(self):
        try:
            with open(self.state_path, encoding='utf-8') as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                data.setdefault('sessions', {})
                data.setdefault('recent', [])
                data.setdefault('current', '')
                data.setdefault('last_search', {})
                return self._sanitize_state(data)
        except Exception:
            pass
        return {'version': 1, 'sessions': {}, 'recent': [], 'current': '', 'last_search': {}}

    @staticmethod
    def _sanitize_state(data):
        """旧版本会话状态可能存过明文任务/密钥：读取时统一清洗。"""
        sessions = data.get('sessions') or {}
        for item in sessions.values():
            if not isinstance(item, dict):
                continue
            for field in ('title', 'last_task', 'last_result'):
                if item.get(field):
                    item[field] = redact(str(item.get(field)))
            keywords = item.get('keywords')
            if isinstance(keywords, list):
                item['keywords'] = [redact(str(word)) for word in keywords]
        search = data.get('last_search')
        if isinstance(search, dict) and search.get('query'):
            search['query'] = redact(str(search.get('query')))
        return data

    def _save_sessions(self):
        folder = os.path.dirname(self.state_path) or '.'
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.dsh-sessions', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self.state, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _prune(self):
        cutoff = time.time() - self.session_days * 86400
        sessions = self.state.get('sessions') or {}
        dead = [sid for sid, item in sessions.items()
                if float((item or {}).get('updated') or 0) < cutoff]
        for sid in dead:
            sessions.pop(sid, None)
        self.state['sessions'] = sessions
        self.state['recent'] = [sid for sid in (self.state.get('recent') or []) if sid in sessions]
        if self.state.get('current') not in sessions:
            self.state['current'] = self.state['recent'][0] if self.state.get('recent') else ''

    def _touch(self, sid, task, result, title=''):
        if not sid:
            return
        now = time.time()
        with self._state_lock:
            self._prune()
            sessions = self.state.setdefault('sessions', {})
            item = sessions.get(sid)
            safe_task = redact(str(task or ''))
            safe_title = redact(str(title)) if title else self._title(safe_task)
            if item is None:
                item = {'created': now, 'turns': 0, 'title': safe_title,
                        'keywords': self._keywords(safe_task)}
                sessions[sid] = item
            item['updated'] = now
            item['turns'] = int(item.get('turns') or 0) + 1
            item['last_task'] = safe_task[:160]
            item['last_result'] = redact(self._clean(str(result or '')))[:160]
            if title:
                item['title'] = safe_title
            recent = self.state.setdefault('recent', [])
            if sid in recent:
                recent.remove(sid)
            recent.insert(0, sid)
            del recent[self.session_limit:]
            self.state['current'] = sid
            self._save_sessions()

    def _title(self, task):
        text = self._clean(redact(task))
        for _ in range(4):
            newer = re.sub(r'^(请帮我|请|帮我|麻烦|帮忙|看一下|看下)\s*', '', text)
            if newer == text:
                break
            text = newer
        return text[:26] + ('…' if len(text) > 26 else '') or '未命名任务'

    def _keywords(self, task):
        text = redact(str(task or ''))
        found = list(re.findall(r'[A-Za-z0-9_./-]{2,}', text))
        for run in re.findall(r'[\u4e00-\u9fa5]{2,}', text):
            for size in (2, 3, 4):
                for index in range(max(0, len(run) - size + 1)):
                    found.append(run[index:index + size])
        out = []
        for word in found:
            if word not in out and word not in STOP_WORDS:
                out.append(word)
            if len(out) >= 12:
                break
        return out[:12]

    @staticmethod
    def _clean(text):
        return re.sub(r'\s+', ' ', str(text or '')).strip()

    def _entry_text(self, item):
        parts = [str((item or {}).get(k) or '') for k in ('title', 'last_task', 'last_result')]
        parts.extend((item or {}).get('keywords') or [])
        return redact(' '.join(parts))

    def _score(self, item, query):
        q = self._clean(query)
        if not q:
            return 0
        text = self._entry_text(item)
        if q in text:
            return 100 + len(q)
        grams = [q[i:i + 2] for i in range(max(0, len(q) - 1))]
        hits = sum(1 for gram in grams if gram in text)
        return hits

    def _search(self, query, limit=6):
        with self._state_lock:
            self._prune()
            sessions = dict(self.state.get('sessions') or {})
        rows = []
        for sid, item in sessions.items():
            score = self._score(item, query)
            if score > 0:
                rows.append((score, float(item.get('updated') or 0), sid, item))
        rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [(sid, item) for _score, _updated, sid, item in rows[:limit]]

    def _recent(self, limit=10):
        with self._state_lock:
            self._prune()
            sessions = dict(self.state.get('sessions') or {})
        rows = [(float(item.get('updated') or 0), sid, item)
                for sid, item in sessions.items()]
        rows.sort(key=lambda x: x[0], reverse=True)
        return [(sid, item) for _updated, sid, item in rows[:limit]]

    @staticmethod
    def _ago(ts):
        try:
            delta = max(0, time.time() - float(ts or 0))
        except (TypeError, ValueError):
            return '时间未知'
        if delta < 60:
            return '刚刚'
        if delta < 3600:
            return '%d 分钟前' % (delta // 60)
        if delta < 86400:
            return '%d 小时前' % (delta // 3600)
        return '%d 天前' % (delta // 86400)

    def _progress(self, item):
        last = self._clean(redact(item.get('last_task') or ''))
        result = self._clean(redact(item.get('last_result') or ''))
        if not last:
            return '暂无进度记录'
        text = '最近任务：%s' % last[:50]
        if result:
            text += ' → %s' % result[:70]
        return text

    def _format_rows(self, rows, title='最近会话'):
        if not rows:
            return '还没有会话记录。新任务跑完会自动登记。'
        lines = ['%s（%d）：' % (title, len(rows))]
        for index, row in enumerate(rows, 1):
            item = row[1] if len(row) > 1 else {}
            lines.append('%d. %s' % (index, redact(item.get('title') or '未命名任务')))
            lines.append('   进度：%s' % self._progress(item))
            lines.append('   %s · %d 轮' % (self._ago(item.get('updated')),
                                           int(item.get('turns') or 0)))
        return chr(10).join(lines)

    def _remember_search(self, query, rows):
        with self._state_lock:
            self.state['last_search'] = {
                'query': redact(str(query or '')),
                'ids': [row[0] for row in rows],
                'ts': time.time(),
            }
            self._save_sessions()

    # ---------- 跑 ----------
    def _run_task(self, task, session_id=None):
        key = credential(getattr(self, 'credential_config', {}), 'key')
        env = {'PATH': os.environ.get('PATH') or '/usr/local/bin:/usr/bin:/bin',
               'DSH_PERMISSION_MODE': 'danger-full-access', 'LANG': 'C.UTF-8'}
        if self.workspace:
            env['HOME'] = self.workspace
        if key:
            env['DEEPSEEK_API_KEY'] = key
        if self.user:
            cmd = (['sudo', '-u', self.user, 'env'] + ['%s=%s' % (k, v) for k, v in env.items()] +
                   [self.bin, '--profile', 'headless', '--json'])
        else:
            cmd = [self.bin, '--profile', 'headless', '--json']
        if session_id:
            cmd += ['--session-id', session_id]
        cmd += [task + chr(10) + chr(10) + task_prefix(self.user, self.workspace)]
        if delivery.is_shadow(getattr(self, 'ctx', None)):
            # 影子模式：不执行任何服务器命令，只记录模拟操作
            delivery.record_simulated(self.ctx, kind='server', action='dsh_run_task',
                                      payload={}, text='')
            return {'text': '（影子模式：未在服务器上执行）', 'elevate': '',
                    'session_id': session_id, 'error': '', 'invalid': False,
                    'simulated': True}
        if not os.path.exists(self.bin):
            return {'text': '（这台服务器还没装 DSH）', 'elevate': '', 'session_id': session_id,
                    'error': 'no dsh', 'invalid': False}
        if not self._lock.acquire(blocking=False):
            return {'text': '上一个任务还在跑，等它完了再叫我。', 'elevate': '',
                    'session_id': session_id, 'error': 'busy', 'invalid': False}
        try:
            proc = subprocess.run(cmd, cwd=self.workspace or None, capture_output=True, text=True,
                                  timeout=self.timeout)
        except subprocess.TimeoutExpired:
            return {'text': '任务超时了（%d 秒）' % self.timeout, 'elevate': '',
                    'session_id': session_id, 'error': 'timeout', 'invalid': False}
        except Exception as error:
            self.logger.warning('DSH 执行异常（%s）', type(error).__name__)
            return {'text': '执行出错了', 'elevate': '', 'session_id': session_id,
                    'error': type(error).__name__, 'invalid': False}
        finally:
            self._lock.release()
        final, sid, err = self._parse_json(proc.stdout or '')
        raw = ((proc.stdout or '') + (proc.stderr or '')).strip()
        note = (proc.stderr or '').strip()
        if proc.returncode != 0:
            message = err or note or final or ('DSH 退出码 %s' % proc.returncode)
            invalid = bool(re.search(r'(does not exist|not exist|cannot be adopted|was recorded in|'
                                     r'not compose|unknown session)', message, re.I))
            self.logger.warning('DSH 退出码 %s，错误长度 %d', proc.returncode, len(message))
            # 任务执行失败不把内部异常/错误正文回给用户或模型。
            return {'text': '任务执行失败（退出码 %s）' % proc.returncode, 'elevate': '',
                    'session_id': session_id,
                    'error': 'exit %s' % proc.returncode, 'invalid': invalid}
        # 只信任解析成功的 final；没有就返回固定提示，不回显原始事件流/标准错误。
        text = final.strip() or '（没有输出）'
        elevate = ''
        keep = []
        for line in text.splitlines():
            if line.strip().upper().startswith('ELEVATE:'):
                elevate = line.split(':', 1)[1].strip()
            else:
                keep.append(line)
        return {'text': chr(10).join(keep).strip() or '（没有输出）', 'elevate': elevate,
                'session_id': sid or session_id, 'error': '', 'invalid': False}

    @staticmethod
    def _parse_json(stdout):
        final = ''
        sid = ''
        err = ''
        for line in str(stdout or '').splitlines():
            line = line.strip()
            if not line.startswith('{'):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            kind = obj.get('type')
            if kind == 'session':
                sid = str(obj.get('sessionId') or '')
            elif kind == 'final':
                final = str(obj.get('text') or '')
            elif kind == 'error':
                err = str(obj.get('message') or '')
        return final, sid, err

    def tool_run(self, task):
        # 高权限工具：显式检查启用状态、上下文和可信主体，任何一项缺失都不执行。
        if not getattr(self, 'enabled', False):
            return {'ok': False, 'error': 'DSH 未启用'}
        ctx = getattr(self, 'ctx', None)
        if ctx is None or not is_trusted_actor(ctx, turn.actor.get()):
            self.logger.warning('拒绝未授权 run_on_server 调用')
            return {'ok': False, 'error': '没有权限调用这个工具'}
        task = (task or '').strip()
        if not task:
            return {'ok': False, 'error': '任务为空'}
        result = self._run_task(task)
        if result.get('simulated'):
            return {'ok': False, 'error': '影子模式：未在服务器上执行'}
        if result.get('elevate'):
            self.elevate_request(result['elevate'])
            return {'ok': False, 'needs_elevation': True,
                    'error': '权限不够，需要主人给令牌'}
        if result.get('error'):
            return {'ok': False, 'error': result.get('text') or '任务执行失败'}
        return {'ok': True, 'result': redact(str(result.get('text') or ''))[:3000]}

    # ---------- 命令 ----------
    def _trusted(self, payload):
        ctx = getattr(self, 'ctx', None)
        return ctx is not None and trusted_actor(ctx, payload) is not None

    def cmd_dsh(self, payload, rest):
        if not getattr(self, 'enabled', False):
            return 'DSH 未启用'
        ctx = getattr(self, 'ctx', None)
        text = (rest or '').strip()
        read_only = (not text or text in ('列表', '会话', '会话列表', '状态', '继续')
                     or text.startswith('列表 ') or text.startswith('搜 ')
                     or text.startswith('搜索 '))
        # 只读会话查询不要求完整上下文（兼容旧会话索引测试）；产生副作用的
        # 启动/继续/执行任务必须来自可信主人私聊，缺失上下文直接拒绝。
        if ctx is not None and not self._trusted(payload):
            return '这条命令只能在主人私聊里用'
        if not read_only and ctx is None:
            return '这条命令只能在主人私聊里用'
        if not text:
            return ('用法：/dsh <任务>；/dsh 列表；/dsh 搜 <关键词>；'
                    '/dsh 继续 <任务>；/dsh 新 <任务>')
        if text in ('列表', '会话', '会话列表'):
            return self._format_rows(self._recent(), '最近会话')
        if text.startswith('列表 '):
            return self._format_rows(self._recent(), '最近会话')
        if text.startswith('搜 ') or text.startswith('搜索 '):
            query = text.split(' ', 1)[1].strip()
            return self._search_reply(query)
        if text == '状态':
            return self._status_reply()
        if text.startswith('新 '):
            task = text[2:].strip()
            return self._start_task(payload, task, None, 'new')
        if text == '继续':
            return self._status_reply()
        if text.startswith('继续 '):
            return self._resume_command(payload, text[3:].strip())
        return self._auto_command(payload, text)

    def _status_reply(self):
        with self._state_lock:
            self._prune()
            sid = self.state.get('current') or ''
            item = (self.state.get('sessions') or {}).get(sid) or {}
        if not sid:
            return '当前还没有默认会话。发 /dsh <任务> 新开一个。'
        return ('当前默认会话：%s\n标题：%s\n进度：%s\n最后使用：%s'
                % (sid, redact(item.get('title') or '未命名'), self._progress(item),
                   self._ago(item.get('updated'))))

    def _search_reply(self, query):
        rows = self._search(query)
        safe_query = redact(query)
        if not rows:
            return '没搜到「%s」相关的会话。直接发新任务也可以。' % safe_query
        self._remember_search(query, rows)
        body = self._format_rows(rows, '和「%s」相关的会话' % safe_query)
        if len(rows) == 1:
            body += chr(10) + '要继续这个会话吗？回 /dsh 继续 1 <任务>'
        else:
            body += chr(10) + '要继续哪个？回 /dsh 继续 <编号> <任务>'
        return body

    def _resume_command(self, payload, rest):
        rest = rest.strip()
        if not rest:
            return self._status_reply()
        match = INDEX_RE.match(rest)
        if match:
            index = int(match.group(1))
            task = match.group(2).strip()
            with self._state_lock:
                ids = (self.state.get('last_search') or {}).get('ids') or []
            if index < 1 or index > len(ids):
                return '编号超出范围，先 /dsh 搜 <关键词> 看看列表。'
            return self._start_task(payload, task, ids[index - 1], 'resume')
        match = SESSION_RE.match(rest)
        if match:
            return self._start_task(payload, match.group(2).strip(), match.group(1), 'resume')
        rows = self._search(rest) if len(rest) >= 2 else []
        if len(rows) == 1:
            return self._start_task(payload, rest, rows[0][0], 'resume')
        if len(rows) > 1:
            self._remember_search(rest, rows)
            body = self._format_rows(rows, '找到多个可能的会话')
            body += chr(10) + '要继续哪个？回 /dsh 继续 <编号> <任务>'
            return body
        with self._state_lock:
            self._prune()
            sid = self.state.get('current') or ''
        if not sid:
            return '还没有会话可续。直接发 /dsh <任务> 新开一个。'
        return self._start_task(payload, rest, sid, 'resume')

    def _auto_command(self, payload, text):
        if not CONTINUE_RE.search(text):
            return self._start_task(payload, text, None, 'new')
        cleaned = text
        for word in STOP_WORDS:
            cleaned = cleaned.replace(word, ' ')
        cleaned = self._clean(cleaned)
        rows = self._search(cleaned) if len(cleaned) >= 2 else []
        if len(rows) == 1:
            return self._start_task(payload, text, rows[0][0], 'resume')
        if len(rows) > 1:
            self._remember_search(cleaned, rows)
            body = self._format_rows(rows, '找到多个可能的会话')
            body += chr(10) + '要继续哪个？回 /dsh 继续 <编号> <任务>；直接发新任务也可以。'
            return body
        with self._state_lock:
            sid = self.state.get('current') or ''
        if sid:
            return self._start_task(payload, text, sid, 'resume')
        return self._start_task(payload, text, None, 'new')

    def _start_task(self, payload, task, session_id, mode):
        ctx = getattr(self, 'ctx', None)
        if ctx is not None and not self._trusted(payload):
            return '这条命令只能在主人私聊里用'
        if ctx is None:
            return '这条命令只能在主人私聊里用'
        if not task:
            return '任务为空。'
        # DSH 执行属于外部 I/O 后台任务：进入有界 io 队列，显式携带可信上下文，
        # 队列满/繁忙时明确拒绝并降级，避免高峰积累进程。
        context = self.tasks_manager().capture() if self.tasks_manager() else None
        if context is not None:
            context['background'] = True
        submitted = self.submit_task('io', self._reply_later,
                                     payload, task, session_id, mode, context=context)
        if not submitted:
            self.logger.warning('DSH 队列已满或不可用（%s），任务未启动', submitted.reason)
            return '后台任务太多了，等会儿再试。'
        if mode == 'resume' and session_id:
            return '收到，接着当前会话处理中…'
        return '收到，处理中…'

    def _reply_later(self, payload, task, session_id, mode):
        started = time.time()
        result = self._run_task(task, session_id)
        prefix = ''
        if result.get('invalid') and session_id:
            result = self._run_task(task, None)
            prefix = '（原来的会话找不到了，已新开一个）' + chr(10)
        out = redact(str(result.get('text') or ''))
        self.logger.info('DSH 完成 %.1fs，输出 %d 字%s', time.time() - started, len(out),
                         ('，要提权' if result.get('elevate') else ''))
        if result.get('session_id') and not result.get('error') and not result.get('simulated'):
            self._touch(result['session_id'], task, out)
        for chunk in [out[i:i + 1200] for i in range(0, len(out), 1200)] or ['（空）']:
            self.reply(payload, prefix + chunk if prefix else chunk)
            prefix = ''
        if result.get('elevate'):
            self.elevate_request(result['elevate'])
            self.reply(payload, '这一步我动不了，要主人点头：去控制台点「生成令牌」，'
                                '再把 /令牌 后面的口令发我。')

    # ---------- 令牌 ----------
    def elevate_request(self, cmd):
        rid = os.urandom(4).hex()
        code = ''.join(random.choice('0123456789') for _ in range(6))
        if delivery.is_shadow(getattr(self, 'ctx', None)):
            # 影子模式：不写待授权记录，只记录模拟操作
            delivery.record_simulated(self.ctx, kind='server', action='elevate_request',
                                      payload={}, text='')
            self.logger.info('影子模式：提权请求未登记')
            return rid, code
        try:
            with file_lock(self.pending_file):
                data = read_json(self.pending_file, {}) or {}
                if not isinstance(data, dict):
                    data = {}
                data[rid] = {'cmd': cmd, 'code': code,
                             'exp': time.time() + self.token_ttl, 'used': False}
                atomic_write_json(self.pending_file, data, 0o600)
        except OSError as error:
            self.logger.warning('登记提权失败（%s）', type(error).__name__)
        self.logger.info('请求提权: rid=%s 命令 %d 字', rid, len(str(cmd or '')))
        return rid, code

    def _audit(self, event, **fields):
        path = getattr(self, 'audit_file', None)
        if path:
            audit_append(path, event, **fields)

    def cmd_token(self, payload, rest):
        if not getattr(self, 'enabled', False):
            self._audit('token-denied', result='rejected', reason='disabled')
            return 'DSH 未启用'
        ctx = getattr(self, 'ctx', None)
        if ctx is None or trusted_actor(ctx, payload) is None:
            self._audit('token-denied', result='rejected', reason='untrusted')
            return '这条命令只能在主人私聊里用'
        token = (rest or '').strip()
        if not token:
            return '用法：/令牌 <口令>'
        if delivery.is_shadow(ctx):
            # 影子模式：不消费令牌、不执行提权命令
            delivery.record_simulated(ctx, kind='server', action='elevate_consume',
                                      payload={}, text='')
            self._audit('token-denied', result='rejected', reason='shadow')
            return '影子模式：未真实执行提权命令'
        # 原子消费：加文件锁后验签/验过期并立即删除，重复提交只会有一次生效。
        cmd = ''
        try:
            with file_lock(self.token_file):
                item = read_json(self.token_file, None)
                if item is None:
                    if os.path.exists(self.token_file):
                        self._audit('token-denied', result='rejected', reason='badfile')
                        return '令牌文件读不出来，去控制台重新生成一次'
                    self._audit('token-denied', result='rejected', reason='missing')
                    return '现在没有可用的令牌'
                if not isinstance(item, dict):
                    self._audit('token-denied', result='rejected', reason='badfile')
                    return '令牌文件读不出来，去控制台重新生成一次'
                if not isinstance(item.get('cmd'), str) or not item.get('cmd').strip() \
                        or not isinstance(item.get('nonce'), str):
                    self._audit('token-denied', result='rejected', reason='invalid')
                    return '令牌格式不合法，去控制台重新生成一次'
                try:
                    expires = float(item.get('expires') or 0)
                except (TypeError, ValueError):
                    expires = 0
                if expires <= time.time():
                    try:
                        os.remove(self.token_file)
                    except OSError:
                        pass
                    self._audit('token-denied', result='rejected', reason='expired')
                    return '令牌过期了，去控制台重新生成'
                if str(item.get('nonce') or '') != token:
                    self._audit('token-denied', result='rejected', reason='mismatch')
                    return '令牌不对'
                cmd = str(item.get('cmd') or '')
                try:
                    # 必须先完成消费（删除令牌文件），失败则不得执行命令。
                    os.remove(self.token_file)
                except OSError as error:
                    self.logger.warning('令牌消费失败（%s）', type(error).__name__)
                    self._audit('token-denied', result='rejected', reason='consume-failed')
                    return '令牌消费失败，请去控制台重新生成'
                self._audit('token-accepted', result='accepted')
        except OSError as error:
            self.logger.warning('令牌读取失败（%s）', type(error).__name__)
            self._audit('token-denied', result='rejected', reason='io')
            return '令牌文件读不出来，去控制台重新生成一次'
        if not cmd:
            self._audit('token-executed', result='skipped', reason='empty')
            return '令牌里没有命令'
        try:
            proc = subprocess.run(['bash', '-lc', cmd], capture_output=True, text=True, timeout=60)
            stdout = (proc.stdout or '').strip()
            stderr_len = len(proc.stderr or '')
            self.logger.info('提权执行 rc=%s，命令 %d 字，输出 %d 字', proc.returncode,
                             len(cmd), len(stdout))
            self._audit('token-executed', result='ok' if proc.returncode == 0 else 'failed',
                        reason='rc=%s' % proc.returncode)
            if proc.returncode != 0:
                # 非零退出不返回任何子进程正文（标准输出/标准错误都不回显）。
                return '执行失败（退出码 %d）' % proc.returncode
            if not stdout:
                return '执行成功了（这条命令本身没有输出）'
            return redact(stdout)[:1500]
        except subprocess.TimeoutExpired:
            self._audit('token-executed', result='failed', reason='timeout')
            return '执行超时（60 秒）'
        except Exception as error:
            self.logger.warning('提权执行异常（%s）', type(error).__name__)
            self._audit('token-executed', result='failed', reason='exception')
            return '执行失败'


PLUGIN = DSHPlugin
