# -*- coding: utf-8 -*-
"""内容安全：敏感词过滤，带语境豁免，避免“只要出现某个词就屏蔽”的误伤。

词库格式（data/sensitive.json）：
{
  "words": [{"w": "你妈逼", "level": "high", "note": "骂人"}],
  "allow": ["你妈妈", "你妈好"]      // 命中词若完整落在这里面，就不算
}
"""
import json
import os
import re
import time

from core.plugin import Plugin
from core.policy import is_blocked, is_sensitive, mark_blocked, mark_sensitive, sensitive_text
from core.redact import redact

PUNCT = re.compile(r'[\s\u3000·．。，,！!？?、~～…—\-_=+*#@$%^&()（）\[\]【】{}<>《》"\'“”‘’|\\/]+')


def normalize(text):
    """去掉空白和标点，全角转半角，英文小写——只用于匹配，不改原文。"""
    text = str(text or '')
    out = []
    for ch in text:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        out.append(ch)
    return PUNCT.sub('', ''.join(out)).lower()


class SafetyPlugin(Plugin):
    name = 'safety'
    description = '敏感词过滤（带语境豁免）'
    version = '0.1'

    def setup(self):
        conf = self.cfg('safety', {}) or {}
        self.enabled = bool(conf.get('enabled', True))
        base = self.cfg('app.data_dir') or 'data'
        self.file = os.path.join(base, conf.get('file') or 'sensitive.json')
        self.log_file = os.path.join(base, 'safety-hits.log')
        self.words = []
        self.allow = []
        self._mtime = 0
        self._loaded = False
        self.load_error = ''
        self.load()
        if not self.enabled:
            self.logger.info('内容安全：配置已禁用（safety.enabled=false），不提供检查服务')
            return
        # 启用即注册服务；初始化失败也要暴露出来（load_error / ready），
        # 与「配置禁用」区分开，且词库修好后可通过 maybe_reload 自动恢复。
        self.provide('safety', self)
        # 走 Plugin.on() 记入 self._offs，teardown 时自动取消订阅
        self.on('message', self.on_message, priority=16)
        self.on('reply', self.on_reply, priority=5)
        if not self._loaded:
            self.logger.error('内容安全：已启用但词库尚未成功加载（%s）', self.load_error or '未知错误')
        self.logger.info('内容安全：%d 个词，%d 条豁免（ready=%s）',
                         len(self.words), len(self.allow), self._loaded)

    @property
    def ready(self):
        return bool(self._loaded)

    def teardown(self):
        super().teardown()

    def load(self):
        """加载词库。失败时保留最后一次有效版本，不清空已有保护。"""
        try:
            mtime = os.path.getmtime(self.file)
        except OSError as error:
            self.load_error = '读取词库文件失败: %s' % error
            self.logger.warning('内容安全：%s（保留 %d 个词）', self.load_error, len(self.words))
            return False
        try:
            with open(self.file, encoding='utf-8') as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError('词库格式必须是 JSON 对象')
            raw_words = data.get('words') or []
            raw_allow = data.get('allow') or []
            if not isinstance(raw_words, list) or not isinstance(raw_allow, list):
                raise ValueError('words/allow 必须是数组')
            words = []
            for item in raw_words:
                if isinstance(item, str):
                    item = {'w': item}
                if not isinstance(item, dict):
                    continue
                word = normalize(item.get('w') or '')
                if len(word) >= 2:
                    words.append({'w': word, 'raw': item.get('w'),
                                  'level': item.get('level') or 'high',
                                  'note': item.get('note') or ''})
            allow = [normalize(x) for x in raw_allow if normalize(x)]
        except Exception as error:
            self._mtime = mtime
            self.load_error = str(error)
            self.logger.warning('内容安全：词库加载失败（保留上次有效词库 %d 个词）：%s',
                                len(self.words), error)
            return False
        self.words = words
        self.allow = allow
        self._mtime = mtime
        self._loaded = True
        self.load_error = ''
        return True

    def maybe_reload(self):
        try:
            mtime = os.path.getmtime(self.file)
        except OSError:
            return
        if mtime == self._mtime:
            return
        if self.load():
            self.logger.info('敏感词库已更新：%d 个词，%d 条豁免', len(self.words), len(self.allow))

    def scan(self, text):
        """返回命中的词条；被豁免规则覆盖的命中会被跳过。"""
        self.maybe_reload()
        body = normalize(text)
        if not body or not self.enabled:
            return []
        hits = []
        for item in self.words:
            word = item['w']
            start = body.find(word)
            while start >= 0:
                end = start + len(word)
                if not self.in_allow(body, start, end):
                    hits.append(dict(item, pos=start))
                    break
                start = body.find(word, end)
        return hits

    def in_allow(self, body, start, end):
        """命中片段是否完整落在某条豁免短语里（例如“你妈”落在“你妈妈”里）。"""
        for phrase in self.allow:
            idx = body.find(phrase)
            while idx >= 0:
                if idx <= start and end <= idx + len(phrase):
                    return True
                idx = body.find(phrase, idx + 1)
        return False

    def record(self, direction, payload, hits, text):
        try:
            sensitive = (is_sensitive(payload)
                         or sensitive_text((payload or {}).get('text'))
                         or sensitive_text(text))
            if sensitive:
                # 敏感/管理命令：只写安全元数据，不记录正文和命中原词。
                row = {'at': int(time.time()), 'dir': direction,
                       'kind': (payload or {}).get('kind'),
                       'gid': (payload or {}).get('group_id'),
                       'uid': (payload or {}).get('user_id'),
                       'hits_count': len(hits or []),
                       'text_len': len(str(text or '')),
                       'sensitive': True}
                line = json.dumps(row, ensure_ascii=False)
            else:
                line = json.dumps({'at': int(time.time()), 'dir': direction,
                                   'kind': payload.get('kind'),
                                   'gid': payload.get('group_id'),
                                   'uid': payload.get('user_id'),
                                   'hits': [h['raw'] for h in hits],
                                   'text': redact(str(text))[:200]}, ensure_ascii=False)
            with open(self.log_file, 'a', encoding='utf-8') as handle:
                handle.write(line + chr(10))
        except Exception:
            pass

    # ---------- 入站 ----------
    def on_message(self, payload):
        if not self.enabled or not payload:
            return None
        if is_blocked(payload):
            return None          # 黑名单/上游已拦截，不重复处理
        text = payload.get('text')
        sensitive = is_sensitive(payload) or sensitive_text(text)
        if sensitive:
            mark_sensitive(payload)
        hits = self.scan(text)
        if hits:
            mark_blocked(payload, 'safety')
            if sensitive:
                self.logger.info('敏感命令命中入站安全规则，命中数=%d', len(hits))
                self.record('in', payload, hits, text)
            else:
                self.record('in', payload, hits, text)
                self.logger.info('拦下入站消息：%s', [h['raw'] for h in hits])
        return None

    # ---------- 出站 ----------
    def on_reply(self, data):
        """发送结果审计：此时消息已发出，只记录命中，不代表拦截成功。"""
        data = data or {}
        payload = data.get('payload') or {}
        text = data.get('text') or ''
        hits = self.scan(text)
        if hits:
            sensitive = is_sensitive(payload) or sensitive_text(payload.get('text'))
            self.record('out', payload, hits, text)
            if sensitive:
                self.logger.warning('敏感回复审计命中敏感词（已发送，未拦截），命中数=%d',
                                    len(hits))
            else:
                self.logger.warning('出站回复审计命中敏感词（已发送，未拦截）：%s',
                                    [h['raw'] for h in hits])
        return None

    def check_out(self, text):
        """给发送方用：返回 (是否安全, 命中词)。未启用时一律放行。"""
        if not self.enabled:
            return True, []
        hits = self.scan(text)
        return (not hits), [h['raw'] for h in hits]

    def report_blocked_out(self, payload, text, hits):
        """发送前拦截的审计记录（只记录实际未发出的内容）。"""
        self.record('out', payload or {}, [{'raw': h} for h in (hits or [])], text)
        if is_sensitive(payload) or sensitive_text((payload or {}).get('text')):
            self.logger.warning('发送前拦下敏感出站内容，命中数=%d', len(hits or []))
        else:
            self.logger.warning('发送前拦下出站内容：%s', hits)


PLUGIN = SafetyPlugin
