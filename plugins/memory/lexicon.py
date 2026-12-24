# -*- coding: utf-8 -*-
"""统一动态词库仓储（整合 jargon + expressions，保留群隔离、多日多人激活、乐观锁与衰减排序）。"""
import hashlib
import math
import re
import time

DAY_SEC = 86400.0
HALF_LIFE_DAYS = {
    'expression': 7.0,
    'jargon': 30.0,
}

# 默认激活门槛（自然发言跨日 + 跨人）
GRADUATION_RULES = {
    'expression': {'min_days': 2, 'min_actors': 2},
    'jargon': {'min_days': 3, 'min_actors': 2},
}

_WS_RE = re.compile(r'\s+')


def term_key_of(term):
    return _WS_RE.sub('', str(term or '')).casefold()


def sense_key_of(meaning):
    norm = _WS_RE.sub('', str(meaning or '')).casefold()
    if not norm:
        return 'default'
    return hashlib.sha1(norm.encode('utf-8')).hexdigest()[:12]


def actor_hash(gid, uid):
    """群内独立的不可逆发言人标识，仅用于多人数统计去重。"""
    raw = '%s:%s' % (str(gid or ''), str(uid or ''))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def decayed_weight(row, now=None):
    """W(t) = W0 * 2^(-dt / H)；pinned 永不衰减。"""
    w0 = float(row.get('weight') or 1.0)
    if int(row.get('pinned') or 0):
        return w0
    typ = row.get('typ') or 'jargon'
    half_days = HALF_LIFE_DAYS.get(typ, 30.0)
    now = time.time() if now is None else float(now)
    last = row.get('last_seen') or row.get('created_at') or now
    dt_days = max(0.0, (now - float(last)) / DAY_SEC)
    return w0 * (2.0 ** (-dt_days / half_days))


