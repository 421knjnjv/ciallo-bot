# -*- coding: utf-8 -*-
"""统一 SQLite v2 表结构定义（原地扩展 memory 数据库，不破坏既有 entries/ledger/journal_pending）。"""
import sqlite3
import time

SCHEMA_V2_VERSION = 2

SCHEMA_V2_DDL = (
    # 供复合外键引用的会话内唯一条目索引
    'CREATE UNIQUE INDEX IF NOT EXISTS entry_scope ON entries(session_kind, session_key, id)',

    # 1. 原文学习资格与来源（与 entries 严格同会话级联）
    'CREATE TABLE IF NOT EXISTS origin ('
    " k TEXT NOT NULL CHECK(k IN ('group', 'private')),"
    " s TEXT NOT NULL CHECK(s <> ''),"
    ' e INTEGER PRIMARY KEY,'
    ' event TEXT NOT NULL,'
    ' actor TEXT NOT NULL,'
    ' src TEXT NOT NULL,'
    ' policy INTEGER NOT NULL,'
    ' flags INTEGER NOT NULL,'
    ' mask INTEGER NOT NULL CHECK(mask BETWEEN 0 AND 31),'
    ' UNIQUE(k, s, event),'
    ' UNIQUE(k, s, e),'
    ' FOREIGN KEY(k, s, e) REFERENCES entries(session_kind, session_key, id) ON DELETE CASCADE)',

    # 2. 人物与消息关系（(k, s, uid) 为唯一身份，严禁按昵称合并 UID）
    'CREATE TABLE IF NOT EXISTS person ('
    " k TEXT NOT NULL CHECK(k IN ('group', 'private')),"
    " s TEXT NOT NULL CHECK(s <> ''),"
    " uid TEXT NOT NULL CHECK(uid <> '' AND uid NOT GLOB '*[^0-9]*' AND substr(uid, 1, 1) <> '0'),"
    ' label TEXT NOT NULL,'
    ' PRIMARY KEY(k, s, uid))',

    'CREATE TABLE IF NOT EXISTS mention ('
    ' k TEXT NOT NULL,'
    ' s TEXT NOT NULL,'
    ' e INTEGER NOT NULL,'
    ' uid TEXT NOT NULL,'
    " role TEXT NOT NULL CHECK(role IN ('speaker', 'subject', 'at')),"
    ' PRIMARY KEY(k, s, e, uid, role),'
    ' FOREIGN KEY(k, s, e) REFERENCES origin(k, s, e) ON DELETE CASCADE,'
    ' FOREIGN KEY(k, s, uid) REFERENCES person(k, s, uid) ON DELETE CASCADE)',
    'CREATE INDEX IF NOT EXISTS ix_mention_uid ON mention(k, s, uid, role, e)',

    # 3. 称呼表与作用群（替代 names.json；激活必须人工确认）
    'CREATE TABLE IF NOT EXISTS name_scope ('
    " gid TEXT PRIMARY KEY CHECK(gid <> ''),"
    ' enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),'
    ' version INTEGER NOT NULL DEFAULT 1)',

    'CREATE TABLE IF NOT EXISTS person_alias ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT,'
    " k TEXT NOT NULL CHECK(k = 'group'),"
    ' s TEXT NOT NULL,'
    ' uid TEXT NOT NULL,'
    ' alias TEXT NOT NULL,'
    " alias_key TEXT NOT NULL CHECK(alias_key <> ''),"
    " status TEXT NOT NULL CHECK(status IN ('candidate', 'active', 'rejected', 'retired')),"
    ' source TEXT NOT NULL,'
    ' hits INTEGER NOT NULL DEFAULT 0 CHECK(hits >= 0),'
    ' first_seen REAL,'
    ' last_seen REAL,'
    ' approved_by TEXT,'
    ' approved_at REAL,'
    ' version INTEGER NOT NULL DEFAULT 1,'
    ' UNIQUE(k, s, uid, alias_key),'
    " CHECK(status <> 'active' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)),"
    ' FOREIGN KEY(k, s, uid) REFERENCES person(k, s, uid) ON DELETE CASCADE)',
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_alias_active ON person_alias(k, s, uid) WHERE status = 'active'",
    'CREATE INDEX IF NOT EXISTS ix_alias_lookup ON person_alias(k, s, alias_key, status, uid)',

    'CREATE TABLE IF NOT EXISTS global_alias ('
    " uid TEXT PRIMARY KEY CHECK(uid <> '' AND uid NOT GLOB '*[^0-9]*' AND substr(uid, 1, 1) <> '0'),"
    ' alias TEXT NOT NULL,'
    ' alias_key TEXT NOT NULL,'
    ' approved_by TEXT NOT NULL,'
    ' approved_at REAL NOT NULL,'
    ' version INTEGER NOT NULL DEFAULT 1)',
    'CREATE INDEX IF NOT EXISTS ix_global_alias_lookup ON global_alias(alias_key, uid)',

    # 4. 统一动态词库（整合 jargon + expressions；公共激活必须人工批准）
    'CREATE TABLE IF NOT EXISTS lexeme ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT,'
    " scope TEXT NOT NULL CHECK(scope IN ('group', 'public')),"
    ' scope_key TEXT NOT NULL,'
    " typ TEXT NOT NULL CHECK(typ IN ('jargon', 'expression')),"
    ' term TEXT NOT NULL,'
    " term_key TEXT NOT NULL CHECK(term_key <> ''),"
    ' sense_key TEXT NOT NULL,'
    " meaning TEXT NOT NULL DEFAULT '',"
    ' source TEXT NOT NULL,'
    " status TEXT NOT NULL CHECK(status IN ('candidate', 'active', 'archived', 'rejected')),"
    ' pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),'
    ' weight REAL NOT NULL DEFAULT 1.0 CHECK(weight >= 0),'
    ' hits INTEGER NOT NULL DEFAULT 0 CHECK(hits >= 0),'
    ' created_at REAL,'
    ' last_seen REAL,'
    ' updated_at REAL NOT NULL,'
    ' approved_by TEXT,'
    ' version INTEGER NOT NULL DEFAULT 1,'
    ' UNIQUE(scope, scope_key, typ, term_key, sense_key),'
    " CHECK((scope = 'group' AND scope_key <> '') OR (scope = 'public' AND scope_key = '')),"
    " CHECK(scope <> 'public' OR status <> 'active' OR approved_by IS NOT NULL))",
    'CREATE INDEX IF NOT EXISTS ix_lexeme_serving ON lexeme(scope, scope_key, typ, status, term_key)',

    'CREATE TABLE IF NOT EXISTS lexeme_alias ('
    ' lexeme_id INTEGER NOT NULL,'
    ' alias_key TEXT NOT NULL,'
    ' alias TEXT NOT NULL,'
    ' PRIMARY KEY(lexeme_id, alias_key),'
    ' FOREIGN KEY(lexeme_id) REFERENCES lexeme(id) ON DELETE CASCADE)',
    'CREATE INDEX IF NOT EXISTS ix_lexeme_alias_rev ON lexeme_alias(alias_key, lexeme_id)',

    'CREATE TABLE IF NOT EXISTS lexeme_seen ('
    ' lexeme_id INTEGER NOT NULL,'
    ' gid TEXT NOT NULL,'
    ' day TEXT NOT NULL,'
    ' actor_key TEXT NOT NULL,'
    ' event_key TEXT NOT NULL,'
    ' PRIMARY KEY(lexeme_id, gid, event_key),'
    ' FOREIGN KEY(lexeme_id) REFERENCES lexeme(id) ON DELETE CASCADE)',
    'CREATE INDEX IF NOT EXISTS ix_lexeme_seen_days ON lexeme_seen(lexeme_id, gid, day, actor_key)',

    # 5. 摘要来源关系（同会话 DL3 -> DL2 溯源，禁止自引用）
    'CREATE TABLE IF NOT EXISTS entry_source ('
    ' k TEXT NOT NULL,'
    ' s TEXT NOT NULL,'
    ' derived INTEGER NOT NULL,'
    ' source INTEGER NOT NULL,'
    ' PRIMARY KEY(k, s, derived, source),'
    ' CHECK(derived <> source),'
    ' FOREIGN KEY(k, s, derived) REFERENCES origin(k, s, e) ON DELETE CASCADE,'
    ' FOREIGN KEY(k, s, source) REFERENCES origin(k, s, e) ON DELETE CASCADE)',
    'CREATE INDEX IF NOT EXISTS ix_entry_source_rev ON entry_source(k, s, source, derived)',

    # 6. 共享学习任务队列与租约
    'CREATE TABLE IF NOT EXISTS learn_work ('
    ' k TEXT NOT NULL,'
    ' s TEXT NOT NULL,'
    ' e INTEGER NOT NULL,'
    " task TEXT NOT NULL CHECK(task IN ('digest', 'jargon', 'expression', 'alias', 'correction')),"
    " state TEXT NOT NULL CHECK(state IN ('waiting', 'leased', 'done', 'retry', 'dead', 'revoked')),"
    ' policy INTEGER NOT NULL,'
    ' attempts INTEGER NOT NULL DEFAULT 0,'
    ' due_at REAL NOT NULL,'
    ' lease_id TEXT,'
    ' lease_until REAL,'
    ' last_error TEXT,'
    ' PRIMARY KEY(k, s, e, task),'
    ' FOREIGN KEY(k, s, e) REFERENCES origin(k, s, e) ON DELETE CASCADE)',
    'CREATE INDEX IF NOT EXISTS ix_learn_due ON learn_work(state, due_at, k, s, task, e)',
    'CREATE INDEX IF NOT EXISTS ix_learn_lease ON learn_work(state, lease_until)',

    'CREATE TABLE IF NOT EXISTS learn_batch ('
    ' id TEXT PRIMARY KEY,'
    ' k TEXT NOT NULL,'
    ' s TEXT NOT NULL,'
    ' tasks TEXT NOT NULL,'
    ' input_digest TEXT NOT NULL,'
    ' protocol INTEGER NOT NULL,'
    ' state TEXT NOT NULL,'
    ' started_at REAL NOT NULL,'
    ' finished_at REAL,'
    ' error_code TEXT)',

    'CREATE TABLE IF NOT EXISTS extraction_result ('
    ' batch_id TEXT NOT NULL,'
    ' task TEXT NOT NULL,'
    ' result_key TEXT NOT NULL,'
    ' target_id TEXT,'
    ' status TEXT NOT NULL,'
    ' PRIMARY KEY(batch_id, task, result_key),'
    ' FOREIGN KEY(batch_id) REFERENCES learn_batch(id) ON DELETE CASCADE)',

    # 7. 规则、主人纠错证据与整批版本回滚（整合 growth）
    'CREATE TABLE IF NOT EXISTS correction ('
    ' id TEXT PRIMARY KEY,'
    " k TEXT NOT NULL CHECK(k = 'private'),"
    ' s TEXT NOT NULL,'
    ' e INTEGER,'
    ' reply_rid TEXT,'
    ' evidence TEXT,'
    ' created_at REAL,'
    ' provenance TEXT NOT NULL,'
    ' FOREIGN KEY(k, s, e) REFERENCES origin(k, s, e))',

    'CREATE TABLE IF NOT EXISTS rule_batch ('
    ' id TEXT PRIMARY KEY,'
    ' previous_batch TEXT,'
    " state TEXT NOT NULL CHECK(state IN ('candidate', 'applied', 'reverted', 'legacy')),"
    ' operator TEXT,'
    ' created_at REAL NOT NULL,'
    ' approved_at REAL,'
    ' FOREIGN KEY(previous_batch) REFERENCES rule_batch(id))',

    'CREATE TABLE IF NOT EXISTS rule_revision ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT,'
    ' rule_key TEXT NOT NULL,'
    ' revision INTEGER NOT NULL,'
    ' batch_id TEXT NOT NULL,'
    ' scope TEXT NOT NULL,'
    ' body TEXT NOT NULL,'
    ' why TEXT,'
    " provenance TEXT NOT NULL CHECK(provenance IN ('verified', 'manual', 'legacy_unverified')),"
    " status TEXT NOT NULL CHECK(status IN ('candidate', 'active', 'retired', 'reverted')),"
    ' previous_id INTEGER,'
    ' approved_by TEXT,'
    ' created_at REAL,'
    ' UNIQUE(scope, rule_key, revision),'
    ' FOREIGN KEY(batch_id) REFERENCES rule_batch(id),'
    ' FOREIGN KEY(previous_id) REFERENCES rule_revision(id))',
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_rule_active ON rule_revision(scope, rule_key) WHERE status = 'active'",
    'CREATE INDEX IF NOT EXISTS ix_rule_serving ON rule_revision(scope, status, batch_id)',

    'CREATE TABLE IF NOT EXISTS rule_evidence ('
    ' rule_id INTEGER NOT NULL,'
    ' correction_id TEXT NOT NULL,'
    ' quote TEXT NOT NULL,'
    ' PRIMARY KEY(rule_id, correction_id),'
    ' FOREIGN KEY(rule_id) REFERENCES rule_revision(id),'
    ' FOREIGN KEY(correction_id) REFERENCES correction(id))',

    # 8. 反馈消费幂等记录（首版仅观察，不自动惩罚条目）
    'CREATE TABLE IF NOT EXISTS consumed_review ('
    ' event_id TEXT PRIMARY KEY,'
    ' rid TEXT NOT NULL,'
    ' revision INTEGER NOT NULL,'
    ' consumed_at REAL NOT NULL,'
    ' UNIQUE(rid, revision))',

    'CREATE TABLE IF NOT EXISTS feedback_effect ('
    ' rid TEXT NOT NULL,'
    ' item_type TEXT NOT NULL,'
    ' item_id TEXT NOT NULL,'
    ' item_version INTEGER NOT NULL,'
    ' review_revision INTEGER NOT NULL,'
    ' effect INTEGER NOT NULL CHECK(effect IN (-1, 0, 1)),'
    ' evidence_type TEXT NOT NULL,'
    ' operator TEXT NOT NULL,'
    ' updated_at REAL NOT NULL,'
    ' PRIMARY KEY(rid, item_type, item_id, item_version))',

    # 9. 迁移版本与来源幂等记录
    'CREATE TABLE IF NOT EXISTS schema_migration ('
    ' version INTEGER PRIMARY KEY,'
    ' checksum TEXT NOT NULL,'
    ' applied_at REAL NOT NULL,'
    ' app_version TEXT NOT NULL)',

    'CREATE TABLE IF NOT EXISTS migration_source ('
    ' source_id TEXT PRIMARY KEY,'
    ' resolved_path TEXT NOT NULL,'
    ' fingerprint TEXT NOT NULL,'
    ' format_version INTEGER NOT NULL DEFAULT 1,'
    ' imported_at REAL NOT NULL,'
    ' source_count INTEGER NOT NULL DEFAULT 0,'
    ' accepted INTEGER NOT NULL DEFAULT 0,'
    ' quarantined INTEGER NOT NULL DEFAULT 0)',
)


