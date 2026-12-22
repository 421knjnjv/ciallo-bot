# -*- coding: utf-8 -*-
"""联网搜索：工具常驻，模型自己决定要不要查。

手上一直挂着搜索工具，真需要核实的时候才去翻；
开着是一回事、真去查是另一回事，别一上来就把整个网页塞进上下文。

两种用法：
  · 工具：persona 的聊天循环里挂着 web_search，模型觉得拿不准就自己调；
  · 显式：有人直接说「搜一下 / 查一下」，立刻搜一次，不占额度。

注入预算（按人说的口径）：
  · 日常闲聊：整块不超过 60 字；
  · 别人在问问题：放宽到 180 字。
只给标题 + 摘要，不给整页、不给长 URL。
"""
import json
import os
import re
import threading
import time
import urllib.request

from core.plugin import Plugin
from core.credentials import CredentialError, credential
from core.tasks import TaskBusy
from core.tools import Tool
from core import delivery
from core import turn

SEARCH_URL = 'https://api.deepseek.com/v1/tools/search'

# 只有这几个词算「人明确让我搜」，才走预搜；闲聊一律不预搜。
EXPLICIT_KEYS = ('搜一下', '搜下', '搜搜', '查一下', '查下', '帮我查', '帮我搜', '联网查', '搜一搜')

# 只用于判断「这句话是不是在问问题」，决定注入预算大小，不用来判断搜不搜。
QUESTION_RE = re.compile(r'[?？]|吗|什么|怎么|为什么|为啥|哪|多少|多久|是不是|能不能|有没有|如何')

TIME_ONLY = re.compile(r'几点|什么时间|现在时间|时间是多少|今天几号|星期几|周几')
TIME_WITH_FACT = re.compile(r'比赛|比分|金价|票价|开盘|汇率|股价')

HEAD_BRIEF = '【搜到】'
HEAD_WIDE = '【搜到，供参考】'


def is_question(text):
    return bool(QUESTION_RE.search(str(text or '')))


