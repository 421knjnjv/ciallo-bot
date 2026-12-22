# -*- coding: utf-8 -*-
"""V10 M1-01 脱敏素材摘要记录（独立于普通聊天/记忆条目）。

一条“素材摘要”只关联真实发言的 event 编号，不生成虚假参与者消息，
不重复进入普通消息总数；只保存实际读取过且通过脱敏的短摘要。

存储边界：
  · 不保存原始媒体 URL、file 标识、base64、完整 OCR / 转发原文；
  · 不保存真实昵称、群号 / QQ（会话只保存不可逆短哈希 session）；
  · 敏感素材（识图判定 sensitive 或命中密钥/口令模式）只记录读取状态，
    archive=False，不进入长期记忆、归档与日记。
"""
import hashlib
import json
import os
import re
import threading
import time

from .redact import redact

DAY_PREFIX = 'media-'


class MediaJournalError(RuntimeError):
    """素材摘要读取失败（严格模式向上传递，不再当作「没有素材」）。"""
_SUMMARY_LIMIT = 60
_EVENT_RE = re.compile(r'^e[0-9a-f]{6,16}$')
_URL_RE = re.compile(r'(?:https?|ftp)://[^\s，。；;]+', re.I)
_B64_RE = re.compile(r'(?:base64://)?[A-Za-z0-9+/=]{40,}')
_CQ_RE = re.compile(r'\[CQ:[^\]]*\]')
_AT_RE = re.compile(r'\[@[^\]]*\]|@[^\s，。；;:：]{1,24}')
_DIGITS_RE = re.compile(r'\d{5,}')
_SECRET_PATTERNS = [
    re.compile(r'sk-[A-Za-z0-9_-]{6,}'),
    re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}'),
    re.compile(r'(?i)(?:token|api[_-]?key|apikey|password|passwd|secret|口令|密码|密钥)'
               r'["\']?\s*[:=：]\s*\S{3,}'),
    re.compile(r'\b\d{17}[\dXx]\b'),
]
_PLACEHOLDER_MARKS = ('未读取', '未纳入', '读取失败', '失败或超出', '未再次展开',
                      '达到读取上限', '达到转发文字预算', '后续未读取', '未展开')
_KIND_LABELS = {
    'screenshot': '截图', 'photo': '照片', 'artwork': '插画', 'meme': '梗图',
    'sticker': '表情', 'emoji': '表情',
}


def session_hash(kind, key):
    """会话关联编号：不可逆短哈希，避免把群号/QQ 写进素材摘要文件。"""
    body = '%s:%s' % ('group' if str(kind) == 'group' else 'private', str(key or ''))
    return hashlib.sha1(body.encode('utf-8')).hexdigest()[:16]


def _clean_line(text, limit=_SUMMARY_LIMIT):
    """脱敏并压缩为单行短文本；返回 (clean, sensitive)。"""
    raw = str(text or '')
    sensitive = False
    for pattern in _SECRET_PATTERNS:
        if pattern.search(raw):
            sensitive = True
    masked = redact(raw)
    if masked != raw:
        sensitive = True
    body = masked
    body = _URL_RE.sub('', body)
    body = _B64_RE.sub('', body)
    body = _CQ_RE.sub('', body)
    body = _AT_RE.sub('', body)
    body = _DIGITS_RE.sub('***', body)
    body = re.sub(r'[\x00-\x1f\x7f]+', ' ', body)
    body = re.sub(r'\s+', ' ', body).strip(' ：:，,。;；')
    if limit and len(body) > limit:
        body = body[:max(1, limit - 1)] + '…'
    return body, sensitive


def sanitize_summary(summary):
    """对外输出前再次清洗摘要文本（幂等）；命中敏感模式返回 (text, True)。"""
    lines, sensitive = [], False
    for line in str(summary or '').splitlines()[:4]:
        line = line.strip()
        if not line:
            continue
        if line == '[合并转发]' or line == '[图片]':
            lines.append(line)
            continue
        mark = '↳ ' if not line.startswith('↳') else ''
        body = line[2:].strip() if line.startswith('↳') else line
        clean, hit = _clean_line(body, limit=120)
        sensitive = sensitive or hit
        if clean:
            lines.append(mark + clean)
    return '\n'.join(lines), sensitive


