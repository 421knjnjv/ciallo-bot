# -*- coding: utf-8 -*-
"""SQLite 存储：分层条目、窗口、检索、台账、整理批次。

为什么从 JSON 换成 SQLite：
- 要按「层 / 时间 / 会话」过滤，JSON 只能全量读进来在内存里筛；
- 每次保存都重写整个文件，一旦有两个进程同时写，后写的会把先写的盖掉
  （2026-11-03 线上真实发生过：控制台实例每 60 秒用启动快照覆盖生产记忆）。
- 迁移、审计、按 id 删除都需要事务和唯一约束，JSON 给不了。

写者保护：启动时对 <db>.writer 做 flock(LOCK_EX|LOCK_NB)，拿不到就只读
（不写库、不整理），两个进程共用同一个库时不会互相覆盖。
"""
from collections import Counter
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse

from core.redact import redact

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


class StorageError(RuntimeError):
    """存储层可识别错误基类。"""


class ReadOnlyError(StorageError):
    """只读实例拒绝写入。"""


class CommitError(StorageError):
    """事务提交失败。"""

SCHEMA = (
    'CREATE TABLE IF NOT EXISTS entries ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT,'
    ' session_kind TEXT NOT NULL, session_key TEXT NOT NULL,'
    " kind TEXT NOT NULL DEFAULT 'raw', channel TEXT NOT NULL DEFAULT 'dialog',"
    " layer TEXT NOT NULL DEFAULT 'L1', state TEXT NOT NULL DEFAULT 'live',"
    " text TEXT NOT NULL, speaker TEXT DEFAULT '', uid TEXT DEFAULT '',"
    " people TEXT DEFAULT '[]', scene TEXT DEFAULT '',"
    ' importance REAL DEFAULT 0.5, heat REAL DEFAULT 1.0, repeat REAL DEFAULT 1.0,'
    ' last_mentioned_at REAL, fusion_count INTEGER DEFAULT 0, recall_count INTEGER DEFAULT 0,'
    ' superseded_by INTEGER, created_at REAL NOT NULL, span_from REAL, span_to REAL,'
    ' sources TEXT, pinned INTEGER DEFAULT 0,'
    " digest_state TEXT DEFAULT 'none', digest_attempt INTEGER DEFAULT 0, next_digest_at REAL,"
    ' dedupe TEXT, updated_at REAL)',
    'CREATE INDEX IF NOT EXISTS ix_win ON entries(session_kind, session_key, layer, created_at)',
    'CREATE INDEX IF NOT EXISTS ix_layer ON entries(layer, created_at)',
    "CREATE INDEX IF NOT EXISTS ix_pending ON entries(digest_state, next_digest_at) WHERE digest_state = 'pending'",
    'CREATE UNIQUE INDEX IF NOT EXISTS ux_dedupe ON entries(dedupe) WHERE dedupe IS NOT NULL',
    'CREATE TABLE IF NOT EXISTS digest_runs ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT, session_kind TEXT, session_key TEXT,'
    ' status TEXT, batch_ids TEXT, raw_output TEXT, error TEXT, started_at REAL, ended_at REAL)',
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_run ON digest_runs(session_kind, session_key) WHERE status = 'running'",
    'CREATE TABLE IF NOT EXISTS ledger ('
    ' seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, action TEXT, entry_id INTEGER,'
    ' session_kind TEXT, session_key TEXT, reason TEXT, run_id INTEGER, snapshot TEXT)',
    'CREATE TABLE IF NOT EXISTS counters (k TEXT PRIMARY KEY, n INTEGER DEFAULT 0)',
    'CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)',
    'CREATE TABLE IF NOT EXISTS journal_pending ('
    ' id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE,'
    ' kind TEXT NOT NULL, session_key TEXT NOT NULL, entry_id INTEGER,'
    ' item TEXT NOT NULL, created_at REAL,'
    ' format_version INTEGER NOT NULL DEFAULT 0,'
    ' main_written INTEGER NOT NULL DEFAULT 0)',
    'CREATE INDEX IF NOT EXISTS ix_journal_pending ON journal_pending(kind, session_key)',
)

COLUMNS = ('id, session_kind, session_key, kind, channel, layer, state, text, speaker, uid,'
           ' people, scene, importance, heat, repeat, last_mentioned_at, fusion_count,'
           ' recall_count, superseded_by, created_at, span_from, span_to, sources, pinned,'
           ' digest_state, digest_attempt, next_digest_at, dedupe, updated_at')

# 归档行的唯一幂等标记（Markdown 渲染不可见）：主行用 <!--jp:token-->，
# 素材摘要行用 <!--jm:token:序号-->；补偿时按标记识别是否已写。
JOURNAL_TOKEN_RE = re.compile(r'\s*<!--jp:([^>\s]+)-->\s*$')
JOURNAL_MEDIA_RE = re.compile(r'\s*<!--jm:([^>:\s]+):(\d+)-->\s*$')
JOURNAL_MAIN_RE = re.compile(r'^- \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] ')
JOURNAL_FORMAT_VERSION = 1


def strip_journal_markers(line):
    """去掉主行/素材行末尾内部幂等标记，返回清洗后的业务文本。"""
    text = str(line or '')
    while True:
        updated = JOURNAL_TOKEN_RE.sub('', text)
        updated = JOURNAL_MEDIA_RE.sub('', updated)
        if updated == text:
            return text
        text = updated


def _dumps(value):
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return '[]'


def _loads(raw, default):
    try:
        out = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return out if isinstance(out, type(default)) else default


def dedupe_key(kind, key, ts, role, text):
    body = '%s|%s|%.3f|%s|%s' % (kind, key, float(ts or 0), role or '', (text or '')[:80])
    return hashlib.sha1(body.encode('utf-8')).hexdigest()


