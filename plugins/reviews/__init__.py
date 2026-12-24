# -*- coding: utf-8 -*-
"""回复记录与修正：把每一条发出的回复连同上下文存下来，供人工改。"""
import contextlib
import json
import os
import re
import sqlite3
import time
import uuid

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.redact import redact


INTERNAL = ('提示词', '系统提示', '内核', '插件', 'prompt', '框架', '服务器',
            '记忆库', 'agent', '线程', '上下文')
ABSTRACT = ('设定', '过拟合', '身份', '自我', '存在', '本质', '魂', '世界')
EXPLAIN = ('就是', '也就是说', '其实', '往往', '说白了', '本质上', '所以说', '这说明')
HABIT = ('￣ω￣', '￣^￣', '喵', '草', '绷')
NAME_HEAD = re.compile(r'^[\s，,。.!！~～…：:、]*([^\s，,。.!！~～…：:、]{1,8})[，, ]')
PUBLIC_REASONS = {
    'shorter': '简短一点',
    'natural': '简短自然',
    'stay_on_topic': '围绕当前话题回答',
    'avoid_interrupting': '避免打断他人对话',
    'avoid_repeating': '避免重复已有内容',
    'avoid_guessing': '不确定时不要猜测',
    'address_current_user': '注意当前对话对象',
}
PUBLIC_TRIGGERS = ('at', 'gates', 'batch', 'followup')


def public_reason(value):
    value = str(value or '').strip()
    if value in PUBLIC_REASONS:
        return PUBLIC_REASONS[value]
    if value in PUBLIC_REASONS.values():
        return value
    return ''


def public_trigger(value):
    value = str(value or '').strip()
    return value if value in PUBLIC_TRIGGERS else ''


