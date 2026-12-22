# -*- coding: utf-8 -*-
"""有界后台任务与模型并发管理（V10 F1-01）。

三类轻量有界队列，保留各插件同步核心，不进行全面异步改写：

  short    配置、状态维护、快速统计与定时调度
  model    聊天、学习、整理、评审、视觉等模型调用
  io       网页、网关查询、下载等外部 I/O

每类队列声明最大长度、最大并发与满载行为：
  · block    最多等待 tasks.wait_seconds 后降级（用于消息链上的关键模型调用）
  · queue    入队等待执行（后台任务，数量受 max_queue 限制，满载时拒绝）
  · drop     立即降级（返回 rejected，并记录 dropped 统计）

模型调用另外共享有界“并发槽位”（tasks.model_concurrency），
聊天与后台任务共用额度；后台任务数量受 model lane 限制，不会占满全部模型槽位。

所有统计仅含数量/枚举/耗时，不含消息正文、URL、凭据。
"""
import heapq
import logging
import threading
import time
import weakref
from collections import deque

logger = logging.getLogger('ciallo.tasks')
_MISSING = object()


class TaskBusy(RuntimeError):
    """模型/队列繁忙降级异常。"""

    def __init__(self, lane='model', reason='busy'):
        self.lane = lane
        self.reason = reason
        super().__init__('task unavailable: %s %s' % (lane, reason))


class TaskHandle:
    """与 concurrent.futures.Future 兼容的最小结果句柄。"""
    __slots__ = ('_event', '_result', '_error', '_cancelled', '_fn', '_lock',
                 '_started', '_owner')

    def __init__(self, fn, owner=None):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._result = None
        self._error = None
        self._cancelled = False
        self._started = False
        self._fn = fn
        self._owner = owner

    def result(self, timeout=None):
        if not self._event.wait(timeout):
            raise TimeoutError('task timeout')
        if self._error is not None:
            raise self._error
        if self._cancelled:
            raise RuntimeError('task cancelled')
        return self._result

    def done(self):
        return self._event.is_set()

    def cancel(self):
        """仅未开始执行的任务可取消；正在执行的任务不会被强行打断。"""
        with self._lock:
            if self._started or self._event.is_set():
                return False
            self._cancelled = True
            self._event.set()
            return True

    def _mark_started(self):
        with self._lock:
            if self._cancelled:
                return False
            self._started = True
            return True

    def _abort(self):
        """任务在执行前被生命周期检查取消：结束句柄且不放结果。"""
        with self._lock:
            self._cancelled = True
            self._event.set()

    def _finish(self, result=None, error=None):
        with self._lock:
            if self._cancelled:
                return
            self._result = result
            self._error = error
            self._event.set()


class SubmitResult:
    __slots__ = ('accepted', 'reason', 'future')

    def __init__(self, accepted, reason='', future=None):
        self.accepted = bool(accepted)
        self.reason = reason
        self.future = future

    def __bool__(self):
        return self.accepted

    def __repr__(self):
        return '<SubmitResult accepted=%s reason=%s>' % (self.accepted, self.reason)

    def result(self, timeout=None):
        if self.future is None:
            raise RuntimeError(self.reason or 'task rejected')
        return self.future.result(timeout=timeout)

    def cancel(self):
        if self.future is None:
            return False
        return self.future.cancel()


class _Job:
    __slots__ = ('fn', 'args', 'kwargs', 'context', 'handle', 'owner')

    def __init__(self, fn, args, kwargs, context, handle, owner=None):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.context = context
        self.handle = handle
        self.owner = owner


class _Scheduled:
    __slots__ = ('due', 'seq', 'fn', 'args', 'kwargs', 'context', 'lane', 'owner',
                 'cancelled', 'done', 'retry', 'on_reject')

    def __init__(self, due, seq, fn, args, kwargs, context, lane, owner, retry=False,
                 on_reject=None):
        self.due = due
        self.seq = seq
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.context = context
        self.lane = lane
        self.owner = owner
        self.cancelled = False
        self.done = False
        self.retry = bool(retry)
        self.on_reject = on_reject

    def __lt__(self, other):
        return (self.due, self.seq) < (other.due, other.seq)