# Persist revocation in the same write transaction as the source change.
# The recursive CTE handles multi-hop descendants and cycles via UNION.
_REVOKE_DESCENDANTS = '''
    UPDATE origin SET mask = mask & 1
    WHERE k=OLD.k AND s=OLD.s AND e IN (
        WITH RECURSIVE descendants(e) AS (
            SELECT derived FROM entry_source WHERE k=OLD.k AND s=OLD.s AND source=OLD.e
            UNION
            SELECT es.derived FROM entry_source es JOIN descendants d ON es.source=d.e
            WHERE es.k=OLD.k AND es.s=OLD.s
        ) SELECT e FROM descendants
    ) AND (mask & 30) != 0;
    INSERT INTO meta(k,v) VALUES ('recall_acl_epoch','1')
        ON CONFLICT(k) DO UPDATE SET v=CAST(v AS INTEGER)+1;
'''
_REVOCATION_DDL = (
    "CREATE TRIGGER IF NOT EXISTS origin_revoke_descendants AFTER UPDATE OF mask ON origin "
    "WHEN (OLD.mask & 7 & ~NEW.mask) != 0 BEGIN " + _REVOKE_DESCENDANTS + " END",
    "CREATE TRIGGER IF NOT EXISTS origin_delete_descendants BEFORE DELETE ON origin "
    "BEGIN " + _REVOKE_DESCENDANTS + " END",
)

def ensure_foreign_keys(conn):
    """写连接必须启用并验证 PRAGMA foreign_keys = ON。"""
    conn.execute('PRAGMA foreign_keys = ON')
    row = conn.execute('PRAGMA foreign_keys').fetchone()
    if not row or int(row[0]) != 1:
        raise sqlite3.OperationalError('SQLite 未启用 foreign_keys 约束')


def apply_schema_v2(conn, index=None):
    """在已获取写者锁的连接上幂等建表，并初始化中文索引。"""
    ensure_foreign_keys(conn)
    for sql in SCHEMA_V2_DDL:
        conn.execute(sql)
    for sql in _REVOCATION_DDL:
        conn.execute(sql)
    if index is not None:
        index.init_schema(conn)
    conn.execute(
        'INSERT OR IGNORE INTO schema_migration (version, checksum, applied_at, app_version)'
        " VALUES (?, 'cognition-v2', ?, 'v2')",
        (SCHEMA_V2_VERSION, time.time()),
    )
