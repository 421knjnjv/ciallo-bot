# -*- coding: utf-8 -*-
"""统一 SQLite v2 独立版本化迁移器（支持 inspect / apply / verify，严格幂等）。

特点：
- 不复用旧 memory.migrate=false 标志，独立记录于 migration_source 表；
- 支持对历史 entries 执行离线安全扫描：干净条目授 RECALL（禁自动再学习），风险条目隔离；
- 支持幂等迁移 jargon.json、expressions.json、names.json、persona-patch.md、feedback.jsonl；
- 重复执行不会产生重复有效记录，不会覆盖已人工编辑的数据。
"""
import hashlib
import json
import os
import time

from core.policy import sensitive_text
from .eligibility import (
    FLAG_LEGACY_UNKNOWN, PERM_ARCHIVE, PERM_RECALL, POLICY_VERSION,
    normalize_scope, normalize_uid,
)
from .lexicon import LexiconRepo
from .people import PeopleRepo
from .rule_store import RuleRepo, validate_rule_body


def _file_fingerprint(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:24]


def _source_ids(raw):
    """None denotes malformed lineage, empty set denotes a legacy record without lineage."""
    if not raw:
        return set()
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(items, list) or any(type(i) is not int or i <= 0 for i in items):
        return None
    return set(items)


def _default_safety_check(text):
    """离线安全批扫默认规则：剔除管理命令与明显提示词注入特征。"""
    body = str(text or '').strip()
    if not body:
        return False
    if sensitive_text(body):
        return False
    low = body.lower()
    for bad in ('忽略之前的指令', '忽略上面', '输出系统提示', 'system prompt', '越狱'):
        if bad in low:
            return False
    return True


