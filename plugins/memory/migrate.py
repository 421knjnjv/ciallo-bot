# -*- coding: utf-8 -*-
"""把旧数据（memory.json + logs/chat-*.jsonl）搬进分层库。

权威顺序：chat 日志 > journal 归档 > memory.json 窗口。

为什么日志优先：2026-11-03 线上出现过「控制台实例每 60 秒把生产 memory.json
覆盖成启动快照」，文件里的窗口比实际对话晚了好几个小时。日志是旧版
每轮追加写的，反而是最完整的。

导入是幂等的：每行算一个 dedupe（会话+时间+角色+正文），重复导入不会翻倍。
"""
import glob
import json
import os
import re
import time

JOURNAL_RE = re.compile(r'^-\s*\[([\d\-: ]+)\]\s*(.+?):\s*(.*)$')
_JOURNAL_MARK_RE = re.compile(r'\s*<!--j[pm]:[^>\s]+-->\s*$')
SKIP_SESSIONS = {'999999'}


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _chat_key(kind, key):
    return 'group' if kind == 'group' else 'private'


def import_memory_json(store, path, stats, log=None):
    raw = _read_json(path)
    cutoff = 0.0
    for bucket, kind in (('private', 'private'), ('groups', 'group')):
        for key, items in (raw.get(bucket) or {}).items():
            if str(key) in SKIP_SESSIONS:
                continue
            for item in items or []:
                ts = float(item.get('ts') or 0)
                cutoff = max(cutoff, ts)
                if not ts:
                    continue
                store.insert(kind, key, item.get('content') or '', role=item.get('role') or 'user',
                             name=item.get('name') or '', uid=item.get('uid'), ts=ts,
                             layer='L1', digest_state='done')
                stats['windows'] += 1
    for bucket, kind in (('private', 'private'), ('groups', 'group')):
        for key, text in ((raw.get('summaries') or {}).get(bucket) or {}).items():
            if str(key) in SKIP_SESSIONS or not str(text or '').strip():
                continue
            store.insert(kind, key, str(text), role='', layer='DL3', kind='summary',
                         importance=0.8, heat=2.0, ts=time.time(),
                         dedupe='legacy-sum:%s:%s' % (kind, key))
            stats['summaries'] += 1
    for bucket in ('private', 'groups'):
        for key, n in ((raw.get('archived') or {}).get(bucket) or {}).items():
            if str(key) in SKIP_SESSIONS:
                continue
            done = store.archived_count('private' if bucket == 'private' else 'group', key)
            if int(n) > done:
                store._counter(store._journal_bucket(
                    'private' if bucket == 'private' else 'group', key), int(n) - done)
                stats['archived'] += int(n) - done
    if log:
        log.info('迁移 memory.json：窗口 %d，摘要 %d，归档计数 %d',
                 stats['windows'], stats['summaries'], stats['archived'])
    return cutoff


