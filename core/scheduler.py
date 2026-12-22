# -*- coding: utf-8 -*-
"""定时任务：并发执行（线程池），单个任务慢不拖累其他任务。"""
import logging
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from .redact import redact

logger = logging.getLogger('ciallo.scheduler')


class Job:
    __slots__ = ('name', 'interval', 'fn', 'next_at', 'runs', 'errors', 'last_error',
                 'enabled', 'running', 'owner', 'last_run')

    def __init__(self, name, interval, fn, immediate=False, owner=None):
        self.name = name
        self.interval = max(1.0, float(interval))
        self.fn = fn
        self.next_at = time.time() if immediate else time.time() + self.interval
        self.runs = 0
        self.errors = 0
        self.last_error = ''
        self.enabled = True
        self.running = False
        self.owner = owner
        self.last_run = 0.0


class Scheduler:
    def __init__(self, workers=4):
        self.jobs = {}
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._workers = workers
        self._pool = None
        self._lifecycle = threading.Lock()

    def add(self, name, interval, fn, immediate=False, owner=None):
        with self._lock:
            self.jobs[name] = Job(name, interval, fn, immediate, owner)
        logger.info('注册任务: %s 每 %.0f 秒', name, float(interval))
        return name

    def remove(self, name, owner=None):
        with self._lock:
            job = self.jobs.get(name)
            if job is None:
                return False
            if owner is not None and job.owner is not owner:
                return False
            self.jobs.pop(name, None)
            return True

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix='job')
            self._thread = threading.Thread(target=self._loop, name='scheduler', daemon=True)
            self._thread.start()

    def stop(self, wait=False):
        with self._lifecycle:
            self._stop.set()
            if self._thread:
                self._thread.join()
            pool, self._pool = self._pool, None
        if pool:
            pool.shutdown(wait=wait)

    def _loop(self):
        while not self._stop.is_set():
            now = time.time()
            due = []
            with self._lock:
                for job in self.jobs.values():
                    if job.enabled and not job.running and job.next_at <= now:
                        # 仅占位防重入；next_at 在实际开始执行时推进，
                        # 这样停止/禁用期间被取消的任务重启后仍会补跑（任务本身须幂等）。
                        job.running = True
                        due.append(job)
            for job in due:
                try:
                    self._pool.submit(self._run, job, self._stop)
                except Exception as error:
                    job.running = False
                    logger.error('任务 %s 提交失败: %s', job.name, error)
            self._stop.wait(0.5)

    def _run(self, job, stop):
        from . import taskctx
        token = taskctx.background.set(True)
        try:
            with self._lock:
                if stop.is_set() or not job.enabled or self.jobs.get(job.name) is not job:
                    # 未真正执行：不推进 next_at，任务保持到期状态，重启后可补跑。
                    return
                started = time.time()
                job.next_at = started + job.interval
                job.last_run = started
            job.fn()
            with self._lock:
                job.runs += 1
                job.last_error = ''
        except Exception as error:
            with self._lock:
                job.errors += 1
                job.last_error = type(error).__name__
            logger.error('任务 %s 失败（%s）\n%s', job.name, type(error).__name__,
                         redact(traceback.format_exc()))
        finally:
            taskctx.background.reset(token)
            with self._lock:
                job.running = False

    def snapshot(self):
        with self._lock:
            return [{'name': j.name, 'interval': j.interval, 'runs': j.runs,
                     'errors': j.errors, 'enabled': j.enabled, 'running': j.running,
                     'next_at': j.next_at, 'last_run': j.last_run}
                    for j in self.jobs.values()]