class ScheduleHandle:
    """延迟任务句柄（兼容 Timer.cancel/dainty attrs）。"""
    __slots__ = ('_item', '_timers', 'daemon', 'cancelled')

    def __init__(self, item, timers=None):
        self._item = item
        self._timers = timers
        self.daemon = True
        self.cancelled = False

    def cancel(self):
        item = self._item
        if self._timers is not None:
            # 立即从调度堆移除并清理，不留下占满配额的取消墓碑。
            if self._timers.cancel_item(item):
                self.cancelled = True
                return True
            return False
        item.cancelled = True
        self.cancelled = True
        return True

    def is_alive(self):
        item = self._item
        return not (self.cancelled or item.cancelled or item.done)

    def join(self, timeout=None):
        return None


class TimerService:
    """单线程延迟调度：替代每会话 threading.Timer，未取消任务数量有上限。

    已取消/已完成的任务立即从调度堆清理，不占用配额；另有少量“重试兜底”
    槽位（max_retries），满载时调用方可登记短延迟重试而不是永久丢失。
    """

    def __init__(self, manager, max_items=256, max_retries=32):
        self.manager = manager
        self.max_items = max(1, int(max_items))
        self.max_retries = max(1, min(256, int(max_retries)))
        self._cond = threading.Condition()
        self._heap = []
        self._seq = 0
        self._thread = None
        self._spawned = 0
        self._stopped = False
        self._scheduled = 0
        self._dropped = 0
        self._fired = 0
        self._cancelled = 0
        self._expired = 0
        self._alive = 0
        self._alive_retry = 0
        self._retry_rejected = 0
        self._dispatch_rejected = 0
        self._dispatch_accepted = 0
        self._reject_callback_failed = 0

    def _compact_locked(self):
        """移除已取消/已完成的墓碑，保持堆结构有效。"""
        if any(item.cancelled or item.done for item in self._heap):
            self._heap = [item for item in self._heap
                          if not (item.cancelled or item.done)]
            heapq.heapify(self._heap)
            self._alive = sum(1 for item in self._heap if not item.retry)
            self._alive_retry = sum(1 for item in self._heap if item.retry)

    def schedule(self, delay, fn, args=(), kwargs=None, lane='short', context=None,
                 owner=None, retry=False, on_reject=None):
        with self._cond:
            if self._stopped:
                self._dropped += 1
                return None
            self._compact_locked()
            if retry:
                if self._alive_retry >= self.max_retries:
                    self._retry_rejected += 1
                    return None
            elif self._alive >= self.max_items:
                # 满载：不再创建新延迟任务，由调用方退避重试或降级。
                self._dropped += 1
                return None
            self._seq += 1
            item = _Scheduled(time.monotonic() + max(0.0, float(delay)),
                              self._seq, fn, tuple(args), dict(kwargs or {}),
                              context, lane, owner, retry=retry, on_reject=on_reject)
            heapq.heappush(self._heap, item)
            self._scheduled += 1
            if retry:
                self._alive_retry += 1
            else:
                self._alive += 1
            self._start_locked()
            self._cond.notify_all()
            return ScheduleHandle(item, self)

    def _start_locked(self):
        if self._stopped or not self._heap:
            return
        # 以 _spawned 计数为准而非 is_alive：线程决定退出时在同锁内清零，
        # 提交若先入堆再看到 _spawned==0 会补起新线程，避免丢失唤醒。
        if self._spawned > 0:
            return
        thread = threading.Thread(target=self._loop, name='task-timer', daemon=True)
        self._thread = thread
        self._spawned = 1
        thread.start()

    def _remove_item_locked(self, item, count_cancel=True):
        if item.done or item.cancelled:
            return False
        item.cancelled = True
        if count_cancel:
            self._cancelled += 1
        if item.retry:
            self._alive_retry = max(0, self._alive_retry - 1)
        else:
            self._alive = max(0, self._alive - 1)
        self._compact_locked()
        return True

    def cancel_item(self, item):
        with self._cond:
            return self._remove_item_locked(item)

    def _loop(self):
        while True:
            with self._cond:
                self._compact_locked()
                if self._stopped or not self._heap:
                    self._spawned = 0
                    self._cond.notify_all()
                    return
                now = time.monotonic()
                if self._heap[0].due > now:
                    self._cond.wait(min(0.5, self._heap[0].due - now))
                    continue
                item = heapq.heappop(self._heap)
                item.done = True
                self._fired += 1
                if item.retry:
                    self._alive_retry = max(0, self._alive_retry - 1)
                else:
                    self._alive = max(0, self._alive - 1)
                self._expired += 1
            if item.cancelled:
                continue
            ctx = item.context
            if ctx is None:
                ctx = self.manager.capture()
            background = bool(ctx.get('background', False)) if isinstance(ctx, dict) else False
            if hasattr(self.manager, 'owner_released') and self.manager.owner_released(item.owner):
                # 插件已卸载：到期任务不再进入队列，仅记录为投递拒绝。
                result = SubmitResult(False, 'owner_released')
            else:
                result = self.manager.submit(item.lane, item.fn, context=ctx,
                                             args=item.args, kwargs=item.kwargs,
                                             on_full='drop', owner=item.owner,
                                             background=background)
            if result is None:
                result = SubmitResult(False, 'unknown')
            if result.accepted:
                with self._cond:
                    self._dispatch_accepted += 1
                continue
            with self._cond:
                self._dropped += 1
                self._dispatch_rejected += 1
            if item.on_reject is not None:
                self._notify_reject(item, ctx, result.reason or 'busy')

    def _notify_reject(self, item, ctx, reason):
        """在原始任务上下文中调用轻量拒绝通知；不得持有 _cond。"""
        try:
            if ctx is not None:
                from . import taskctx
                taskctx.run(ctx, item.on_reject, reason)
            else:
                item.on_reject(reason)
        except Exception:
            with self._cond:
                self._reject_callback_failed += 1
            logger.warning('定时任务拒绝通知失败 type=callback')

    def cancel_owner(self, owner):
        with self._cond:
            cancelled = 0
            for item in self._heap:
                if item.owner is owner and not item.cancelled and not item.done:
                    item.cancelled = True
                    self._cancelled += 1
                    cancelled += 1
                    if item.retry:
                        self._alive_retry = max(0, self._alive_retry - 1)
                    else:
                        self._alive = max(0, self._alive - 1)
            self._compact_locked()
            return cancelled

    def stop(self):
        with self._cond:
            self._stopped = True
            for item in self._heap:
                if not item.cancelled and not item.done:
                    item.cancelled = True
                    self._cancelled += 1
            self._heap = []
            self._alive = 0
            self._alive_retry = 0
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def snapshot(self):
        with self._cond:
            self._compact_locked()
            return {'pending': len(self._heap), 'max': self.max_items,
                    'active': self._alive, 'retry_active': self._alive_retry,
                    'max_retries': self.max_retries,
                    'scheduled': self._scheduled, 'fired': self._fired,
                    'dropped': self._dropped, 'cancelled': self._cancelled,
                    'retry_rejected': self._retry_rejected,
                    'dispatch_accepted': self._dispatch_accepted,
                    'dispatch_rejected': self._dispatch_rejected,
                    'reject_callback_failed': self._reject_callback_failed}


