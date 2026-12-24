"""单线程异步解析。入队前在总线线程内预留额度，避免无限堆积回调。"""
import asyncio
import os
import queue
import threading
import time
from collections import OrderedDict

from core import taskctx
from . import credentials, summary
from .inspector import BiliError, BiliInspector, Paused


class Worker:
    def __init__(self, plugin):
        self.plugin = plugin
        self.path = plugin.cfg('bili.credentials_file') or credentials.DEFAULT_FILE
        self.session = None
        self.inspector = None
        self.lock = threading.Lock()
        self.pending = {}
        self.recent = OrderedDict()
        self.closed = False
        self.queue = queue.Queue(maxsize=8)
        self.current = None
        self.thread = threading.Thread(target=self.run, name='bili-worker', daemon=True)
        self.thread.start()

    def run(self):
        with asyncio.Runner() as runner:
            try:
                self.consume(runner)
            finally:
                if self.inspector:
                    runner.run(self.inspector.close())
                self.inspector = self.session = None
                self.pending.clear()

    def stop(self):
        with self.lock:
            self.closed = True
            if self.current:
                self.current.get_loop().call_soon_threadsafe(self.current.cancel)
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass
        self.thread.join(timeout=18)
        if self.thread.is_alive():
            self.plugin.logger.warning('B站 worker 仍在等待 I/O 结束')

    def remember(self, key, ttl):
        self.recent[key] = time.monotonic() + ttl
        self.recent.move_to_end(key)
        if len(self.recent) > 4096:
            self.recent.popitem(last=False)

    def submit(self, event, value):
        gid, uid = str(event['group_id']), str(event['user_id'])
        mid = ('message', gid, str(event['message_id']))
        key = (gid, value)
        with self.lock:
            if self.closed:
                return False
            now = time.monotonic()
            if self.recent.get(mid, 0) > now:
                return True
            self.remember(mid, 3600)
            if key in self.pending or self.recent.get(key, 0) > now:
                return True
            if (len(self.pending) >= 8 or uid in self.pending.values()
                    or sum(g == gid for g, _ in self.pending) >= 3):
                busy = ('busy', gid)
                if self.recent.get(busy, 0) <= now:
                    self.remember(busy, 60)
                    self.plugin.ctx.tasks.submit('short', self.plugin.send_group, owner=self.plugin,
                                                 args=(event, 'B站解析繁忙，请稍后再试。'), wait=0)
                return True
            self.pending[key] = uid
            self.queue.put_nowait((key, event, taskctx.capture()))
            return True

    def consume(self, runner):
        while not self.closed:
            item = self.queue.get()
            if item is None or self.closed:
                return
            key, event, context = item
            gid, value = key
            try:
                if self.plugin.allowed(gid):
                    text = runner.run(self.process(gid, value, context))
                    if text:
                        self.plugin.send_group(event, text)
            except asyncio.CancelledError:
                return
            except Exception:
                self.plugin.logger.warning('B站任务处理失败')
            finally:
                with self.lock:
                    self.current = None
                    self.pending.pop(key, None)
                    self.remember(key, 60)
                self.queue.task_done()

    async def switch(self, cookies):
        old = self.inspector
        new = BiliInspector(cookies, proxy=self.plugin.cfg('bili.proxy'))
        if old:
            new.last, new.until, new.streak = old.last, old.until, old.streak
        self.inspector = new
        if old:
            await old.close()

    async def refresh(self):
        try:
            data = credentials.load(self.path)
            info = os.lstat(self.path) if data else None
            session = (info.st_ino, info.st_mtime_ns, data) if info else ()
        except (ValueError, OSError):
            data, session = {}, ()
            self.plugin.notify('凭据无效')
        if session != self.session:
            await self.switch(credentials.cookies(data))
            self.session = session
        if data.get('expires') and data['expires'] < time.time() + 86400:
            self.plugin.notify('凭据即将到期')

    async def process(self, gid, value, context):
        with self.lock:
            if self.closed:
                return
            self.current = asyncio.current_task()
        await self.refresh()
        inspector = self.inspector
        comments = self.plugin.cfg('bili.include_comments', False) is True
        try:
            # 串行队列中不同群的同一任务复用刚完成的解析。
            key = ('result', value, comments)
            data = inspector.cached(key)
            if data is None:
                timeout = float(self.plugin.cfg('bili.inspect_timeout', 45))
                data = await asyncio.wait_for(inspector.inspect(value, comments), timeout)
                inspector.save(key, data, 60)
        except Paused:
            return 'B站访问暂时受限，请稍后再试。'
        except TimeoutError:
            return 'B站解析超时，请稍后再试。'
        except BiliError:
            return '无法解析，请检查视频地址、分 P 或访问权限。'
        finally:
            if inspector.auth_blocked:
                self.plugin.notify('凭据无效' if inspector.cookies else '需要登录')
                # 保留文件版本，直到重新扫码才恢复账号请求。
                await self.switch({})
        if not self.plugin.allowed(gid) or self.closed:
            return
        with self.lock:
            cid_key = ('cid', gid, data['cid'])
            if self.recent.get(cid_key, 0) > time.monotonic():
                return
            self.remember(cid_key, 60)
        try:
            body = await summary.summarize(self.plugin, data, context, inspector)
        except Exception:
            body = ''
        return summary.render(data, body, int(self.plugin.cfg('bili.reply_chars', 1200)))
