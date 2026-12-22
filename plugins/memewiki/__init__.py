# -*- coding: utf-8 -*-
"""梗百科：6792 条网络梗词库，问梗时先查好再答。

数据来源为公开词库（cnmeme.wiki），本地 SQLite 只读，不联网。
预查只对「像在问梗」的消息触发，命中只注入那一条；另外挂 search_meme_wiki 工具，
模型没把握时自己查。词库更新跑 node scripts/sync-cnmeme.mjs（4–5 分钟）。
"""
import os
import re
import sqlite3

from core.plugin import Plugin
from core.tools import Tool

# 「X 是什么梗 / 什么来头 / 怎么接」——问梗句式
ASK = re.compile(r'(?:是)?(?:什么梗|啥梗|什么来头|什么来历|什么出处|什么意思|啥意思|'
                 r'怎么用|怎么接|怎么玩|如何用)(?:啊|呀|呢|的)?[？?。！!~～]*$')
BARE = re.compile(r'^[\u4e00-\u9fa5A-Za-z0-9·]{2,10}$')
# 光说这些词别当梗去查（照抄上游的停用表，别删，删了「典」「草」天天乱中）
MEANINGLESS = {'这', '那', '它', '他', '她', '这个', '那个', '你',
               '这句话', '那句话', '上面', '刚才', '下文', '前面'}
STOP = {'在吗', '在不在', '哈哈', '哈哈哈', '笑死', '好的', '好吧', '晚安', '早安',
        '睡觉', '吃饭', '干嘛', '没事', '收到', '谢谢', '好耶', '草', '典', '乐'}
CHAT = {'我是谁', '错了', '情绪', '接下一句', '你也学一个', '今天看什么', '到底多少了',
        '搜出来了吗', '来点贴吧评价', '都是同龄人', '你同事', '道德这么高',
        '这是谁的手臂', '比我能串', '宝宝你醒了', '中国人能不能飞', '你现在什么人格'}
SENTENCE = re.compile(r'怎么样|怎么|多少|为什么|能不能|是不是|什么|了吗|了没|一下|你说|要不要|有没有')
# 唤醒称呼默认从配置传入（persona.names）；未配置时不剥离任何称呼前缀。
WAKES = ()


def clean(text, wakes=None):
    t = str(text or '').strip()
    t = re.sub(r'^(@\S+\s*)+', '', t)
    for word in (WAKES if wakes is None else wakes):
        if t.lower().startswith(word.lower()):
            t = t[len(word):].strip().strip('，,。.！!？?:：')
            break
    return t.strip()


def extract_query(text, wakes=None):
    """从一句话里提取候选词条；不是问梗就返回空串。"""
    t = clean(text, wakes)
    if not t:
        return ''
    m = ASK.search(t)
    if m:
        head = t[:m.start()].strip(' ，,。.！!？?')
        head = head.strip('是').strip()
        head = re.sub(r'(这个梗|那个梗|这梗|那梗|这个|那个)$', '', head).strip()
        head = re.sub(r'(到底|究竟)$', '', head).strip()
        if head in MEANINGLESS:
            return ''
        if len(head) <= 2 and head[:1] in '这那它他她':
            return ''
        return head if 1 < len(head) <= 12 else ''
    if BARE.match(t) and t not in STOP and t not in CHAT:
        if SENTENCE.search(t):
            return ''
        return t
    return ''


