# -*- coding: utf-8 -*-
"""用量统计：记每一次模型调用的 token，算钱，回答 /用量。

数据格式为 JSONL，每行一条用量记录：

    {"ts": 1792983181, "kind": "chat", "model": "deepseek-flash",
     "prompt": 2268, "completion": 32, "cached": 0}

价格按 deepseek 官方价（美元/百万 token），高峰/低谷分开算。
"""
import datetime
import json
import os
import sys
import tempfile
import threading
import time

from core.plugin import Plugin

# 节假日表：优先使用已安装的 chinese_calendar，没装就退回配置里的日期列表
try:
    import chinese_calendar as _cc
except Exception:      # 没装也能跑，只是节假日按配置算
    _cc = None

# 官方价：元 / 百万 token（api-docs.deepseek.com/quick_start/pricing）
#   高峰 = 北京时间周一至周五 9:00-12:00、14:00-18:00（法定节假日算空闲）
#   空闲 = 高峰的一半
PRICE_PEAK = {'in': 2.0, 'cache': 0.04, 'out': 8.0}
PRICE_OFF = {'in': 1.0, 'cache': 0.02, 'out': 4.0}
# 不同模型单价不同，按模型名取；认不出来的按 flash
PRICE_BY_MODEL = {
    'deepseek-flash': (PRICE_PEAK, PRICE_OFF),
    'deepseek-chat': (PRICE_PEAK, PRICE_OFF),
    'deepseek-v4-flash': (PRICE_PEAK, PRICE_OFF),
    'deepseek-v4-pro': ({'in': 9.0, 'cache': 0.30, 'out': 27.0},
                        {'in': 4.5, 'cache': 0.15, 'out': 13.5}),
}
KIND_NAMES = {'chat': '聊天', 'semantic_route': '语义路由', 'meme-pick': '挑表情', 'vision': '识图',
              'auto-tag': '打标签', 'summary': '整理记忆', 'grow': '复盘',
              'search': '搜索', 'fetch': '抓取', 'review': '自动评审', 'jargon': '黑话学习',
              'expressions': '表达学习', 'digest': '记忆整理', 'diary': '日记',
              'proactive': '主动冒泡', 'agent': '执行体'}


def _retention(value, default=90):
    try:
        days = int(value if value is not None else default)
    except (TypeError, ValueError):
        days = default
    return max(0, days)


def _day_of(ts):
    try:
        return time.strftime('%Y-%m-%d', time.localtime(float(ts or 0)))
    except (OverflowError, OSError, ValueError):
        return '1970-01-01'


def _parse_rows(raw):
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _empty_day():
    """单日聚合桶：报表/日聚合都从它派生，避免反复扫描全量记录。"""
    return {'calls': 0, 'prompt': 0, 'completion': 0, 'cached': 0,
            'requests': 0, 'unknown': 0, 'failed': 0, 'req_unknown': 0,
            'token_cost': 0.0, 'search_cost': 0.0, 'by_kind': {}}


def _public_day(bucket):
    """落盘日聚合格式（与旧版输出保持完全一致，去掉内部累计字段）。"""
    return {
        'calls': bucket['calls'], 'prompt': bucket['prompt'],
        'completion': bucket['completion'], 'cached': bucket['cached'],
        'requests': bucket['requests'], 'unknown': bucket['unknown'],
        'failed': bucket['failed'],
        'by_kind': {kind: {'calls': item['n'], 'prompt': item['in'],
                           'completion': item['out']}
                    for kind, item in bucket['by_kind'].items()},
    }


def _kind_bucket():
    return {'n': 0, 'in': 0, 'out': 0, 'cache': 0, 'req': 0,
            'req_unknown': 0, 'unknown': 0, 'failed': 0}


def _day_start(day):
    """本地日期 'YYYY-MM-DD' 的零点时间戳；非法日期退回 0。"""
    try:
        return time.mktime(time.strptime(str(day), '%Y-%m-%d'))
    except (OverflowError, OSError, ValueError):
        return 0.0


def _safe_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


