# -*- coding: utf-8 -*-
"""V10 F0-03 回归：SQLite 只读语义、事务失败可识别、归档补偿与缓存失效。"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.memory import MemoryService  # noqa: E402
from plugins.memory import digest as digest_mod  # noqa: E402
from plugins.memory import migrate  # noqa: E402
from plugins.memory.store import (  # noqa: E402
    CommitError, ReadOnlyError, SqliteStore, StorageError)


class _CommitFailConn:
    """代理连接：执行 COMMIT 时抛错，其它语句照常转发。"""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if str(sql).strip().upper() == 'COMMIT':
            raise sqlite3.OperationalError('simulated commit failure')
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class V10F003Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        self.db = os.path.join(self.base, 'memory.db')
        self.journal = os.path.join(self.base, 'journal')

    def _store(self, **kwargs):
        store = SqliteStore(self.db, journal_dir=self.journal, logger=None, **kwargs)
        self.addCleanup(store.close)
        return store

    def _service(self, **conf):
        base_conf = {'backend': 'sqlite', 'db': 'memory.db', 'journal_dir': 'journal',
                     'migrate': False}
        base_conf.update(conf)
        service = MemoryService(self.base, base_conf)
        self.addCleanup(service.close)
        return service

    # ---------- 只读语义 ----------
    def test_readonly_connection_is_database_level_readonly(self):
        writer = self._store()
        entry_id = writer.insert('group', 7, '只读测试')
        from plugins.memory.migrations_v2 import MigratorV2; MigratorV2(writer).backfill_entries_origin(grant_safe_recall=True)
        self.assertTrue(entry_id)
        writer.conn.execute(
            "INSERT INTO digest_runs(session_kind, session_key, status, started_at)"
            " VALUES('group','7','running',?)", (time.time(),))
        writer.close()

        reader = self._store(reader=True)
        self.assertTrue(reader.read_only)
        self.assertEqual(len(reader.history('group', 7)), 1)
        with self.assertRaises(sqlite3.OperationalError):
            reader.conn.execute('INSERT INTO entries(session_kind, session_key, text, created_at)'
                                ' VALUES(?,?,?,?)', ('group', '7', 'x', time.time()))
        # 存储层所有写入口统一拒绝
        for call in (
            lambda: reader.insert('group', 7, 'x'),
            lambda: reader.remember('group', 7, 'user', 'x'),
            lambda: reader.attend([entry_id]),
            lambda: reader.forget(entry_id),
            lambda: reader.fade(entry_id),
            lambda: reader.patch([entry_id], text='x'),
            lambda: reader.touch_entry(entry_id),
            lambda: reader.decay_pass(),
            lambda: reader.crash_recovery(),
            lambda: reader.start_run('group', 7),
            lambda: reader.finish_run(1, 'ok'),
            lambda: reader.write_journal('group', 7, [{'content': 'x'}]),
            lambda: reader.flush_pending_journals(),
            lambda: reader._set_meta('migrated_at', 'now'),
        ):
            with self.assertRaises(ReadOnlyError):
                call()
        self.assertEqual(len(reader.history('group', 7)), 1)
        # 业务记录与整理状态原样保留
        run = reader.conn.execute('SELECT status FROM digest_runs').fetchone()
        self.assertEqual(run['status'], 'running')

    def test_readonly_service_skips_recovery_and_migration(self):
        writer = self._store()
        writer.insert('group', 7, '已有记忆')
        from plugins.memory.migrations_v2 import MigratorV2; MigratorV2(writer).backfill_entries_origin(grant_safe_recall=True)
        writer.conn.execute(
            "INSERT INTO digest_runs(session_kind, session_key, status, started_at)"
            " VALUES('group','7','running',?)", (time.time(),))
        writer.close()
        # 构造可迁移的旧数据，但只读实例不得写入迁移标记
        with open(os.path.join(self.base, 'memory.json'), 'w', encoding='utf-8') as handle:
            handle.write('{"groups": {"7": [{"role": "user", "content": "旧数据", "ts": 1}]}}')

        service = self._service(write_mode='readonly', migrate=True)
        self.assertTrue(service.read_only)
        self.assertIsNone(service.migrate_stats)
        self.assertIsNone(service.store._meta('migrated_at'))
        run = service.store.conn.execute('SELECT status FROM digest_runs').fetchone()
        self.assertEqual(run['status'], 'running')
        self.assertEqual(service.remember('group', 7, 'user', '不该写入'), ([], 0))
        self.assertEqual(len(service.history('group', 7)), 1)
        self.assertEqual(service.attend([1]), 0)
        self.assertFalse(service.forget(1))
        self.assertFalse(os.path.exists(self.journal))

    def test_second_instance_degrades_or_refuses(self):
        first = self._store()
        self.assertFalse(first.read_only)
        second = self._store()
        self.assertTrue(second.read_only)
        auto = self._service(write_mode='auto')
        self.assertTrue(auto.read_only)
        with self.assertRaises(RuntimeError):
            self._service(write_mode='exclusive')

    def test_readonly_missing_database_fails_explicitly(self):
        with self.assertRaises(StorageError):
            SqliteStore(os.path.join(self.base, 'missing.db'), journal_dir=self.journal,
                        reader=True)
        self.assertFalse(os.path.exists(os.path.join(self.base, 'missing.db')))

    def test_migrate_refuses_readonly_store(self):
        writer = self._store()
        writer.close()
        reader = self._store(reader=True)
        with self.assertRaises(ReadOnlyError):
            migrate.run(reader, self.base, self.journal)
        self.assertIsNone(reader._meta('migrated_at'))
        self.assertFalse(os.path.exists(os.path.join(self.base, 'memory-migrate-report.json')))

    # ---------- 事务可靠性 ----------
    def test_commit_failure_propagates_and_rolls_back(self):
        store = self._store()
        store.conn.execute('PRAGMA foreign_keys=ON')
        real = store.conn
        store.conn = _CommitFailConn(real)
        with self.assertRaises(CommitError):
            store.remember('group', 7, 'user', '提交会失败')
        store.conn = real
        self.assertEqual(store.history('group', 7), [])
        # 失败后连接仍可用，下一次写入正常提交
        from plugins.memory.eligibility import SourcePermit, PERM_ARCHIVE, PERM_RECALL, POLICY_VERSION
        store.remember('group', 7, 'user', '恢复后写入', permit=SourcePermit('f03:rec', 'group', '7', '1', 'chat', POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL))
        self.assertEqual(len(store.history('group', 7)), 1)

    def test_save_commit_failure_is_not_swallowed(self):
        service = self._service()
        store = service.store
        real = store.conn
        store._begin()
        store.insert('group', 7, '待提交')
        store.conn = _CommitFailConn(real)
        with self.assertRaises(CommitError):
            service.save()
        store.conn = real
        self.assertEqual(store.history('group', 7), [])

    def test_attend_and_forget_rollback_on_commit_failure(self):
        store = self._store()
        entry_id = store.insert('group', 7, '待确认')
        from plugins.memory.migrations_v2 import MigratorV2; MigratorV2(store).backfill_entries_origin(grant_safe_recall=True)
        real = store.conn
        store.conn = _CommitFailConn(real)
        with self.assertRaises(CommitError):
            store.attend([entry_id])
        with self.assertRaises(CommitError):
            store.forget(entry_id)
        store.conn = real
        row = real.execute('SELECT recall_count FROM entries WHERE id = ?', (entry_id,)).fetchone()
        self.assertEqual(int(row['recall_count']), 0)
        self.assertEqual(real.execute('SELECT COUNT(*) FROM ledger').fetchone()[0], 0)
        self.assertTrue(store.history('group', 7))

    def test_digest_exception_leaves_no_running_status(self):
        service = self._service(live_max=2)
        store = service.store
        for i in range(12):
            from plugins.memory.eligibility import SourcePermit, PERM_ARCHIVE, PERM_RECALL, PERM_FACT, POLICY_VERSION
            service.remember('group', 7, 'user', '待整理第%d条，内容足够长' % i, permit=SourcePermit('f03:d:%d' % i, 'group', '7', '1', 'chat', POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL | PERM_FACT))
        self.assertEqual(len(store.take_pending('group', 7)), 10)
        original = store.patch

        def broken_patch(ids, **fields):
            if fields.get('layer') == 'DL2':
                raise RuntimeError('simulated digest failure')
            return original(ids, **fields)

        store.patch = broken_patch
        result = service.digest_once('group', 7, lambda *a, **k: '★ 摘要《1,2》')
        store.patch = original
        self.assertFalse(result.get('ok'))
        self.assertEqual(result.get('error'), 'exception')
        # 不留下 running 状态，也不留下半成品摘要
        rows = store.conn.execute('SELECT status FROM digest_runs').fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(row['status'] != 'running' for row in rows))
        counts = store.counts()
        self.assertEqual(counts.get('DL3', {}).get('n', 0), 0)
        self.assertEqual(counts.get('DL1', {}).get('n', 0), 10)
        # 数据可恢复：下次整理能正常处理同一批
        store.patch = original
        ok = service.digest_once('group', 7, lambda *a, **k: '★ 摘要《1,2》')
        self.assertTrue(ok.get('ok'), ok)
        self.assertEqual(store.counts().get('DL3', {}).get('n'), 1)

    # ---------- 归档补偿 ----------
    def test_journal_failure_keeps_pending_and_retry_once(self):
        service = self._service(live_max=1)
        store = service.store
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        dropped, total = service.remember('group', 7, 'user', '第二条')
        self.assertEqual(len(dropped), 1)
        self.assertEqual(total, 1)
        pending = store.pending_journals()
        self.assertEqual(len(pending), 1)
        self.assertFalse(os.path.exists(os.path.join(self.journal, 'groups-7.md')))

        store._append_journal_lines = real_append
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        path = os.path.join(self.journal, 'groups-7.md')
        with open(path, encoding='utf-8') as handle:
            lines = [line for line in handle if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn('第一条', lines[0])

        # 重复补偿不重复生成归档
        self.assertEqual(store.flush_pending_journals(), 0)
        with open(path, encoding='utf-8') as handle:
            lines2 = [line for line in handle if line.strip()]
        self.assertEqual(len(lines2), 1)

    def test_journal_crash_after_write_does_not_duplicate(self):
        service = self._service(live_max=1)
        store = service.store
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        # 模拟写完文件但没来得及删队列（崩溃窗口）：队列里是同一条已写记录
        path = os.path.join(self.journal, 'groups-7.md')
        with open(path, encoding='utf-8') as handle:
            first_lines = [line for line in handle if line.strip()]
        row = store.conn.execute(
            "SELECT * FROM entries WHERE text = '第一条'").fetchone()
        self.assertIsNotNone(row)
        token = 'sim-crash-token'
        item = {'role': row['speaker'], 'content': row['text'], 'ts': row['created_at'],
                'name': (json.loads(row['people'] or '[]') or [''])[0]}
        with store.atomic():
            store.conn.execute(
                'INSERT INTO journal_pending(token, kind, session_key, item, created_at)'
                ' VALUES(?,?,?,?,?)',
                (token, 'group', '7', json.dumps(item, ensure_ascii=False),
                 time.time()))
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(store.pending_journals(), [])
        with open(path, encoding='utf-8') as handle:
            after_lines = [line for line in handle if line.strip()]
        self.assertEqual(len(after_lines), len(first_lines))

    # ---------- 缓存失效 ----------
    def test_forget_invalidates_prompt_cache(self):
        service = self._service()
        store = service.store
        entry_id = store.insert('group', 7, '临时秘密标记XYZ', layer='DL3', kind='summary')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        block = service.prompt_block('group', 7)
        self.assertIn('临时秘密标记XYZ', block)
        self.assertTrue(service.forget(entry_id))
        block2 = service.prompt_block('group', 7)
        self.assertNotIn('临时秘密标记XYZ', block2)

    def test_decay_invalidates_prompt_cache(self):
        service = self._service()
        store = service.store
        store.insert('group', 7, '很旧的L2条目', layer='L2')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        block = service.prompt_block('group', 7)
        self.assertIn('很旧的L2条目', block)
        old = time.time() - 400 * 86400
        store.conn.execute("UPDATE entries SET created_at=?, last_mentioned_at=?, layer='DL1'"
                           " WHERE text=?", (old, old, '很旧的L2条目'))
        # 绕开缓存直接改库后，decay 使旧条目淡出并清缓存
        self.assertEqual(service.decay(), 1)
        self.assertNotIn('很旧的L2条目', service.prompt_block('group', 7))


if __name__ == '__main__':
    unittest.main()