def image_summary(obs, success):
    """根据识图结果生成脱敏短摘要。返回 {label, summary, sensitive, unread, archive}。"""
    obs = obs if isinstance(obs, dict) else {}
    label = '[图片]'
    if not success:
        return {'label': label, 'summary': '[图片]\n↳ 未读取或识别失败（仅记录状态）。',
                'sensitive': False, 'unread': True, 'archive': True}
    if obs.get('sensitive'):
        return {'label': label, 'summary': '[图片]\n↳ 敏感素材，仅记录已读取（未保存内容）。',
                'sensitive': True, 'unread': False, 'archive': False}
    kind = _KIND_LABELS.get(str(obs.get('kind') or '').lower(), '图片')
    desc, hit = _clean_line(obs.get('brief') or obs.get('text') or '', limit=_SUMMARY_LIMIT)
    if hit:
        return {'label': label, 'summary': '[图片]\n↳ 敏感素材，仅记录已读取（未保存内容）。',
                'sensitive': True, 'unread': False, 'archive': False}
    if not desc:
        desc = '已读取，无文字描述'
    summary = '[图片]\n↳ 识别摘要：%s，%s。' % (kind, desc)
    return {'label': label, 'summary': summary, 'sensitive': False,
            'unread': False, 'archive': True}


def _is_placeholder(text):
    body = str(text or '')
    return any(mark in body for mark in _PLACEHOLDER_MARKS)


def forward_summary(records, images_total=0, images_ok=0, extra_unread=False):
    """根据转发展开记录生成脱敏短摘要。返回 {label, summary, sensitive, unread, archive}。"""
    records = [r for r in (records or []) if isinstance(r, dict)]
    readable = 0
    participants = set()
    unread = bool(extra_unread)
    gist = ''
    sensitive = False
    for rec in records:
        text = str(rec.get('text') or '')
        speaker = str(rec.get('speaker') or '')
        if rec.get('sensitive'):
            sensitive = True
        if not speaker:
            # 结构占位行（[合并转发 · 共 N 条] 等）不算可读节点
            if _is_placeholder(text):
                unread = True
            continue
        if _is_placeholder(text):
            unread = True
            continue
        if not text.strip():
            continue
        readable += 1
        sid = rec.get('speaker_id')
        candidates = {str(sid)} if sid else {hashlib.sha1(speaker.encode('utf-8')).hexdigest()[:8]}
        participants.update(candidates)
        if not gist and not sensitive:
            clean, hit = _clean_line(text, limit=40)
            if hit:
                sensitive = True
                gist = ''
            elif clean and not gist:
                gist = clean
    images_total = max(0, int(images_total or 0))
    images_ok = max(0, min(images_total, int(images_ok or 0)))
    if images_ok < images_total:
        unread = True
    label = '[合并转发]'
    if readable <= 0:
        summary = '[合并转发]\n↳ 未读取到可展示内容，仅记录状态。'
        archive = True
    elif sensitive:
        summary = ('[合并转发]\n↳ 已读取 %d 条，涉及 %d 位参与者，含 %d 张图片（成功 %d 张）。\n'
                   '↳ 含敏感内容，仅记录读取状态。' % (readable, len(participants), images_total, images_ok))
        archive = False
    else:
        lines = ['[合并转发]',
                 '↳ 已读取 %d 条，涉及 %d 位参与者，含 %d 张图片（成功 %d 张）。'
                 % (readable, len(participants), images_total, images_ok)]
        if unread:
            lines.append('↳ 另有部分内容未读取或图片失效。')
        if gist:
            lines.append('↳ 摘要：%s' % gist)
        summary = '\n'.join(lines)
        archive = True
    return {'label': label, 'summary': summary, 'sensitive': sensitive,
            'unread': unread, 'archive': archive}