class WebSearchPlugin(Plugin):
    name = 'websearch'
    description = '联网搜索'
    version = '0.2'

    def setup(self):
        conf = self.cfg('websearch', {}) or {}
        self.enabled = bool(conf.get('enabled', True))
        self.url = conf.get('url') or SEARCH_URL
        self.key_file = conf.get('key_file') or (
            self.cfg('llm.key_file') if self.url == SEARCH_URL else '')
        self.count = int(conf.get('count') or 5)
        self.timeout = int(conf.get('timeout') or 25)
        self.brief_chars = int(conf.get('brief_chars') or 60)
        self.wide_chars = int(conf.get('wide_chars') or 180)
        self.hourly_cap = int(conf.get('hourly_cap') or 12)
        self.daily_cap = int(conf.get('daily_cap') or 60)
        self.groups = set(int(g) for g in (conf.get('groups') or []))
        self.cache = {}
        self.hits = {}
        self._active = threading.local()
        self.provide('websearch', self)
        self.register_tool(Tool(
            name='web_search',
            description=('联网搜一下再回答。拿不准的事实、时效信息（新闻、价格、比分、'
                         '版本号、梗或事件出处）先搜；闲聊不用搜。'),
            parameters={'type': 'object', 'properties': {
                'query': {'type': 'string', 'description': '搜索词'}},
                'required': ['query']},
            handler=self.tool_search, danger='medium'))
        self.logger.info('搜索常驻（%s，日常 %d 字 / 提问 %d 字，%d 次/时 %d 次/天）',
                         self.url, self.brief_chars, self.wide_chars,
                         self.hourly_cap, self.daily_cap)

    # ---------- 额度 ----------
    def _bucket(self, payload):
        kind = payload.get('kind')
        if kind == 'group':
            return 'g:%s' % payload.get('group_id')
        return 'p:%s' % payload.get('user_id')

    def _allow(self, payload):
        """非显式搜索的额度检查：每小时、每天各一个上限，超了就不搜。"""
        key = self._bucket(payload)
        now = time.time()
        marks = [t for t in self.hits.get(key, []) if now - t < 86400]
        self.hits[key] = marks
        hour = sum(1 for t in marks if now - t < 3600)
        if hour >= self.hourly_cap:
            self.logger.info('搜索额度用完（%s 本小时 %d 次），这次不搜', key, hour)
            return False
        if len(marks) >= self.daily_cap:
            self.logger.info('搜索额度用完（%s 今天 %d 次），这次不搜', key, len(marks))
            return False
        marks.append(now)
        return True

    # ---------- 检索 ----------
    def _key(self):
        conf = self.cfg('websearch', {}) or {}
        try:
            if not any(conf.get(key) for key in ('key_env', 'key_file', 'key')):
                return credential({'key_file': self.key_file}, 'key')
            return credential(conf, 'key')
        except CredentialError as error:
            self.logger.warning('搜索凭据不可用（%s）', error)
            return ''

    def search_items(self, query, limit=None):
        """返回 [{title, url, snippet}]；失败或没结果给空列表，绝不抛。"""
        query = str(query or '').strip()
        if not query or not self.enabled:
            return []
        meter = getattr(getattr(self, 'ctx', None), 'meter', None)
        if meter is not None and not meter.search_allowed():
            self.logger.info('搜索共享日上限已到，跳过本次搜索')
            try:
                meter.record_search_limited()
            except Exception:
                pass
            return []
        mode = getattr(getattr(self, '_active', None), 'search_mode', 'auto') or 'auto'
        if delivery.is_shadow(getattr(self, 'ctx', None)):
            delivery.record_simulated(self.ctx, kind='external', action='web_search',
                                      payload={}, text='')
            return []
        limit = limit or min(self.count, 3)
        now = time.time()
        hit = self.cache.get((query, limit))
        if hit and now - hit[0] < 300:
            return hit[1]
        key = self._key()
        if not key:
            return []
        body = json.dumps({'query': '%s（%s 北京时间）' % (
            query, time.strftime('%Y年%m月%d日 %H:%M')), 'count': limit,
            'need_content': False}).encode()
        request = urllib.request.Request(self.url, data=body, headers={
            'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        def fetch():
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode('utf-8', 'replace'))

        # 外部搜索属于 io 后台配额：繁忙时直接降级为无结果，不让消息链无限等待。
        started = time.monotonic()
        try:
            data = self.run_task('io', fetch)
        except TaskBusy as error:
            self.logger.info('搜索排队繁忙，跳过（%s）', error.reason)
            if meter is not None:
                try:
                    # 排队繁忙未真正发出请求，不计入共享日额度。
                    meter.record_search(mode, ok=False,
                                        elapsed_ms=(time.monotonic() - started) * 1000.0,
                                        consumed=False)
                except Exception:
                    pass
            return []
        except Exception as error:
            self.logger.warning('搜索失败: %s', error)
            if meter is not None:
                try:
                    meter.record_search(mode, ok=False,
                                        elapsed_ms=(time.monotonic() - started) * 1000.0)
                except Exception:
                    pass
            return []
        if meter is not None:
            try:
                meter.record_search(mode, ok=True,
                                    elapsed_ms=(time.monotonic() - started) * 1000.0)
            except Exception:
                pass
        items = []
        for item in (data.get('results') or [])[:limit]:
            items.append({
                'title': str(item.get('title') or '').strip(),
                'url': str(item.get('url') or '').strip(),
                'snippet': str(item.get('snippet') or '').replace(chr(10), ' ').strip(),
            })
        self.cache[(query, limit)] = (now, items)
        usage = self.ctx.get('usage')
        if usage is not None:
            try:
                usage.record_search('search_' + mode if mode in ('explicit', 'auto') else 'search')
            except Exception:
                pass
        if items:
            self.logger.info('搜索「%s」→ %d 条', query[:20], len(items))
            turn.external.set(True)
        else:
            self.logger.info('搜索「%s」→ 没有结果', query[:20])
        return items

    def search(self, query, limit=None):
        """拼成纯文本，给 /agent 那类显式工具用。"""
        lines = []
        for item in self.search_items(query, limit):
            title = item.get('title') or item.get('url')
            snippet = (item.get('snippet') or '')[:80]
            lines.append('- %s  %s' % (title, snippet) if snippet else '- %s' % title)
        if lines:
            # 直接调用（不经过工具注册表）也视为引入了外部资料，降权本轮高权限动作。
            turn.external.set(True)
        return chr(10).join(lines).strip()

    def compact(self, items, budget):
        """压成一块：标题 + 摘要，总长不超过 budget（含开头标记）。"""
        if not items:
            return ''
        head = HEAD_WIDE if budget >= self.wide_chars else HEAD_BRIEF
        room = max(20, budget - len(head))
        parts = []
        for item in items:
            title = (item.get('title') or '').strip()
            snippet = (item.get('snippet') or '').strip()
            piece = ('%s：%s' % (title, snippet)) if snippet else title
            if not piece:
                continue
            left = room - sum(len(p) + 1 for p in parts)
            if left <= 8:
                break
            parts.append(piece[:left])
            if len(parts) >= (2 if budget < self.wide_chars else 3):
                break
        if not parts:
            return ''
        return head + '；'.join(parts)

    def block_for(self, text, payload, wide=False):
        items = self.search_items(text, 3 if wide else 2)
        return self.compact(items, self.wide_chars if wide else self.brief_chars)

    # ---------- 两个入口 ----------
    def note_block(self, payload):
        """persona 每轮问一次：要不要预搜。

        只认人明确说的「搜一下 / 查一下」，而且不占额度；
        其余一律返回空，把决定权交给模型自己调工具。
        """
        self._active.payload = payload
        text = str(payload.get('text') or '').strip()
        if not text or not self.enabled:
            return ''
        if text.startswith('/'):
            return ''
        if self.groups and payload.get('kind') == 'group' \
                and int(payload.get('group_id') or 0) not in self.groups:
            return ''
        if not any(k in text for k in EXPLICIT_KEYS):
            return ''
        if TIME_ONLY.search(text) and not TIME_WITH_FACT.search(text):
            return ''      # 问时间用系统时间，不联网
        self._active.search_mode = 'explicit'
        try:
            block = self.block_for(text, payload, wide=is_question(text))
        finally:
            self._active.search_mode = 'auto'
        if block:
            self.logger.info('显式搜索（不占额度）「%s」', text[:20])
        return block

    def tool_search(self, query=''):
        text = str(query or '').strip()[:80]
        if not text:
            return {'ok': True, 'result': '没给搜索词'}
        if TIME_ONLY.search(text) and not TIME_WITH_FACT.search(text):
            return {'ok': True, 'result': '问时间直接用系统时间，不用联网。'}
        payload = getattr(self._active, 'payload', None) or {}
        if not self._allow(payload):
            return {'ok': True, 'result': '这个会话的搜索额度用完了，先不搜。'}
        items = self.search_items(text, 3)
        if not items:
            return {'ok': True, 'result': '没搜到，别编，直接说不确定。'}
        return {'ok': True, 'result': self.compact(items, self.wide_chars)}


PLUGIN = WebSearchPlugin