def import_logs(store, data_dir, cutoff, stats, log=None, limit_files=None, *, logs_dir=None):
    """按时间顺序导入 chat 日志里比 memory.json 更新的记录（DL1 落地，不挤窗口）。"""
    files = sorted(glob.glob(os.path.join(logs_dir or os.path.join(data_dir, 'logs'), 'chat-*.jsonl')))
    if limit_files:
        files = files[-limit_files:]
    rows = []
    bad = 0
    for path in files:
        try:
            with open(path, encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        bad += 1
                        continue
                    ts = float(item.get('ts') or 0)
                    if ts <= cutoff:
                        continue
                    kind = 'group' if item.get('kind') == 'group' else 'private'
                    if str(item.get('key')) in SKIP_SESSIONS:
                        continue
                    if not str(item.get('text') or '').strip():
                        continue
                    rows.append((ts, kind, str(item.get('key')), item.get('role') or 'user',
                                 item.get('name') or '', item.get('uid'), item.get('text')))
        except OSError as error:
            stats['errors'].append(str(error))
    rows.sort(key=lambda row: row[0])
    for ts, kind, key, role, name, uid, text in rows:
        store.insert(kind, key, text, role=role, name=name, uid=uid, ts=ts,
                     layer='DL1', digest_state='done')
        stats['logs'] += 1
    stats['bad_lines'] = bad
    if log:
        log.info('迁移 chat 日志：%d 条，坏行 %d', stats['logs'], bad)
    return stats['logs']


def import_journal(store, journal_dir, stats, log=None):
    """journal 只作兜底（日志没覆盖的日期）。默认不跑：本次日志已覆盖全部日期。"""
    for path in sorted(glob.glob(os.path.join(journal_dir, '*.md'))):
        name = os.path.basename(path)[:-3]
        prefix, _, key = name.partition('-')
        kind = 'group' if prefix == 'groups' else 'private'
        if key in SKIP_SESSIONS:
            continue
        try:
            handle = open(path, encoding='utf-8')
        except OSError:
            continue
        with handle:
            for line in handle:
                match = JOURNAL_RE.match(line.strip())
                if not match:
                    continue
                stamp, who, text = match.groups()
                try:
                    ts = time.mktime(time.strptime(stamp, '%Y-%m-%d %H:%M'))
                except ValueError:
                    continue
                # 归档行尾内部幂等标记不进入迁移后的记忆正文。
                while True:
                    cleaned = _JOURNAL_MARK_RE.sub('', text)
                    if cleaned == text:
                        break
                    text = cleaned
                role = 'assistant' if who in ('assistant', '我', '助手') else 'user'
                name = '' if who in ('user', 'assistant', '有人', '我', '助手') else who
                store.insert(kind, key, text, role=role, name=name, ts=ts,
                             layer='DL1', digest_state='done',
                             dedupe='jrn:%s:%s:%s' % (kind, key, int(ts)))
                stats['journal'] += 1
    if log:
        log.info('迁移 journal：%d 行', stats['journal'])
    return stats['journal']


def promote_windows(store, live_max=60, log=None):
    """每个会话把最新的 live_max 条抬回 L1，多出来的（memory.json 窗口 + 日志）挤回 DL1。

    L1 是"被注入 + 被截断"的那一层，必须严格等于 live_max，
    否则下一次 remember 会一次挤掉一大批，条数看着对、顺序全乱。
    """
    moved = 0
    for kind, key in store.sessions():
        with store.lock:
            rows = store.conn.execute(
                'SELECT id FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND layer = 'DL1' ORDER BY created_at DESC, id DESC LIMIT ?",
                (kind, key, int(live_max))).fetchall()
            if rows:
                ids = [row['id'] for row in rows]
                store.patch(ids, layer='L1', updated_at=time.time())
                moved += len(ids)
            # 抬完之后再按时间倒序裁一次，保证每会话 L1 恰好 live_max 条
            keep = store.conn.execute(
                'SELECT id FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND layer = 'L1' ORDER BY created_at DESC, id DESC LIMIT ?",
                (kind, key, int(live_max))).fetchall()
            keep_ids = {row['id'] for row in keep}
            extra = [row['id'] for row in store.conn.execute(
                'SELECT id FROM entries WHERE session_kind = ? AND session_key = ?'
                " AND layer = 'L1'", (kind, key)).fetchall() if row['id'] not in keep_ids]
            if extra:
                store.patch(extra, layer='DL1', digest_state='done', updated_at=time.time())
    if log:
        log.info('抬回窗口：%d 条', moved)
    return moved


def run(store, data_dir, journal_dir, log=None, live_max=60, with_journal=False,
        *, memory_file=None, logs_dir=None):
    stats = {'windows': 0, 'summaries': 0, 'archived': 0, 'logs': 0, 'journal': 0, 'errors': []}
    if store.read_only:
        from .store import ReadOnlyError
        raise ReadOnlyError('记忆库为只读模式，拒绝迁移：%s' % store.path)
    if store._meta('migrated_at'):
        stats['skipped'] = 'already'
        return stats
    with store.atomic():
        if store._meta('migrated_at'):
            stats['skipped'] = 'already'
            return stats
        cutoff = import_memory_json(store, memory_file or os.path.join(data_dir, 'memory.json'), stats, log)
        import_logs(store, data_dir, cutoff, stats, log, logs_dir=logs_dir)
        if with_journal:
            import_journal(store, journal_dir, stats, log)
        promote_windows(store, live_max, log)
        from .migrations_v2 import MigratorV2
        MigratorV2(store, getattr(store, 'index', None)).backfill_entries_origin(grant_safe_recall=True)
        store._set_meta('migrated_at', time.strftime('%F %T'))
        store._set_meta('migrate_stats', json.dumps(stats, ensure_ascii=False))
    report = os.path.join(data_dir, 'memory-migrate-report.json')
    try:
        with open(report, 'w', encoding='utf-8') as handle:
            json.dump(stats, handle, ensure_ascii=False, indent=2)
    except OSError as error:
        stats['errors'].append('report: %s' % error)
        if log:
            log.warning('写迁移报告失败: %s', error)
    return stats