class MediaJournal:
    """按天保存的独立素材摘要记录（JSONL），按 ref 幂等。"""

    def __init__(self, folder, logger=None):
        self.folder = folder
        self.logger = logger
        self._lock = threading.RLock()
        self._by_ref = None          # ref -> (date, record)
        self._cache = {}             # date -> list[record]

    # ---------- 路径 / 读 ----------
    def _path(self, date):
        return os.path.join(self.folder, '%s%s.jsonl' % (DAY_PREFIX, date))

    def _index(self):
        if self._by_ref is not None:
            return self._by_ref
        index = {}
        records = self._load_all()
        for rec in records:
            ref = rec.get('ref')
            if ref and ref not in index:
                index[ref] = (str(rec.get('day') or ''), rec)
        self._by_ref = index
        return index

    def _load_all(self, strict=False):
        out = []
        try:
            names = sorted(n for n in os.listdir(self.folder)
                           if n.startswith(DAY_PREFIX) and n.endswith('.jsonl'))
        except FileNotFoundError:
            return out
        except OSError as error:
            if strict:
                raise MediaJournalError('读取素材摘要目录失败：%s' % type(error).__name__)
            return out
        for name in names:
            date = name[len(DAY_PREFIX):-6]
            for rec in self._read_file(self._path(date), strict=strict):
                out.append(rec)
        return out

    @staticmethod
    def _read_file(path, strict=False, cache=None, date=None):
        rows = []
        try:
            handle = open(path, encoding='utf-8', errors='strict' if strict else 'replace')
        except FileNotFoundError:
            return rows
        except OSError as error:
            if strict:
                raise MediaJournalError('打开素材摘要文件失败：%s' % type(error).__name__)
            return rows
        try:
            with handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        item = json.loads(line)
                        if not isinstance(item, dict):
                            raise ValueError
                    except ValueError:
                        if strict:
                            raise MediaJournalError('素材摘要记录格式损坏')
                        cache = None
                        continue
                    rows.append(item)
        except (OSError, UnicodeError) as error:
            if strict:
                raise MediaJournalError('读取素材摘要文件失败：%s' % type(error).__name__)
            return rows
        if cache is not None:
            cache[date] = rows
        return rows

    def records_for_day(self, date, strict=False):
        with self._lock:
            # 归档必须核对当前文件，不能采信容错读取或其他进程写入前的快照。
            if strict or date not in self._cache:
                rows = self._read_file(self._path(date), strict=strict,
                                       cache=self._cache, date=date)
            else:
                rows = self._cache[date]
            return [dict(r) for r in rows]

    # ---------- 清洗 / 写 ----------
    @staticmethod
    def _clean(event, date):
        try:
            ts = float(event.get('ts') or time.time())
        except (TypeError, ValueError):
            ts = time.time()
        summary, summary_sensitive = sanitize_summary(event.get('summary') or '')
        sensitive = bool(event.get('sensitive')) or summary_sensitive
        archive = bool(event.get('archive', True)) and not sensitive
        if sensitive:
            # 敏感素材只记录读取状态，不落任何摘要正文。
            label = '[合并转发]' if str(event.get('media') or '') == 'forward' else '[图片]'
            summary = '%s\n↳ 敏感素材，仅记录已读取（未保存内容）。' % label
        try:
            message_ts = round(float(event.get('message_ts')), 6) if event.get('message_ts') else 0.0
        except (TypeError, ValueError):
            message_ts = 0.0
        try:
            chat_ts = round(float(event.get('chat_ts')), 6) if event.get('chat_ts') else 0.0
        except (TypeError, ValueError):
            chat_ts = 0.0
        kind = 'group' if str(event.get('kind')) == 'group' else 'private'
        source = str(event.get('source') or 'direct')
        if source not in ('direct', 'quoted', 'forward', 'recent'):
            source = 'direct'
        media = str(event.get('media') or 'image')
        if media not in ('image', 'forward', 'sticker'):
            media = 'image'
        event_id = event.get('event_id')
        event_id = event_id if isinstance(event_id, str) and _EVENT_RE.match(event_id) else ''
        session = event.get('session')
        if not (isinstance(session, str) and re.match(r'^[0-9a-f]{8,32}$', session)):
            session = ''
        ref = str(event.get('ref') or '')
        if not re.match(r'^[A-Za-z0-9_-]{6,64}$', ref):
            ref = hashlib.sha1(('%s|%s|%s|%s' % (session, event_id, source, summary))
                               .encode('utf-8')).hexdigest()[:24]
        label = '[合并转发]' if media == 'forward' else '[图片]'
        try:
            nodes = max(0, int(event.get('nodes') or 0))
            participants = max(0, int(event.get('participants') or 0))
            images = max(0, int(event.get('images') or 0))
            images_ok = max(0, min(images, int(event.get('images_ok') or 0)))
        except (TypeError, ValueError):
            nodes = participants = images = images_ok = 0
        events = []
        for value in ([event_id] + list(event.get('events') or [])):
            if isinstance(value, str) and _EVENT_RE.match(value) and value not in events:
                events.append(value)
        return {
            'ts': round(ts, 3), 'day': date, 'message_ts': message_ts, 'chat_ts': chat_ts,
            'event_id': event_id, 'events': events[:8],
            'session': session, 'kind': kind, 'source': source, 'media': media,
            'label': label, 'nodes': nodes, 'participants': participants,
            'images': images, 'images_ok': images_ok,
            'unread': bool(event.get('unread')),
            'sensitive': sensitive, 'archive': archive,
            'ref': ref, 'summary': summary,
        }

    def record(self, event):
        """写入一条素材摘要；同 ref 重复处理只保留一份，返回 (record, created)。"""
        if not isinstance(event, dict):
            return None, False
        ts = event.get('ts')
        try:
            ts = float(ts or time.time())
        except (TypeError, ValueError):
            ts = time.time()
        date = time.strftime('%Y-%m-%d', time.localtime(ts))
        clean = self._clean(event, date)
        if not clean['summary']:
            return None, False
        with self._lock:
            index = self._index()
            ref = clean['ref']
            existing = index.get(ref)
            if existing is not None:
                old_date, old = existing
                merged = False
                events = list(old.get('events') or [])
                for value in ([clean['event_id']] + clean['events']):
                    if value and value not in events:
                        events.append(value)
                        merged = True
                old_unread = bool(old.get('unread'))
                richer = (old_unread and not clean['unread']) or (
                    not old.get('summary') and bool(clean.get('summary')))
                if richer:
                    old = dict(clean, events=events[:8])
                    merged = True
                elif merged:
                    old = dict(old, events=events[:8])
                if merged:
                    self._rewrite_day(old_date, ref, old)
                return old, False
            try:
                os.makedirs(self.folder, exist_ok=True)
                with open(self._path(date), 'a', encoding='utf-8') as handle:
                    handle.write(json.dumps(clean, ensure_ascii=False) + '\n')
            except OSError as error:
                if self.logger:
                    self.logger.warning('写素材摘要失败（%s）', type(error).__name__)
                return None, False
            cache = self._cache.get(date)
            if cache is not None:
                cache.append(clean)
            index[ref] = (date, clean)
            return clean, True

    def _rewrite_day(self, date, ref, record):
        rows = self.records_for_day(date)
        updated = []
        for row in rows:
            if row.get('ref') == ref:
                updated.append(record)
            else:
                updated.append(row)
        path = self._path(date)
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as handle:
                for row in updated:
                    handle.write(json.dumps(row, ensure_ascii=False) + '\n')
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return
        self._cache[date] = updated
        self._index()[ref] = (date, record)

    # ---------- 查询 ----------
    @staticmethod
    def _matches(rec, kind=None, session=None):
        if kind and rec.get('kind') != kind:
            return False
        if session is not None and str(rec.get('session') or '') != str(session):
            return False
        return True

    def records_for_session(self, kind, key, date=None, archive_only=True, limit=50,
                            strict=False):
        """按会话查询素材摘要（会话以 session_hash 关联）。"""
        session = session_hash(kind, key)
        out = []
        if date:
            rows = self.records_for_day(date, strict=strict)
        else:
            if strict:
                rows = self._load_all(strict=True)
            else:
                with self._lock:
                    self._index()
                rows = self._load_all()
        for rec in rows:
            if not self._matches(rec, kind='group' if str(kind) == 'group' else 'private', session=session):
                continue
            if archive_only and not rec.get('archive'):
                continue
            out.append(dict(rec))
        out.sort(key=lambda r: float(r.get('ts') or 0))
        return out[-limit:] if limit else out

    def by_event_ids(self, event_ids, date=None, archive_only=True):
        wanted = set(str(e) for e in (event_ids or []) if e)
        out = {}
        if not wanted:
            return out
        rows = self.records_for_day(date) if date else self._load_all()
        for rec in rows:
            if archive_only and not rec.get('archive'):
                continue
            for value in [rec.get('event_id')] + list(rec.get('events') or []):
                if value in wanted and value not in out:
                    out[value] = dict(rec)
        return out

    def summaries_for_message(self, kind, key, message_ts, date=None, tolerance=0.05,
                              strict=False):
        """按真实发言时间戳取已脱敏、可归档的素材摘要行（供记忆归档/群记录关联）。

        strict=True 时读取失败抛 MediaJournalError，不把失败当成「没有素材」。
        """
        if not message_ts:
            return []
        try:
            target = float(message_ts)
        except (TypeError, ValueError):
            return []
        session = session_hash(kind, key)
        out = []
        for scope in ((date, None) if date else (None,)):
            for rec in self.records_for_session(kind, key, date=scope, archive_only=True,
                                                limit=None if strict else 500, strict=strict):
                if rec.get('session') != session:
                    continue
                try:
                    candidates = (float(rec.get('message_ts') or 0), float(rec.get('chat_ts') or 0))
                except (TypeError, ValueError):
                    continue
                if any(value and abs(value - target) <= tolerance for value in candidates):
                    out.extend(render_lines(rec.get('summary')))
            if out or not date:
                break
        return out

    def summaries_for_chat_ts(self, kind, key, chat_ts, date=None, tolerance=0.003,
                              strict=False):
        """按群记录行时间戳取已脱敏、可归档的素材摘要行（供日记/回顾层关联）。"""
        if chat_ts is None:
            return []
        try:
            target = float(chat_ts)
        except (TypeError, ValueError):
            return []
        session = session_hash(kind, key)
        out = []
        for scope in ((date, None) if date else (None,)):
            for rec in self.records_for_session(kind, key, date=scope, archive_only=True,
                                                limit=500, strict=strict):
                if rec.get('session') != session:
                    continue
                try:
                    refs = (float(rec.get('chat_ts') or 0), float(rec.get('message_ts') or 0))
                except (TypeError, ValueError):
                    continue
                if any(value and abs(value - target) <= tolerance for value in refs):
                    out.extend(render_lines(rec.get('summary')))
            if out or not date:
                break
        return out

    def summary_lines(self, kind, key, date=None, event_id=None, limit=8):
        records = self.records_for_session(kind, key, date=date, archive_only=True, limit=limit)
        if event_id:
            records = [r for r in records
                       if event_id == r.get('event_id') or event_id in (r.get('events') or [])]
        return [r.get('summary') for r in records if r.get('summary')]


