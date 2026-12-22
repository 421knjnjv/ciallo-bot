# -*- coding: utf-8 -*-
"""全局模型调用计量、时限与降级统计（V10 F1-03）。

集中记录每一次模型请求（经 Plugin.model_request / LLMPlugin）、工具调用、
搜索请求的计数、耗时与 Token 用量，并可按轮（media_trace turn_id）汇总：

  · 成功 / 失败 / 超时 / 繁忙降级分别统计；
  · 未知用量单独统计，绝不当作 0 Token 处理；
  · 各调用类别 P50/P95、自动重试放大率、单次有效回复平均 Token、
    后台模型请求与 Token 占比；
  · 可配置每轮请求数/时长上限与搜索共享日上限（超限抛 TaskBusy 由上层降级）。

统计只含编号、枚举、计数与耗时，不含消息正文、URL、凭据或异常正文。
"""
import contextlib
import contextvars
import math
import re
import threading
import time
from collections import OrderedDict, deque

from .tasks import TaskBusy

_MISSING = object()
_KIND_RE = re.compile(r'^[A-Za-z0-9_.-]{1,32}$')
_TURN_RE = re.compile(r'^t[0-9a-f]{6,16}$')
_DEFAULT_KIND = 'chat'
_UNKNOWN = object()


def clean_kind(kind):
    kind = str(kind or _DEFAULT_KIND).strip()
    return kind if _KIND_RE.match(kind) else 'other'


def is_timeout(error):
    if isinstance(error, TimeoutError):
        return True
    if 'timeout' in type(error).__name__.lower():
        return True
    try:
        return 'timed out' in str(error).lower()
    except Exception:
        return False


def extract_usage(usage):
    """把 API usage 归一化为 {prompt, completion, cached}。

    支持 API 原始格式（prompt_tokens/completion_tokens）以及插件假模型
    返回的已归一化格式（prompt/completion/cached）；无效或全 0 返回 None。
    """
    if not isinstance(usage, dict):
        return None
    if 'prompt_tokens' in usage or 'completion_tokens' in usage:
        raw_prompt = usage.get('prompt_tokens')
        raw_completion = usage.get('completion_tokens')
    else:
        raw_prompt = usage.get('prompt')
        raw_completion = usage.get('completion')
    try:
        prompt = int(raw_prompt or 0)
        completion = int(raw_completion or 0)
    except (TypeError, ValueError):
        return None
    if prompt < 0 or completion < 0:
        return None
    cached = 0
    details = usage.get('prompt_tokens_details')
    if isinstance(details, dict):
        try:
            cached = max(0, int(details.get('cached_tokens') or 0))
        except (TypeError, ValueError):
            cached = 0
    else:
        try:
            cached = max(0, int(usage.get('cached') or 0))
        except (TypeError, ValueError):
            cached = 0
    if prompt <= 0 and completion <= 0:
        return None
    return {'prompt': prompt, 'completion': completion, 'cached': cached}


def _percentile(values, percent):
    if not values:
        return 0
    ordered = sorted(values)
    index = int(math.ceil(percent / 100.0 * len(ordered))) - 1
    index = max(0, min(len(ordered) - 1, index))
    return ordered[index]


def _empty_bucket():
    return {
        'requests': 0, 'ok': 0, 'failed': 0, 'timeouts': 0, 'busy': 0,
        'unknown_usage': 0, 'retry_requests': 0, 'limited': 0,
        'prompt_tokens': 0, 'completion_tokens': 0, 'cached_tokens': 0,
    }