class Lane:
    """有界队列执行器：最多 workers 个并发线程，空闲即退出，不留常驻线程。

    _spawned 仅由持锁路径维护：worker 决定退出时在同一把锁内递减并检查
    pending，避免“退出中线程仍 is_alive”导致新任务丢失唤醒。
    """

    def __init__(self, name, workers, max_queue, on_full='queue', owner_released=None):
        self.name = name
        self.workers = max(1, int(workers))
        self.max_queue = max(1, int(max_queue))
        self.on_full = on_full if on_full in ('queue', 'drop', 'block') else 'queue'
        self._owner_released = owner_released
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending = deque()
        self._active = 0
        self._spawned = 0
        self._stopped = False
        self._threads = []
        self.stats = {'submitted': 0, 'completed': 0, 'failed': 0, 'dropped': 0,
                      'cancelled': 0, 'rejected_full': 0, 'active': 0, 'queued': 0,
                      'max_queued': 0, 'active_peak': 0}

    # ---------- 状态 ----------
    @property
    def active(self):
        with self._lock:
            return self._active

    @property
    def queued(self):
        with self._lock:
            return len(self._pending)

    def snapshot(self):
        with self._lock:
            out = dict(self.stats)
            out.update({'workers': self.workers, 'max_queue': self.max_queue,
                        'on_full': self.on_full, 'active': self._active,
                        'queued': len(self._pending), 'workers_alive': self._spawned})
        return out

    # ---------- 提交 ----------
    def submit(self, fn, context=None, args=(), kwargs=None, on_full=None, wait=0.0,
               background=True, owner=None):
        """提交任务；`context` 为显式可信上下文（由 TaskManager.capture 采集）。"""
        kwargs = dict(kwargs or {})
        mode = on_full if on_full in ('queue', 'drop', 'block') else self.on_full
        deadline = time.monotonic() + max(0.0, float(wait or 0.0))
        if context is not None:
            context = dict(context)
            context['lane'] = str(self.name)
            context['background'] = bool(background)
        with self._cond:
            if self._stopped:
                self.stats['dropped'] += 1
                return SubmitResult(False, 'stopped')
            # block 模式等待队列空位；后台 queue/drop 模式已满时由下方判定拒绝。
            while (len(self._pending) >= self.max_queue
                   and mode == 'block' and not self._stopped):
                left = deadline - time.monotonic()
                if left <= 0:
                    self.stats['dropped'] += 1
                    self.stats['rejected_full'] += 1
                    return SubmitResult(False, 'busy')
                self._cond.wait(left)
            if len(self._pending) >= self.max_queue:
                self.stats['dropped'] += 1
                self.stats['rejected_full'] += 1
                return SubmitResult(False, 'full')
            handle = TaskHandle(fn, owner=owner)
            job = _Job(fn, args, kwargs, context, handle, owner=owner)
            self._pending.append(job)
            self.stats['submitted'] += 1
            self.stats['queued'] = len(self._pending)
            self.stats['max_queued'] = max(self.stats.get('max_queued', 0), len(self._pending))
            self._start_locked()
            self._cond.notify_all()
            return SubmitResult(True, '', handle)

    def _start_locked(self):
        """仅在持有 self._cond 时调用；_spawned 由 worker 退出时持锁递减，不以 is_alive 重算。"""
        if self._stopped or not self._pending:
            return
        # _spawned 包含正在执行任务的 worker，目标并发需按“活跃+排队”计算，
        # 否则已有 worker 忙碌时会闲置第二个可用 worker 额度。
        want = min(self.workers, self._active + len(self._pending))
        # 清理已结束线程引用，避免无限增长；不修改 _spawned 语义。
        self._threads = [t for t in self._threads if t.is_alive()][-self.workers:]
        while self._spawned < want:
            idx = self._spawned + 1
            thread = threading.Thread(target=self._loop, name='task-%s-%d' % (
                self.name, idx), daemon=True)
            self._threads.append(thread)
            self._spawned += 1
            thread.start()

    def cancel_owner(self, owner):
        """移除该 owner 尚未开始的排队任务；已开始执行的不打断。"""
        with self._cond:
            kept = deque()
            cancelled = 0
            while self._pending:
                job = self._pending.popleft()
                if job.owner is owner:
                    if job.handle.cancel():
                        cancelled += 1
                        self.stats['cancelled'] += 1
                    continue
                kept.append(job)
            self._pending = kept
            self.stats['queued'] = len(self._pending)
            self._cond.notify_all()
            return cancelled

    def _loop(self):
        while True:
            with self._cond:
                if self._stopped or not self._pending:
                    # 持锁递减并再检查一次 pending：若期间已有新提交，submit 看到的
                    # _spawned 已减少并会补充线程；这里不退出继续处理，杜绝丢失唤醒。
                    if not self._pending or self._stopped:
                        self._spawned = max(0, self._spawned - 1)
                        self._cond.notify_all()
                        return
                job = self._pending.popleft()
                if not job.handle._mark_started():
                    # 已被取消（例如 owner 释放）：不执行，继续取下一条。
                    self.stats['cancelled'] += 1
                    self.stats['queued'] = len(self._pending)
                    self._cond.notify_all()
                    continue
                if self._owner_released is not None and self._owner_released(job.owner):
                    # 所属插件已卸载：开始前再次检查生命周期，取消并结束句柄。
                    job.handle._abort()
                    self.stats['cancelled'] += 1
                    self.stats['queued'] = len(self._pending)
                    self._cond.notify_all()
                    continue
                self._active += 1
                self.stats['queued'] = len(self._pending)
                self.stats['active'] = self._active
                self.stats['active_peak'] = max(self.stats.get('active_peak', 0), self._active)
            error = None
            result = None
            try:
                if job.context is not None:
                    from . import taskctx
                    result = taskctx.run(job.context, job.fn, *job.args, **job.kwargs)
                else:
                    result = job.fn(*job.args, **job.kwargs)
            except BaseException as exc:
                error = exc
                if not isinstance(exc, Exception):
                    raise
                logger.warning('后台任务失败 lane=%s type=%s', self.name, type(exc).__name__)
            finally:
                job.handle._finish(result, error)
                with self._cond:
                    self._active -= 1
                    self.stats['active'] = self._active
                    if error is not None:
                        self.stats['failed'] += 1
                    else:
                        self.stats['completed'] += 1
                    self._cond.notify_all()

    def wait_idle(self, timeout=None):
        end = None if timeout is None else time.monotonic() + float(timeout)
        with self._cond:
            while self._pending or self._active:
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    return False
                self._cond.wait(left if left is not None else 0.5)
            return True

    def stop(self, wait=True, timeout=5.0):
        with self._cond:
            self._stopped = True
            # 停止后不再执行排队中的任务：取消并结束句柄。
            while self._pending:
                job = self._pending.popleft()
                if job.handle.cancel():
                    self.stats['cancelled'] += 1
            self.stats['queued'] = 0
            self._cond.notify_all()
            threads = list(self._threads)
        if not wait:
            return
        end = time.monotonic() + float(timeout)
        for thread in threads:
            left = max(0.0, end - time.monotonic())
            thread.join(left)


