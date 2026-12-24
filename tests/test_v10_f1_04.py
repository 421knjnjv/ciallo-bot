# -*- coding: utf-8 -*-
"""V10 F1-04 回归：归档补偿、记忆整理事务和缓存失效。"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from plugins.memory import MemoryService  # noqa: E402
from plugins.memory import digest as digest_mod  # noqa: E402
from plugins.memory import inject as inject_mod  # noqa: E402
from plugins.memory.store import CommitError, SqliteStore  # noqa: E402
from core import loader  # noqa: E402
from core import media_journal  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402


class _CommitFailConn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if str(sql).strip().upper() == 'COMMIT':
            raise sqlite3.OperationalError('simulated commit failure')
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class V10F104Tests(unittest.TestCase):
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

    def _lines(self, kind='group', key=7):
        path = os.path.join(self.journal, '%s-%s.md' % ('groups' if kind == 'group' else 'private', key))
        if not os.path.exists(path):
            return []
        with open(path, encoding='utf-8') as handle:
            return [line.rstrip('\n') for line in handle if line.strip()]

    # ---------- 归档补偿 ----------
    def test_duplicate_pending_lines_are_both_written_once(self):
        service = self._service(live_max=1)
        store = service.store
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        # 同一分钟内的不同条目：dedupe 不同，但归档行文本完全相同
        for offset in (0.0, 0.1, 0.2):
            service.remember('group', 7, 'user', '同文', ts=1000.0 + offset)
        pending = store.pending_journals()
        self.assertEqual(len(pending), 2)
        store._append_journal_lines = real_append
        # verify=True 补偿两条相同文本的待归档行，一条都不能漏
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(len(self._lines()), 2)
        # 再补偿一次不新增
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(len(self._lines()), 2)

    def test_media_failure_retries_without_duplicating_main_line(self):
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda kind, key, ts: ['  ↳ 素材摘要A']
        real_media = store._append_journal_media
        store._append_journal_media = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        self.assertEqual(len(store.pending_journals()), 1)
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)
        # 恢复后可补上素材摘要，主行不重复
        store._append_journal_media = real_media
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(store.pending_journals(), [])
        lines = self._lines()
        self.assertEqual(len([x for x in lines if '第一条' in x]), 1)
        self.assertEqual(len([x for x in lines if '素材摘要A' in x]), 1)

    def test_startup_flushes_pending_archive_once(self):
        store = self._store(live_max=1)
        store._append_journal_lines = lambda *a, **k: False
        store.remember('group', 7, 'user', '第一条')
        store.remember('group', 7, 'user', '第二条')
        self.assertEqual(len(store.pending_journals()), 1)
        store.close()
        # 重启（新写者）在 media_lookup 就绪后自动补偿，写一次且不重复
        again = self._store(live_max=1)
        self.assertEqual(len(again.pending_journals()), 1)
        self.assertEqual(again.set_media_lookup(lambda *a: [], flush=True), 0)
        self.assertEqual(again.pending_journals(), [])
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)
        again.close()
        third = self._store(live_max=1)
        third.set_media_lookup(lambda *a: [])
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)
        third.close()

    def test_process_exit_after_media_before_delete(self):
        script = """