class SqliteStore:
    """分层记忆的落库层。线程安全（RLock），写操作走 BEGIN IMMEDIATE。

    连接模式在建连前决定：
    - 可写实例：先抢 <db>.writer 的 flock，拿到后才建目录、建表、恢复、迁移；
    - 只读实例：用 SQLite URI mode=ro + PRAGMA query_only=ON 打开，不建目录、
      不建表、不改 WAL/业务记录，所有写操作在存储层统一抛 ReadOnlyError。
    """

    def __init__(self, path, journal_dir='', live_max=60, logger=None, reader=False):
        self.path = path
        self.reader = bool(reader)
        self.journal_dir = journal_dir
        self.live_max = max(1, int(live_max or 60))
        self.log = logger
        self.lock = threading.RLock()
        self.read_only = False
        self._fd = None
        self.conn = None
        self._dirty = set()
        self._dirty_all = False
        self.media_lookup = None
        if self.reader:
            # 只读实例（控制台）不抢写锁，否则会把真正的主人挡成只读
            self.read_only = True
        else:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            self._acquire_writer()
        self.index = None
        if self.read_only:
            self.conn = self._open_readonly()
            from . import index as index_mod
            self.index = index_mod.ChineseIndex(self)
            self.index.has_fts5 = index_mod.fts5_available(self.conn)
        else:
            try:
                self.conn = self._open_writable()
                self._schema()
            except BaseException:
                try:
                    if self.conn is not None:
                        self.conn.close()
                except Exception:
                    pass
                self._release_writer()
                raise
            # 启动补偿推迟到 media_lookup 就绪后（set_media_lookup），
            # 否则素材摘要行会在 lookup 为空时被静默丢弃。

    # ---------- 基础设施 ----------
    def _open_writable(self):
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=15,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        for pragma in ('PRAGMA journal_mode=WAL', 'PRAGMA synchronous=NORMAL',
                       'PRAGMA busy_timeout=15000', 'PRAGMA foreign_keys=ON'):
            try:
                conn.execute(pragma)
            except sqlite3.Error as error:
                if self.log:
                    self.log.warning('记忆库 PRAGMA 失败（%s）: %s', pragma, error)
        return conn

    def _open_readonly(self):
        if not os.path.exists(self.path):
            raise StorageError('只读模式无法打开不存在的记忆库：%s' % self.path)
        uri = 'file:%s?mode=ro' % urllib.parse.quote(os.path.abspath(self.path), safe='/')
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=15,
                                   isolation_level=None)
        except sqlite3.Error as error:
            raise StorageError('只读打开记忆库失败：%s' % error)
        conn.row_factory = sqlite3.Row
        for pragma in ('PRAGMA busy_timeout=15000', 'PRAGMA query_only=ON'):
            try:
                conn.execute(pragma)
            except sqlite3.Error as error:
                conn.close()
                raise StorageError('设置只读连接失败（%s）: %s' % (pragma, error))
        return conn

    def _require_writable(self):
        if self.read_only:
            raise ReadOnlyError('记忆库为只读模式，拒绝写入：%s' % self.path)

    def in_write_transaction(self):
        with self.lock:
            if self.read_only or self.conn is None:
                return False
            try:
                return bool(self.conn.in_transaction)
            except Exception:
                return False

    @contextlib.contextmanager
    def atomic(self):
        """事务上下文：已在外层事务里时直接复用，不重复提交。"""
        self._require_writable()
        with self.lock:
            if self.conn.in_transaction:
                yield self.conn
                return
            self._begin()
            try:
                yield self.conn
            except BaseException:
                self._commit(False)
                raise
            else:
                self._commit(True)

    def _schema(self):
        with self.lock:
            try:
                for sql in SCHEMA:
                    self.conn.execute(sql)
                cols = {row['name'] for row in self.conn.execute(
                    'PRAGMA table_info(journal_pending)').fetchall()}
                for name, ddl in (('format_version', 'INTEGER NOT NULL DEFAULT 0'),
                                  ('main_written', 'INTEGER NOT NULL DEFAULT 0')):
                    if name not in cols:
                        self.conn.execute(
                            'ALTER TABLE journal_pending ADD COLUMN %s %s' % (name, ddl))
                from . import index as index_mod
                from . import schema_v2
                self.index = index_mod.ChineseIndex(self)
                schema_v2.apply_schema_v2(self.conn, self.index)
            except sqlite3.Error as error:
                raise StorageError('初始化记忆库表结构失败：%s' % error)

    def _acquire_writer(self):
        """同一份库只允许一个进程写。拿不到锁就退化成只读。"""
        if fcntl is None:
            return True
        fd = None
        try:
            fd = os.open(self.path + '.writer', os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fd = fd
            self.read_only = False
            try:
                os.write(fd, ('%d %s\n' % (os.getpid(), time.strftime('%F %T'))).encode('utf-8'))
            except OSError:
                pass
            return True
        except (OSError, IOError):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.read_only = True
            if self.log:
                self.log.warning('记忆库已被其他进程占用，本次以只读方式运行：%s', self.path)
            return False

    def close(self):
        with self.lock:
            if not self.read_only:
                try:
                    if self.conn.in_transaction:
                        self.conn.execute('COMMIT')
                except sqlite3.Error as error:
                    if self.log:
                        self.log.warning('关闭前提交记忆库失败: %s', error)
                    try:
                        self.conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            if self._fd is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                    os.close(self._fd)
                except (OSError, IOError):
                    pass
                self._fd = None

    def _release_writer(self):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            except (OSError, IOError):
                pass
            self._fd = None

    def _begin(self):
        self._require_writable()
        self.conn.execute('BEGIN IMMEDIATE')

    def _mark_dirty(self, kind=None, key=None):
        """登记受影响的会话；事务内推迟到提交成功后再失效缓存。"""
        if self.read_only:
            return
        in_tx = False
        try:
            in_tx = bool(self.conn.in_transaction)
        except Exception:
            in_tx = False
        if not in_tx:
            self._clear_cache(kind, key)
            return
        if kind is None or key is None:
            self._dirty_all = True
            self._dirty.clear()
        elif not self._dirty_all:
            self._dirty.add((kind, str(key)))

    def _apply_dirty(self):
        dirty_all, dirty = self._dirty_all, list(self._dirty)
        self._dirty_all = False
        self._dirty.clear()
        if dirty_all:
            self._clear_cache()
        else:
            for kind, key in dirty:
                self._clear_cache(kind, key)

    def _discard_dirty(self):
        self._dirty_all = False
        self._dirty.clear()

    def _commit(self, ok=True):
        """提交/回滚；提交失败抛 CommitError，不再静默吞掉。

        缓存失效在 COMMIT 成功之后执行：事务失败回滚时数据库未变化，
        不误清缓存；提交后立刻清掉，避免并发读把提交前的旧数据留在缓存里。
        """
        if not ok:
            if self.conn.in_transaction:
                try:
                    self.conn.execute('ROLLBACK')
                except sqlite3.Error as error:
                    if self.log:
                        self.log.warning('回滚记忆事务失败: %s', error)
            self._discard_dirty()
            return
        try:
            self.conn.execute('COMMIT')
        except sqlite3.Error as error:
            try:
                if self.conn.in_transaction:
                    self.conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            self._discard_dirty()
            if self.log:
                self.log.error('提交记忆事务失败: %s', error)
            raise CommitError('提交记忆事务失败: %s' % error)
        self._apply_dirty()

    def save(self):
        """安全提交共享连接：与其它事务共用存储锁；失败抛 CommitError。"""
        with self.lock:
            if self.read_only or not self.conn.in_transaction:
                return False
            self._commit(True)
            return True

    def recall_acl_epoch(self):
        with self.lock:
            return self._meta('recall_acl_epoch', '0')

    def _meta(self, key, default=None):
        row = self.conn.execute('SELECT v FROM meta WHERE k = ?', (key,)).fetchone()
        return row['v'] if row else default

    def _set_meta(self, key, value):
        self._require_writable()
        self.conn.execute('INSERT INTO meta(k, v) VALUES(?, ?) '
                          'ON CONFLICT(k) DO UPDATE SET v = excluded.v', (key, str(value)))

    def _counter(self, key, delta=0):
        if self.read_only:
            if int(delta or 0) != 0:
                self._require_writable()
            row = self.conn.execute('SELECT n FROM counters WHERE k = ?', (key,)).fetchone()
            return int(row['n']) if row else 0
        self.conn.execute('INSERT INTO counters(k, n) VALUES(?, ?) '
                          'ON CONFLICT(k) DO UPDATE SET n = n + excluded.n', (key, int(delta)))
        row = self.conn.execute('SELECT n FROM counters WHERE k = ?', (key,)).fetchone()
        return int(row['n']) if row else 0

    def set_media_lookup(self, lookup, flush=True):
        """注入素材摘要查询并触发启动归档补偿（必须在 lookup 就绪后）。"""
        self.media_lookup = lookup
        if not flush or self.read_only:
            return 0
        try:
            return self.flush_pending_journals(verify=True)
        except StorageError as error:
            if self.log:
                self.log.warning('启动归档补偿失败（队列保留）: %s', error)
            return -1

    @staticmethod
    def _clear_cache(kind=None, key=None):
        try:
            from . import inject
            if kind is None or key is None:
                inject.clear_cache()
            else:
                inject.clear_cache(kind, key)
        except Exception:
            pass

    # ---------- 写 ----------
    def insert(self, session_kind, session_key, text, role='user', name='', uid=None,
               ts=None, layer='L1', kind='raw', channel='dialog', importance=None,
               heat=1.0, repeat=1.0, sources=None, span=None, digest_state='none',
               dedupe=None, pinned=0, scene=''):
        self._require_writable()
        text = str(text or '').strip()
        if not text:
            return None
        now = time.time()
        ts = float(ts or now)
        dedupe = dedupe or dedupe_key(session_kind, session_key, ts, role, text)
        people = [name] if name else []
        row = (kind, channel, layer, 'live', session_kind, str(session_key), text[:4000],
               role or '', str(uid or ''), _dumps(people), scene or '',
               float(importance) if importance is not None else 0.5,
               float(heat), float(repeat), ts, 0, 0, None, ts,
               span[0] if span else None, span[1] if span else None,
               _dumps(sources) if sources else None, int(pinned or 0),
               digest_state, 0, None, dedupe, now)
        with self.lock:
            try:
                self.conn.execute(
                    'INSERT OR IGNORE INTO entries (kind, channel, layer, state, session_kind,'
                    ' session_key, text, speaker, uid, people, scene, importance, heat, repeat,'
                    ' last_mentioned_at, fusion_count, recall_count, superseded_by, created_at,'
                    ' span_from, span_to, sources, pinned, digest_state, digest_attempt,'
                    ' next_digest_at, dedupe, updated_at)'
                    ' VALUES (' + ','.join('?' * 28) + ')', row)
            except sqlite3.Error as error:
                if self.log:
                    self.log.warning('写入记忆失败: %s', error)
                if self.conn.in_transaction:
                    raise
                return None
            row = self.conn.execute('SELECT id FROM entries WHERE dedupe = ?', (dedupe,)).fetchone()
            self._mark_dirty(session_kind, session_key)
            return row['id']

    def _record_permit_tx(self, kind, key, entry_id, text, name='', uid=None, permit=None):
        """在当前写事务内写入 origin、人物关系、中文索引投影及学习任务。"""
        if permit is None or not entry_id:
            return
        from .eligibility import PERM_LEX, PERM_RECALL, normalize_scope, normalize_uid
        k, s = normalize_scope(kind, key)
        if not k or not s:
            return
        actor = normalize_uid(permit.actor_uid or uid)
        self.conn.execute(
            'INSERT OR IGNORE INTO origin '
            '(k, s, e, event, actor, src, policy, flags, mask) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (k, s, int(entry_id), permit.event_key, actor, permit.source_type,
             int(permit.policy_version), int(permit.safety_flags), int(permit.mask)),
        )
        if actor:
            lbl = str(name or actor).strip()[:40] or actor
            self.conn.execute(
                'INSERT INTO person (k, s, uid, label) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(k, s, uid) DO UPDATE SET label = excluded.label',
                (k, s, actor, lbl),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO mention (k, s, e, uid, role) VALUES (?, ?, ?, ?, 'speaker')",
                (k, s, int(entry_id), actor),
            )
        if permit.allows(PERM_RECALL) and getattr(self, 'index', None) is not None:
            self.index.index_entry(self.conn, k, s, int(entry_id), text)
        if k == 'group' and permit.allows(PERM_LEX):
            now = time.time()
            for task in ('jargon', 'expression'):
                self.conn.execute(
                    'INSERT OR IGNORE INTO learn_work '
                    "(k, s, e, task, state, policy, attempts, due_at) "
                    "VALUES (?, ?, ?, ?, 'waiting', ?, 0, ?)",
                    (k, s, int(entry_id), task, int(permit.policy_version), now),
                )

    def remember(self, kind, key, role, text, name='', uid=None, ts=None, permit=None):
        """记一条到 L1 窗口；超出 live_max 的最老条目挤到 DL1 等整理。

        数据库事务提交成功后才把下沉内容记入待归档队列并尝试写 Markdown；
        写归档失败时待补偿记录留在库里，由后续 flush_pending_journals 重试。
        """
        self._require_writable()
        if permit is not None:
            from .eligibility import PERM_ARCHIVE, SourcePermit, normalize_scope
            if (not isinstance(permit, SourcePermit)
                    or normalize_scope(kind, key) != normalize_scope(permit.session_kind, permit.session_key)
                    or not permit.allows(PERM_ARCHIVE)):
                return [], 0
        dropped = []
        with self.lock:
            self._begin()
            try:
                inserted = self.insert(kind, key, text, role=role, name=name, uid=uid, ts=ts)
                if str(text or '').strip() and inserted is None:
                    raise sqlite3.OperationalError('insert 未返回条目 id')
                if permit is not None and inserted:
                    self._record_permit_tx(kind, key, inserted, text, name=name, uid=uid, permit=permit)
                rows = self.conn.execute(
                    'SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                    " AND layer = 'L1' ORDER BY created_at ASC, id ASC", (kind, str(key))).fetchall()
                overflow = rows[:max(0, len(rows) - self.live_max)]
                if overflow:
                    ids = [r['id'] for r in overflow]
                    now = time.time()
                    self.conn.execute(
                        'UPDATE entries SET layer = ?, digest_state = ?, next_digest_at = ?,'
                        ' updated_at = ? WHERE id IN (' + ','.join('?' * len(ids)) + ')',
                        ['DL1', 'pending', now, now] + ids)
                    from .eligibility import PERM_FACT, POLICY_VERSION
                    for oid in ids:
                        orow = self.conn.execute(
                            'SELECT mask, policy FROM origin WHERE k = ? AND s = ? AND e = ?',
                            (kind, str(key), int(oid)),
                        ).fetchone()
                        if orow and (int(orow['mask']) & PERM_FACT):
                            self.conn.execute(
                                'INSERT OR IGNORE INTO learn_work '
                                "(k, s, e, task, state, policy, attempts, due_at) "
                                "VALUES (?, ?, ?, 'digest', 'waiting', ?, 0, ?)",
                                (kind, str(key), int(oid), int(orow['policy'] or POLICY_VERSION), now),
                            )
                    dropped = [{'role': r['speaker'], 'content': r['text'], 'ts': r['created_at'],
                                'name': (_loads(r['people'], []) or [''])[0],
                                '_entry_id': r['id']} for r in overflow]
                    total = self._counter(self._journal_bucket(kind, key), len(ids))
                else:
                    total = int(self._counter(self._journal_bucket(kind, key), 0))
                if dropped:
                    self._queue_journal(kind, key, dropped)
                self._commit(True)
            except sqlite3.Error as error:
                self._commit(False)
                if self.log:
                    self.log.warning('remember 失败: %s', error)
                return [], 0
            except BaseException:
                self._commit(False)
                raise
        if dropped:
            # 归档写入失败时待补偿记录留在 journal_pending，下次重试；不重复追加。
            # 数据库已提交，补偿异常不能把整条记忆写入报告为失败。
            try:
                self.flush_pending_journals(kind, key)
            except Exception as error:
                if self.log:
                    self.log.warning('归档补偿写入失败（已保留队列）: %s', error)
        return dropped, total

    def supersede(self, kind, key, match, reason='corrected'):
        """把与 match(text 子串) 匹配的旧事实标记失效，避免纠正后反复召回。"""
        self._require_writable()
        needle = str(match or '').strip()
        if not needle:
            return 0
        with self.lock:
            rows = self.conn.execute(
                'SELECT id FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND superseded_by IS NULL AND state IN ('live', 'faded')"
                ' AND text LIKE ? ORDER BY created_at DESC LIMIT 20',
                (kind, str(key), '%' + needle + '%')).fetchall()
            ids = [r['id'] for r in rows]
            if not ids:
                return 0
            now = time.time()
            # superseded_by 记成自己之外的一个哨兵：-1 表示被纠正/失效，不指向具体新行。
            self.conn.execute(
                'UPDATE entries SET superseded_by = -1, updated_at = ? WHERE id IN ('
                + ','.join('?' * len(ids)) + ')', [now] + ids)
            if getattr(self, 'index', None) is not None:
                for sid in ids:
                    self.index.remove_entry(self.conn, kind, key, int(sid))
            self._mark_dirty(kind, key)
            return len(ids)

    def remember_meta(self, kind, key, role, text, name='', uid=None, ts=None, **meta):
        """写入 L1 并附带来源/事实主体/证据类型（存 scene 字段，不新增列）。"""
        self._require_writable()
        try:
            payload = _dumps(meta) if meta else ''
        except (TypeError, ValueError):
            payload = ''
        with self.lock:
            self._begin()
            try:
                inserted = self.insert(kind, key, text, role=role, name=name, uid=uid, ts=ts,
                                       scene=payload)
                if str(text or '').strip() and inserted is None:
                    raise sqlite3.OperationalError('insert 未返回条目 id')
                rows = self.conn.execute(
                    'SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                    " AND layer = 'L1' ORDER BY created_at ASC, id ASC", (kind, str(key))).fetchall()
                overflow = rows[:max(0, len(rows) - self.live_max)]
                if overflow:
                    ids = [r['id'] for r in overflow]
                    now = time.time()
                    self.conn.execute(
                        'UPDATE entries SET layer = ?, digest_state = ?, next_digest_at = ?,'
                        ' updated_at = ? WHERE id IN (' + ','.join('?' * len(ids)) + ')',
                        ['DL1', 'pending', now, now] + ids)
                self._commit(True)
            except sqlite3.Error as error:
                self._commit(False)
                if self.log:
                    self.log.warning('remember_meta 失败: %s', error)
                return None
            except BaseException:
                self._commit(False)
                raise
        return inserted

    # ---------- 读 ----------
    def history(self, kind, key, limit=None):
        with self.lock:
            sql = ('SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                   " AND layer = 'L1' AND state = 'live'"
                   ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                   ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 2) != 0)')
            args = [kind, str(key)]
            if limit and limit > 0:
                rows = list(reversed(self.conn.execute(sql + ' ORDER BY created_at DESC, id DESC LIMIT ?',
                                                       args + [limit]).fetchall()))
            else:
                rows = self.conn.execute(sql + ' ORDER BY created_at ASC, id ASC', args).fetchall()
        out = []
        for row in rows:
            people = _loads(row['people'], [])
            out.append({'role': 'assistant' if row['speaker'] == 'assistant' else 'user',
                        'content': row['text'], 'ts': row['created_at'],
                        'name': people[0] if people else '',
                        'uid': int(row['uid']) if str(row['uid']).isdigit() else row['uid']})
        return out[-limit:] if limit else out

    def rows(self, kind, key, layer, limit=None, order='DESC', recall_only=False):
        with self.lock:
            sql = ('SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                   " AND layer = ? AND state IN ('live', 'faded')")
            if recall_only:
                sql += (' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                        ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 2) != 0)')
            sql += ' ORDER BY created_at ' + order
            args = [kind, str(key), layer]
            if limit:
                sql += ' LIMIT ?'
                args.append(int(limit))
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def sessions(self):
        with self.lock:
            rows = self.conn.execute(
                'SELECT DISTINCT session_kind, session_key FROM entries').fetchall()
        return [(r['session_kind'], r['session_key']) for r in rows]

    def counts(self, kind=None, key=None):
        sql = 'SELECT layer, COUNT(*) AS n, SUM(LENGTH(text)) AS chars FROM entries'
        args = []
        where = []
        if kind is not None:
            where.append('session_kind = ?')
            args.append(kind)
        if key is not None:
            where.append('session_key = ?')
            args.append(str(key))
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' GROUP BY layer'
        with self.lock:
            return {r['layer']: {'n': int(r['n']), 'chars': int(r['chars'] or 0)}
                    for r in self.conn.execute(sql, args).fetchall()}

    # ---------- 检索 ----------
    def search(self, query, limit=6, kind=None, key=None, layers=None, partial=False):
        """关键词召回 + 打分排序。命中不涨热度（只 attend 才涨）。"""
        query = str(query or '').strip()
        if not query:
            return []
        terms = self._terms(query)
        if not terms:
            return []
        like = ['%' + t + '%' for t in terms[:4]]
        if partial:
            like = ['%' + t + '%' for t in terms[:8]]
        where = '(' + (' OR ' if partial else ' AND ').join(['text LIKE ?'] * len(like)) + ')'
        # 淡出的不消失：仍然能搜到，只是排在后面（"忘掉"= 不再主动注入，不是删）
        sql = ('SELECT ' + COLUMNS + ' FROM entries WHERE ' + where +
               " AND state IN ('live', 'faded') AND superseded_by IS NULL"
               ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
               ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 2) != 0)')
        args = list(like)
        if layers:
            sql += ' AND layer IN (' + ','.join('?' for _ in layers) + ')'
            args.extend(layers)
        if kind:
            sql += ' AND session_kind = ?'
            args.append(kind)
        if key is not None:
            sql += ' AND session_key = ?'
            args.append(str(key))
        sql += ' ORDER BY created_at DESC LIMIT 400'
        with self.lock:
            rows = [dict(r) for r in self.conn.execute(sql, args).fetchall()]
        now = time.time()
        lower = query.lower()
        scored = []
        for row in rows:
            body = row['text'].lower()
            coverage = sum(1 for t in terms if t in body) / float(len(terms))
            if lower in body:
                coverage = min(1.0, coverage + 0.3)
            if partial and coverage < 0.25:
                continue
            fresh = 1.0 / (1.0 + max(0.0, now - (row['created_at'] or now)) / (7 * 86400.0))
            scored.append((0.55 * coverage + 0.25 * fresh +
                           0.12 * float(row['importance'] or 0) +
                           0.08 * {'DL3': 1.0, 'L2': 0.8, 'DL2': 0.6, 'L1': 0.5, 'DL1': 0.3}.get(row['layer'], 0.3),
                           row))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        out = []
        for value, row in scored[:max(1, int(limit))]:
            people = _loads(row.get('people'), [])
            speaker = str(row.get('speaker') or '')
            source = '助手旧回答' if speaker == 'assistant' else (
                str(people[0]) if isinstance(people, list) and people and people[0] else '')
            out.append({'id': row['id'], 'text': row['text'], 'layer': row['layer'],
                        'kind': row['kind'], 'score': round(value, 4), 'speaker': speaker,
                        'source': source, 'people': people if isinstance(people, list) else [],
                        'when': time.strftime('%m-%d', time.localtime(row['created_at'] or now)),
                        'session': '%s:%s' % (row['session_kind'], row['session_key'])})
        return out

    @staticmethod
    def _terms(query):
        out = []
        lower = str(query or '').lower()
        for piece in lower.replace('，', ' ').replace('。', ' ').split():
            if len(piece) >= 2:
                out.append(piece)
        zh = ''.join(ch for ch in lower if '\u4e00' <= ch <= '\u9fa5')
        for i in range(max(0, len(zh) - 1)):
            gram = zh[i:i + 2]
            if gram not in out:
                out.append(gram)
        return out[:8]

    # ---------- 信号 ----------
    def touch_entry(self, entry_id, now=None):
        """被再次提到：涨热度、涨重复度。同一天只算一次（见 tiers.touch）。"""
        self._require_writable()
        from . import tiers
        now = time.time() if now is None else now
        with self.lock:
            row = self.conn.execute('SELECT ' + COLUMNS + ' FROM entries WHERE id = ?',
                                    (int(entry_id),)).fetchone()
            if not row:
                return False
            patch = tiers.touch(dict(row), now)
            sets = ','.join('%s = ?' % k for k in patch)
            self.conn.execute('UPDATE entries SET ' + sets + ', updated_at = ? WHERE id = ?',
                              list(patch.values()) + [now, int(entry_id)])
            self._mark_dirty(row['session_kind'], row['session_key'])
            return True

    def attend(self, ids, now=None, kind=None, key=None):
        self._require_writable()
        now = time.time() if now is None else now
        done = 0
        with self.lock:
            self._begin()
            try:
                for entry_id in (ids or []):
                    try:
                        entry_id = int(entry_id)
                    except (TypeError, ValueError):
                        continue
                    sql = ('SELECT id FROM entries WHERE id = ?'
                           ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                           ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 2) != 0)')
                    args = [entry_id]
                    if kind is not None:
                        sql += ' AND session_kind = ?'
                        args.append(kind)
                    if key is not None:
                        sql += ' AND session_key = ?'
                        args.append(str(key))
                    row = self.conn.execute(sql, args).fetchone()
                    if not row:
                        continue
                    self.conn.execute('UPDATE entries SET recall_count = recall_count + 1,'
                                      ' last_mentioned_at = ?, updated_at = ? WHERE id = ?',
                                      (now, now, entry_id))
                    self._mark_dirty(kind, key)
                    done += 1
                self._commit(True)
            except BaseException:
                self._commit(False)
                raise
        return done

    def forget(self, entry_id, reason='manual', run_id=0):
        """删除前先写台账（同事务）。删除只发生在明确要求时。"""
        self._require_writable()
        with self.lock:
            row = self.conn.execute('SELECT ' + COLUMNS + ' FROM entries WHERE id = ?',
                                    (int(entry_id),)).fetchone()
            if not row:
                return False
            self._begin()
            try:
                self.conn.execute(
                    'INSERT INTO ledger(at, action, entry_id, session_kind, session_key, reason,'
                    ' run_id, snapshot) VALUES(?,?,?,?,?,?,?,?)',
                    (time.time(), 'forget', int(entry_id), row['session_kind'], row['session_key'],
                     reason, run_id, json.dumps(dict(row), ensure_ascii=False)))
                if getattr(self, 'index', None) is not None:
                    descendants = self.conn.execute(
                        'WITH RECURSIVE d(e) AS (SELECT derived FROM entry_source WHERE k=? AND s=? AND source=? '
                        'UNION SELECT es.derived FROM entry_source es JOIN d ON es.source=d.e WHERE es.k=? AND es.s=?) '
                        'SELECT e FROM d',
                        (row['session_kind'], row['session_key'], int(entry_id),
                         row['session_kind'], row['session_key'])).fetchall()
                    for related in [int(entry_id)] + [int(v['e']) for v in descendants]:
                        self.index.remove_entry(self.conn, row['session_kind'], row['session_key'], related)
                self.conn.execute('DELETE FROM entries WHERE id = ?', (int(entry_id),))
                self._mark_dirty(row['session_kind'], row['session_key'])
                self._commit(True)
            except BaseException:
                self._commit(False)
                raise
            return True

    def fade(self, entry_id):
        self._require_writable()
        with self.lock:
            row = self.conn.execute(
                'SELECT session_kind, session_key FROM entries WHERE id = ?',
                (int(entry_id),)).fetchone()
            self.conn.execute("UPDATE entries SET state = 'faded', updated_at = ? WHERE id = ?",
                              (time.time(), int(entry_id)))
            if row:
                self._mark_dirty(row['session_kind'], row['session_key'])
            return True

    # ---------- 整理批次 ----------
    def pending_batches(self, min_batch=10):
        """哪些会话攒够了待整理的原文。"""
        now = time.time()
        with self.lock:
            # 退避到期才捞：失败过的批次不会每 120 秒重试一次
            # failed 也属于「留在 DL1 等待下轮」的可重试状态：退避到期后继续重试，
            # 标记本身保留给上层统计/界面识别，不会永久卡死。
            rows = self.conn.execute(
                "SELECT session_kind, session_key, COUNT(*) AS n, MIN(next_digest_at) AS due"
                " FROM entries WHERE layer = 'DL1' AND digest_state IN ('pending', 'failed')"
                ' AND (next_digest_at IS NULL OR next_digest_at <= ?)'
                ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 4) != 0)'
                ' GROUP BY session_kind, session_key HAVING n >= ? ORDER BY due ASC',
                (now, max(1, int(min_batch)))).fetchall()
        return [{'kind': r['session_kind'], 'key': r['session_key'], 'n': int(r['n'])}
                for r in rows]

    def take_pending(self, kind, key, limit=60):
        now = time.time()
        with self.lock:
            rows = self.conn.execute(
                'SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND layer = 'DL1' AND digest_state IN ('pending', 'failed')"
                ' AND (next_digest_at IS NULL OR next_digest_at <= ?)'
                ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 4) != 0)'
                ' ORDER BY created_at ASC, id ASC LIMIT ?',
                (kind, str(key), now, int(limit))).fetchall()
            return [dict(r) for r in rows]

    def idle_for(self, kind, key):
        """这个会话安静了多久（秒）——据 L1 里最后一条算。"""
        with self.lock:
            row = self.conn.execute(
                "SELECT MAX(created_at) AS last FROM entries WHERE session_kind = ? AND session_key = ?"
                " AND layer = 'L1'", (kind, str(key))).fetchone()
        last = row['last'] if row and row['last'] else 0
        return 1e9 if not last else max(0.0, time.time() - last)

    def start_run(self, kind, key):
        self._require_writable()
        with self.lock:
            try:
                cur = self.conn.execute(
                    "INSERT INTO digest_runs(session_kind, session_key, status, started_at)"
                    " VALUES(?,?, 'running', ?)", (kind, str(key), time.time()))
                return cur.lastrowid
            except sqlite3.IntegrityError:
                return None

    def finish_run(self, run_id, status, raw='', error=''):
        self._require_writable()
        with self.lock:
            cur = self.conn.execute(
                'UPDATE digest_runs SET status = ?, raw_output = ?, error = ?,'
                ' ended_at = ? WHERE id = ?',
                (status, str(raw)[:4000], str(error)[:500], time.time(), int(run_id)))
            if not cur.rowcount:
                raise StorageError('整理运行记录不存在：%s' % run_id)
            return cur.rowcount

    def crash_recovery(self):
        """上次崩溃留下的 running 记录收回，否则那个会话永远整理不了。"""
        self._require_writable()
        with self.lock:
            self.conn.execute("UPDATE digest_runs SET status = 'crashed', ended_at = ?"
                              " WHERE status = 'running'", (time.time(),))


    # ---------- 批量改层 / 摘要 ----------
    def patch(self, ids, **fields):
        self._require_writable()
        ids = [int(i) for i in (ids or []) if str(i).strip()]
        if not ids or not fields:
            return 0
        sets = ','.join('%s = ?' % key for key in fields)
        with self.lock:
            cur = self.conn.execute(
                'UPDATE entries SET ' + sets + ' WHERE id IN (' + ','.join('?' * len(ids)) + ')',
                list(fields.values()) + ids)
            if cur.rowcount:
                self._mark_dirty()
            return cur.rowcount

    def summary_exists(self, src_key):
        with self.lock:
            row = self.conn.execute('SELECT id FROM entries WHERE dedupe = ?', (src_key,)).fetchone()
        return bool(row)

    def summaries(self, kind, key, limit=40):
        with self.lock:
            rows = self.conn.execute(
                'SELECT ' + COLUMNS + ' FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND layer = 'DL3' AND state = 'live' AND superseded_by IS NULL"
                ' AND EXISTS (SELECT 1 FROM origin o WHERE o.k = entries.session_kind'
                ' AND o.s = entries.session_key AND o.e = entries.id AND (o.mask & 2) != 0)'
                ' ORDER BY created_at DESC LIMIT ?',
                (kind, str(key), int(limit))).fetchall()
        return [dict(r) for r in rows]

    def decay_pass(self, cfg=None):
        """跑一遍衰减：太冷的 DL1 淡出（不物理删除）。返回淡出条数。"""
        self._require_writable()
        from . import tiers
        now = time.time()
        faded = 0
        with self.lock:
            self._begin()
            try:
                rows = self.conn.execute(
                    "SELECT " + COLUMNS + " FROM entries WHERE layer = 'DL1' AND state = 'live'").fetchall()
                for row in rows:
                    gone, keep = tiers.should_forget(dict(row), now, cfg)
                    if gone:
                        self.conn.execute(
                            "UPDATE entries SET state = 'faded', updated_at = ? WHERE id = ?",
                            (now, row['id']))
                        self._mark_dirty(row['session_kind'], row['session_key'])
                        faded += 1
                self._commit(True)
            except BaseException:
                self._commit(False)
                raise
        return faded

    # ---------- 归档文件（人肉可读，保留） ----------
    def _journal_bucket(self, kind, key):
        return '%s-%s' % ('groups' if kind == 'group' else 'private', key)

    def journal_path(self, kind, key):
        if not self.read_only:
            os.makedirs(self.journal_dir, exist_ok=True)
        return os.path.join(self.journal_dir, self._journal_bucket(kind, key) + '.md')

    def _journal_line(self, item, token=None):
        stamp = time.strftime('%Y-%m-%d %H:%M',
                              time.localtime(item.get('ts') or time.time()))
        who = str(item.get('name') or ('助手' if item.get('role') == 'assistant' else '有人'))
        who = who.replace('\n', ' ').replace('\r', ' ').strip() or '有人'
        # 疑似敏感信息不写入长期 Markdown 归档。
        body = redact(str(item.get('content') or '')).replace('\n', ' ').replace('\r', ' ')
        line = '- [%s] %s: %s' % (stamp, who, body[:400])
        if token:
            clean = re.sub(r'[^A-Za-z0-9_.:-]', '', str(token))
            if clean:
                line += ' <!--jp:%s-->' % clean
        return line

    def _journal_media_lines(self, kind, key, item):
        """关联的脱敏素材摘要缩进行；查询失败向上抛出，不当作「没有素材」。"""
        lookup = getattr(self, 'media_lookup', None)
        if lookup is None or not isinstance(item, dict):
            return []
        if item.get('role') == 'assistant' or item.get('sensitive'):
            return []
        lines = lookup(kind, key, item.get('ts') or item.get('created_at'))
        return [str(x).replace('\n', ' ').replace('\r', ' ').strip() for x in (lines or []) if str(x).strip()][:8]

    def _queue_journal(self, kind, key, dropped):
        """在当前事务内登记待写 Markdown 的条目（新队列 format_version=1）。"""
        for item in dropped:
            entry_id = item.get('_entry_id')
            token = 'e%d' % entry_id if entry_id is not None else dedupe_key(
                kind, key, item.get('ts'), item.get('role'), item.get('content'))
            clean = {k: v for k, v in item.items() if k != '_entry_id'}
            self.conn.execute(
                'INSERT OR IGNORE INTO journal_pending(token, kind, session_key, entry_id, item,'
                ' created_at, format_version, main_written)'
                ' VALUES(?,?,?,?,?,?,?,0)',
                (token, kind, str(key), entry_id,
                 json.dumps(clean, ensure_ascii=False), time.time(),
                 JOURNAL_FORMAT_VERSION))

    def journal_legacy_matches(self):
        """累计按文本确认的旧主行数。旧文件缺少身份标记，同文匹配存在歧义。"""
        with self.lock:
            return self.conn.execute(
                "SELECT count(*) FROM meta WHERE k GLOB 'journal_legacy:*'").fetchone()[0]

    def _claim_legacy_line(self, bucket, row, candidates):
        # 旧归档只追加。持久记录主行位置的归属，即使删队列后重启也不能再认领。
        for number, marker, media in candidates:
            if marker and row['entry_id'] is not None:
                continue
            key = 'journal_legacy:%s:%d' % (self._journal_bucket(*bucket), number)
            owner = self._meta(key)
            if owner == row['token']:
                return media
            if owner is None:
                self._set_meta(key, row['token'])
                if self.log:
                    self.log.warning('旧归档按文本匹配主行，历史同文归属可能有歧义')
                return media
        return None

    def flush_pending_journals(self, kind=None, key=None, verify=None):
        """把待归档队列写到 Markdown；成功一条删一条，失败保留并返回失败条数。

        新队列（format_version>=1）严格按主行唯一标记 <!--jp:token--> 判断是否已写；
        旧队列优先匹配标记，再按历史主行和所属素材段兼容。verify 仅保留调用兼容，
        每次都核验文件，不能仅凭 main_written 跳过已丢失的主行。
        文件读取、写入、同步或队列删除失败都计入失败数并保留队列。
        """
        self._require_writable()
        with self.lock:
            try:
                pending = self.conn.execute(
                    'SELECT token, kind, session_key, entry_id, item, format_version,'
                    ' main_written FROM journal_pending ORDER BY id ASC').fetchall()
            except sqlite3.Error as error:
                raise StorageError('读取归档待补偿队列失败：%s' % error)
            if kind is not None or key is not None:
                pending = [row for row in pending
                           if (kind is None or row['kind'] == kind) and
                           (key is None or str(row['session_key']) == str(key))]
            if not pending:
                return 0
            failed = 0
            blocked = set()
            scans = {}
            legacy_lines = {}
            for row in pending:
                if not row['format_version']:
                    bucket = (row['kind'], row['session_key'])
                    legacy_lines.setdefault(bucket, set()).add(
                        self._journal_line(_loads(row['item'], {})))

            def mark_failed(bucket):
                nonlocal failed
                failed += 1
                blocked.add(bucket)

            for row in pending:
                bucket = (row['kind'], str(row['session_key']))
                if bucket in blocked:
                    continue
                if bucket not in scans:
                    try:
                        scans[bucket] = self._scan_journal(*bucket, legacy_lines.get(bucket, ()))
                    except (StorageError, OSError) as error:
                        if self.log:
                            self.log.warning('读取归档文件失败（保留队列）: %s', error)
                        mark_failed(bucket)
                        continue
                main_tokens, media_tokens, segments = scans[bucket]
                item = _loads(row['item'], {})
                token = str(row['token'])
                confirmed = token in main_tokens
                old_media = Counter()
                if not row['format_version']:
                    candidates = segments.get(self._journal_line(item), ())
                    if confirmed:
                        old_media = next((media for _, marker, media in candidates
                                          if marker == token), Counter())
                    else:
                        try:
                            matched = self._claim_legacy_line(bucket, row, candidates)
                        except sqlite3.Error:
                            mark_failed(bucket)
                            continue
                        if matched is not None:
                            confirmed = True
                            old_media = matched
                if not confirmed:
                    if not self._append_journal_lines(row['kind'], row['session_key'],
                                                      [item], token=token):
                        mark_failed(bucket)
                        continue
                    main_tokens.add(token)
                # 主行已确认：未确认时先写主行；已确认也要重新确认文件持久化。
                if not self._fsync_journal(row['kind'], row['session_key']):
                    mark_failed(bucket)
                    continue
                if not row['main_written']:
                    if not self._set_pending_meta(token, 'main_written'):
                        mark_failed(bucket)
                        continue
                # 素材摘要：按 token:序号 幂等标记写入，失败保留队列。
                try:
                    media_lines = self._journal_media_lines(row['kind'], row['session_key'],
                                                            item)
                except Exception as error:
                    if self.log:
                        self.log.warning('查询素材摘要失败（保留队列）: %s',
                                         type(error).__name__)
                    mark_failed(bucket)
                    continue
                missing = []
                for index, media in enumerate(media_lines, 1):
                    if '%s:%d' % (token, index) in media_tokens:
                        continue
                    if old_media[media]:
                        old_media[media] -= 1
                        continue
                    missing.append((index, media))
                if missing:
                    if not self._append_journal_media(row['kind'], row['session_key'],
                                                      missing, token):
                        mark_failed(bucket)
                        continue
                    for index, _media in missing:
                        media_tokens.add('%s:%d' % (token, index))
                    if not self._fsync_journal(row['kind'], row['session_key']):
                        mark_failed(bucket)
                        continue
                # 确认主行和素材均已写入并持久化后再删队列。
                if not self._delete_pending(token):
                    mark_failed(bucket)
                    continue
            if failed and self.log:
                self.log.warning('仍有 %d 条归档待补偿（%s）', failed, self.path)
            return failed

    def _set_pending_meta(self, token, field):
        if field not in ('main_written',):
            return False
        try:
            return self.conn.execute(
                'UPDATE journal_pending SET %s = 1 WHERE token = ?' % field, (token,)).rowcount == 1
        except sqlite3.Error as error:
            if self.log:
                self.log.warning('更新归档补偿状态失败: %s', error)
            return False

    def _delete_pending(self, token):
        try:
            return self.conn.execute(
                'DELETE FROM journal_pending WHERE token = ?', (token,)).rowcount == 1
        except sqlite3.Error as error:
            if self.log:
                self.log.warning('清理归档补偿记录失败: %s', error)
            return False

    def _scan_journal(self, kind, key, legacy_lines=()):
        """只为待兼容的旧主行收集各自的无标记素材，不跨主行去重。"""
        main_tokens, media_tokens, segments = set(), set(), {}
        path = self.journal_path(kind, key)
        try:
            handle = open(path, encoding='utf-8')
        except FileNotFoundError:
            return main_tokens, media_tokens, segments
        except OSError as error:
            raise StorageError('读取归档文件失败：%s' % type(error).__name__)
        current = None
        try:
            with handle:
                for number, raw in enumerate(handle, 1):
                    if not raw.endswith('\n'):
                        raise StorageError('归档末行不完整，保留队列')
                    line = raw.rstrip('\n')
                    if JOURNAL_MAIN_RE.match(line):
                        current = None
                        match = JOURNAL_TOKEN_RE.search(line)
                        marker = match.group(1) if match else None
                        if marker:
                            main_tokens.add(marker)
                        if legacy_lines:
                            plain = strip_journal_markers(line)
                            if plain in legacy_lines:
                                current = Counter()
                                segments.setdefault(plain, []).append((number, marker, current))
                    elif line:
                        match = JOURNAL_MEDIA_RE.search(line)
                        if match:
                            media_tokens.add('%s:%s' % (match.group(1), match.group(2)))
                        elif current is not None:
                            current[line.strip()] += 1
        except UnicodeError as error:
            raise StorageError('解码归档文件失败：%s' % type(error).__name__)
        except OSError as error:
            raise StorageError('读取归档文件失败：%s' % type(error).__name__)
        return main_tokens, media_tokens, segments

    def _fsync_journal(self, kind, key):
        try:
            path = self.journal_path(kind, key)
            with open(path, 'r+', encoding='utf-8') as handle:
                handle.flush()
                os.fsync(handle.fileno())
            return True
        except OSError as error:
            if self.log:
                self.log.warning('同步归档文件失败（保留队列）: %s', type(error).__name__)
            return False

    def _append_journal_media(self, kind, key, missing, token=None):
        """追加素材摘要行；missing 为 [(序号, 文本)]，带 <!--jm:token:序号--> 标记。"""
        if not missing:
            return True
        try:
            path = self.journal_path(kind, key)
            with self.lock:
                with open(path, 'a', encoding='utf-8') as handle:
                    for index, line in missing:
                        suffix = ''
                        if token:
                            clean = re.sub(r'[^A-Za-z0-9_.:-]', '', str(token))
                            if clean:
                                suffix = ' <!--jm:%s:%d-->' % (clean, int(index))
                        handle.write(str(line) + suffix + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
            return True
        except OSError as error:
            if self.log:
                self.log.warning('写归档素材摘要失败: %s', type(error).__name__)
            return False

    def pending_journals(self, kind=None, key=None):
        with self.lock:
            cols = {row['name'] for row in self.conn.execute(
                'PRAGMA table_info(journal_pending)').fetchall()}
            select = 'token, kind, session_key, entry_id, item, created_at'
            # 只读实例也可能遇到上次升级中断、只增加了一列的库。
            for name in ('format_version', 'main_written'):
                select += ', ' + (name if name in cols else '0 AS ' + name)
            sql = 'SELECT ' + select + ' FROM journal_pending'
            args = []
            where = []
            if kind is not None:
                where.append('kind = ?')
                args.append(kind)
            if key is not None:
                where.append('session_key = ?')
                args.append(str(key))
            if where:
                sql += ' WHERE ' + ' AND '.join(where)
            sql += ' ORDER BY id ASC'
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def _append_journal_lines(self, kind, key, items, token=None):
        try:
            path = self.journal_path(kind, key)
            with self.lock:
                with open(path, 'a', encoding='utf-8') as handle:
                    for index, item in enumerate(items):
                        handle.write(self._journal_line(
                            item, token if index == 0 else None) + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
            return True
        except OSError as error:
            if self.log:
                self.log.warning('写归档失败（已保留待补偿记录）: %s', type(error).__name__)
            return False

    def write_journal(self, kind, key, dropped):
        self._require_writable()
        if not dropped:
            return 0
        written = 0
        for item in dropped:
            token = dedupe_key(kind, key, item.get('ts'), item.get('role'),
                               item.get('content'))
            if not self._append_journal_lines(kind, key, [item], token=token):
                break
            try:
                media = self._journal_media_lines(kind, key, item)
            except Exception:
                media = []
            if media and not self._append_journal_media(
                    kind, key, list(enumerate(media, 1)), token=token):
                break
            written += 1
        return written

    def journal_tail(self, kind, key, lines=80):
        try:
            with open(self.journal_path(kind, key), encoding='utf-8') as handle:
                from collections import deque
                raw = list(deque(handle, maxlen=lines)) if lines > 0 else handle.readlines()[-lines:]
            return [strip_journal_markers(x) for x in raw]
        except OSError:
            return []

    def archived_count(self, kind, key):
        with self.lock:
            row = self.conn.execute('SELECT n FROM counters WHERE k = ?',
                                    (self._journal_bucket(kind, key),)).fetchone()
        return int(row['n']) if row else 0

    def digest_failures(self):
        """等待重试/已多次失败的待整理条数，供健康统计和失败反馈。"""
        with self.lock:
            rows = self.conn.execute(
                "SELECT digest_state, COUNT(*) AS n FROM entries"
                " WHERE layer = 'DL1' AND digest_state IN ('pending', 'failed')"
                ' AND digest_attempt > 0 GROUP BY digest_state').fetchall()
        return {row['digest_state']: int(row['n']) for row in rows}

    # ---------- 兼容视图：老代码直接读 .data ----------
    def legacy_view(self):
        view = {'private': {}, 'groups': {}, 'summaries': {}, 'archived': {}, 'windows': {}}
        with self.lock:
            rows = self.conn.execute(
                'SELECT ' + COLUMNS + ' FROM entries ORDER BY created_at ASC').fetchall()
            counters = {r['k']: int(r['n']) for r in
                        self.conn.execute('SELECT k, n FROM counters').fetchall()}
        for row in rows:
            bucket = 'groups' if row['session_kind'] == 'group' else 'private'
            key = str(row['session_key'])
            people = _loads(row['people'], [])
            if row['layer'] == 'L1':
                view[bucket].setdefault(key, []).append({
                    'role': row['speaker'], 'content': row['text'], 'ts': row['created_at'],
                    'name': people[0] if people else ''})
            elif row['layer'] == 'DL3' and row['kind'] == 'summary':
                view['summaries'].setdefault(bucket, {})
                view['summaries'][bucket][key] = (view['summaries'][bucket].get(key) or '') + \
                    (('\n' if view['summaries'][bucket].get(key) else '') + row['text'])
        for key, total in counters.items():
            bucket, _, rest = key.partition('-')
            if bucket in ('groups', 'private'):
                view['archived'].setdefault(bucket, {})[rest] = total
        return view


def now_iso(ts=None):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts or time.time()))
