# -*- coding: utf-8 -*-
"""共享学习任务调度器：持久化 learn_work 队列、租约领取、联合词库提取、条件 digest 合并与独立退避。"""
import hashlib
import json
import time
import uuid

from .eligibility import PERM_FACT, PERM_LEX, POLICY_VERSION
from . import extraction

RETRY_BASE_SEC = 1800.0
RETRY_MAX_SEC = 6 * 3600.0
MAX_ATTEMPTS = 5
DEFAULT_LEASE_SEC = 180.0
DIGEST_MERGE_OVERLAP = 0.70


class LearningScheduler:
    def __init__(self, store, lexicon_repo, logger=None):
        self.store = store
        self.lexicon = lexicon_repo
        self.logger = logger
        self._next_digest = True

    def enqueue(self, conn, kind, key, entry_id, permit, now=None):
        """根据不可变 SourcePermit 权限位登记学习任务（同事务调用）。"""
        ts = time.time() if now is None else float(now)
        tasks = []
        if kind == 'group' and permit.allows(PERM_LEX):
            tasks.extend(('jargon', 'expression'))
        for task in tasks:
            conn.execute(
                'INSERT OR IGNORE INTO learn_work '
                "(k, s, e, task, state, policy, attempts, due_at) "
                "VALUES (?, ?, ?, ?, 'waiting', ?, 0, ?)",
                (kind, str(key), int(entry_id), task, int(permit.policy_version), ts),
            )
        return tasks

    def enqueue_digest(self, conn, kind, key, entry_id, policy_version=POLICY_VERSION, now=None):
        """L1 溢出进入 DL1 且具备 FACT 权限时，登记 digest 学习任务。"""
        ts = time.time() if now is None else float(now)
        row = conn.execute(
            'SELECT mask FROM origin WHERE k = ? AND s = ? AND e = ?',
            (kind, str(key), int(entry_id)),
        ).fetchone()
        if not row or not (int(row['mask']) & PERM_FACT):
            return False
        conn.execute(
            'INSERT OR IGNORE INTO learn_work '
            "(k, s, e, task, state, policy, attempts, due_at) "
            "VALUES (?, ?, ?, 'digest', 'waiting', ?, 0, ?)",
            (kind, str(key), int(entry_id), int(policy_version), ts),
        )
        return True

    def reclaim_expired_leases(self, now=None):
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            cur = self.store.conn.execute(
                "UPDATE learn_work SET state = 'retry', lease_id = NULL, lease_until = NULL, "
                "due_at = ?, last_error = 'lease_expired' "
                "WHERE state = 'leased' AND lease_until IS NOT NULL AND lease_until < ?",
                (ts, ts),
            )
            return cur.rowcount

    def due_sessions(self, task='jargon', min_batch=10, quiet_sec=900, hard_batch=40, now=None):
        """找出到达触发条件的会话列表（达到 hard_batch 或达到 min_batch 且安静超过 quiet_sec）。"""
        ts = time.time() if now is None else float(now)
        with self.store.lock:
            rows = self.store.conn.execute(
                'SELECT w.k, w.s, COUNT(*) AS cnt, MAX(e.created_at) AS last_ts '
                'FROM learn_work w '
                'JOIN entries e ON e.id = w.e AND e.session_kind = w.k AND e.session_key = w.s '
                'JOIN origin o ON o.k = w.k AND o.s = w.s AND o.e = w.e '
                "WHERE w.task = ? AND w.state IN ('waiting', 'retry') AND w.due_at <= ? "
                "AND (o.mask & ?) != 0 AND e.state IN ('live', 'faded') "
                "AND e.superseded_by IS NULL AND (w.task != 'digest' OR (e.layer='DL1' AND e.digest_state IN ('pending','failed'))) "
                'GROUP BY w.k, w.s ORDER BY MIN(w.due_at), w.k, w.s',
                (task, ts, PERM_FACT if task == 'digest' else PERM_LEX),
            ).fetchall()
        ready = []
        for r in rows:
            cnt = int(r['cnt'])
            last_ts = float(r['last_ts'] or 0.0)
            if cnt >= hard_batch or (cnt >= min_batch and (ts - last_ts) >= quiet_sec):
                ready.append((r['k'], r['s'], cnt))
        return ready

    def run_due(self, llm_call, *, max_sessions=2, batch_size=20,
                digest_quiet=180, digest_min=10, digest_backlog=50):
        # Separate FACT and LEX batches: do not expose records to an unauthorized task.
        max_sessions = min(32, max(1, int(max_sessions)))
        batch_size = min(60, max(1, int(batch_size)))
        jobs = []
        for kind, key, _ in self.due_sessions('digest', min_batch=digest_min,
                                               quiet_sec=digest_quiet, hard_batch=digest_backlog):
            jobs.append((kind, key, ('digest',)))
        seen = set()
        for task in ('jargon', 'expression'):
            for kind, key, _ in self.due_sessions(task):
                if (kind, key) not in seen:
                    jobs.append((kind, key, ('jargon', 'expression')))
                    seen.add((kind, key))
        # Alternate FACT and LEX jobs within the total per-tick limit.
        digest_jobs = [j for j in jobs if j[2] == ('digest',)]
        lex_jobs = [j for j in jobs if j[2] != ('digest',)]
        chosen = []
        while len(chosen) < max_sessions and (digest_jobs or lex_jobs):
            preferred, fallback = (digest_jobs, lex_jobs) if self._next_digest else (lex_jobs, digest_jobs)
            chosen.append((preferred or fallback).pop(0))
            self._next_digest = not self._next_digest
        results = []
        for kind, key, tasks in chosen:
            lease_id, batch_id, task_map, rows = self.lease_batch(
                kind, key, tasks=tasks, limit=batch_size)
            if lease_id and rows:
                results.append(self.run_leased_batch(kind, key, lease_id, batch_id,
                                                     task_map, rows, llm_call))
        return results

    def lease_batch(self, kind, key, tasks=('jargon', 'expression'), limit=40,
                    lease_sec=DEFAULT_LEASE_SEC, now=None):
        """原子领取某会话的待学习任务批次，返回 (lease_id, batch_id, leased_by_task, rows)。"""
        ts = time.time() if now is None else float(now)
        lease_id = 'ls_' + uuid.uuid4().hex[:12]
        batch_id = 'lb_' + uuid.uuid4().hex[:12]
        lease_until = ts + float(lease_sec)
        leased_by_task = {}
        all_ids = set()

        with self.store.atomic():
            c = self.store.conn
            for task in tasks:
                perm_bit = PERM_FACT if task == 'digest' else PERM_LEX
                rows = c.execute(
                    'SELECT w.e FROM learn_work w '
                    'JOIN origin o ON o.k = w.k AND o.s = w.s AND o.e = w.e '
                    'JOIN entries e ON e.id=w.e AND e.session_kind=w.k AND e.session_key=w.s '
                    "WHERE w.k = ? AND w.s = ? AND w.task = ? "
                    "AND w.state IN ('waiting', 'retry') AND w.due_at <= ? "
                    "AND (o.mask & ?) <> 0 AND e.state IN ('live','faded') AND e.superseded_by IS NULL "
                    "AND (w.task != 'digest' OR (e.layer='DL1' AND e.digest_state IN ('pending','failed'))) "
                    'ORDER BY w.e ASC LIMIT ?',
                    (kind, str(key), task, ts, perm_bit, int(limit)),
                ).fetchall()
                ids = [int(r['e']) for r in rows]
                if not ids:
                    continue
                placeholders = ','.join('?' for _ in ids)
                c.execute(
                    "UPDATE learn_work SET state = 'leased', lease_id = ?, lease_until = ? "
                    'WHERE k = ? AND s = ? AND task = ? AND e IN (' + placeholders + ')',
                    [lease_id, lease_until, kind, str(key), task] + ids,
                )
                leased_by_task[task] = ids
                all_ids.update(ids)

            if not all_ids:
                return '', '', {}, []

            # FACT 与 LEX 只有在来源集合完全一致时才允许共用同一个模型调用。
            if 'digest' in leased_by_task and ('jargon' in leased_by_task or 'expression' in leased_by_task):
                lex_set = set(leased_by_task.get('jargon', [])) | set(leased_by_task.get('expression', []))
                dig_set = set(leased_by_task['digest'])
                if lex_set != dig_set or any(set(ids) != dig_set for ids in leased_by_task.values()):
                    d_ids = leased_by_task.pop('digest')
                    placeholders = ','.join('?' for _ in d_ids)
                    c.execute(
                        "UPDATE learn_work SET state = 'waiting', lease_id = NULL, lease_until = NULL "
                        "WHERE k = ? AND s = ? AND task = 'digest' AND e IN (" + placeholders + ')',
                        [kind, str(key)] + d_ids,
                    )
                    all_ids = set()
                    for v in leased_by_task.values():
                        all_ids.update(v)

            ordered_ids = sorted(all_ids)
            placeholders = ','.join('?' for _ in ordered_ids)
            entry_rows = [
                dict(r) for r in c.execute(
                    'SELECT * FROM entries '
                    'WHERE session_kind = ? AND session_key = ? AND id IN (' + placeholders + ') '
                    'ORDER BY id ASC',
                    [kind, str(key)] + ordered_ids,
                ).fetchall()
            ]
            digest_hash = hashlib.sha256(
                json.dumps(ordered_ids).encode('utf-8')
            ).hexdigest()[:16]
            c.execute(
                'INSERT INTO learn_batch (id, k, s, tasks, input_digest, protocol, state, started_at) '
                "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                (batch_id, kind, str(key), ','.join(sorted(leased_by_task.keys())),
                 digest_hash, extraction.PROTOCOL_VERSION, ts),
            )

        return lease_id, batch_id, leased_by_task, entry_rows

    def run_leased_batch(self, kind, key, lease_id, batch_id, leased_by_task, entry_rows,
                         llm_call, scene_hint='', now=None):
        """在事务外调模型，校验后按子任务原子提交（校验 lease 防止旧 worker 覆盖）。"""
        tasks = tuple(leased_by_task.keys())
        if not tasks or not entry_rows:
            return {'ok': False, 'error': 'empty_batch'}
        sys_prompt, user_prompt, visible = extraction.build_joint_prompt(
            entry_rows, tasks=tasks, scene_hint=scene_hint,
        )
        try:
            raw = llm_call(sys_prompt, user_prompt)
        except Exception as err:
            self._fail_tasks(kind, key, lease_id, batch_id, leased_by_task,
                             error_code=type(err).__name__, count_attempt=type(err).__name__ != 'TaskBusy', now=now)
            return {'ok': False, 'error': type(err).__name__}

        parsed = extraction.validate_joint_output(raw, visible, tasks=tasks)
        if not parsed['ok']:
            self._fail_tasks(kind, key, lease_id, batch_id, leased_by_task,
                             error_code=parsed['error'], count_attempt=True, now=now)
            return {'ok': False, 'error': parsed['error']}

        ts = time.time() if now is None else float(now)
        committed = {}
        failed_subtasks = {}

        with self.store.atomic():
            c = self.store.conn
            for task, ids in leased_by_task.items():
                # 校验 lease 仍属于当前 worker
                placeholders = ','.join('?' for _ in ids)
                valid_cnt = c.execute(
                    'SELECT COUNT(*) FROM learn_work w JOIN origin o ON o.k=w.k AND o.s=w.s AND o.e=w.e '
                    "WHERE w.k = ? AND w.s = ? AND w.task = ? AND w.state = 'leased' AND w.lease_id = ? "
                    'AND w.lease_until >= ? AND (o.mask & ?) != 0 AND w.e IN (' + placeholders + ')',
                    [kind, str(key), task, lease_id, ts, PERM_FACT if task == 'digest' else PERM_LEX] + ids,
                ).fetchone()[0]
                if int(valid_cnt) != len(ids):
                    failed_subtasks[task] = ids
                    continue

                tres = parsed['tasks'].get(task) or {'ok': False, 'error': 'missing_task'}
                if not tres.get('ok'):
                    failed_subtasks[task] = ids
                    continue

                # 写入对应业务仓储
                if task == 'jargon':
                    written = 0
                    for item in tres.get('items', []):
                        lid = self.lexicon.upsert_lexeme(
                            scope='group', scope_key=str(key), typ='jargon',
                            term=item['term'], meaning=item['meaning'],
                            source='joint_extract', status='candidate', now=ts,
                        )
                        if lid:
                            written += 1
                    committed['jargon'] = written
                elif task == 'expression':
                    written = 0
                    for item in tres.get('items', []):
                        lid = self.lexicon.upsert_lexeme(
                            scope='group', scope_key=str(key), typ='expression',
                            term=item['text'], meaning='',
                            source='joint_extract', status='candidate', now=ts,
                        )
                        if lid:
                            written += 1
                    committed['expression'] = written
                elif task == 'digest':
                    from .digest import apply_digest
                    # Lease batches use the same transactional digest writer as the legacy path.
                    written, _, _ = apply_digest(self.store, kind, key, entry_rows, tres)
                    committed['digest'] = written

                # 标记该子任务 done
                c.execute(
                    "UPDATE learn_work SET state = 'done', lease_id = NULL, lease_until = NULL, "
                    "last_error = NULL WHERE k = ? AND s = ? AND task = ? AND lease_id = ? "
                    'AND e IN (' + placeholders + ')',
                    [kind, str(key), task, lease_id] + ids,
                )

            batch_state = 'done' if not failed_subtasks else ('partial' if committed else 'failed')
            c.execute(
                'UPDATE learn_batch SET state = ?, finished_at = ?, error_code = ? WHERE id = ?',
                (batch_state, ts, ','.join(sorted(failed_subtasks.keys())), batch_id),
            )

        if failed_subtasks:
            self._fail_tasks(kind, key, lease_id, batch_id, failed_subtasks,
                             error_code='subtask_invalid', count_attempt=True, now=ts)

        return {'ok': bool(committed), 'committed': committed, 'failed': list(failed_subtasks.keys())}

    def _fail_tasks(self, kind, key, lease_id, batch_id, task_map, error_code='',
                    count_attempt=True, now=None):
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            c = self.store.conn
            for task, ids in task_map.items():
                for eid in ids:
                    row = c.execute(
                        'SELECT attempts FROM learn_work '
                        'WHERE k = ? AND s = ? AND e = ? AND task = ? AND lease_id = ?',
                        (kind, str(key), int(eid), task, lease_id),
                    ).fetchone()
                    if not row:
                        continue
                    attempts = int(row['attempts']) + (1 if count_attempt else 0)
                    if attempts >= MAX_ATTEMPTS:
                        state = 'dead'
                        due = ts
                    else:
                        state = 'retry'
                        delay = min(RETRY_MAX_SEC, RETRY_BASE_SEC * (2 ** max(0, attempts - 1)))
                        due = ts + delay
                    c.execute(
                        'UPDATE learn_work SET state = ?, attempts = ?, due_at = ?, '
                        'lease_id = NULL, lease_until = NULL, last_error = ? '
                        'WHERE k = ? AND s = ? AND e = ? AND task = ?',
                        (state, attempts, due, str(error_code)[:80], kind, str(key), int(eid), task),
                    )
            c.execute(
                "UPDATE learn_batch SET state = 'failed', finished_at = ?, error_code = ? "
                "WHERE id = ? AND state = 'running'",
                (ts, str(error_code)[:80], batch_id),
            )