class ModelMeter:
    def __init__(self, config=None, max_turns=512, sample_size=512):
        self.config = config
        self.max_turns = max(16, int(max_turns))
        self.sample_size = max(16, int(sample_size))
        self._lock = threading.RLock()
        self._turns = OrderedDict()
        self._latencies = deque(maxlen=self.sample_size)
        self._kind_latencies = {}
        self._kinds = {}
        self._totals = _empty_bucket()
        self._totals.update({
            'tool_calls': 0, 'tool_failures': 0,
            'effective_replies': 0,
            'background_requests': 0, 'foreground_requests': 0,
            'background_prompt_tokens': 0, 'background_completion_tokens': 0,
            'search_explicit': 0, 'search_auto': 0, 'search_failed': 0,
            'search_limited': 0, 'search_ms': 0.0,
        })
        self._searches = deque(maxlen=10000)
        self._search_latencies = deque(maxlen=self.sample_size)
        self._turn_max = self._int('meter.turn_max_requests', 16, 0, 1000)
        try:
            self._turn_timeout = float(self._cfg('meter.turn_timeout_seconds', 180.0) or 0.0)
        except (TypeError, ValueError):
            self._turn_timeout = 180.0
        # 显式与自动搜索共享的全局日上限（默认 200 次/天；0 表示不限）。
        # 显式预搜与自动搜索共用同一份日计数。
        self._search_cap = self._int('meter.search_daily_cap', 200, 0, 1000000)
        self._retry_ctx = contextvars.ContextVar('meter_retry', default=False)
        self._usage_ctx = contextvars.ContextVar('meter_usage', default=_UNKNOWN)
        self._active_ctx = contextvars.ContextVar('meter_active', default=False)

    # ---------- 配置 ----------
    def _cfg(self, dotted, default):
        cfg = self.config
        if cfg is None or not hasattr(cfg, 'get'):
            return default
        try:
            value = cfg.get(dotted, _MISSING)
        except Exception:
            value = _MISSING
        if value is _MISSING:
            node = cfg if isinstance(cfg, dict) else None
            for part in str(dotted).split('.'):
                if not isinstance(node, dict) or part not in node:
                    node = _MISSING
                    break
                node = node[part]
            value = node
        return default if value is _MISSING or value is None else value

    def _int(self, dotted, default, low, high):
        try:
            value = int(self._cfg(dotted, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    # ---------- 上下文 ----------
    def in_call(self):
        """当前线程是否已处于一次受计量的模型调用中（避免重复计数）。"""
        return bool(self._active_ctx.get())

    @contextlib.contextmanager
    def retry_scope(self, value=True):
        token = self._retry_ctx.set(bool(value))
        try:
            yield
        finally:
            self._retry_ctx.reset(token)

    def note_usage(self, usage):
        """LLMPlugin 在一次受计量调用中回填原始 usage；不在计量作用域内则忽略。"""
        if not self._active_ctx.get():
            return
        self._usage_ctx.set(usage if isinstance(usage, dict) else None)

    @staticmethod
    def current_turn():
        try:
            from . import media_trace
            turn = media_trace.current_turn()
        except Exception:
            turn = None
        if isinstance(turn, str) and _TURN_RE.match(turn):
            return turn
        return None

    # ---------- 调用记录 ----------
    def model_call(self, plugin, fn, args, kwargs, kind=None, retry=None):
        kind = clean_kind(kind or getattr(fn, 'meter_kind', None) or _DEFAULT_KIND)
        retry_flag = bool(self._retry_ctx.get()) if retry is None else bool(retry)
        try:
            from . import taskctx
            background = bool(taskctx.background.get())
        except Exception:
            background = False
        turn = self.current_turn()
        started = time.monotonic()
        if turn:
            denied = self._check_turn_limit(turn, started)
            if denied:
                finished = time.monotonic()
                self.record_call(kind, 'busy', (finished - started) * 1000.0,
                                 usage=None, turn=turn, background=background,
                                 retry=retry_flag, started=started, finished=finished,
                                 limited=denied)
                raise TaskBusy('model', denied)
        usage_token = self._usage_ctx.set(_UNKNOWN)
        active_token = self._active_ctx.set(True)
        result = _UNKNOWN
        status = 'ok'
        try:
            if plugin is None:
                result = fn(*args, **kwargs)
            else:
                result = plugin.run_task('model', fn, *args, **kwargs)
        except TaskBusy as error:
            status = 'timeout' if getattr(error, 'reason', '') == 'timeout' else 'busy'
            raise
        except Exception as error:
            status = 'timeout' if is_timeout(error) else 'error'
            raise
        finally:
            finished = time.monotonic()
            usage = None
            if status == 'ok':
                raw = self._usage_ctx.get()
                if raw is _UNKNOWN:
                    usage = extract_usage(result.get('usage')) if isinstance(result, dict) else None
                else:
                    usage = extract_usage(raw)
            self._usage_ctx.reset(usage_token)
            self._active_ctx.reset(active_token)
            self.record_call(kind, status, (finished - started) * 1000.0,
                             usage=usage, turn=turn, background=background,
                             retry=retry_flag, started=started, finished=finished)
        return result

    def _check_turn_limit(self, turn, now):
        with self._lock:
            record = self._turns.get(turn)
            if record is None:
                return ''
            if self._turn_max > 0 and record['requests'] >= self._turn_max:
                return 'turn_limit'
            if (self._turn_timeout > 0 and record.get('first') is not None
                    and now - record['first'] > self._turn_timeout):
                return 'turn_timeout'
            return ''

    def _turn_record_locked(self, turn):
        if not turn:
            return None
        record = self._turns.get(turn)
        if record is None:
            record = {
                'turn': turn, 'requests': 0, 'tool_calls': 0, 'searches': 0,
                'search_failed': 0, 'prompt_tokens': 0, 'completion_tokens': 0,
                'cached_tokens': 0, 'unknown_usage': 0, 'failed': 0,
                'timeouts': 0, 'busy': 0, 'retry': 0, 'limited': 0,
                'elapsed_ms': 0, 'duration_ms': 0, 'search_ms': 0.0,
                'first': None, 'last': None, 'kinds': {},
            }
            self._turns[turn] = record
        else:
            self._turns.move_to_end(turn)
        while len(self._turns) > self.max_turns:
            self._turns.popitem(last=False)
        return record

    def record_call(self, kind, status, elapsed_ms, usage=None, turn=None,
                    background=False, retry=False, started=None, finished=None,
                    limited=''):
        kind = clean_kind(kind)
        elapsed_ms = max(0.0, float(elapsed_ms or 0.0))
        tokens = extract_usage(usage) if usage else None
        turn = turn if (isinstance(turn, str) and _TURN_RE.match(turn)) else None
        with self._lock:
            bucket = self._kinds.setdefault(kind, _empty_bucket())
            latencies = self._kind_latencies.setdefault(
                kind, deque(maxlen=self.sample_size))
            latencies.append(elapsed_ms)
            self._latencies.append(elapsed_ms)
            for target in (self._totals, bucket):
                target['requests'] += 1
                if status == 'ok':
                    target['ok'] += 1
                    if tokens is None:
                        target['unknown_usage'] += 1
                    else:
                        target['prompt_tokens'] += tokens['prompt']
                        target['completion_tokens'] += tokens['completion']
                        target['cached_tokens'] += tokens['cached']
                elif status == 'timeout':
                    target['timeouts'] += 1
                elif status == 'busy':
                    target['busy'] += 1
                else:
                    target['failed'] += 1
                if retry:
                    target['retry_requests'] += 1
                if limited:
                    target['limited'] += 1
            if background:
                self._totals['background_requests'] += 1
                if tokens is not None:
                    self._totals['background_prompt_tokens'] += tokens['prompt']
                    self._totals['background_completion_tokens'] += tokens['completion']
            else:
                self._totals['foreground_requests'] += 1
            record = self._turn_record_locked(turn)
            if record is not None:
                record['requests'] += 1
                if status == 'ok':
                    if tokens is None:
                        record['unknown_usage'] += 1
                    else:
                        record['prompt_tokens'] += tokens['prompt']
                        record['completion_tokens'] += tokens['completion']
                        record['cached_tokens'] += tokens['cached']
                elif status == 'timeout':
                    record['timeouts'] += 1
                elif status == 'busy':
                    record['busy'] += 1
                else:
                    record['failed'] += 1
                if retry:
                    record['retry'] += 1
                if limited:
                    record['limited'] += 1
                record['elapsed_ms'] = int(round(record['elapsed_ms'] + elapsed_ms))
                if started is not None:
                    if record['first'] is None or started < record['first']:
                        record['first'] = float(started)
                    end = float(finished if finished is not None else started)
                    if record['last'] is None or end > record['last']:
                        record['last'] = end
                    record['duration_ms'] = max(
                        0, int(round((record['last'] - record['first']) * 1000.0)))
                kb = record['kinds'].setdefault(kind, {'requests': 0, 'unknown_usage': 0})
                kb['requests'] += 1
                if status == 'ok' and tokens is None:
                    kb['unknown_usage'] += 1

    def record_tool_call(self, ok=True, turn=None):
        turn = turn if (isinstance(turn, str) and _TURN_RE.match(turn)) else self.current_turn()
        with self._lock:
            self._totals['tool_calls'] += 1
            if not ok:
                self._totals['tool_failures'] += 1
            record = self._turn_record_locked(turn)
            if record is not None:
                record['tool_calls'] += 1

    def record_effective_reply(self):
        with self._lock:
            self._totals['effective_replies'] += 1

    # ---------- 搜索计量 ----------
    def search_allowed(self, now=None):
        with self._lock:
            if self._search_cap <= 0:
                return True
            stamp = time.time() if now is None else float(now)
            while self._searches and stamp - self._searches[0] >= 86400:
                self._searches.popleft()
            return len(self._searches) < self._search_cap

    def record_search_limited(self):
        """搜索因共享日上限被跳过：计入降级统计。"""
        with self._lock:
            self._totals['search_limited'] += 1
            self._totals['limited'] += 1

    def record_search(self, mode='auto', ok=True, elapsed_ms=0.0, turn=None, consumed=True):
        """记录一次搜索请求：模式、成功/失败、耗时；consumed=False 表示未真正发出（不占日额度）。"""
        mode = mode if mode in ('explicit', 'auto') else 'auto'
        turn = turn if (isinstance(turn, str) and _TURN_RE.match(turn)) else self.current_turn()
        elapsed_ms = max(0.0, float(elapsed_ms or 0.0))
        with self._lock:
            if consumed:
                self._searches.append(time.time())
            self._search_latencies.append(elapsed_ms)
            self._totals['search_' + mode] += 1
            self._totals['search_ms'] = round(self._totals['search_ms'] + elapsed_ms, 2)
            if not ok:
                self._totals['search_failed'] += 1
            record = self._turn_record_locked(turn)
            if record is not None:
                record['searches'] += 1
                record['search_ms'] = round(record.get('search_ms', 0.0) + elapsed_ms, 2)
                if not ok:
                    record['search_failed'] += 1

    # ---------- 快照 ----------
    def _turn_view(self, record):
        out = {key: value for key, value in record.items()
               if key not in ('first', 'last', 'kinds')}
        out['kinds'] = {kind: dict(item) for kind, item in record.get('kinds', {}).items()}
        return out

    def turn(self, turn):
        with self._lock:
            record = self._turns.get(turn)
            return self._turn_view(record) if record is not None else None

    def snapshot(self):
        with self._lock:
            totals = dict(self._totals)
            kinds = {}
            for kind, bucket in self._kinds.items():
                item = dict(bucket)
                lat = list(self._kind_latencies.get(kind) or ())
                item['latency_ms'] = {
                    'p50': _percentile(lat, 50),
                    'p95': _percentile(lat, 95),
                    'avg': round(sum(lat) / len(lat), 2) if lat else 0,
                }
                kinds[kind] = item
            latencies = list(self._latencies)
            turns = [self._turn_view(item) for item in list(self._turns.values())[-50:]]
            searches = list(self._searches)
            now = time.time()
            while searches and now - searches[0] >= 86400:
                searches.pop(0)
            search_recent = len(searches)
            search_lat = list(self._search_latencies)
        requests = totals['requests']
        total_tokens = totals['prompt_tokens'] + totals['completion_tokens']
        bg_tokens = (totals['background_prompt_tokens']
                     + totals['background_completion_tokens'])
        replies = totals['effective_replies']
        return {
            'requests': requests,
            'ok': totals['ok'],
            'failed': totals['failed'],
            'timeouts': totals['timeouts'],
            'busy': totals['busy'],
            'degraded': totals['busy'] + totals['timeouts'],
            'limited': totals['limited'],
            'unknown_usage': totals['unknown_usage'],
            'retry_requests': totals['retry_requests'],
            'retry_rate': round(totals['retry_requests'] / float(requests), 4) if requests else 0.0,
            'prompt_tokens': totals['prompt_tokens'],
            'completion_tokens': totals['completion_tokens'],
            'cached_tokens': totals['cached_tokens'],
            'latency_ms': {
                'p50': _percentile(latencies, 50),
                'p95': _percentile(latencies, 95),
                'avg': round(sum(latencies) / len(latencies), 2) if latencies else 0,
            },
            'by_kind': kinds,
            'tool_calls': totals['tool_calls'],
            'tool_failures': totals['tool_failures'],
            'effective_replies': replies,
            'tokens_per_reply': round(total_tokens / float(replies), 2) if replies else 0.0,
            'background': {
                'requests': totals['background_requests'],
                'prompt_tokens': totals['background_prompt_tokens'],
                'completion_tokens': totals['background_completion_tokens'],
            },
            'foreground': {
                'requests': totals['foreground_requests'],
                'prompt_tokens': totals['prompt_tokens'] - totals['background_prompt_tokens'],
                'completion_tokens': totals['completion_tokens'] - totals['background_completion_tokens'],
            },
            'background_share': round(
                totals['background_requests'] / float(requests), 4) if requests else 0.0,
            'background_token_share': round(
                bg_tokens / float(total_tokens), 4) if total_tokens else 0.0,
            'searches': {
                'explicit': totals['search_explicit'],
                'auto': totals['search_auto'],
                'failed': totals['search_failed'],
                'limited': totals['search_limited'],
                'recent_24h': search_recent,
                'daily_cap': self._search_cap,
                'elapsed_ms': round(totals['search_ms'], 2),
                'latency_ms': {
                    'p50': _percentile(search_lat, 50),
                    'p95': _percentile(search_lat, 95),
                    'avg': round(sum(search_lat) / len(search_lat), 2) if search_lat else 0,
                },
            },
            'turns': turns,
            'config': {
                'turn_max_requests': self._turn_max,
                'turn_timeout_seconds': self._turn_timeout,
            },
        }