class UsagePlugin(Plugin):
    name = 'usage'
    description = 'token 用量与花费'
    version = '0.1'
    settings_apply = 'immediate'
    settings_schema = {
        'retention_days': {'type': 'int', 'min': 0, 'max': 3650},
        'search_price': {'type': 'number', 'min': 0},
    }

    def setup(self):
        conf = self.cfg('usage', {}) or {}
        base = self.cfg('app.data_dir') or 'data'
        self.file = conf.get('file') or os.path.join(base, 'usage.jsonl')
        self.holidays = set(str(x) for x in (conf.get('holidays') or []))
        self.search_price = float(conf.get('search_price') or 0.005)   # 元/次
        # 保留策略：默认保留 90 天，0 表示不自动清理；每日清理任务只删过期行。
        self.retention_days = _retention(conf.get('retention_days', 90))
        self.daily_file = conf.get('daily_file') or ''
        self._cache_lock = threading.RLock()
        self._stats = {}
        if _cc is not None:
            self.logger.info('用量：节假日表已加载（chinese_calendar）')
        self.on('llm/usage', self.record)
        self.command(['/用量', '/花费'], self.cmd_usage, scope='private')
        self.provide('usage', self)      # 搜索计费要拿到它
        self.every('prune', 86400, self.prune)
        self.every('daily', 3600, self.refresh_daily)
        self.logger.info('用量记录：%s（保留 %s 天）', self.file,
                         self.retention_days or '不限')

    def teardown(self):
        """注销事件/命令/服务/定时任务，并释放内存里的行缓存与日索引。"""
        try:
            super().teardown()
        finally:
            lock = getattr(self, '_cache_lock', None)
            if lock is not None:
                with lock:
                    self._rows_state = None
            else:
                self._rows_state = None

    # ---------- 记账 ----------
    def _warn(self, fmt, *args):
        logger = getattr(self, 'logger', None)
        if logger is not None:
            logger.warning(fmt, *args)

    def _stats_obj(self):
        stats = getattr(self, '_stats', None)
        if stats is None:
            stats = {}
            self._stats = stats
        return stats

    def _note(self, key, amount=1):
        stats = self._stats_obj()
        stats[key] = stats.get(key, 0) + amount

    def _lock_obj(self):
        lock = getattr(self, '_cache_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._cache_lock = lock
        return lock

    def _append(self, entry):
        try:
            with self._lock_obj():
                os.makedirs(os.path.dirname(self.file) or '.', exist_ok=True)
                with open(self.file, 'a', encoding='utf-8') as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
        except OSError as error:
            self._note('record_failed')
            self._warn('记账失败: %s', error)

    def record(self, data):
        if not data or not isinstance(data, dict):
            return None
        usage = data.get('usage') or {}
        if not isinstance(usage, dict):
            usage = {}
        details = usage.get('prompt_tokens_details') or {}
        if not isinstance(details, dict):
            details = {}
        entry = {
            'ts': int(time.time()),
            'kind': data.get('kind') or 'chat',
            'model': data.get('model') or '',
            'prompt': _safe_int(usage.get('prompt_tokens')),
            'completion': _safe_int(usage.get('completion_tokens')),
            'cached': _safe_int(details.get('cached_tokens')),
        }
        error = data.get('error')
        if error:
            # 失败/超时单独统计；error 只保存固定枚举或短类型名，不含原始异常正文。
            entry['status'] = 'error'
            entry['error'] = str(error)[:32]
        elif not entry['prompt'] and not entry['completion']:
            # 未知用量单独记录：报表显示次数，绝不当成 0 Token 成本。
            entry['unknown'] = 1
            entry['status'] = 'unknown'
        else:
            entry['status'] = 'ok'
        self._append(entry)
        return None

    def record_search(self, kind='search', n=1):
        """记一次搜索/抓取请求（按次计费，不按 token）。"""
        entry = {'ts': int(time.time()), 'kind': kind, 'model': '',
                 'prompt': 0, 'completion': 0, 'cached': 0, 'requests': _safe_int(n)}
        if str(kind).startswith('search_') and '_' in kind:
            entry['kind'] = 'search'
            entry['mode'] = kind.split('_', 1)[1]
        self._append(entry)

    # ---------- 报表 ----------
    def _rows(self):
        try:
            with open(self.file, 'rb') as handle:
                return _parse_rows(handle.read().decode('utf-8', 'replace'))
        except OSError:
            return []

    def _sig(self):
        holidays = getattr(self, 'holidays', None) or ()
        price = getattr(self, 'search_price', 0.005)
        try:
            price = float(price if price is not None else 0.005)
        except (TypeError, ValueError):
            price = 0.005
        return (frozenset(str(x) for x in holidays), price)

    def _row_token_cost(self, row):
        """单行 token 费用（搜索等按次请求不计 token 费用）。"""
        if _safe_int(row.get('requests')):
            return 0.0
        peak_p, off_p = PRICE_BY_MODEL.get(
            str(row.get('model') or ''), (PRICE_PEAK, PRICE_OFF))
        price = peak_p if self._in_peak(_safe_float(row.get('ts'))) else off_p
        prompt = _safe_int(row.get('prompt'))
        cached = _safe_int(row.get('cached'))
        cost = max(0, prompt - cached) / 1e6 * price['in']
        cost += cached / 1e6 * price['cache']
        cost += _safe_int(row.get('completion')) / 1e6 * price['out']
        return cost

    def _fold(self, bucket, row):
        """把一行记录折进单日聚合桶（增量、不回溯历史行）。"""
        prompt = _safe_int(row.get('prompt'))
        completion = _safe_int(row.get('completion'))
        cached = _safe_int(row.get('cached'))
        req = _safe_int(row.get('requests'))
        failed = row.get('status') == 'error'
        unknown = bool(row.get('unknown'))
        bucket['calls'] += 1
        bucket['prompt'] += prompt
        bucket['completion'] += completion
        bucket['cached'] += cached
        bucket['requests'] += req
        if unknown:
            bucket['unknown'] += 1
        if failed:
            bucket['failed'] += 1
        bucket['token_cost'] += self._row_token_cost(row)
        kind = row.get('kind') or '?'
        item = bucket['by_kind'].get(kind)
        if item is None:
            item = bucket['by_kind'][kind] = _kind_bucket()
        item['n'] += 1
        item['in'] += prompt
        item['out'] += completion
        item['cache'] += cached
        item['req'] += req
        if row.get('mode') == 'unknown':
            item['req_unknown'] += req or 1
        if unknown:
            item['unknown'] += 1
        if failed:
            item['failed'] += 1

    def _new_state(self, path, st, rows):
        state = {'path': path, 'ino': st.st_ino, 'size': st.st_size,
                 'mtime_ns': st.st_mtime_ns, 'offset': st.st_size,
                 'rows': [], 'days': {}, 'day_rows': {}, 'sig': self._sig()}
        self._fold_rows(state, rows)
        return state

    def _fold_rows(self, state, rows):
        for row in rows:
            state['rows'].append(row)
            day = _day_of(row.get('ts'))
            bucket = state['days'].get(day)
            if bucket is None:
                bucket = state['days'][day] = _empty_day()
            self._fold(bucket, row)
            state['day_rows'].setdefault(day, []).append(row)

    def _refresh_state_locked(self):
        """在锁内维护增量缓存：行列表 + 按日聚合索引（查询只读索引，不扫全文件）。"""
        path = self.file
        try:
            handle = open(path, 'rb')
        except OSError:
            self._rows_state = None
            return None
        with handle:
            try:
                st = os.fstat(handle.fileno())
            except OSError:
                return None
            state = getattr(self, '_rows_state', None)
            if (state and state['path'] == path and state['ino'] == st.st_ino
                    and st.st_size >= state['offset'] and state.get('sig') == self._sig()):
                if st.st_size > state['offset']:
                    handle.seek(state['offset'])
                    chunk = handle.read()
                    rows = _parse_rows(chunk.decode('utf-8', 'replace'))
                    self._fold_rows(state, rows)
                    state['offset'] = st.st_size
                    state['size'] = st.st_size
                    state['mtime_ns'] = st.st_mtime_ns
                return state
            handle.seek(0)
            rows = _parse_rows(handle.read().decode('utf-8', 'replace'))
            state = self._new_state(path, st, rows)
            self._rows_state = state
            return state

    def _rows_cached(self):
        """按文件 inode/大小增量解析：只读追加部分，文件被轮转/重写时重新加载。

        stat 与读取全部在缓存锁内完成（与 _append/prune 互斥），避免追加交错
        导致缓存 offset 与内容不一致而重复计数或漏计。
        """
        with self._lock_obj():
            state = self._refresh_state_locked()
            return list(state['rows']) if state else []

    def _index_snapshot(self):
        """返回 (总行数, 按日聚合桶副本, 按日行列表引用)；无缓存时懒加载一次。"""
        with self._lock_obj():
            state = self._refresh_state_locked()
            if not state:
                return 0, {}, {}
            days = {day: dict(bucket, by_kind={k: dict(v) for k, v in bucket['by_kind'].items()})
                    for day, bucket in state['days'].items()}
            return len(state['rows']), days, dict(state['day_rows'])

    def _invalidate(self):
        with self._lock_obj():
            self._rows_state = None

    def _atomic_write(self, path, lines):
        folder = os.path.dirname(path) or '.'
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.usage', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                for line in lines:
                    handle.write(line)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def prune(self, now=None, keep_days=None):
        """清理超过保留期（默认 retention_days）的记录；返回删除条数。幂等可重复执行。

        读取、过滤、原子替换全部在缓存锁内完成（与 _append 互斥），避免覆盖并发
        追加的新行；无法解析的行原样保留并告警，不静默丢弃。
        """
        days = _retention(getattr(self, 'retention_days', 90) if keep_days is None else keep_days)
        if days <= 0:
            return 0
        now = time.time() if now is None else float(now)
        cutoff = now - days * 86400
        self._note('last_prune_at', int(now))
        with self._lock_obj():
            try:
                with open(self.file, 'rb') as handle:
                    raw = handle.read().decode('utf-8', 'replace')
            except OSError:
                return 0
            kept, removed, bad = [], 0, 0
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise TypeError('row')
                    ts = float(row.get('ts') or 0)
                except (ValueError, TypeError, AttributeError):
                    # 坏行保留原样，避免清理时静默丢数据。
                    bad += 1
                    kept.append(line + '\n')
                    continue
                if ts < cutoff:
                    removed += 1
                    continue
                kept.append(line + '\n')
            if bad:
                self._note('bad_lines')
                self._warn('用量记录含 %d 条无法解析的行，已保留', bad)
            if not removed:
                return 0
            try:
                self._atomic_write(self.file, kept)
            except OSError as error:
                self._note('prune_failed')
                self._warn('用量保留清理失败: %s', error)
                return 0
            self._rows_state = None
            self._note('pruned', removed)
            self._note('last_prune_removed', removed)
        return removed

    def daily_path(self):
        return getattr(self, 'daily_file', '') or (self.file + '.daily.json')

    def refresh_daily(self, now=None):
        """按日聚合落盘（原子替换，重复执行结果一致）；查询走内存日索引。"""
        _total, days, _day_rows = self._index_snapshot()
        now = time.time() if now is None else float(now)
        out_days = {day: _public_day(bucket) for day, bucket in days.items()}
        # 输出只由记录内容决定，重启/重复执行得到相同结果（便于比对与补齐）。
        data = {'days': out_days}
        self._note('last_daily_at', int(now))
        try:
            self._atomic_write(self.daily_path(),
                               [json.dumps(data, ensure_ascii=False, sort_keys=True) + '\n'])
        except OSError as error:
            self._note('daily_failed')
            self._warn('用量日聚合保存失败: %s', error)
            return data
        return data

    def _is_holiday(self, t):
        key = '%04d-%02d-%02d' % (t.tm_year, t.tm_mon, t.tm_mday)
        if key in self.holidays:
            return True
        if _cc is not None:
            try:
                return bool(_cc.is_holiday(datetime.date(t.tm_year, t.tm_mon, t.tm_mday)))
            except Exception:
                return False
        return False

    def _in_peak(self, ts):
        """工作日 09:00-12:00、14:00-18:00 是高峰；法定节假日全天算空闲。"""
        t = time.localtime(ts)
        if t.tm_wday >= 5:
            return False
        if self._is_holiday(t):
            return False
        return (9 <= t.tm_hour < 12) or (14 <= t.tm_hour < 18)

    def report(self, days=1, now=None):
        now = time.time() if now is None else float(now)
        span = max(1, _safe_int(days) or 1)
        total_rows, day_map, day_rows = self._index_snapshot()
        if not total_rows:
            return '还没有调用记录。'
        since = now - span * 86400
        agg = {}
        picked = 0
        unknown = 0
        cost = 0.0
        search_cost = 0.0
        # 只遍历时间窗覆盖的日期；边界日按原始行精确过滤，其余日直接用日聚合。
        for day in sorted(day_map):
            start = _day_start(day)
            end = start + 86400
            if end <= since:
                continue
            if start >= since:
                bucket = day_map[day]
                picked += bucket['calls']
                unknown += bucket['unknown']
                cost += bucket['token_cost']
                search_cost += bucket['requests'] * float(self.search_price or 0)
                for kind, item in bucket['by_kind'].items():
                    target = agg.get(kind)
                    if target is None:
                        target = agg[kind] = _kind_bucket()
                    for key in target:
                        target[key] += item[key]
            else:
                for row in day_rows.get(day) or ():
                    if _safe_float(row.get('ts')) < since:
                        continue
                    picked += 1
                    kind = row.get('kind') or '?'
                    item = agg.get(kind)
                    if item is None:
                        item = agg[kind] = _kind_bucket()
                    item['n'] += 1
                    item['in'] += _safe_int(row.get('prompt'))
                    item['out'] += _safe_int(row.get('completion'))
                    item['cache'] += _safe_int(row.get('cached'))
                    req = _safe_int(row.get('requests'))
                    item['req'] += req
                    if row.get('mode') == 'unknown':
                        item['req_unknown'] += req or 1
                    if row.get('unknown'):
                        item['unknown'] += 1
                        unknown += 1
                    if row.get('status') == 'error':
                        item['failed'] += 1
                    if req:
                        search_cost += req * float(self.search_price or 0)
                    else:
                        cost += self._row_token_cost(row)
        if not picked:
            return '最近 %d 天没有调用记录' % span
        total_in = sum(v['in'] for v in agg.values())
        total_out = sum(v['out'] for v in agg.values())
        total_cache = sum(v['cache'] for v in agg.values())
        lines = ['🐟 用量（最近 %d 天，共 %d 次调用）' % (span, picked), '']
        for kind, item in sorted(agg.items(), key=lambda kv: -kv[1]['in']):
            if item['req'] and not item['in'] and not item['out']:
                continue        # 纯请求类（搜索）单独一行，别显示成 0 token
            lines.append('· %s %d 次：入 %s / 出 %s%s%s' % (
                KIND_NAMES.get(kind, kind), item['n'],
                format(item['in'], ','), format(item['out'], ','),
                ('（缓存 %s）' % format(item['cache'], ',')) if item['cache'] else '',
                ('（未知用量 %d 次）' % item['unknown']) if item['unknown'] else ''))
        reqs = sum(v['req'] for v in agg.values())
        req_unknown = sum(v['req_unknown'] for v in agg.values())
        if reqs:
            lines.append('· 搜索 %d 次：¥%.3f%s' % (
                reqs, search_cost,
                ('（其中未知用量 %d 次）' % req_unknown) if req_unknown else ''))
        lines.append('')
        lines.append('合计：输入 %s（缓存命中 %s）/ 输出 %s'
                     % (format(total_in, ','), format(total_cache, ','), format(total_out, ',')))
        if unknown:
            lines.append('未知用量：%d 次（未计入 Token 与费用）' % unknown)
        failed = sum(v['failed'] for v in agg.values())
        if failed:
            lines.append('失败：%d 次' % failed)
        lines.append('费用：¥%.3f（峰/谷 + 节假日已折算%s）'
                     % (cost + search_cost, '，含搜索' if reqs else ''))
        return '\n'.join(lines)

    # ---------- 诊断 / 控制台 ----------
    def diagnostics(self):
        """只返回计数、时间与保留策略，不含任何文件内容/密钥/配置值。"""
        stats = dict(self._stats_obj())
        info = {
            'retention_days': _retention(getattr(self, 'retention_days', 90)),
            'daily_path': os.path.basename(self.daily_path()),
            'rows': 0,
            'days': 0,
            'cached': False,
            'last_prune_at': int(stats.get('last_prune_at', 0) or 0),
            'last_prune_removed': int(stats.get('last_prune_removed', 0) or 0),
            'last_daily_at': int(stats.get('last_daily_at', 0) or 0),
            'pruned_total': int(stats.get('pruned', 0) or 0),
            'prune_failed': int(stats.get('prune_failed', 0) or 0),
            'daily_failed': int(stats.get('daily_failed', 0) or 0),
            'record_failed': int(stats.get('record_failed', 0) or 0),
            'bad_lines': int(stats.get('bad_lines', 0) or 0),
        }
        try:
            with self._lock_obj():
                state = getattr(self, '_rows_state', None)
                if state:
                    info['rows'] = len(state.get('rows') or [])
                    info['days'] = len(state.get('days') or {})
                    info['cached'] = True
            if not info['cached']:
                try:
                    with open(self.file, 'rb') as handle:
                        size = os.fstat(handle.fileno()).st_size
                except OSError:
                    size = 0
                info['file_bytes'] = int(size)
        except Exception:
            pass
        return info

    def summary(self, days=7, now=None):
        """给控制台用的结构化用量摘要（只含计数与费用）。"""
        now = time.time() if now is None else float(now)
        span = max(1, _safe_int(days) or 1)
        total_rows, day_map, day_rows = self._index_snapshot()
        since = now - span * 86400
        result = {'days': span, 'calls': 0, 'prompt': 0, 'completion': 0, 'cached': 0,
                  'requests': 0, 'unknown': 0, 'failed': 0, 'cost': 0.0,
                  'search_cost': 0.0, 'by_day': [], 'by_kind': {}}
        for day in sorted(day_map):
            start = _day_start(day)
            end = start + 86400
            if end <= since:
                continue
            bucket = day_map[day]
            if start >= since:
                calls = bucket['calls']
                prompt = bucket['prompt']
                completion = bucket['completion']
                cached = bucket['cached']
                requests = bucket['requests']
                unknown = bucket['unknown']
                failed = bucket['failed']
                cost = bucket['token_cost']
                search_cost = requests * float(self.search_price or 0)
            else:
                calls = prompt = completion = cached = requests = unknown = failed = 0
                cost = search_cost = 0.0
                kinds = {}
                for row in day_rows.get(day) or ():
                    if _safe_float(row.get('ts')) < since:
                        continue
                    calls += 1
                    prompt += _safe_int(row.get('prompt'))
                    completion += _safe_int(row.get('completion'))
                    cached += _safe_int(row.get('cached'))
                    req = _safe_int(row.get('requests'))
                    requests += req
                    if row.get('unknown'):
                        unknown += 1
                    if row.get('status') == 'error':
                        failed += 1
                    if req:
                        search_cost += req * float(self.search_price or 0)
                    else:
                        cost += self._row_token_cost(row)
                    kind = row.get('kind') or '?'
                    target = kinds.get(kind)
                    if target is None:
                        target = kinds[kind] = {
                            'calls': 0, 'prompt': 0, 'completion': 0, 'requests': 0,
                            'unknown': 0, 'failed': 0}
                    target['calls'] += 1
                    target['prompt'] += _safe_int(row.get('prompt'))
                    target['completion'] += _safe_int(row.get('completion'))
                    target['requests'] += req
                    if row.get('unknown'):
                        target['unknown'] += 1
                    if row.get('status') == 'error':
                        target['failed'] += 1
            if not calls:
                continue
            result['calls'] += calls
            result['prompt'] += prompt
            result['completion'] += completion
            result['cached'] += cached
            result['requests'] += requests
            result['unknown'] += unknown
            result['failed'] += failed
            result['cost'] += cost
            result['search_cost'] += search_cost
            result['by_day'].append({'day': day, 'calls': calls, 'prompt': prompt,
                                     'completion': completion, 'cost': round(cost + search_cost, 6)})
            if start >= since:
                for kind, item in bucket['by_kind'].items():
                    target = result['by_kind'].get(kind)
                    if target is None:
                        target = result['by_kind'][kind] = {
                            'calls': 0, 'prompt': 0, 'completion': 0, 'requests': 0,
                            'unknown': 0, 'failed': 0}
                    target['calls'] += item['n']
                    target['prompt'] += item['in']
                    target['completion'] += item['out']
                    target['requests'] += item['req']
                    target['unknown'] += item['unknown']
                    target['failed'] += item['failed']
            else:
                for kind, item in kinds.items():
                    target = result['by_kind'].get(kind)
                    if target is None:
                        target = result['by_kind'][kind] = {
                            'calls': 0, 'prompt': 0, 'completion': 0, 'requests': 0,
                            'unknown': 0, 'failed': 0}
                    for key in target:
                        target[key] += item[key]
        result['cost'] = round(result['cost'], 6)
        result['search_cost'] = round(result['search_cost'], 6)
        return result

    def on_settings(self, values):
        """控制台保存配置后立即生效：更新保留期限/价格等运行参数，不需重启。"""
        conf = values if isinstance(values, dict) else {}
        if 'retention_days' in conf:
            self.retention_days = _retention(conf.get('retention_days'))
        if 'search_price' in conf:
            try:
                self.search_price = float(conf.get('search_price') or 0.005)
            except (TypeError, ValueError):
                pass
        if 'holidays' in conf:
            self.holidays = set(str(x) for x in (conf.get('holidays') or []))
        with self._lock_obj():
            self._rows_state = None
        self.logger.info('用量配置已更新（保留 %s 天）', self.retention_days or '不限')

    def cmd_usage(self, payload, rest):
        days = 1
        for token in (rest or '').split():
            if token.isdigit():
                days = max(1, min(90, int(token)))
        return self.report(days)


PLUGIN = UsagePlugin
