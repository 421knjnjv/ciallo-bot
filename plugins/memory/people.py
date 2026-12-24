# -*- coding: utf-8 -*-
"""人物身份、消息关系与称呼仓储（(k, s, uid) 唯一身份，称呼激活强制人工确认）。"""
import re
import time

from .eligibility import normalize_scope, normalize_uid

_WS_RE = re.compile(r'\s+')


def alias_key_of(text):
    return _WS_RE.sub('', str(text or '')).casefold()


class PeopleRepo:
    def __init__(self, store):
        self.store = store

    def upsert_person(self, kind, key, uid, label, conn=None):
        """按 (k, s, uid) 维护人物显示名；改名只更新 label，绝不合并不同 UID。"""
        k, s = normalize_scope(kind, key)
        u = normalize_uid(uid)
        if not k or not s or not u:
            return False
        lbl = str(label or u).strip()[:40] or u

        def _do(c):
            c.execute(
                'INSERT INTO person (k, s, uid, label) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(k, s, uid) DO UPDATE SET label = excluded.label',
                (k, s, u, lbl),
            )
            return True

        if conn is not None:
            return _do(conn)
        with self.store.atomic():
            return _do(self.store.conn)

    def add_mention(self, kind, key, entry_id, uid, role='speaker', label='', conn=None):
        k, s = normalize_scope(kind, key)
        u = normalize_uid(uid)
        if not k or not s or not u or role not in ('speaker', 'subject', 'at'):
            return False

        def _do(c):
            self.upsert_person(k, s, u, label or u, conn=c)
            c.execute(
                'INSERT OR IGNORE INTO mention (k, s, e, uid, role) VALUES (?, ?, ?, ?, ?)',
                (k, s, int(entry_id), u, role),
            )
            return True

        if conn is not None:
            return _do(conn)
        with self.store.atomic():
            return _do(self.store.conn)

    # ---------- 作用群与称呼管理 ----------
    def set_group_scoped(self, gid, enabled=True):
        g = str(gid or '').strip()
        if not g:
            return False
        with self.store.atomic():
            self.store.conn.execute(
                'INSERT INTO name_scope (gid, enabled, version) VALUES (?, ?, 1) '
                'ON CONFLICT(gid) DO UPDATE SET enabled = excluded.enabled, version = version + 1',
                (g, 1 if enabled else 0),
            )
        return True

    def is_group_scoped(self, gid):
        g = str(gid or '').strip()
        if not g:
            return False
        with self.store.lock:
            row = self.store.conn.execute(
                'SELECT enabled FROM name_scope WHERE gid = ?', (g,)
            ).fetchone()
        return bool(row and int(row['enabled']) == 1)

    def observe_alias_candidate(self, gid, uid, alias, source='chat', label='', now=None):
        """观察称呼候选：只写 candidate，绝不自动激活。"""
        g = str(gid or '').strip()
        u = normalize_uid(uid)
        text = str(alias or '').strip()[:16]
        akey = alias_key_of(text)
        if not g or not u or not akey:
            return False
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            c = self.store.conn
            self.upsert_person('group', g, u, label or text, conn=c)
            row = c.execute(
                'SELECT id, status FROM person_alias '
                "WHERE k = 'group' AND s = ? AND uid = ? AND alias_key = ?",
                (g, u, akey),
            ).fetchone()
            if row:
                if row['status'] in ('rejected', 'active'):
                    return False
                c.execute(
                    'UPDATE person_alias SET hits = hits + 1, last_seen = ?, version = version + 1 '
                    'WHERE id = ?',
                    (ts, row['id']),
                )
            else:
                c.execute(
                    'INSERT INTO person_alias '
                    "(k, s, uid, alias, alias_key, status, source, hits, first_seen, last_seen, version) "
                    "VALUES ('group', ?, ?, ?, ?, 'candidate', ?, 1, ?, ?, 1)",
                    (g, u, text, akey, str(source or 'chat')[:32], ts, ts),
                )
        return True

    def confirm_alias(self, gid, uid, alias, approved_by='owner', now=None):
        """人工确认群称呼：同群同 UID 仅保留一条 active，旧 active 退为 retired。"""
        g = str(gid or '').strip()
        u = normalize_uid(uid)
        text = str(alias or '').strip()[:16]
        akey = alias_key_of(text)
        if not g or not u or not akey or not approved_by:
            return False
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            c = self.store.conn
            self.upsert_person('group', g, u, text, conn=c)
            c.execute(
                "UPDATE person_alias SET status = 'retired', version = version + 1 "
                "WHERE k = 'group' AND s = ? AND uid = ? AND status = 'active' AND alias_key <> ?",
                (g, u, akey),
            )
            c.execute(
                'INSERT INTO person_alias '
                "(k, s, uid, alias, alias_key, status, source, hits, first_seen, last_seen, "
                ' approved_by, approved_at, version) '
                "VALUES ('group', ?, ?, ?, ?, 'active', 'manual', 1, ?, ?, ?, ?, 1) "
                'ON CONFLICT(k, s, uid, alias_key) DO UPDATE SET '
                " alias = excluded.alias, status = 'active', approved_by = excluded.approved_by, "
                ' approved_at = excluded.approved_at, last_seen = excluded.last_seen, '
                ' version = version + 1',
                (g, u, text, akey, ts, ts, str(approved_by), ts),
            )
        return True

    def dismiss_alias(self, gid, uid, alias):
        g = str(gid or '').strip()
        u = normalize_uid(uid)
        akey = alias_key_of(alias)
        if not g or not u or not akey:
            return False
        with self.store.atomic():
            cur = self.store.conn.execute(
                "UPDATE person_alias SET status = 'rejected', version = version + 1 "
                "WHERE k = 'group' AND s = ? AND uid = ? AND alias_key = ?",
                (g, u, akey),
            )
            return cur.rowcount > 0

    def set_global_alias(self, uid, alias, approved_by='owner', now=None):
        u = normalize_uid(uid)
        text = str(alias or '').strip()[:16]
        akey = alias_key_of(text)
        if not u or not akey or not approved_by:
            return False
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            self.store.conn.execute(
                'INSERT INTO global_alias (uid, alias, alias_key, approved_by, approved_at, version) '
                'VALUES (?, ?, ?, ?, ?, 1) '
                'ON CONFLICT(uid) DO UPDATE SET alias = excluded.alias, alias_key = excluded.alias_key, '
                'approved_by = excluded.approved_by, approved_at = excluded.approved_at, version = version + 1',
                (u, text, akey, str(approved_by), ts),
            )
        return True

    def resolve_name(self, gid, uid, fallback='', owner_uid=''):
        """按优先级解析群内称呼：主人固定称呼 > 本群 active > (作用群且本群存在该人)全局称呼 > fallback。"""
        u = normalize_uid(uid)
        owner = normalize_uid(owner_uid)
        if u and owner and u == owner:
            return '主人'
        g = str(gid or '').strip()
        if not g or not u or not self.is_group_scoped(g):
            return str(fallback or '')
        with self.store.lock:
            c = self.store.conn
            row = c.execute(
                "SELECT alias FROM person_alias WHERE k = 'group' AND s = ? AND uid = ? AND status = 'active'",
                (g, u),
            ).fetchone()
            if row:
                return row['alias']
            # 全局回退必须证明本群有该 UID 的可信人物记录
            exists = c.execute(
                "SELECT 1 FROM person WHERE k = 'group' AND s = ? AND uid = ?", (g, u)
            ).fetchone()
            if exists:
                grow = c.execute('SELECT alias FROM global_alias WHERE uid = ?', (u,)).fetchone()
                if grow:
                    return grow['alias']
        return str(fallback or '')

    def lookup_uids_by_alias(self, gid, alias):
        """在指定群内反查已确认称呼对应的 UID 列表。

        返回 {'status': 'unique'|'ambiguous'|'none', 'uids': [...]}。
        命中多个 UID 时明确返回 ambiguous，绝不猜测。
        """
        g = str(gid or '').strip()
        akey = alias_key_of(alias)
        if not g or not akey:
            return {'status': 'none', 'uids': []}
        with self.store.lock:
            c = self.store.conn
            rows = c.execute(
                "SELECT DISTINCT uid FROM person_alias "
                "WHERE k = 'group' AND s = ? AND alias_key = ? AND status = 'active'",
                (g, akey),
            ).fetchall()
            uids = [r['uid'] for r in rows]
            if not uids and self.is_group_scoped(g):
                # 仅限已在本群登记的 person 才允许全局称呼回退
                grows = c.execute(
                    'SELECT DISTINCT ga.uid FROM global_alias ga '
                    "JOIN person p ON p.k = 'group' AND p.s = ? AND p.uid = ga.uid "
                    'WHERE ga.alias_key = ?',
                    (g, akey),
                ).fetchall()
                uids = [r['uid'] for r in grows]
        if len(uids) == 1:
            return {'status': 'unique', 'uids': uids}
        if len(uids) > 1:
            return {'status': 'ambiguous', 'uids': sorted(uids)}
        return {'status': 'none', 'uids': []}

    def list_aliases_in_group(self, gid, status='active'):
        g = str(gid or '').strip()
        if not g:
            return []
        with self.store.lock:
            rows = self.store.conn.execute(
                'SELECT id, uid, alias, alias_key, status, hits, approved_by, version '
                "FROM person_alias WHERE k = 'group' AND s = ? AND status = ? ORDER BY hits DESC, id ASC",
                (g, status),
            ).fetchall()
        return [dict(r) for r in rows]

    def entries_for_uid(self, kind, key, uid, limit=40):
        """按 (k, s, uid) 查同会话内关联的带 RECALL 权限条目 ID。"""
        k, s = normalize_scope(kind, key)
        u = normalize_uid(uid)
        if not k or not s or not u:
            return []
        from .eligibility import PERM_RECALL
        with self.store.lock:
            rows = self.store.conn.execute(
                'SELECT DISTINCT m.e AS id '
                'FROM mention m '
                'JOIN origin o ON o.k = m.k AND o.s = m.s AND o.e = m.e '
                'JOIN entries e ON e.id = m.e AND e.session_kind = m.k AND e.session_key = m.s '
                'WHERE m.k = ? AND m.s = ? AND m.uid = ? '
                'AND (o.mask & ?) <> 0 '
                "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                'ORDER BY e.created_at DESC, m.e DESC LIMIT ?',
                (k, s, u, PERM_RECALL, int(limit)),
            ).fetchall()
        return [int(r['id']) for r in rows]