def render_lines(summary):
    """把摘要文本拆成可供群记录/日记显示的缩进行。"""
    return [line for line in str(summary or '').splitlines() if line.strip()]


def summaries_for_day(folder, date, kind, key):
    """读取指定群记录目录中某日、某会话可归档的素材摘要记录。"""
    if not folder or not date:
        return []
    try:
        journal = MediaJournal(folder)
        return journal.records_for_session(kind, key, date=date, archive_only=True, limit=500)
    except Exception:
        return []


def lines_for_ts(records, ts, tolerance=0.003):
    """按真实发言/群记录时间戳匹配关联的摘要行；不按转发者归因。"""
    try:
        target = float(ts)
    except (TypeError, ValueError):
        return []
    out = []
    for rec in records or ():
        if rec.get('kind') and rec.get('kind') not in ('group', 'private'):
            continue
        try:
            refs = (float(rec.get('chat_ts') or 0), float(rec.get('message_ts') or 0))
        except (TypeError, ValueError):
            continue
        if any(value and abs(value - target) <= tolerance for value in refs):
            out.extend(render_lines(rec.get('summary')))
    return out


def journal_dir_for(config):
    """素材摘要目录：显式配置 > chatlog.dir（群记录目录）> data_dir/logs。"""
    if config is None or not hasattr(config, 'get'):
        return ''
    try:
        configured = config.get('media_journal.dir')
        if isinstance(configured, str) and configured:
            return configured
        chat_dir = config.get('chatlog.dir')
        if isinstance(chat_dir, str) and chat_dir:
            return chat_dir
        data_dir = config.get('app.data_dir')
    except Exception:
        return ''
    if isinstance(data_dir, str) and data_dir:
        return os.path.join(data_dir, 'logs')
    return ''