import os, sys
from plugins.memory.store import SqliteStore
store = SqliteStore(sys.argv[1], journal_dir=sys.argv[2], live_max=1)
store.media_lookup = lambda *a: ['↳ 崩溃前素材']
store._delete_pending = lambda token: os._exit(23)
store.remember('group', 7, 'user', '崩溃前主行')
store.remember('group', 7, 'user', '后续')
"""
        child = subprocess.run([sys.executable, '-B', '-c', script, self.db, self.journal],
                               cwd=BASE, timeout=10)
        self.assertEqual(child.returncode, 23)
        store = self._store()
        self.assertEqual(len(store.pending_journals()), 1)
        before = self._lines()
        self.assertEqual(len(before), 2)
        self.assertIn('崩溃前主行', before[0])
        self.assertIn('崩溃前素材', before[1])
        self.assertEqual(store.set_media_lookup(lambda *a: ['↳ 崩溃前素材']), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(self._lines(), before)

    def test_archive_counter_not_double_counted_on_retry(self):
        service = self._service(live_max=1)
        store = service.store
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        dropped, total = service.remember('group', 7, 'user', '第二条')
        self.assertEqual(total, 1)
        self.assertEqual(service.archived_count('group', 7), 1)
        self.assertEqual(len(store.pending_journals()), 1)
        store._append_journal_lines = real_append
        self.assertEqual(service.flush_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        # 补偿成功后计数仍只算一次
        self.assertEqual(service.archived_count('group', 7), 1)

    # ---------- 整理失败可重试 / 事务 ----------
    def test_failed_digest_batch_is_retryable_after_backoff(self):
        service = self._service(live_max=1)
        store = service.store
        for i in range(11):
            service.remember('group', 7, 'user', '待整理第%d条，内容足够长' % i, permit=__import__('plugins.memory.eligibility', fromlist=['SourcePermit']).SourcePermit('f04:%d:%d' % (i, id(service)), 'group', '7', '1', 'chat', 1, 0, 7))

        def broken_llm(*a, **k):
            raise RuntimeError('model down')

        old_min = digest_mod.MIN_BATCH
        digest_mod.MIN_BATCH = 1
        try:
            first = service.digest_once('group', 7, broken_llm)
            self.assertFalse(first.get('ok'), first)
            self.assertEqual(first.get('error'), 'model')
            state = store.conn.execute(
                "SELECT digest_state, digest_attempt FROM entries WHERE layer='DL1'"
                ' AND digest_state != \'done\'').fetchall()
            self.assertEqual(len(state), 10)
            self.assertTrue(all(row['digest_attempt'] == 1 for row in state))
            # 退避未到期不重复捞
            self.assertEqual(store.take_pending('group', 7), [])
            # 退避到期后仍可重试（含 failed 状态）
            past = time.time() - 1
            store.conn.execute('UPDATE entries SET next_digest_at = ?', (past,))
            batch = store.take_pending('group', 7)
            self.assertEqual(len(batch), 10)
            # 连续失败三次后状态为 failed，到期后仍能重新整理
            for _ in range(2):
                store.patch([row['id'] for row in batch], next_digest_at=past)
                service.digest_once('group', 7, broken_llm)
                store.conn.execute('UPDATE entries SET next_digest_at = ?', (past,))
            failed = store.digest_failures()
            self.assertEqual(failed.get('failed'), 10)
            self.assertTrue(store.pending_batches(min_batch=1))
            ok = service.digest_once('group', 7, lambda *a, **k: '★ 主人喜欢咖啡《1,2》')
            self.assertTrue(ok.get('ok'), ok)
            self.assertEqual(store.digest_failures(), {})
            self.assertEqual(store._meta('last_digest_error'), '')
        finally:
            digest_mod.MIN_BATCH = old_min

    def test_digest_commit_failure_rolls_back_and_is_reported(self):
        service = self._service(live_max=1)
        store = service.store
        old_min = digest_mod.MIN_BATCH
        digest_mod.MIN_BATCH = 1
        try:
            for i in range(11):
                service.remember('group', 7, 'user', '待整理第%d条，内容足够长' % i, permit=__import__('plugins.memory.eligibility', fromlist=['SourcePermit']).SourcePermit('f04:%d:%d' % (i, id(service)), 'group', '7', '1', 'chat', 1, 0, 7))
            store.conn.execute(
                "UPDATE entries SET digest_state='pending', next_digest_at=NULL"
                " WHERE layer='DL1' AND digest_state='done'")
            real = store.conn
            store.conn = _CommitFailConn(real)
            result = service.digest_once('group', 7, lambda *a, **k: '★ 摘要《1,2》')
            store.conn = real
            self.assertFalse(result.get('ok'), result)
            self.assertEqual(result.get('error'), 'exception')
            # 事务回滚：无半成品摘要、原批次仍待整理
            self.assertEqual(store.counts().get('DL3', {}).get('n', 0), 0)
            self.assertEqual(len(store.take_pending('group', 7)), 10)
            rows = store.conn.execute(
                "SELECT status FROM digest_runs ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(rows['status'], 'failed')
            # 恢复后同一批可以正常整理
            ok = service.digest_once('group', 7, lambda *a, **k: '★ 主人喜欢咖啡《1,2》')
            self.assertTrue(ok.get('ok'), ok)
            self.assertEqual(store.counts().get('DL3', {}).get('n'), 1)
        finally:
            digest_mod.MIN_BATCH = old_min

    def test_startup_compensation_waits_for_media_lookup(self):
        # 主行已写、素材失败、队列保留（生产顺序：新建 service 后再注入 lookup）
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda kind, key, ts: ['  ↳ 素材摘要B']
        store._append_journal_media = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        self.assertEqual(len(store.pending_journals()), 1)
        service.close()

        restarted = self._service(live_max=1)
        # 未注入 lookup 前不能消费队列，否则素材摘要行会丢失
        self.assertEqual(len(restarted.store.pending_journals()), 1)
        restarted.set_media_lookup(lambda kind, key, ts: ['  ↳ 素材摘要B'])
        self.assertEqual(restarted.store.pending_journals(), [])
        lines = self._lines()
        self.assertEqual(len([x for x in lines if '第一条' in x]), 1)
        self.assertEqual(len([x for x in lines if '素材摘要B' in x]), 1)
        self.assertEqual(restarted.flush_journals(), 0)
        self.assertEqual(self._lines(), lines)

    def test_failed_bucket_flag_survives_other_bucket_success(self):
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda kind, key, ts: ['  ↳ 素材A'] if str(key) == '7' else []
        real_media = store._append_journal_media
        # A 使用旧式无条目 ID 队列行
        os.makedirs(self.journal, exist_ok=True)
        ts = 1000.0
        item = {'role': 'user', 'content': 'A的旧条目', 'ts': ts, 'name': '主人'}
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))
        with open(os.path.join(self.journal, 'groups-7.md'), 'w', encoding='utf-8') as handle:
            handle.write('- [%s] 主人: A的旧条目\n' % stamp)
        with store.atomic():
            store.conn.execute(
                'INSERT INTO journal_pending(token, kind, session_key, entry_id, item, created_at)'
                ' VALUES(?,?,?,?,?,?)',
                ('legacy-a', 'group', '7', None,
                 __import__('json').dumps(item, ensure_ascii=False), time.time()))
        # A 素材写入失败：确认状态和归属必须持久保留
        store._append_journal_media = lambda kind, key, *a, **k: (
            False if str(key) == '7' else real_media(kind, key, *a, **k))
        self.assertEqual(store.flush_pending_journals('group', 7), 1)
        self.assertEqual(store.pending_journals('group', 7)[0]['main_written'], 1)
        self.assertEqual(store.journal_legacy_matches(), 1)
        # B 局部补偿成功，不得清掉 A 的待校验状态
        service.remember('group', 8, 'user', 'B的第一条')
        service.remember('group', 8, 'user', 'B的第二条')
        self.assertEqual(store.pending_journals('group', 8), [])
        self.assertEqual(store.pending_journals('group', 7)[0]['main_written'], 1)
        self.assertEqual(store.journal_legacy_matches(), 1)
        # 恢复素材写入后全量补偿：A 主行仍只有一条，素材仅一份，B 正常
        store._append_journal_media = real_media
        self.assertEqual(service.flush_journals(), 0)
        a_lines = self._lines('group', 7)
        self.assertEqual(len([x for x in a_lines if 'A的旧条目' in x]), 1, a_lines)
        self.assertEqual(len([x for x in a_lines if '素材A' in x]), 1, a_lines)
        self.assertEqual(len([x for x in self._lines('group', 8) if 'B的第一条' in x]), 1)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(store.journal_legacy_matches(), 1)

    def test_historical_same_line_does_not_swallow_new_pending(self):
        service = self._service(live_max=1)
        store = service.store
        os.makedirs(self.journal, exist_ok=True)
        path = os.path.join(self.journal, 'groups-7.md')
        # 归档里已有一条同文历史行（同一分钟、同说话人、同正文）
        ts = 1000.0
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('- [%s] 主人: 哈哈哈\n' % stamp)
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '哈哈哈', name='主人', ts=ts)
        service.remember('group', 7, 'user', '后续消息', name='主人', ts=ts + 1)
        self.assertEqual(len(store.pending_journals()), 1)
        store._append_journal_lines = real_append
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(store.pending_journals(), [])
        lines = self._lines('group', 7)
        same = [x for x in lines if '哈哈哈' in x]
        self.assertEqual(len(same), 2, lines)

    # ---------- R3 兼容与故障注入 ----------
    def test_legacy_pending_with_entry_id(self):
        service = self._service(live_max=1)
        store = service.store
        os.makedirs(self.journal, exist_ok=True)
        ts = 1000.0
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))
        path = os.path.join(self.journal, 'groups-7.md')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('- [%s] 主人: 旧队列主行\n' % stamp)
        item = {'role': 'user', 'content': '旧队列主行', 'ts': ts, 'name': '主人'}
        with store.atomic():
            store.conn.execute(
                'INSERT INTO journal_pending(token, kind, session_key, entry_id, item, created_at)'
                ' VALUES(?,?,?,?,?,?)',
                ('e999', 'group', '7', 999, __import__('json').dumps(item, ensure_ascii=False),
                 time.time()))
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(len([x for x in self._lines('group', 7) if '旧队列主行' in x]), 1)

    def _legacy_pending(self, store, entry_id, text='同文'):
        item = {'role': 'user', 'content': text, 'ts': 1000.0, 'name': '主人'}
        store.conn.execute(
            "INSERT INTO journal_pending(token, kind, session_key, entry_id, item)"
            " VALUES(?, 'group', '7', ?, ?)", ('e%d' % entry_id, entry_id, json.dumps(item)))
        return store._journal_line(item)

    def test_legacy_media_already_written(self):
        store = self._store()
        line = self._legacy_pending(store, 1)
        with open(store.journal_path('group', 7), 'w', encoding='utf-8') as handle:
            handle.write(line + '\n  ↳ 素材A\n')
        self.assertEqual(store.set_media_lookup(lambda *a: ['↳ 素材A']), 0)
        self.assertEqual(self._lines(), [line, '  ↳ 素材A'])
        self.assertEqual(store.pending_journals(), [])

    def test_adjacent_legacy_media_only_skips_own_segment(self):
        store = self._store()
        first = self._legacy_pending(store, 1)
        second = self._legacy_pending(store, 2)
        with open(store.journal_path('group', 7), 'w', encoding='utf-8') as handle:
            handle.write(first + '\n  ↳ 相同素材\n' + second + '\n')
        self.assertEqual(store.set_media_lookup(lambda *a: ['↳ 相同素材']), 0)
        lines = self._lines()
        self.assertEqual(lines[:3], [first, '  ↳ 相同素材', second])
        self.assertEqual(len(lines), 4)
        self.assertIn('相同素材 <!--jm:e2:1-->', lines[3])
        self.assertEqual(store.pending_journals(), [])

    def test_legacy_ambiguous_match_diagnosed_and_not_reused(self):
        from plugins.console.ops import OperationsMixin
        service = self._service()
        store = service.store
        line = self._legacy_pending(store, 1)
        with open(store.journal_path('group', 7), 'w', encoding='utf-8') as handle:
            handle.write(line + '\n')
        # 无标记历史同文与已写旧主行无法区分，必须告警并保留累计诊断。
        store.log = mock.Mock()
        with mock.patch.object(store, '_set_pending_meta', return_value=False):
            self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(store.pending_journals()[0]['main_written'], 0)
        self.assertTrue(any('歧义' in str(call) for call in store.log.warning.call_args_list))
        service.close()
        again = self._service()
        self.assertEqual(again.flush_journals(), 0)
        self.assertEqual(self._lines(), [line])
        self.assertEqual(again.store.pending_journals(), [])
        console = OperationsMixin()
        console.ctx = {'memory': again}
        self.assertEqual(console.memory()['journal_legacy_matches'], 1)
        again.close()
        last = self._store()
        self._legacy_pending(last, 2)
        self.assertEqual(last.flush_pending_journals(), 0)
        self.assertEqual(len(self._lines()), 2)
        self.assertIn('<!--jp:e2-->', self._lines()[1])
        self.assertEqual(last.journal_legacy_matches(), 1)

    def test_legacy_with_id_cannot_claim_marked_history(self):
        store = self._store()
        line = self._legacy_pending(store, 2)
        with open(store.journal_path('group', 7), 'w', encoding='utf-8') as handle:
            handle.write(line + ' <!--jp:e1-->\n')
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(self._lines(), [line + ' <!--jp:e1-->', line + ' <!--jp:e2-->'])
        self.assertEqual(store.journal_legacy_matches(), 0)

    def test_truncated_archive_blocks_only_its_session(self):
        store = self._store()
        line = self._legacy_pending(store, 1)
        with open(store.journal_path('group', 7), 'w', encoding='utf-8') as handle:
            handle.write(line[:12])
        with store.atomic():
            store._queue_journal('group', 8, [{'content': '正常', 'ts': 1000}])
        self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(self._lines(), [line[:12]])
        self.assertEqual(len(store.pending_journals('group', 7)), 1)
        self.assertEqual(store.pending_journals('group', 8), [])
        self.assertEqual(len(self._lines(key=8)), 1)

    def test_partial_schema_readonly_then_writer(self):
        conn = sqlite3.connect(self.db)
        conn.executescript(
            'CREATE TABLE journal_pending (id INTEGER PRIMARY KEY, token TEXT UNIQUE,'
            ' kind TEXT, session_key TEXT, entry_id INTEGER, item TEXT, created_at REAL,'
            ' format_version INTEGER NOT NULL DEFAULT 0);'
            "INSERT INTO journal_pending VALUES(1,'e1','group','7',1,'{}',1,1);")
        conn.close()
        reader = self._store(reader=True)
        row = reader.pending_journals()[0]
        self.assertEqual((row['format_version'], row['main_written']), (1, 0))
        self.assertNotIn('main_written', [r[1] for r in reader.conn.execute(
            'PRAGMA table_info(journal_pending)')])
        reader.close()
        writer = self._store()
        self.assertIn('main_written', [r[1] for r in writer.conn.execute(
            'PRAGMA table_info(journal_pending)')])
        self.assertEqual(writer.pending_journals(), [row])

    def test_new_pending_same_text_after_upgrade(self):
        service = self._service(live_max=1)
        store = service.store
        os.makedirs(self.journal, exist_ok=True)
        ts = 1000.0
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))
        path = os.path.join(self.journal, 'groups-7.md')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('- [%s] 主人: 同文升级\n' % stamp)
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '同文升级', name='主人', ts=ts)
        service.remember('group', 7, 'user', '后续', name='主人', ts=ts + 1)
        store._append_journal_lines = real_append
        self.assertEqual(store.flush_pending_journals(verify=True), 0)
        self.assertEqual(len([x for x in self._lines() if '同文升级' in x]), 2)

    def test_journal_schema_upgrade_idempotent(self):
        os.makedirs(self.base, exist_ok=True)
        conn = sqlite3.connect(self.db)
        conn.executescript(
            'CREATE TABLE journal_pending ('
            ' id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE,'
            ' kind TEXT NOT NULL, session_key TEXT NOT NULL, entry_id INTEGER,'
            ' item TEXT NOT NULL, created_at REAL);'
            "INSERT INTO journal_pending(token, kind, session_key, entry_id, item, created_at)"
            " VALUES('old', 'group', '7', 1, '{\"content\":\"x\"}', 1);")
        conn.close()
        store = SqliteStore(self.db, journal_dir=self.journal)
        cols = {r['name'] for r in store.conn.execute('PRAGMA table_info(journal_pending)')}
        self.assertIn('format_version', cols)
        self.assertIn('main_written', cols)
        self.assertEqual(len(store.pending_journals()), 1)
        store.close()
        store2 = SqliteStore(self.db, journal_dir=self.journal)
        cols2 = {r['name'] for r in store2.conn.execute('PRAGMA table_info(journal_pending)')}
        self.assertEqual(cols, cols2)
        self.assertEqual(len(store2.pending_journals()), 1)
        store2.close()

    def test_readonly_no_schema_upgrade(self):
        os.makedirs(self.base, exist_ok=True)
        conn = sqlite3.connect(self.db)
        conn.executescript(
            'CREATE TABLE journal_pending ('
            ' id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE,'
            ' kind TEXT NOT NULL, session_key TEXT NOT NULL, entry_id INTEGER,'
            ' item TEXT NOT NULL, created_at REAL);'
            "INSERT INTO journal_pending(token, kind, session_key, entry_id, item, created_at)"
            " VALUES('old', 'group', '7', 1, '{\"content\":\"x\"}', 1);")
        conn.commit()
        conn.close()
        reader = SqliteStore(self.db, journal_dir=self.journal, reader=True)
        self.addCleanup(reader.close)
        cols = {r['name'] for r in reader.conn.execute('PRAGMA table_info(journal_pending)')}
        self.assertNotIn('format_version', cols)
        self.assertEqual(len(reader.pending_journals()), 1)
        self.assertEqual(reader.set_media_lookup(lambda *a: [], flush=True), 0)
        self.assertEqual(len(reader.pending_journals()), 1)

    def test_lookup_exception_retains_pending(self):
        service = self._service(live_max=1)
        store = service.store
        flag = {'fail': True}

        def lookup(kind, key, ts):
            if flag['fail']:
                raise media_journal.MediaJournalError('temporary')
            return ['  ↳ 素材重试']

        store.media_lookup = lookup
        real_media = store._append_journal_media
        store._append_journal_media = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        store._append_journal_media = real_media
        self.assertEqual(len(store.pending_journals()), 1)
        self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(len(store.pending_journals()), 1)
        flag['fail'] = False
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        lines = self._lines()
        self.assertEqual(len([x for x in lines if '第一条' in x]), 1)
        self.assertEqual(len([x for x in lines if '素材重试' in x]), 1)

    def test_media_read_error_retry(self):
        folder = os.path.join(self.base, 'media')
        os.makedirs(folder, exist_ok=True)
        journal = media_journal.MediaJournal(folder)
        date = time.strftime('%Y-%m-%d')
        path = os.path.join(folder, 'media-%s.jsonl' % date)
        with open(path, 'wb') as handle:
            handle.write(b'\xff\xfe\n')
        with self.assertRaises(media_journal.MediaJournalError):
            journal.records_for_day(date, strict=True)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('{"ref":"abc123","day":"%s","summary":"[图片]\\n↳ 识别摘要：恢复"}\n' % date)
        rows = journal.records_for_day(date, strict=True)
        self.assertEqual(len(rows), 1)

    def test_tolerant_error_then_strict_retry_keeps_pending(self):
        journal = media_journal.MediaJournal(os.path.join(self.base, 'media'))
        ts = time.time()
        date = time.strftime('%Y-%m-%d', time.localtime(ts))
        journal.record({'kind': 'group', 'session': media_journal.session_hash('group', 7),
                        'ts': ts, 'message_ts': ts, 'media': 'image',
                        'summary': '[图片]\n↳ 识别摘要：恢复读取'})
        store = self._store(live_max=1)
        store.media_lookup = lambda k, key, t: journal.summaries_for_message(
            k, key, t, date=date, strict=True)
        with mock.patch.object(media_journal, 'open', create=True, side_effect=OSError):
            self.assertEqual(journal.records_for_day(date), [])
            self.assertNotIn(date, journal._cache)
            with self.assertRaises(media_journal.MediaJournalError):
                journal.records_for_day(date, strict=True)
            store.remember('group', 7, 'user', '有图', ts=ts)
            store.remember('group', 7, 'user', '后续', ts=ts + 10)
            self.assertEqual(store.flush_pending_journals(), 1)
            self.assertEqual(len(store.pending_journals()), 1)
        self.assertEqual(len(journal.records_for_day(date, strict=True)), 1)
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(sum('恢复读取' in line for line in self._lines()), 1)
        self.assertEqual(sum('有图' in line for line in self._lines()), 1)

    def test_strict_read_rechecks_cached_day_and_rejects_broken_json(self):
        journal = media_journal.MediaJournal(self.base)
        date = '2026-01-01'
        with open(journal._path(date), 'w', encoding='utf-8') as handle:
            handle.write('{"ref":"abc123"}\n')
        self.assertEqual(len(journal.records_for_day(date)), 1)
        with open(journal._path(date), 'a', encoding='utf-8') as handle:
            handle.write('{"ref":')
        with self.assertRaises(media_journal.MediaJournalError):
            journal.records_for_day(date, strict=True)

    def test_empty_lookup_finishes_pending(self):
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda *a: []
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        store._append_journal_lines = real_append
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)

    def test_same_media_different_entries(self):
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda *a: ['  ↳ 素材X']
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        service.remember('group', 7, 'user', '第三条')
        lines = self._lines()
        self.assertEqual(len([x for x in lines if '素材X' in x]), 2)
        self.assertEqual(len([x for x in lines if '第一条' in x or '第二条' in x]), 2)

    def test_partial_media_retry(self):
        service = self._service(live_max=1)
        store = service.store
        store.media_lookup = lambda *a: ['  ↳ 素材1', '  ↳ 素材2']
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        store._append_journal_lines = real_append
        real_media = store._append_journal_media
        store._append_journal_media = lambda *a, **k: False
        store.flush_pending_journals()
        # 模拟素材1已写入（带标记），素材2未写
        token = store.pending_journals()[0]['token']
        path = os.path.join(self.journal, 'groups-7.md')
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('  ↳ 素材1 <!--jm:%s:1-->\n' % token)
        store._append_journal_media = real_media
        self.assertEqual(store.flush_pending_journals(), 0)
        lines = self._lines()
        self.assertEqual(len([x for x in lines if '素材1' in x]), 1, lines)
        self.assertEqual(len([x for x in lines if '素材2' in x]), 1, lines)
        self.assertEqual(store.pending_journals(), [])

    def test_journal_scan_error_no_append(self):
        service = self._service(live_max=1)
        store = service.store
        os.makedirs(store.journal_path('group', 7), exist_ok=True)
        real_append = store._append_journal_lines
        store._append_journal_lines = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        store._append_journal_lines = real_append
        self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(len(store.pending_journals()), 1)

    def test_journal_fsync_failure(self):
        service = self._service(live_max=1)
        store = service.store
        real_fsync = store._fsync_journal
        store._fsync_journal = lambda *a, **k: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        self.assertEqual(len(store.pending_journals()), 1)
        self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(len(store.pending_journals()), 1)
        store._fsync_journal = real_fsync
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)
        self.assertEqual(store.pending_journals(), [])

    def test_pending_delete_failure_reported(self):
        service = self._service(live_max=1)
        store = service.store
        real_delete = store._delete_pending
        store._delete_pending = lambda token: False
        service.remember('group', 7, 'user', '第一条')
        service.remember('group', 7, 'user', '第二条')
        self.assertEqual(store.flush_pending_journals(), 1)
        self.assertEqual(len(store.pending_journals()), 1)
        store._delete_pending = real_delete
        self.assertEqual(store.flush_pending_journals(), 0)
        self.assertEqual(store.pending_journals(), [])
        self.assertEqual(len([x for x in self._lines() if '第一条' in x]), 1)

    def test_digest_insert_failure_rolls_back(self):
        service = self._service(live_max=1)
        store = service.store
        for i in range(11):
            service.remember('group', 7, 'user', '待整理第%d条，内容足够长' % i, permit=__import__('plugins.memory.eligibility', fromlist=['SourcePermit']).SourcePermit('f04:%d:%d' % (i, id(service)), 'group', '7', '1', 'chat', 1, 0, 7))
        store.conn.execute(
            "CREATE TRIGGER fail_summary BEFORE INSERT ON entries WHEN NEW.layer = 'DL3'"
            " BEGIN SELECT RAISE(ABORT, 'injected summary failure'); END")
        old_min = digest_mod.MIN_BATCH
        digest_mod.MIN_BATCH = 1
        try:
            result = service.digest_once('group', 7, lambda *a, **k: '★ 摘要《1,2》')
            self.assertFalse(result.get('ok'), result)
            self.assertEqual(store.counts().get('DL3', {}).get('n', 0), 0)
            rows = store.conn.execute(
                "SELECT status FROM digest_runs ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(rows['status'], 'failed')
            self.assertEqual(len(store.take_pending('group', 7)), 10)
            store.conn.execute('DROP TRIGGER fail_summary')
            ok = service.digest_once('group', 7, lambda *a, **k: '★ 摘要《1,2》')
            self.assertTrue(ok.get('ok'), ok)
            self.assertEqual(store.counts().get('DL3', {}).get('n'), 1)
        finally:
            digest_mod.MIN_BATCH = old_min

    def test_digest_second_insert_failure(self):
        service = self._service(live_max=1)
        store = service.store
        for i in range(11):
            service.remember('group', 7, 'user', '待整理第%d条，内容足够长' % i, permit=__import__('plugins.memory.eligibility', fromlist=['SourcePermit']).SourcePermit('f04:%d:%d' % (i, id(service)), 'group', '7', '1', 'chat', 1, 0, 7))
        store.conn.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON entries"
            " WHEN NEW.layer = 'DL3' AND NEW.text LIKE '%坏%'"
            " BEGIN SELECT RAISE(ABORT, 'injected second failure'); END")
        old_min = digest_mod.MIN_BATCH
        digest_mod.MIN_BATCH = 1
        try:
            result = service.digest_once('group', 7,
                                         lambda *a, **k: '★ 好摘要《1》\n★ 坏摘要《2》')
            self.assertFalse(result.get('ok'), result)
            self.assertEqual(store.counts().get('DL3', {}).get('n', 0), 0)
            self.assertFalse(store.summary_exists(
                digest_mod._src_key([r['id'] for r in store.take_pending('group', 7)][:1])))
        finally:
            store.conn.execute('DROP TRIGGER IF EXISTS fail_second')
            digest_mod.MIN_BATCH = old_min

    def test_start_run_isolated_from_other_transaction(self):
        store = self._store()
        started = threading.Event()
        done = threading.Event()
        result = {}

        def other():
            started.set()
            result['run_id'] = store.start_run('group', 7)
            done.set()

        thread = threading.Thread(target=other)
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with store.atomic():
                store.insert('group', 7, 'tx')
                thread.start()
                self.assertTrue(started.wait(2))
                self.assertFalse(done.wait(0.1))
                raise RuntimeError('rollback')
        thread.join(2)
        self.assertTrue(done.is_set())
        self.assertEqual(store.history('group', 7), [])
        run_id = result.get('run_id')
        self.assertTrue(run_id)
        row = store.conn.execute('SELECT id FROM digest_runs WHERE id = ?', (run_id,)).fetchone()
        self.assertIsNotNone(row)

    def test_transaction_cache_rollback(self):
        service = self._service()
        store = service.store
        # 预热旧缓存
        store.insert('group', 7, '旧长期', layer='DL3', kind='summary')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        self.assertIn('旧长期', service.prompt_block('group', 7))
        with self.assertRaises(RuntimeError):
            with store.atomic():
                tid = store.insert('group', 7, '临时回滚摘要', layer='DL3', kind='summary')
                store.conn.execute(
                    "INSERT INTO origin (k, s, e, event, actor, src, policy, flags, mask) "
                    "VALUES ('group', '7', ?, 'tx:tmp', '', 'digest', 1, 0, 3)", (tid,)
                )
                # 事务内能读到自己的修改，但不回填全局缓存
                self.assertIn('临时回滚摘要', service.prompt_block('group', 7))
                with inject_mod._LOCK:
                    cache = inject_mod._CACHE.get(store) or {}
                    self.assertFalse(any('临时回滚摘要' in e[1] for e in cache.values()))
                raise RuntimeError('force-rollback')
        self.assertEqual(store.counts().get('DL3', {}).get('n'), 1)
        self.assertNotIn('临时回滚摘要', service.prompt_block('group', 7))

    def test_transaction_cache_reads_own_write(self):
        service = self._service()
        store = service.store
        entry_id = store.insert('group', 7, '旧值', layer='DL3', kind='summary')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        self.assertIn('旧值', service.prompt_block('group', 7))
        with mock.patch.object(inject_mod, 'stable_block', wraps=inject_mod.stable_block) as build:
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                with store.atomic():
                    store.patch([entry_id], text='事务新值')
                    self.assertIn('事务新值', service.prompt_block('group', 7))
                    raise RuntimeError('rollback')
            self.assertEqual(build.call_count, 1)
            self.assertIn('旧值', service.prompt_block('group', 7))
            self.assertNotIn('事务新值', service.prompt_block('group', 7))
            self.assertEqual(build.call_count, 1)
            with store.atomic():
                store.patch([entry_id], text='提交新值')
            self.assertIn('提交新值', service.prompt_block('group', 7))
            self.assertEqual(build.call_count, 2)

    def test_readonly_prompt_sees_external_commit(self):
        writer = self._store()
        entry = writer.insert('group', 7, '旧摘要', layer='DL3', kind='summary')
        from plugins.memory.migrations_v2 import MigratorV2; MigratorV2(writer).backfill_entries_origin(grant_safe_recall=True)
        reader = self._store(reader=True)
        self.assertIn('旧摘要', inject_mod.build(reader, 'group', 7))
        # 独立连接直接提交，不经过本进程的缓存失效回调。
        writer.conn.execute("UPDATE entries SET text='外部更新' WHERE id=?", (entry,))
        block = inject_mod.build(reader, 'group', 7)
        self.assertIn('外部更新', block)
        self.assertNotIn('旧摘要', block)

    def test_plugin_lookup_exception_retains_pending(self):
        # 真实插件装配：素材目录不可读时 _media_lookup 必须抛出而不是返回空
        cfg = Config(os.path.join(self.base, 'config.json'), {})
        cfg.set('app.data_dir', self.base)
        cfg.set('memory.backend', 'sqlite')
        cfg.set('memory.db', 'memory.db')
        cfg.set('memory.journal_dir', 'journal')
        cfg.set('memory.live_max', 1)
        cfg.set('memory.migrate', False)
        ctx = AppContext(cfg)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory'})
        try:
            memory = ctx.get('memory')
            store = memory.store
            bad = os.path.join(self.base, 'badmedia')
            with open(bad, 'w', encoding='utf-8') as handle:
                handle.write('not a dir')
            ctx.provide('media_journal', media_journal.MediaJournal(bad))
            store.media_lookup = ctx.plugins['memory']._media_lookup
            real_append = store._append_journal_lines
            store._append_journal_lines = lambda *a, **k: False
            memory.remember('group', 7, 'user', '第一条')
            memory.remember('group', 7, 'user', '第二条')
            store._append_journal_lines = real_append
            self.assertEqual(store.flush_pending_journals(), 1)
            self.assertEqual(len(store.pending_journals()), 1)
        finally:
            loader.unload_all(ctx)

    def test_plugin_startup_compensation(self):
        # 用真实 loader 装配 memory 插件，启动后自动补偿（素材行齐全）
        base = self.base
        cfg = Config(os.path.join(base, 'config.json'), {})
        cfg.set('app.data_dir', base)
        cfg.set('memory.backend', 'sqlite')
        cfg.set('memory.db', 'memory.db')
        cfg.set('memory.journal_dir', 'journal')
        cfg.set('memory.live_max', 1)
        cfg.set('memory.migrate', False)
        ts = time.time()
        journal = media_journal.MediaJournal(os.path.join(base, 'logs'))
        journal.record({
            'ref': 'ref123456', 'event_id': 'e12345678', 'kind': 'group',
            'session': media_journal.session_hash('group', 7),
            'media': 'image', 'summary': '[图片]\n↳ 识别摘要：重启补写', 'ts': ts,
            'message_ts': ts, 'archive': True, 'sensitive': False})
        ctx = AppContext(cfg)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory'})
        try:
            memory = ctx.get('memory')
            store = memory.store
            real_media = store._append_journal_media
            store._append_journal_media = lambda *a, **k: False
            memory.remember('group', 7, 'user', '重启第一条', ts=ts)
            memory.remember('group', 7, 'user', '重启第二条', ts=ts + 10)
            store._append_journal_media = real_media
            self.assertEqual(len(store.pending_journals()), 1)
        finally:
            loader.unload_all(ctx)
        ctx2 = AppContext(cfg)
        loaded2 = loader.load_all(ctx2, os.path.join(BASE, 'plugins'), only={'memory'})
        try:
            store2 = ctx2.get('memory').store
            self.assertEqual(store2.pending_journals(), [])
            lines = self._lines('group', 7)
            self.assertEqual(len([x for x in lines if '重启第一条' in x]), 1)
            self.assertEqual(len([x for x in lines if '重启补写' in x]), 1)
        finally:
            loader.unload_all(ctx2)

    # ---------- 缓存失效 ----------
    def test_commit_failure_does_not_invalidate_valid_cache(self):
        service = self._service()
        store = service.store
        store.insert('group', 7, '长期摘要ABC', layer='DL3', kind='summary')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        block = service.prompt_block('group', 7)
        self.assertIn('长期摘要ABC', block)
        real = store.conn
        store.conn = _CommitFailConn(real)
        with self.assertRaises(CommitError):
            store.forget(store.search('长期摘要ABC')[0]['id'])
        store.conn = real
        # 提交失败回滚，数据库未变，缓存仍有效，且不会读到已删数据
        with mock.patch.object(inject_mod, 'stable_block', wraps=inject_mod.stable_block) as build:
            self.assertIn('长期摘要ABC', service.prompt_block('group', 7))
            build.assert_not_called()
        # 真正删除后立刻失效，不读旧缓存
        self.assertTrue(service.forget(store.search('长期摘要ABC')[0]['id']))
        self.assertNotIn('长期摘要ABC', service.prompt_block('group', 7))

    def test_concurrent_stale_build_does_not_refill_cache(self):
        service = self._service()
        store = service.store
        store.insert('group', 7, '旧摘要XYZ', layer='DL3', kind='summary')
        service.migrator.backfill_entries_origin(grant_safe_recall=True)
        self.assertIn('旧摘要XYZ', service.prompt_block('group', 7))
        started = threading.Event()
        release = threading.Event()
        original = inject_mod.stable_block
        captured = {}

        def slow_stable(*a, **k):
            # 先读旧快照，再等删除发生后返回：模拟计算期间数据被失效
            snapshot = original(*a, **k)
            captured['snapshot'] = snapshot
            started.set()
            release.wait(2)
            return snapshot

        inject_mod.stable_block = slow_stable
        try:
            inject_mod.clear_cache('group', 7)
            reader = threading.Thread(target=lambda: service.prompt_block('group', 7))
            reader.start()
            self.assertTrue(started.wait(2))
            self.assertIn('旧摘要XYZ', captured.get('snapshot', ''))
            row = store.conn.execute("SELECT id FROM entries WHERE text='旧摘要XYZ'").fetchone()
            self.assertTrue(service.forget(row['id']))
        finally:
            inject_mod.stable_block = original
        release.set()
        reader.join(2)
        # 直接检查缓存对象：旧快照不得回填
        with inject_mod._LOCK:
            cache = inject_mod._CACHE.get(store) or {}
            cached = [entry[1] for entry in cache.values() if entry[0] is not None]
        self.assertFalse(any('旧摘要XYZ' in text for text in cached), cached)
        # 后续读不出现已删除内容
        self.assertNotIn('旧摘要XYZ', service.prompt_block('group', 7))
        self.assertNotIn('旧摘要XYZ', service.prompt_block('group', 7))


if __name__ == '__main__':
    unittest.main()