class ModelGate:
    """带类别配额的并发闸门：前台（聊天/命令）与后台任务共享总量上限。

    · 前台请求最多等待 wait_seconds，超时降级为 TaskBusy；
    · 后台任务受 background_limit 约束，最多等待 background_wait_seconds；
    · 同线程可重入（嵌套模型调用不再占用第二个槽位，避免自锁）；
    · 每次获取/拒绝都记入统计（仅数量，不含内容）。
    """

    def __init__(self, limit, background_limit=None, wait_seconds=15.0,
                 background_wait_seconds=5.0):
        self.limit = max(1, int(limit))
        if background_limit is None:
            self.background_limit = self.limit
        else:
            self.background_limit = max(1, min(self.limit, int(background_limit)))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.background_wait_seconds = max(0.0, float(background_wait_seconds))
        self._cond = threading.Condition()
        self._active = 0
        self._background = 0
        self._peak = 0
        self._local = threading.local()
        self.stats = {'acquired': 0, 'background_acquired': 0, 'rejected': 0,
                      'background_rejected': 0, 'released': 0,
                      'background_released': 0, 'active_peak': 0}

    @property
    def active(self):
        with self._cond:
            return self._active

    @property
    def background(self):
        with self._cond:
            return self._background

    def _full_locked(self, background):
        if self._active >= self.limit:
            return True
        return bool(background and self._background >= self.background_limit)

    def acquire(self, timeout=None, background=False):
        held = getattr(self._local, 'held', None)
        if isinstance(held, list) and held:
            held.append(bool(background))
            self._local.depth = len(held)
            return True
        wait = (self.background_wait_seconds if background else self.wait_seconds) \
            if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + wait
        with self._cond:
            while self._full_locked(background):
                left = deadline - time.monotonic()
                if left <= 0:
                    self.stats['rejected'] += 1
                    if background:
                        self.stats['background_rejected'] += 1
                    return False
                self._cond.wait(left)
            self._active += 1
            if background:
                self._background += 1
                self.stats['background_acquired'] += 1
            self._peak = max(self._peak, self._active)
            self.stats['acquired'] += 1
            self.stats['active_peak'] = self._peak
        self._local.held = [bool(background)]
        self._local.depth = 1
        return True

    def release(self, background=False):
        held = getattr(self._local, 'held', None)
        if isinstance(held, list) and held:
            flag = held.pop()
            self._local.depth = len(held)
            if held:
                return
            self._local.held = None
            background = flag
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self.stats['released'] += 1
            if background and self._background > 0:
                self._background -= 1
                self.stats['background_released'] += 1
            self._cond.notify_all()

    def set_limit(self, limit):
        with self._cond:
            self.limit = max(1, int(limit))
            self.background_limit = max(1, min(self.limit, self.background_limit))
            self._cond.notify_all()

    def snapshot(self):
        with self._cond:
            active = self._active
            background = self._background
        out = dict(self.stats)
        out.update({'limit': self.limit, 'background_limit': self.background_limit,
                    'active': active, 'background_active': background,
                    'wait_seconds': self.wait_seconds})
        return out