def journal_for(ctx):
    """取得或按配置懒创建素材摘要存储；不可用时返回 None（不影响主流程）。"""
    if ctx is None:
        return None
    try:
        existing = ctx.get('media_journal') if hasattr(ctx, 'get') else None
    except Exception:
        existing = None
    if isinstance(existing, MediaJournal):
        return existing
    config = getattr(ctx, 'config', None)
    folder = journal_dir_for(config)
    if not folder:
        return None
    journal = MediaJournal(folder, logger=getattr(ctx, 'logger', None))
    try:
        if hasattr(ctx, 'provide'):
            ctx.provide('media_journal', journal)
    except Exception:
        pass
    return journal


def publish(ctx, event):
    """保存素材摘要并发出 media/resolved 事件（带脱敏追踪与白名单字段）。"""
    from . import media_trace
    journal = journal_for(ctx)
    if journal is None or not isinstance(event, dict):
        return None
    try:
        record, _created = journal.record(event)
    except Exception:
        record = None
    if not record:
        return None
    payload = {
        'event_id': record.get('event_id') or '',
        'events': list(record.get('events') or []),
        'session': record.get('session') or '',
        'kind': record.get('kind') or 'group',
        'source': record.get('source') or 'direct',
        'media': record.get('media') or 'image',
        'nodes': int(record.get('nodes') or 0),
        'participants': int(record.get('participants') or 0),
        'images': int(record.get('images') or 0),
        'images_ok': int(record.get('images_ok') or 0),
        'summary': record.get('summary') or '',
        'unread': bool(record.get('unread')),
        'archive': bool(record.get('archive')),
        'sensitive': bool(record.get('sensitive')),
        'ref': record.get('ref') or '',
        'ts': record.get('ts') or time.time(),
    }
    bus = getattr(ctx, 'bus', None)
    if bus is not None and hasattr(bus, 'emit'):
        try:
            bus.emit('media/resolved', dict(payload))
        except Exception:
            pass
    status = 'ok'
    if payload['sensitive']:
        status = 'sensitive'
    elif payload['unread']:
        status = 'partial'
    media_trace.trace(
        'resolved', event=payload['event_id'] or None,
        source=payload['source'], media=payload['media'],
        nodes=payload['nodes'], images=payload['images'],
        ok=payload['images_ok'], unread=payload['unread'],
        archive=payload['archive'], status=status)
    return payload