class LexiconRepo:
    def __init__(self, store):
        self.store = store

    def upsert_lexeme(self, *, scope='group', scope_key='', typ='jargon',
                      term='', meaning='', source='chat', status='candidate',
                      pinned=0, weight=1.0, approved_by=None, now=None,
                      sense_key=None, aliases=()):
        """写入或更新词条；公共词条若为 active 必须显式提供 approved_by。"""
        scope = 'public' if scope == 'public' else 'group'
        skey = '' if scope == 'public' else str(scope_key or '').strip()
        if scope == 'group' and not skey:
            return None
        if typ not in ('jargon', 'expression'):
            return None
        text = str(term or '').strip()
        tkey = term_key_of(text)
        if not tkey:
            return None
        if scope == 'public' and status == 'active' and not approved_by:
            status = 'candidate'
        m_text = str(meaning or '').strip()
        sense = str(sense_key or sense_key_of(m_text if typ == 'jargon' else 'default'))
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            c = self.store.conn
            row = c.execute(
                'SELECT id, status, pinned, weight, hits FROM lexeme '
                'WHERE scope = ? AND scope_key = ? AND typ = ? AND term_key = ? AND sense_key = ?',
                (scope, skey, typ, tkey, sense),
            ).fetchone()
            if row:
                lid = int(row['id'])
                new_status = row['status']
                if status == 'active' and (scope == 'group' or approved_by):
                    new_status = 'active'
                c.execute(
                    'UPDATE lexeme SET meaning = COALESCE(NULLIF(?, ""), meaning), '
                    'status = ?, pinned = MAX(pinned, ?), last_seen = ?, updated_at = ?, '
                    'hits = hits + 1, approved_by = COALESCE(?, approved_by), version = version + 1 '
                    'WHERE id = ?',
                    (m_text, new_status, int(bool(pinned)), ts, ts, approved_by, lid),
                )
            else:
                cur = c.execute(
                    'INSERT INTO lexeme '
                    '(scope, scope_key, typ, term, term_key, sense_key, meaning, source, status, '
                    ' pinned, weight, hits, created_at, last_seen, updated_at, approved_by, version) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 1)',
                    (scope, skey, typ, text, tkey, sense, m_text, str(source or 'chat'),
                     status, int(bool(pinned)), float(weight), ts, ts, ts, approved_by),
                )
                lid = int(cur.lastrowid)
            for al in (aliases or ()):
                at = str(al or '').strip()
                ak = term_key_of(at)
                if ak and ak != tkey:
                    c.execute(
                        'INSERT OR IGNORE INTO lexeme_alias (lexeme_id, alias_key, alias) VALUES (?, ?, ?)',
                        (lid, ak, at),
                    )
        return lid

    def record_natural_seen(self, lexeme_id, gid, uid, event_key, now=None):
        """记录自然用户发言中的词条复现，并在满足跨日跨人门槛时自动将群候选升为 active。

        禁止由被动检索或机器人自身回复调用。
        """
        g = str(gid or '').strip()
        ek = str(event_key or '').strip()
        if not g or not ek:
            return {'recorded': False, 'graduated': False}
        ts = time.time() if now is None else float(now)
        day = time.strftime('%Y-%m-%d', time.localtime(ts))
        akey = actor_hash(g, uid)
        with self.store.atomic():
            c = self.store.conn
            row = c.execute(
                'SELECT id, scope, scope_key, typ, status FROM lexeme WHERE id = ?',
                (int(lexeme_id),),
            ).fetchone()
            if not row or (row['scope'] == 'group' and row['scope_key'] != g):
                return {'recorded': False, 'graduated': False}
            cur = c.execute(
                'INSERT OR IGNORE INTO lexeme_seen (lexeme_id, gid, day, actor_key, event_key) '
                'VALUES (?, ?, ?, ?, ?)',
                (int(lexeme_id), g, day, akey, ek),
            )
            if cur.rowcount == 0:
                return {'recorded': False, 'graduated': False}
            c.execute(
                'UPDATE lexeme SET hits = hits + 1, last_seen = ?, updated_at = ?, version = version + 1 '
                'WHERE id = ?',
                (ts, ts, int(lexeme_id)),
            )
            graduated = False
            if row['scope'] == 'group' and row['status'] == 'candidate':
                rule = GRADUATION_RULES.get(row['typ'], {'min_days': 3, 'min_actors': 2})
                stats = c.execute(
                    'SELECT COUNT(DISTINCT day) AS d, COUNT(DISTINCT actor_key) AS a '
                    'FROM lexeme_seen WHERE lexeme_id = ? AND gid = ?',
                    (int(lexeme_id), g),
                ).fetchone()
                if int(stats['d']) >= rule['min_days'] and int(stats['a']) >= rule['min_actors']:
                    c.execute(
                        "UPDATE lexeme SET status = 'active', updated_at = ?, version = version + 1 "
                        'WHERE id = ?',
                        (ts, int(lexeme_id)),
                    )
                    graduated = True
        return {'recorded': True, 'graduated': graduated}

    def update_with_version(self, lexeme_id, expected_version, *, term=None, meaning=None,
                            status=None, pinned=None, weight=None, approved_by=None):
        """基于 id + version 乐观锁更新词条；版本不匹配返回 False。"""
        with self.store.atomic():
            c = self.store.conn
            row = c.execute('SELECT * FROM lexeme WHERE id = ?', (int(lexeme_id),)).fetchone()
            if not row or int(row['version']) != int(expected_version):
                return False
            new_scope = row['scope']
            new_status = status if status is not None else row['status']
            new_approved = approved_by if approved_by is not None else row['approved_by']
            if new_scope == 'public' and new_status == 'active' and not new_approved:
                return False
            new_term = str(term).strip() if term is not None else row['term']
            new_tkey = term_key_of(new_term)
            if not new_tkey:
                return False
            new_meaning = str(meaning).strip() if meaning is not None else row['meaning']
            new_pinned = int(bool(pinned)) if pinned is not None else int(row['pinned'])
            new_weight = float(weight) if weight is not None else float(row['weight'])
            c.execute(
                'UPDATE lexeme SET term = ?, term_key = ?, meaning = ?, status = ?, '
                'pinned = ?, weight = ?, approved_by = ?, updated_at = ?, version = version + 1 '
                'WHERE id = ? AND version = ?',
                (new_term, new_tkey, new_meaning, new_status, new_pinned, new_weight,
                 new_approved, time.time(), int(lexeme_id), int(expected_version)),
            )
            return c.execute('SELECT changes()').fetchone()[0] > 0

    def delete_with_version(self, lexeme_id, expected_version=None):
        with self.store.atomic():
            c = self.store.conn
            if expected_version is None:
                cur = c.execute('DELETE FROM lexeme WHERE id = ?', (int(lexeme_id),))
            else:
                cur = c.execute(
                    'DELETE FROM lexeme WHERE id = ? AND version = ?',
                    (int(lexeme_id), int(expected_version)),
                )
            return cur.rowcount > 0

    def active_for_group(self, gid, typ='jargon', include_public=True, limit=50, now=None):
        """按群返回有效词条（严格校验 scope，不泄露其他群词条），按衰减权重排序。"""
        g = str(gid or '').strip()
        if not g:
            return []
        with self.store.lock:
            c = self.store.conn
            if include_public and typ == 'jargon':
                rows = c.execute(
                    'SELECT * FROM lexeme '
                    "WHERE typ = ? AND status = 'active' "
                    "AND ((scope = 'group' AND scope_key = ?) OR (scope = 'public' AND approved_by IS NOT NULL))",
                    (typ, g),
                ).fetchall()
            else:
                rows = c.execute(
                    'SELECT * FROM lexeme '
                    "WHERE typ = ? AND status = 'active' AND scope = 'group' AND scope_key = ?",
                    (typ, g),
                ).fetchall()
        items = [dict(r) for r in rows]
        # 同群词条优先于公共词条，再按衰减权重排序
        items.sort(
            key=lambda x: (
                1 if x['scope'] == 'group' else 0,
                1 if x['pinned'] else 0,
                decayed_weight(x, now=now),
                int(x['hits'] or 0),
            ),
            reverse=True,
        )
        return items[:int(limit)]

    def lookup(self, query, gid=None, include_public=True, now=None):
        """精确或子串查词：优先本群 active，再查已批准 public，绝不越群泄露。"""
        qkey = term_key_of(query)
        if not qkey:
            return []
        items = self.active_for_group(gid, typ='jargon', include_public=include_public, limit=200, now=now) if gid else []
        if not gid and include_public:
            with self.store.lock:
                rows = self.store.conn.execute(
                    "SELECT * FROM lexeme WHERE typ = 'jargon' AND status = 'active' "
                    "AND scope = 'public' AND approved_by IS NOT NULL"
                ).fetchall()
            items = [dict(r) for r in rows]
        matched = []
        for item in items:
            if item['term_key'] == qkey or (len(item['term_key']) >= 2 and item['term_key'] in qkey):
                matched.append(item)
        return matched

    def expand_query_terms(self, gid, query, max_terms=6):
        """检索前词库扩展：命中本群或公共有效 jargon 时，补入释义关键词（保守受限）。"""
        if not gid or not query:
            return []
        from .index import normalize_v1
        hits = self.lookup(query, gid=gid, include_public=True)
        out = []
        seen = set()
        for item in hits[:3]:
            # 只扩展短释义里的核心词，避免长句污染检索
            tokens, _ = normalize_v1(item.get('meaning') or '', max_tokens=4)
            for tok in tokens:
                if tok not in seen and len(out) < max_terms:
                    seen.add(tok)
                    out.append(tok)
        return out

    def archive_stale(self, min_weight=0.15, now=None):
        """后台归档长期无自然复现且衰减权重低于阈值的非 pinned 词条。"""
        now = time.time() if now is None else float(now)
        archived = 0
        with self.store.atomic():
            c = self.store.conn
            rows = c.execute(
                "SELECT * FROM lexeme WHERE status = 'active' AND pinned = 0"
            ).fetchall()
            for r in rows:
                item = dict(r)
                if decayed_weight(item, now=now) < float(min_weight):
                    c.execute(
                        "UPDATE lexeme SET status = 'archived', updated_at = ?, version = version + 1 "
                        'WHERE id = ?',
                        (now, item['id']),
                    )
                    archived += 1
        return archived
