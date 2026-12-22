# -*- coding: utf-8 -*-
"""Persona 媒体并行任务交接（V10 F0-08）。

媒体识别（图片下载、识图、转发解析）属于外部 I/O，与上下文组装互不依赖。
本模块提供有界、可取消、可回收的任务交接：

  · 固定工作线程 + 在途/排队上限，满载立即降级为 busy，不无限堆积；
  · 每个任务独立上下文（taskctx），线程复用时不会串轮；
  · 结果只领取一次；等待超时立即取消并丢弃迟到结果；
  · 任务快照与原始消息隔离，工作线程只返回独立结果，不改共享状态；
  · teardown/重载后新实例无法领取旧实例结果。

本模块不写生产配置、数据库，也不发起模型请求本身；它只调度采集函数。
"""
from collections import deque
from concurrent.futures import Future
import threading
import time

from core import net, taskctx

_MEDIA_KEYS = ('kind', 'group_id', 'user_id', 'self_id', 'text', 'images',
               'image_meta', 'forwards', 'nickname', '_event_id', '_memory_ts', '_chat_ts', 'time')


def _clone(value, budget, depth=0):
    """受限深复制：只复制 JSON 风格结构，遇到未知对象直接丢弃。"""
    budget[0] -= 1
    if depth > 24 or budget[0] < 0:
        raise ValueError('media_snapshot_limit')
    if isinstance(value, (str, bytes)):
        budget[1] -= len(value)
        if budget[1] < 0:
            raise ValueError('media_snapshot_limit')
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, (str, int, float, bool, type(None))):
                continue
            cloned = _clone(item, budget, depth + 1)
            if cloned is not None or item is None:
                out[key] = cloned
        return out
    if isinstance(value, (list, tuple)):
        return [_clone(item, budget, depth + 1) for item in value]
    return None


def snapshot_message(message, budget=None):
    """只保留媒体采集需要且可安全复制的字段，避免共享可变嵌套结构。"""
    if not isinstance(message, dict):
        return {}
    out = {}
    if budget is None:
        budget = [32768, net.MAX_IMAGE_BYTES * 6]
    for key in _MEDIA_KEYS:
        if key in message:
            out[key] = _clone(message[key], budget)
    return out


def snapshot_batch(batch):
    if not isinstance(batch, (list, tuple)):
        return [snapshot_message(batch)]
    budget = [32768, net.MAX_IMAGE_BYTES * 6]
    return [snapshot_message(item, budget) for item in batch]


class MediaJob:
    def __init__(self, key, fn, deadline, context, generation):
        self.key = key
        self.fn = fn
        self.deadline = deadline
        self.context = context
        self.generation = generation
        self.cancel_event = threading.Event()
        self.future = Future()
        self.ready = threading.Event()
        self.taken = False

    @property
    def done(self):
        return self.future.done()


class MediaJobManager:
    """按句柄登记。排队取消时直接移除队列项，运行中取消只唤醒领取方。"""

    def __init__(self, max_workers=2, max_pending=4, default_timeout=20.0):
        self.max_workers = max(1, min(8, max_workers))
        self.max_pending = max(1, min(32, max_pending))
        self.default_timeout = max(0.1, min(120.0, default_timeout))
        self._generation = object()
        self._cond = threading.Condition()
        self._jobs = set()
        self._queue = deque()
        self._threads = []
        self._closed = False

    def submit(self, key, fn, *, timeout=None, deadline=None):
        timeout = self.default_timeout if timeout is None else timeout
        end = time.monotonic() + timeout
        context = taskctx.capture()
        context.update(background=True, actor=None, external=True)
        job = MediaJob(key, fn, min(deadline, end) if deadline is not None else end,
                       context, self._generation)
        with self._cond:
            if self._closed or len(self._jobs) >= self.max_pending:
                return None
            if len(self._threads) < min(len(self._jobs) + 1, self.max_workers):
                thread = threading.Thread(target=self._worker, daemon=True, name='persona-media')
                try:
                    thread.start()
                except RuntimeError:
                    return None
                self._threads.append(thread)
            self._jobs.add(job)
            self._queue.append(job)
            self._cond.notify_all()
        return job

    def _worker(self):
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._closed or self._queue)
                if self._closed:
                    return
                job = self._queue.popleft()
                job.future.set_running_or_notify_cancel()
            result = None
            try:
                with net.media_scope(job.deadline, job.cancel_event):
                    net.media_timeout()
                    result = taskctx.run(job.context, job.fn, job.cancel_event, job.deadline)
                    net.media_timeout()
            except Exception:
                result = None
            finally:
                job.fn = None
                job.future.set_result(None if job.cancel_event.is_set() else result)
                with self._cond:
                    self._jobs.discard(job)
                    job.ready.set()
                    self._cond.notify_all()
                del job, result

    def take(self, job, timeout=None):
        with self._cond:
            if (job is None or job.generation is not self._generation
                    or self._closed or job.taken):
                return None
            job.taken = True
        left = max(0, job.deadline - time.monotonic())
        if not job.ready.wait(left if timeout is None else min(timeout, left)):
            self.cancel(job)
            return None
        with self._cond:
            if self._closed or job.cancel_event.is_set() or time.monotonic() >= job.deadline:
                return None
        return job.future.result()

    def cancel(self, job):
        with self._cond:
            if job is None or job.generation is not self._generation:
                return False
            job.cancel_event.set()
            job.ready.set()
            queued = job in self._queue
            if queued:
                self._queue.remove(job)
                self._jobs.discard(job)
                job.fn = None
                self._cond.notify_all()
        if queued:
            job.future.cancel()
        return True

    def shutdown(self, wait=False):
        with self._cond:
            self._closed = True
            jobs = list(self._jobs)
            self._cond.notify_all()
        for job in jobs:
            self.cancel(job)
        if wait:
            end = time.monotonic() + 5
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(max(0, end - time.monotonic()))

    def wait_idle(self, timeout=5.0):
        with self._cond:
            return self._cond.wait_for(lambda: not self._jobs, timeout)

    def snapshot(self):
        with self._cond:
            return {'closed': self._closed, 'active': len(self._jobs),
                    'capacity': self.max_pending, 'workers': self.max_workers}