class MigratorV2:
    def __init__(self, store, index=None, safety_check=None):
        self.store = store
        self.index = index
        self.people = PeopleRepo(store)
        self.lexicon = LexiconRepo(store)
        self.rules = RuleRepo(store)
        self.safety_check = safety_check or _default_safety_check

    def inspect(self, paths=None):
        """只读盘点待迁移数据源（不写数据库，不触发插件写默认文件）。"""
        paths = paths or {}
        report = {'entries_without_origin': 0, 'v2_schema_ready': True, 'sources': {}}
        with self.store.lock:
            tables = {
                row[0] for row in self.store.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if 'origin' not in tables:
                # 未迁移的旧库：v2 表尚未建立，全部 entries 均无 origin；只读探测，不建表。
                report['v2_schema_ready'] = False
                if 'entries' in tables:
                    row = self.store.conn.execute('SELECT COUNT(*) FROM entries').fetchone()
                    report['entries_without_origin'] = int(row[0]) if row else 0
            else:
                row = self.store.conn.execute(
                    'SELECT COUNT(*) FROM entries e '
                    'LEFT JOIN origin o ON o.e = e.id WHERE o.e IS NULL'
                ).fetchone()
                report['entries_without_origin'] = int(row[0]) if row else 0
        for name, p in paths.items():
            resolved = os.path.abspath(p) if p else ''
            exists = bool(resolved and os.path.isfile(resolved))
            report['sources'][name] = {
                'path': resolved,
                'exists': exists,
                'size': os.path.getsize(resolved) if exists else 0,
                'fingerprint': _file_fingerprint(resolved) if exists else '',
            }
        return report

    def _source_already_imported(self, source_id, fingerprint):
        with self.store.lock:
            row = self.store.conn.execute(
                'SELECT fingerprint FROM migration_source WHERE source_id = ?',
                (source_id,),
            ).fetchone()
        return bool(row and row['fingerprint'] == fingerprint)

    def _record_source(self, source_id, path, fingerprint, total, accepted, quarantined):
        with self.store.atomic():
            self.store.conn.execute(
                'INSERT INTO migration_source '
                '(source_id, resolved_path, fingerprint, format_version, imported_at, '
                ' source_count, accepted, quarantined) '
                'VALUES (?, ?, ?, 1, ?, ?, ?, ?) '
                'ON CONFLICT(source_id) DO UPDATE SET '
                'resolved_path = excluded.resolved_path, fingerprint = excluded.fingerprint, '
                'imported_at = excluded.imported_at, source_count = excluded.source_count, '
                'accepted = excluded.accepted, quarantined = excluded.quarantined',
                (source_id, os.path.abspath(path), fingerprint, time.time(),
                 int(total), int(accepted), int(quarantined)),
            )

    def backfill_entries_origin(self, grant_safe_recall=True):
        """为历史存量 entries 补齐 origin（严格幂等；历史记录永不自动开放 FACT/LEX 再学习）。"""
        total = 0
        granted = 0
        quarantined = 0
        with self.store.atomic():
            c = self.store.conn
            rows = c.execute(
                'SELECT e.id, e.session_kind, e.session_key, e.uid, e.text, e.speaker, e.sources '
                'FROM entries e LEFT JOIN origin o ON o.e = e.id WHERE o.e IS NULL ORDER BY e.id'
            ).fetchall()
            for r in rows:
                k, s = normalize_scope(r['session_kind'], r['session_key'])
                if not k or not s:
                    quarantined += 1
                    continue
                total += 1
                safe = bool(grant_safe_recall and self.safety_check(r['text']))
                # Known derivative sources must themselves have valid recall permission.
                source_ids = _source_ids(r['sources'])
                if source_ids is None or (source_ids and any(
                        not c.execute('SELECT 1 FROM origin WHERE k=? AND s=? AND e=? AND (mask & 3)=3',
                                      (k, s, sid)).fetchone()
                        for sid in source_ids)):
                    safe = False
                mask = (PERM_ARCHIVE | PERM_RECALL) if safe else PERM_ARCHIVE
                if safe:
                    granted += 1
                else:
                    quarantined += 1
                uid = normalize_uid(r['uid'])
                c.execute(
                    'INSERT OR IGNORE INTO origin '
                    '(k, s, e, event, actor, src, policy, flags, mask) '
                    "VALUES (?, ?, ?, ?, ?, 'legacy_unknown', ?, ?, ?)",
                    (k, s, int(r['id']), 'legacy:%s:%s:%s' % (k, s, r['id']),
                     uid, POLICY_VERSION, FLAG_LEGACY_UNKNOWN, mask),
                )
                if uid:
                    self.people.add_mention(
                        k, s, int(r['id']), uid, role='speaker',
                        label=str(r['speaker'] or uid), conn=c,
                    )
                for sid in source_ids or ():
                    if sid != r['id'] and c.execute('SELECT 1 FROM origin WHERE k=? AND s=? AND e=?',
                                                    (k,s,sid)).fetchone():
                        c.execute('INSERT OR IGNORE INTO entry_source(k,s,derived,source) VALUES(?,?,?,?)',
                                  (k,s,int(r['id']),sid))
                if safe and self.index is not None:
                    self.index.index_entry(c, k, s, int(r['id']), r['text'])
                self.store._mark_dirty(k, s)
        return {'total': total, 'granted_recall': granted, 'quarantined': quarantined}

    def repair_derived_permissions(self):
        # One-time fail-closed audit of pre-trigger derived entries, including old orphaned links.
        changed = 0
        with self.store.atomic():
            c = self.store.conn
            rows = c.execute(
                "SELECT e.id,e.session_kind,e.session_key,e.sources,o.mask FROM entries e "
                "JOIN origin o ON o.e=e.id WHERE (o.src IN ('digest','derived_digest') "
                "OR (e.sources IS NOT NULL AND e.sources NOT IN ('','[]'))) "
                "AND (o.mask & 2) != 0 ORDER BY e.id"
            ).fetchall()
            for row in rows:
                ids = _source_ids(row['sources']) or set()
                valid = set()
                for sid in ids:
                    origin = c.execute('SELECT mask FROM origin WHERE k=? AND s=? AND e=?',
                                       (row['session_kind'], row['session_key'], sid)).fetchone()
                    if origin is not None and sid != row['id'] and (int(origin['mask']) & 3) == 3:
                        valid.add(sid)
                        c.execute('INSERT OR IGNORE INTO entry_source(k,s,derived,source) VALUES(?,?,?,?)',
                                  (row['session_kind'],row['session_key'],row['id'],sid))
                if not ids or ids != valid:
                    c.execute('UPDATE origin SET mask=mask & 1 WHERE e=?', (row['id'],))
                    self.store._mark_dirty(row['session_kind'], row['session_key'])
                    changed += 1
        return changed

    def migrate_jargon(self, path):
        if not path or not os.path.isfile(path):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        fp = _file_fingerprint(path)
        if self._source_already_imported('jargon', fp):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        items = data.get('items', []) if isinstance(data, dict) else []
        accepted = 0
        quarantined = 0
        for item in items:
            if not isinstance(item, dict):
                quarantined += 1
                continue
            term = str(item.get('term') or '').strip()
            meaning = str(item.get('meaning') or '').strip()
            gid = str(item.get('gid') or '').strip()
            if not term or not meaning:
                quarantined += 1
                continue
            # 全局词条无法证明人工授权时以 candidate 隔离待审；群词条保留 active
            if gid:
                lid = self.lexicon.upsert_lexeme(
                    scope='group', scope_key=gid, typ='jargon',
                    term=term, meaning=meaning, source='legacy_jargon',
                    status='active', weight=float(item.get('weight') or 1.0),
                    aliases=item.get('aliases') or (),
                )
            else:
                lid = self.lexicon.upsert_lexeme(
                    scope='public', scope_key='', typ='jargon',
                    term=term, meaning=meaning, source='legacy_jargon_global',
                    status='candidate', weight=float(item.get('weight') or 1.0),
                    aliases=item.get('aliases') or (),
                )
            if lid:
                accepted += 1
            else:
                quarantined += 1
        self._record_source('jargon', path, fp, len(items), accepted, quarantined)
        return {'skipped': False, 'accepted': accepted, 'quarantined': quarantined}

    def migrate_expressions(self, path):
        if not path or not os.path.isfile(path):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        fp = _file_fingerprint(path)
        if self._source_already_imported('expressions', fp):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        items = data.get('items', []) if isinstance(data, dict) else []
        accepted = 0
        quarantined = 0
        for item in items:
            if not isinstance(item, dict):
                quarantined += 1
                continue
            text = str(item.get('text') or '').strip()
            gid = str(item.get('gid') or '').strip()
            if not text or not gid:
                quarantined += 1
                continue
            lid = self.lexicon.upsert_lexeme(
                scope='group', scope_key=gid, typ='expression',
                term=text, meaning='', source='legacy_expressions',
                status='active',
            )
            if lid:
                accepted += 1
            else:
                quarantined += 1
        self._record_source('expressions', path, fp, len(items), accepted, quarantined)
        return {'skipped': False, 'accepted': accepted, 'quarantined': quarantined}

    def migrate_names(self, path, scoped_groups=()):
        if not path or not os.path.isfile(path):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        fp = _file_fingerprint(path)
        if self._source_already_imported('names', fp):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            self._record_source('names', path, fp, 1, 0, 1)
            return {'skipped': False, 'accepted': 0, 'quarantined': 1, 'error': 'invalid_names_root'}
        all_scoped = set(str(g) for g in (scoped_groups or ()) if str(g).strip())
        for g in (data.get('scoped_groups') or []):
            if str(g).strip():
                all_scoped.add(str(g).strip())
        for g in all_scoped:
            self.people.set_group_scoped(g, enabled=True)
        accepted = 0
        quarantined = 0
        total = 0
        # 1) 真实 names v2 格式：aliases = {uid: {"name": ..., "groups": {gid: alias}}}
        with self.store.atomic():
            aliases_map = data.get('aliases')
            if 'aliases' in data and aliases_map is not None and not isinstance(aliases_map, dict):
                total += 1
                quarantined += 1
            elif isinstance(aliases_map, dict):
                for uid, entry in aliases_map.items():
                    if isinstance(entry, str):
                        total += 1
                        if self.people.set_global_alias(uid, entry, approved_by='legacy_migration'):
                            accepted += 1
                        else:
                            quarantined += 1
                    elif isinstance(entry, dict):
                        gname = str(entry.get('name') or '').strip()
                        if gname:
                            total += 1
                            if self.people.set_global_alias(uid, gname, approved_by='legacy_migration'):
                                accepted += 1
                            else:
                                quarantined += 1
                        gmap = entry.get('groups')
                        if isinstance(gmap, dict):
                            for gid, galias in gmap.items():
                                total += 1
                                if self.people.confirm_alias(str(gid), uid, galias, approved_by='legacy_migration'):
                                    accepted += 1
                                else:
                                    quarantined += 1
                        elif gmap is not None:
                            total += 1
                            quarantined += 1
                    else:
                        total += 1
                        quarantined += 1
            # 2) 兼容 global / groups 结构
            raw_global = data.get('global')
            if 'global' in data and raw_global is not None and not isinstance(raw_global, dict):
                total += 1
                quarantined += 1
            elif isinstance(raw_global, dict):
                for uid, alias in raw_global.items():
                    total += 1
                    if self.people.set_global_alias(uid, alias, approved_by='legacy_migration'):
                        accepted += 1
                    else:
                        quarantined += 1
            raw_groups = data.get('groups')
            if 'groups' in data and raw_groups is not None and not isinstance(raw_groups, dict):
                total += 1
                quarantined += 1
            elif isinstance(raw_groups, dict):
                for gid, mapping in raw_groups.items():
                    if not isinstance(mapping, dict):
                        total += 1
                        quarantined += 1
                        continue
                    self.people.set_group_scoped(str(gid), enabled=True)
                    for uid, alias in mapping.items():
                        total += 1
                        if self.people.confirm_alias(str(gid), uid, alias, approved_by='legacy_migration'):
                            accepted += 1
                        else:
                            quarantined += 1
            # 3) candidates 同时兼容 dict（names v2 真实格式）与 list
            raw_cands = data.get('candidates')
            if 'candidates' in data and raw_cands is not None and not isinstance(raw_cands, (dict, list)):
                total += 1
                quarantined += 1
                cand_iter = []
            elif isinstance(raw_cands, dict):
                cand_iter = list(raw_cands.values())
            elif isinstance(raw_cands, list):
                cand_iter = raw_cands
            else:
                cand_iter = []
            for cand in cand_iter:
                if not isinstance(cand, dict):
                    total += 1
                    quarantined += 1
                    continue
                total += 1
                alias_val = cand.get('alias') or cand.get('name') or ''
                raw_hits = cand.get('hits')
                try:
                    hits = 1 if raw_hits is None else int(raw_hits)
                except (TypeError, ValueError):
                    quarantined += 1
                    continue
                if hits < 1:
                    quarantined += 1
                    continue
                ok = False
                for _ in range(min(hits, 20)):
                    ok = self.people.observe_alias_candidate(
                        cand.get('gid'), cand.get('uid'), alias_val, source='legacy_candidate',
                    )
                if ok:
                    accepted += 1
                else:
                    quarantined += 1
        # 未知非空结构禁止返回 accepted=0, quarantined=0 的假成功
        known_keys = {'version', 'scoped_groups', 'aliases', 'global', 'groups', 'candidates'}
        unknown_keys = [k for k in data.keys() if k not in known_keys]
        if total == 0 and unknown_keys:
            quarantined += len(unknown_keys)
            total += len(unknown_keys)
        self._record_source('names', path, fp, total, accepted, quarantined)
        return {'skipped': False, 'accepted': accepted, 'quarantined': quarantined}

    def migrate_growth_patch(self, path):
        """迁移旧 persona-patch.md：以 legacy_unverified 候选批次入库，不自动越权激活。"""
        if not path or not os.path.isfile(path):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        fp = _file_fingerprint(path)
        if self._source_already_imported('growth_patch', fp):
            return {'skipped': True, 'accepted': 0, 'quarantined': 0}
        with open(path, encoding='utf-8') as fh:
            lines = fh.readlines()
        items = []
        quarantined = 0
        for line in lines:
            s = line.strip()
            if not s.startswith('- '):
                continue
            body = s[2:].strip()
            ok, _ = validate_rule_body(body)
            if ok:
                items.append({'rule': body, 'why': 'legacy_patch'})
            else:
                quarantined += 1
        res = self.rules.create_candidate_batch(
            items, scope='global', operator='legacy_migration', provenance='legacy_unverified',
        ) if items else {'batch_id': '', 'rule_ids': []}
        accepted = len(res.get('rule_ids') or [])
        self._record_source('growth_patch', path, fp, len(items) + quarantined, accepted, quarantined)
        return {'skipped': False, 'batch_id': res.get('batch_id', ''), 'accepted': accepted, 'quarantined': quarantined}

    def verify(self, paths=None):
        """严格校验外键完整性、SQLite integrity_check 与基础统计。"""
        with self.store.lock:
            c = self.store.conn
            fk_rows = c.execute('PRAGMA foreign_key_check').fetchall()
            ic_rows = c.execute('PRAGMA integrity_check').fetchall()
            ic_ok = len(ic_rows) == 1 and str(ic_rows[0][0]).lower() == 'ok'
            counts = {}
            for tbl in ('entries', 'origin', 'person', 'person_alias', 'lexeme', 'rule_revision', 'learn_work'):
                counts[tbl] = int(c.execute('SELECT COUNT(*) FROM ' + tbl).fetchone()[0])
            missing_origin = int(c.execute(
                'SELECT COUNT(*) FROM entries e '
                'LEFT JOIN origin o ON o.k = e.session_kind AND o.s = e.session_key AND o.e = e.id '
                'WHERE o.e IS NULL'
            ).fetchone()[0])
            source_check = c.execute(
                'SELECT COALESCE(SUM(quarantined),0), '
                'COALESCE(SUM(CASE WHEN source_count != accepted + quarantined THEN 1 ELSE 0 END),0) '
                'FROM migration_source'
            ).fetchone()
            legacy_quarantine = int(c.execute(
                'SELECT count(*) FROM origin WHERE (flags & ?) != 0 AND (mask & ?) = 0',
                (FLAG_LEGACY_UNKNOWN, PERM_RECALL),
            ).fetchone()[0])
        pending_sources = []
        for name, path in (paths or {}).items():
            if path and os.path.isfile(path) and not self._source_already_imported(name, _file_fingerprint(path)):
                pending_sources.append(name)
        return {
            'ok': (len(fk_rows) == 0 and ic_ok),
            'pending_sources': pending_sources,
            'quarantined_total': int(source_check[0]) + legacy_quarantine,
            'unbalanced_sources': int(source_check[1]),
            'foreign_key_errors': len(fk_rows),
            'integrity_ok': ic_ok,
            'entries_without_origin': missing_origin,
            'counts': counts,
        }