class TaskManager:
    """统一任务提交服务：三类有界队列 + 模型并发额度。"""

    def __init__(self, config=None):
        self.config = config
        self._lock = threading.Lock()
        self.lanes = {}
        self._closed = False
        self.owner_handles = {}
        self._released_owners = weakref.WeakSet()
        for name, default_workers, default_queue, default_full in (
                ('short', 2, 64, 'drop'),
                ('model', 2, 32, 'queue'),
                ('io', 3, 16, 'drop')):
            self._configure_lane(name, default_workers, default_queue, default_full)
        self.model_gate = ModelGate(
            self._int('tasks.model_concurrency', 4, 1, 32),
            self._int('tasks.background_concurrency', 2, 1, 32),
            float(self._cfg('tasks.model_wait_seconds', 15.0) or 15.0),
            float(self._cfg('tasks.background_wait_seconds', 5.0) or 5.0))
        self.io_gate = ModelGate(
            self._int('tasks.io_concurrency', 3, 1, 32), None,
            float(self._cfg('tasks.io_wait_seconds', 3.0) or 3.0), 0.0)
        self.short_gate = ModelGate(
            self._int('tasks.short_concurrency', 4, 1, 32), None,
            float(self._cfg('tasks.short_wait_seconds', 2.0) or 2.0), 0.0)
        self.gates = {'model': self.model_gate, 'io': self.io_gate,
                      'short': self.short_gate}
        self.timers = TimerService(self, self._int('tasks.timers_max', 256, 1, 2048))

    def _cfg(self, dotted, default):
        cfg = self.config
        if cfg is None or not hasattr(cfg, 'get'):
            return default
        try:
            value = cfg.get(dotted, _MISSING)
        except Exception:
            value = _MISSING
        if value is _MISSING:
            # 兼容普通 dict 配置（测试直接传入嵌套字典）。
            node = cfg if isinstance(cfg, dict) else None
            for part in str(dotted).split('.'):
                if not isinstance(node, dict) or part not in node:
                    node = _MISSING
                    break
                node = node[part]
            value = node
        return default if value is _MISSING or value is None else value

    def _configure_lane(self, name, default_workers, default_queue, default_full):
        workers = self._int('tasks.%s_workers' % name, default_workers, 1, 16)
        queue = self._int('tasks.%s_queue' % name, default_queue, 1, 512)
        on_full = str(self._cfg('tasks.%s_on_full' % name, default_full) or default_full).lower()
        if on_full not in ('queue', 'drop', 'block'):
            on_full = default_full
        self.lanes[name] = Lane(name, workers, queue, on_full,
                                owner_released=self.owner_released)

    def _int(self, dotted, default, low, high):
        try:
            value = int(self._cfg(dotted, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def lane(self, name='model'):
        name = str(name)
        with self._lock:
            lane = self.lanes.get(name)
            if lane is None:
                lane = Lane(name, 2, 32, 'queue', owner_released=self.owner_released)
                self.lanes[name] = lane
            return lane

    def owner_released(self, owner):
        """owner 是否已被 release_owner 失效（弱引用记录，不阻止回收）。"""
        if owner is None:
            return False
        try:
            if owner in self._released_owners:
                return True
        except TypeError:
            pass
        return bool(getattr(owner, '_tasks_released', False))

    def capture(self, **overrides):
        """显式采集当前线程的可信上下文（对话/主体/外部标记/追踪）。"""
        try:
            from . import taskctx
            data = taskctx.capture()
        except Exception:
            data = {}
        if overrides:
            data.update(overrides)
        return data

    def submit(self, lane, fn, context=None, args=(), kwargs=None, on_full=None, wait=0.0,
               owner=None, background=True):
        if self._closed:
            return SubmitResult(False, 'closed')
        result = self.lane(lane).submit(fn, context=context, args=args, kwargs=kwargs,
                                        on_full=on_full, wait=wait, background=background,
                                        owner=owner)
        if result.accepted and owner is not None:
            with self._lock:
                kept = [h for h in self.owner_handles.get(id(owner), ()) if not h.done()]
                kept.append(result.future)
                # 只保留未完成句柄，长期运行插件不会累积引用。
                self.owner_handles[id(owner)] = kept[-64:]
        return result

    def schedule(self, delay, fn, args=(), kwargs=None, lane='short', context=None,
                 owner=None, retry=False, on_reject=None):
        """有界延迟调度：用于替代每会话独立 Timer 线程。

        retry=True 时使用少量独立兜底槽位，用于 person 等“主槽位满载后的退避重试”。
        on_reject(reason) 在到期回调因队列/生命周期被拒绝时调用。
        """
        if self._closed:
            return None
        if context is None:
            context = self.capture()
        return self.timers.schedule(delay, fn, args=args, kwargs=kwargs, lane=lane,
                                    context=context, owner=owner, retry=retry,
                                    on_reject=on_reject)

    def release_owner(self, owner):
        """插件卸载时取消其未开始的排队任务与延迟任务，清理句柄引用。

        已开始执行的任务无法强制中断（fn 正在运行）；排队中任务从队列移除并
        结束句柄，不会在 teardown 后执行。
        """
        try:
            self._released_owners.add(owner)
        except TypeError:
            pass
        try:
            setattr(owner, '_tasks_released', True)
        except Exception:
            pass
        with self._lock:
            handles = self.owner_handles.pop(id(owner), [])
        cancelled = 0
        for lane in list(self.lanes.values()):
            try:
                cancelled += lane.cancel_owner(owner)
            except Exception:
                pass
        for handle in handles:
            if not handle.done() and handle.cancel():
                cancelled += 1
        timers_cancelled = 0
        try:
            timers_cancelled = self.timers.cancel_owner(owner)
        except Exception:
            pass
        return {'handles': len(handles), 'cancelled': cancelled,
                'timers': timers_cancelled}

    def run(self, lane, fn, *args, wait=None, timeout=None, context=None, **kwargs):
        """在指定 lane 中执行并同步等待结果（用于必须同步返回的调用，如模型/外部 I/O 请求）。

        失败/满载抛出 TaskBusy，调用方按既有降级路径处理。
        已在同一 lane 工作线程内时直接执行，避免嵌套等待死锁。
        """
        if self._closed:
            raise TaskBusy(lane, 'closed')
        if wait is None:
            wait = float(self._cfg('tasks.wait_seconds', 5.0) or 5.0)
        result = self.submit(lane, fn, context=self.capture() if context is None else context,
                             args=args, kwargs=kwargs, on_full='block', wait=wait)
        if not result.accepted:
            raise TaskBusy(lane, result.reason or 'busy')
        if timeout is None:
            timeout = float(self._cfg('tasks.run_timeout', 180.0) or 180.0)
        try:
            return result.result(timeout=timeout)
        except TimeoutError:
            raise TaskBusy(lane, 'timeout')

    def model_slot(self, timeout=None, background=False):
        """获取一个模型并发槽位；返回上下文管理器，繁忙时抛 TaskBusy。"""
        return _ModelSlot(self.model_gate, timeout, background)

    def run_sync(self, lane, fn, *args, gate_timeout=None, background=None, **kwargs):
        """在当前线程内按 lane 并发闸门执行（保留 ContextVar），繁忙时抛 TaskBusy。

        注意：*args/**kwargs 原样传给 fn；gate_timeout 仅控制排队等待上限。
        """
        if self._closed:
            raise TaskBusy(lane, 'closed')
        gate = self.gates.get(str(lane))
        if gate is None:
            return fn(*args, **kwargs)
        if background is None:
            try:
                from . import taskctx
                background = bool(taskctx.background.get())
            except Exception:
                background = False
        if not gate.acquire(gate_timeout, background=bool(background)):
            raise TaskBusy(lane, 'busy')
        try:
            return fn(*args, **kwargs)
        finally:
            gate.release(background=bool(background))

    def snapshot(self):
        out = {name: lane.snapshot() for name, lane in sorted(self.lanes.items())}
        out['model_gate'] = self.model_gate.snapshot()
        out['io_gate'] = self.io_gate.snapshot()
        out['short_gate'] = self.short_gate.snapshot()
        out['timers'] = self.timers.snapshot()
        return out

    def close(self, wait=True, timeout=5.0):
        self._closed = True
        try:
            self.timers.stop()
        except Exception:
            pass
        for lane in list(self.lanes.values()):
            lane.stop(wait=wait, timeout=timeout)


class _ModelSlot:
    __slots__ = ('gate', 'timeout', 'background', 'held')

    def __init__(self, gate, timeout=None, background=False):
        self.gate = gate
        self.timeout = timeout
        self.background = bool(background)
        self.held = False

    def __enter__(self):
        if not self.gate.acquire(self.timeout, background=self.background):
            raise TaskBusy('model', 'busy')
        self.held = True
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.held:
            self.gate.release(background=self.background)
            self.held = False
        return False