class ReplyReviews(Plugin):
    name = 'reviews'
    description = '回复记录与修正'
    version = '0.1'

    def setup(self):
        conf = self.cfg('reviews', {}) or {}
        base = self.cfg('app.data_dir') or 'data'
        self.path = state_path(self.ctx, conf.get('db'), 'reply-reviews.db',
                               legacy=conf.get('db') or os.path.join(base, 'reply-reviews.db'))
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        self._init()
        self.provide('reviews', self)
        self.logger.info('回复记录：%s', self.path)

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        return conn

    @contextlib.contextmanager
    def _read(self):
        conn = self._conn()
        try:
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @contextlib.contextmanager
    def _tx(self):
        """短连接事务：退出时提交并关闭；提交失败向上抛出，不静默吞掉。"""
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _init(self):
        with self._tx() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS replies (
                    id TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    kind TEXT,
                    session_key TEXT,
                    sender TEXT,
                    trigger TEXT,
                    reply TEXT,
                    context TEXT,
                    correction TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    status TEXT DEFAULT 'pending',
                    decision TEXT DEFAULT '',
                    public INTEGER DEFAULT 0,
                    public_note TEXT DEFAULT '',
                    updated_at REAL
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_replies_ts ON replies(ts DESC)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_replies_status ON replies(status, ts DESC)')
            cols = {row['name'] for row in conn.execute('PRAGMA table_info(replies)')}
            if 'decision' not in cols:
                conn.execute("ALTER TABLE replies ADD COLUMN decision TEXT DEFAULT ''")
            if 'public' not in cols:
                # 跨会话公共行为案例需人工显式批准；默认不公开。
                conn.execute('ALTER TABLE replies ADD COLUMN public INTEGER DEFAULT 0')
            if 'public_note' not in cols:
                # 公共案例单独维护的脱敏原因，不复用原会话 note。
                conn.execute("ALTER TABLE replies ADD COLUMN public_note TEXT DEFAULT ''")
            if 'snapshot' not in cols:
                # 生成前冻结的审核快照（实际入模历史/记忆/素材/工具、原始输出、后处理差异）。
                conn.execute("ALTER TABLE replies ADD COLUMN snapshot TEXT DEFAULT ''")
            if 'revision' not in cols:
                conn.execute('ALTER TABLE replies ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
            if 'delivery_key' not in cols:
                conn.execute('ALTER TABLE replies ADD COLUMN delivery_key TEXT')
            if 'last_actor' not in cols:
                conn.execute("ALTER TABLE replies ADD COLUMN last_actor TEXT DEFAULT ''")
            conn.execute(
                'CREATE UNIQUE INDEX IF NOT EXISTS ux_replies_delivery '
                'ON replies(delivery_key) WHERE delivery_key IS NOT NULL AND delivery_key <> ""'
            )
            conn.execute('''
                CREATE TABLE IF NOT EXISTS reply_trace (
                    rid TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    item_type TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    item_version INTEGER NOT NULL,
                    k TEXT NOT NULL,
                    s TEXT NOT NULL,
                    section TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    partial INTEGER NOT NULL DEFAULT 0,
                    selected INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(rid, request_id, item_type, item_id, item_version, section, position),
                    FOREIGN KEY(rid) REFERENCES replies(id) ON DELETE CASCADE
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS ix_trace_item ON reply_trace(item_type, item_id, item_version, created_at)')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS review_event (
                    event_id TEXT PRIMARY KEY,
                    rid TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    actor_type TEXT NOT NULL CHECK(actor_type IN ('human', 'auto', 'bulk', 'system')),
                    operation TEXT NOT NULL,
                    old_decision TEXT NOT NULL,
                    new_decision TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(rid, revision),
                    FOREIGN KEY(rid) REFERENCES replies(id) ON DELETE CASCADE
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS review_outbox (
                    event_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL,
                    FOREIGN KEY(event_id) REFERENCES review_event(event_id) ON DELETE CASCADE
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS ix_review_outbox_due ON review_outbox(state, next_attempt)')

    @staticmethod
    def _safe_snapshot(snapshot):
        """脱敏后序列化冻结快照；不保存密钥/凭据。"""
        if not isinstance(snapshot, dict):
            return ''
        try:
            from core.redact import redact_obj
            clean = redact_obj(snapshot)
            raw = json.dumps(clean, ensure_ascii=False, default=str)
            # 单条上限，避免异常大对象撑爆审核库。
            return raw[:120000]
        except Exception:
            return ''

    def record(self, payload, reply, why='', context=None, snapshot=None,
               traces=None, delivery_key=None):
        body = str(reply or '').strip()
        if not body:
            return ''
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        dkey = str(delivery_key or '').strip() or None
        snap = self._safe_snapshot(snapshot if snapshot is not None else payload.get('_review_snapshot'))
        item = {
            'id': rid,
            'ts': now,
            'kind': payload.get('kind') or '',
            'session_key': str(payload.get('group_id') if payload.get('kind') == 'group'
                                else payload.get('user_id') or ''),
            'sender': payload.get('nickname') or '',
            'trigger': why or '',
            'reply': body,
            'context': json.dumps(context or [], ensure_ascii=False),
            'snapshot': snap,
            'updated_at': now,
        }
        with self._tx() as conn:
            if dkey:
                existing = conn.execute(
                    'SELECT id FROM replies WHERE delivery_key = ?', (dkey,)
                ).fetchone()
                if existing:
                    return str(existing['id'])
            conn.execute('''INSERT INTO replies
                (id, ts, kind, session_key, sender, trigger, reply, context, snapshot,
                 correction, note, status, decision, updated_at, revision, delivery_key, last_actor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 'pending', '', ?, 0, ?, '')''',
                        (item['id'], item['ts'], item['kind'], item['session_key'],
                         item['sender'], item['trigger'], item['reply'], item['context'],
                         item['snapshot'], item['updated_at'], dkey))
            for idx, tr in enumerate(traces or (), 1):
                if not isinstance(tr, dict):
                    continue
                scope = tr.get('scope') or [item['kind'], item['session_key']]
                tk = str(scope[0] if len(scope) > 0 else item['kind'])
                ts_key = str(scope[1] if len(scope) > 1 else item['session_key'])
                conn.execute(
                    'INSERT OR IGNORE INTO reply_trace '
                    '(rid, request_id, item_type, item_id, item_version, k, s, section, '
                    ' position, content_hash, partial, selected, created_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (rid, str(tr.get('request_id') or 'req_default'),
                     str(tr.get('item_type') or 'entry'), str(tr.get('item_id') or ''),
                     int(tr.get('version') or tr.get('item_version') or 1),
                     tk, ts_key, str(tr.get('section') or 'recall'),
                     int(tr.get('position') or idx), str(tr.get('content_hash') or ''),
                     int(bool(tr.get('partial'))), int(bool(tr.get('selected', 1))), now),
                )
        return rid

    def traces_for(self, rid):
        with self._read() as conn:
            rows = conn.execute(
                'SELECT * FROM reply_trace WHERE rid = ? ORDER BY section ASC, position ASC',
                (str(rid or ''),),
            ).fetchall()
        return [dict(r) for r in rows]

    def pull_outbox(self, limit=100):
        now = time.time()
        with self._read() as conn:
            rows = conn.execute(
                'SELECT e.event_id, e.rid, e.revision, e.actor_type, e.operation, '
                'e.old_decision, e.new_decision, e.created_at '
                'FROM review_outbox o JOIN review_event e ON e.event_id = o.event_id '
                "WHERE o.state = 'pending' AND o.next_attempt <= ? "
                'ORDER BY e.created_at ASC, e.revision ASC LIMIT ?',
                (now, int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                ev = dict(r)
                trows = conn.execute(
                    'SELECT item_type, item_id, item_version, section, position '
                    'FROM reply_trace WHERE rid = ?',
                    (ev['rid'],),
                ).fetchall()
                ev['traces'] = [dict(t) for t in trows]
                out.append(ev)
        return out

    def ack_outbox(self, event_ids):
        ids = [str(x) for x in (event_ids or ()) if str(x)]
        if not ids:
            return 0
        with self._tx() as conn:
            placeholders = ','.join('?' for _ in ids)
            cur = conn.execute(
                "UPDATE review_outbox SET state = 'done' WHERE event_id IN (" + placeholders + ')',
                ids,
            )
            return cur.rowcount

    def _row(self, row):
        item = dict(row)
        try:
            item['context'] = json.loads(item.get('context') or '[]')
        except ValueError:
            item['context'] = []
        raw_snap = item.get('snapshot')
        if isinstance(raw_snap, str) and raw_snap:
            try:
                item['snapshot'] = json.loads(raw_snap)
            except ValueError:
                item['snapshot'] = {}
        elif not isinstance(raw_snap, dict):
            item['snapshot'] = {}
        return item

    # ---------------------------------------------------------------- 正例接口
    # 人工确认的自然/可爱/沉默案例：只接受人工 decision 明确且带 public_note 的条目，
    # 不编造任何“人工确认”数据。自然/可爱对应 speak，沉默对应 silent。
    POSITIVE_KINDS = ('natural', 'cute', 'silent')

    def positive_examples(self, kind='', key='', limit=3, public_only=True):
        """返回人工确认的正例（自然/可爱/沉默）；无数据时返回空列表。"""
        rows = self.samples(kind, key, limit=max(0, min(5, int(limit or 0))),
                            public_only=public_only)
        out = []
        for row in rows:
            decision = str(row.get('decision') or '')
            note = str(row.get('note') or '') if not row.get('desensitized') else str(row.get('note') or '')
            if decision not in ('speak', 'silent'):
                continue
            category = 'silent' if decision == 'silent' else (
                'cute' if any(w in note for w in ('可爱', 'cute', '卖萌')) else 'natural')
            out.append({'id': row.get('id') or '', 'decision': decision,
                        'category': category, 'reply': row.get('correction') or row.get('reply') or '',
                        'note': note, 'trigger': row.get('trigger') or '',
                        'desensitized': bool(row.get('desensitized'))})
        return out

    def tags(self, item):
        """自动分类：给待判回复贴几个便宜、可解释的标签，方便人工抽查。

        只是辅助分流，不改变判定；标签可以同时命中多个。
        """
        out = []
        text = str(item.get('reply') or '')
        if len(text) > 120:
            out.append('过长')
        if chr(10) * 2 in text.strip():
            out.append('两段')
        if any(word in text for word in INTERNAL):
            out.append('越界')
        if any(word in text for word in ABSTRACT) and any(word in text for word in EXPLAIN):
            out.append('抽象')
        if any(word in text for word in HABIT):
            out.append('口头禅')
        ctx = item.get('context') or []
        users = [x for x in ctx if (x.get('role') or '') != 'assistant']
        names = {str(x.get('name') or '') for x in users if x.get('name')}
        who = str(users[-1].get('name') or '') if users else ''
        match = NAME_HEAD.match(text.strip())
        head = match.group(1) if match else ''
        if head and head in names and head != who:
            out.append('对象错')
        return out

    def list(self, limit=50, offset=0, status='all'):
        limit = max(1, min(200, int(limit or 50)))
        offset = max(0, int(offset or 0))
        where, args = '', []
        if status == 'pending':
            where, args = " WHERE decision = ''", []
        elif status in ('speak', 'silent', 'wrong_target'):
            where, args = ' WHERE decision = ?', [status]
        elif status == 'corrected':
            where, args = " WHERE decision != ''", []
        with self._read() as conn:
            total = conn.execute('SELECT COUNT(*) FROM replies' + where, args).fetchone()[0]
            rows = conn.execute('SELECT * FROM replies' + where +
                                ' ORDER BY ts DESC LIMIT ? OFFSET ?', args + [limit, offset]).fetchall()
        stats = self.stats()
        items = [self._row(r) for r in rows]
        for item in items:
            item['tags'] = self.tags(item)
            item['public'] = bool(int(item.get('public') or 0))
        return {'items': items, 'total': total,
                'limit': limit, 'offset': offset, 'stats': stats}

    def stats(self):
        with self._read() as conn:
            rows = conn.execute('SELECT decision, COUNT(*) FROM replies GROUP BY decision').fetchall()
            two_para = conn.execute(
                "SELECT COUNT(*) FROM replies WHERE reply LIKE '%' || char(10) || char(10) || '%'").fetchone()[0]
            rewrites = conn.execute(
                "SELECT COUNT(*) FROM replies WHERE decision='speak' AND correction != '' "
                'AND correction != reply').fetchone()[0]
        out = {'all': 0, 'pending': 0, 'speak': 0, 'silent': 0, 'wrong_target': 0,
               'corrected': 0, 'two_para': two_para, 'rewrites': rewrites}
        for decision, count in rows:
            out['all'] += count
            if decision in ('speak', 'silent', 'wrong_target'):
                out[decision] = count
                out['corrected'] += count
            else:
                out['pending'] += count
        return out

    def revise(self, rid, decision, correction, note='', public=None, public_note=None,
               actor_type='human', expected_revision=None):
        decision = str(decision or '').strip()
        if decision not in ('speak', 'silent', 'wrong_target'):
            decision = ''
        actor = actor_type if actor_type in ('human', 'auto', 'bulk', 'system') else 'human'
        text = str(correction or '').strip()
        now = time.time()
        with self._tx() as conn:
            existing = conn.execute(
                'SELECT reply, decision, public, public_note, revision, last_actor '
                'FROM replies WHERE id = ?',
                (str(rid or ''),)).fetchone()
            if not existing:
                return False
            cur_rev = int(existing['revision'] or 0)
            if expected_revision is not None and cur_rev != int(expected_revision):
                return False
            # 自动判定不得覆盖已由人工确认的结论
            if actor == 'auto' and str(existing['last_actor'] or '') == 'human':
                return False
            if decision in ('silent', 'wrong_target'):
                text = ''
            elif decision == 'speak' and not text:
                text = str(existing['reply'] or '').strip()
            status = decision or 'pending'
            next_rev = cur_rev + 1
            sets = ['correction = ?', 'note = ?', 'status = ?', 'decision = ?',
                    'updated_at = ?', 'revision = ?', 'last_actor = ?']
            args = [text, str(note or '').strip(), status, decision, now, next_rev, actor]
            old_decision = str(existing['decision'] or '')
            old_public = int(existing['public'] or 0) if existing else 0
            old_public_note = str(existing['public_note'] or '') if existing else ''
            allowed_public = decision in ('speak', 'silent')
            if public is True:
                if allowed_public:
                    sets.append('public = ?')
                    args.append(1)
                else:
                    sets.append('public = ?')
                    args.append(0)
            elif public is False:
                sets.append('public = ?')
                args.append(0)
            elif public is None and old_public:
                # 判定变化或不再是可公共结论时撤销批准；自动/批量操作不新增授权。
                if not allowed_public or decision != old_decision:
                    sets.append('public = ?')
                    args.append(0)
            if public_note is not None:
                sets.append('public_note = ?')
                args.append(public_reason(public_note))
            elif old_public and old_decision != decision:
                sets.append('public_note = ?')
                args.append('')
            args.append(str(rid or ''))
            conn.execute('UPDATE replies SET ' + ', '.join(sets) + ' WHERE id = ?', args)
            ev_id = 'rev_' + uuid.uuid4().hex[:14]
            conn.execute(
                'INSERT INTO review_event '
                '(event_id, rid, revision, actor_type, operation, old_decision, new_decision, created_at) '
                "VALUES (?, ?, ?, ?, 'revise', ?, ?, ?)",
                (ev_id, str(rid or ''), next_rev, actor, old_decision, decision, now),
            )
            conn.execute(
                "INSERT INTO review_outbox (event_id, state, attempts, next_attempt) VALUES (?, 'pending', 0, ?)",
                (ev_id, now),
            )
        return True

    def set_public(self, rid, public=True, public_note=None):
        """人工批准/撤销一条评审样例作为可跨会话使用的公共行为案例。"""
        with self._tx() as conn:
            row = conn.execute('SELECT decision, public_note FROM replies WHERE id = ?',
                               (str(rid or ''),)).fetchone()
            if not row:
                return False
            decision = str(row['decision'] or '')
            note = public_reason(public_note if public_note is not None
                                 else row['public_note'])
            if public and decision not in ('speak', 'silent'):
                cur = conn.execute(
                    'UPDATE replies SET public = 0, public_note = ?, updated_at = ? WHERE id = ?',
                    (note if public_note is not None else '', time.time(), str(rid or '')))
                return bool(cur.rowcount)
            cur = conn.execute(
                'UPDATE replies SET public = ?, public_note = ?, updated_at = ? WHERE id = ?',
                (1 if public else 0, note, time.time(), str(rid or '')))
            return bool(cur.rowcount)

    @staticmethod
    def public_case(row):
        """脱敏后的公共行为案例：只回传受控行为结论和受控原因，不含任何自由文本。"""
        decision = row.get('decision') or ''
        if decision not in ('speak', 'silent'):
            decision = ''
        return {
            'id': '',
            'ts': 0,
            'kind': '',
            'session_key': '',
            'sender': '',
            'trigger': public_trigger(row.get('trigger')),
            'reply': '',
            'correction': '',
            'context': [],
            'decision': decision,
            'note': public_reason(row.get('public_note')),
            'public': 1,
            'desensitized': True,
        }

    def _public_rows(self, trigger=''):
        """公共案例池独立查询，不受同会话最近 200 条窗口限制。"""
        sql = ("SELECT * FROM replies WHERE decision IN ('speak', 'silent') AND public = 1")
        args = []
        if trigger:
            sql += ' AND trigger = ?'
            args.append(str(trigger))
        sql += ' ORDER BY ts DESC, id DESC'
        with self._read() as conn:
            rows = [self._row(r) for r in conn.execute(sql, args).fetchall()]
        rows = [r for r in rows
                if not (r.get('decision') == 'speak'
                        and str(r.get('correction') or '').strip() == str(r.get('reply') or '').strip())]
        labeled = [r for r in rows if public_reason(r.get('public_note'))]
        return labeled or rows

    def samples(self, kind='', key='', limit=2, prefer='', trigger='', public_only=False,
                cross_group=None):
        """few-shot 样例：确定性取最近的，过滤掉「改了等于没改」的空样本。

        以前是 random.sample——同一窗口每次注入的样例都不同，做单变量对比时是硬伤。
        wrong_target（对象错）不进这个池子：它该学的是「回对人」，不是「别说话」。
        prefer='speak' 时只取该接的样例（@ 场景用）。

        public_only=True（persona 模型注入默认开启，或配置 reviews.cross_group_mode='public'）：
        同会话优先保留原始样例；需要跨会话回退时只使用人工批准(public=1)并脱敏的公共行为案例。
        public_only=False 保留旧兼容行为（其他会话回退全局池）。
        """
        if cross_group is not None and public_only is False:
            public_only = (str(cross_group) == 'public')
        limit = max(0, min(5, int(limit or 0)))
        if not limit:
            return []
        same = []
        if public_only:
            # 模型安全路径：先按当前会话查询，再独立查询公共池，避免全局 200 条窗口
            # 和其他会话标注把本会话样本挤掉。
            with self._read() as conn:
                same_rows = conn.execute(
                    "SELECT * FROM replies WHERE kind = ? AND session_key = ? "
                    "AND decision IN ('speak', 'silent') ORDER BY ts DESC, id DESC LIMIT 200",
                    (kind, str(key))).fetchall()
            same = [self._row(r) for r in same_rows]
        else:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT * FROM replies WHERE decision IN ('speak', 'silent') "
                    'ORDER BY ts DESC, id DESC LIMIT 200').fetchall()
            rows = [self._row(r) for r in rows]
            same = [r for r in rows if r.get('kind') == kind and str(r.get('session_key')) == str(key)]
        def _clean(rows):
            rows = [r for r in rows
                    if not (r.get('decision') == 'speak'
                            and str(r.get('correction') or '').strip() == str(r.get('reply') or '').strip())]
            if trigger:
                same_trigger = [r for r in rows if str(r.get('trigger') or '') == str(trigger)]
                rows = same_trigger or rows
            labeled = [r for r in rows if str(r.get('note') or '').strip()]
            return labeled or rows
        same = _clean(same)
        if same:
            pool = same
        elif public_only:
            shared = self._public_rows(trigger=trigger)
            if trigger and not shared:
                shared = self._public_rows()
            pool = [self.public_case(r) for r in shared]
        else:
            rows = _clean(rows)
            if trigger:
                same_trigger = [r for r in rows if str(r.get('trigger') or '') == str(trigger)]
                rows = same_trigger or rows
            pool = rows
        if prefer == 'speak':
            speak = [r for r in pool if r.get('decision') == 'speak']
            if speak:
                pool = speak
        return pool[:limit]

    def pending_since(self, ts, limit=200):
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM replies WHERE decision='' AND ts >= ? ORDER BY ts ASC LIMIT ?",
                (float(ts), int(limit))).fetchall()
        return [self._row(r) for r in rows]

    def bulk(self, ids, decision, note=''):
        allowed = ('speak', 'silent', 'wrong_target')
        decision = str(decision or '').strip()
        if decision not in allowed:
            return 0
        done = 0
        for rid in [str(x) for x in (ids or []) if str(x).strip()][:500]:
            if self.revise(rid, decision, '', note):
                done += 1
        return done

    def export(self):
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM replies WHERE decision != '' ORDER BY ts ASC").fetchall()
        out = []
        for row in rows:
            item = self._row(row)
            out.append({
                'id': item['id'],
                'ts': item['ts'],
                'kind': item['kind'],
                'session_key': item['session_key'],
                'sender': item['sender'],
                'trigger': item['trigger'],
                'context': item['context'],
                'decision': item['decision'],
                'original': item['reply'],
                'approved': item['correction'],
                'note': item['note'],
                'snapshot': item.get('snapshot') or {},
            })
        return out


PLUGIN = ReplyReviews