class MemeWikiPlugin(Plugin):
    name = 'memewiki'
    description = '梗百科：问梗时查词库再答'
    version = '0.1'

    def setup(self):
        conf = self.cfg('memewiki', {}) or {}
        self.enabled = bool(conf.get('enabled', True))
        self.auto = bool(conf.get('auto', True))
        self.limit = int(conf.get('chars') or 600)
        self.db = conf.get('db') or './data/memes.db'
        self.wakes = tuple(self.cfg('persona.names') or ()) or WAKES
        self.count = 0
        self.provide('memewiki', self)
        self.register_tool(Tool(
            name='search_meme_wiki',
            description='查网络梗/黑话的意思、出处、怎么接。碰到不懂的新梗、缩写、圈子黑话时用；'
                        '闲聊别查。',
            parameters={'type': 'object', 'properties': {
                'query': {'type': 'string', 'description': '词条或梗名'}},
                'required': ['query']},
            handler=self.tool_search, danger='medium'))
        try:
            row = self._q('select count(*) from memes')
            self.count = int(row[0][0]) if row else 0
        except Exception:
            self.count = 0
        self.logger.info('梗百科：%d 条（%s）', self.count, self.db)

    # ---------- 词库 ----------
    def _q(self, sql, args=()):
        """每次现开连接：回复在定时器线程里跑，共享连接会跨线程触发 SQLite 报错。"""
        conn = sqlite3.connect('file:%s?mode=ro' % self.db, uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def lookup(self, query):
        """上游那套五段式：精确 → 别名 → 前缀 → 反查 → 短词正查。"""
        q = str(query or '').strip()
        if not q or not self.count:
            return None
        try:
            rows = self._q('select * from memes where title = ? limit 1', (q,))
            if rows:
                return rows[0]
            rows = self._q("select * from memes where aliases is not null and "
                           "instr(',' || lower(aliases) || ',', ',' || lower(?) || ',') > 0 limit 1", (q,))
            if rows:
                return rows[0]
            rows = self._q("select * from memes where lower(title) like lower(?) || '%' "
                           "order by length(title) asc limit 1", (q,))
            if rows:
                return rows[0]
            rows = self._q('select * from memes where length(title) >= 2 and instr(?, title) > 0 '
                           'order by length(title) desc limit 1', (q,))
            if rows:
                return rows[0]
            short_ok = len(q) >= 2 and re.match(r'^[0-9a-z]+$', q, re.I)
            if len(q) >= 3 or short_ok:
                rows = self._q('select * from memes where instr(title, ?) > 0 '
                               'order by length(title) asc limit 1', (q,))
                if rows:
                    return rows[0]
        except sqlite3.Error as error:
            self.logger.warning('查词库失败: %s', error)
        return None

    @staticmethod
    def _cut(value, n):
        text = re.sub(r'\s+', ' ', str(value or '')).strip()
        return text[:n] + '…' if len(text) > n else text

    def render(self, row):
        lines = ['[梗百科]「%s」' % row['title']]
        tags = self._cut(row['tags'], 60)
        if tags:
            lines.append('标签：' + tags)
        usage = self._cut(row['usage'], 260)
        if usage:
            lines.append('怎么用：' + usage)
        meaning = self._cut(row['summary'] or row['origin'], 240)
        if meaning:
            lines.append('出处与含义：' + meaning)
        return chr(10).join(lines)

    # ---------- 两个入口 ----------
    def note_block(self, payload):
        """persona 每轮问一次：这句像不像在问梗；不像就返回空串。"""
        if not self.enabled or not self.auto:
            return ''
        text = str(payload.get('text') or '')
        if not text or text.startswith('/'):
            return ''
        service = self.ctx.get('persona_card')
        query = extract_query(text, service.card.names if service else self.wakes)
        if not query:
            return ''
        gid = payload.get('group_id') if payload.get('kind') == 'group' else None
        # 先看群里的黑话：本群学到的更准，别被全网词库盖过去
        jargon = self.ctx.get('jargon')
        if jargon is not None:
            try:
                item = jargon.lookup(query, gid)
                if item:
                    already = ''
                    try:
                        already = jargon.jargon_block(gid) or ''
                    except Exception:
                        pass
                    if str(item.get('term')) in already:
                        return ''          # 常规黑话块里已经有了，别重复塞
                    self.logger.info('黑话命中「%s」（群 %s）', item.get('term'), gid)
                    return '【群里的黑话】%s：%s' % (item.get('term'),
                                                  str(item.get('meaning') or '')[:120])
            except Exception as error:
                self.logger.warning('查黑话失败: %s', error)
        row = self.lookup(query)
        if row is None:
            return ''
        self.logger.info('梗百科命中「%s」', row['title'])
        return self.render(row)

    def tool_search(self, query=''):
        q = str(query or '')[:40]
        jargon = self.ctx.get('jargon')
        if jargon is not None:
            try:
                item = jargon.lookup(q, None)
                if item:
                    return {'ok': True, 'result': '【群里的黑话】%s：%s' % (
                        item.get('term'), str(item.get('meaning') or '')[:120])}
            except Exception:
                pass
        row = self.lookup(q)
        if row is None:
            return {'ok': True, 'result': '词库里没这条，别硬编，说不确定。'}
        return {'ok': True, 'result': self.render(row)}


PLUGIN = MemeWikiPlugin
