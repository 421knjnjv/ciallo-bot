# -*- coding: utf-8 -*-
"""插件基类：一个目录一个插件，显式声明依赖和能力。"""
import logging

from .policy import outbound_check
from . import delivery

logger = logging.getLogger('ciallo.plugin')


class Plugin:
    name = 'unnamed'
    description = ''
    version = '0.1'
    requires = ()
    needs = ()
    # 配置面板声明（V10 F1-05）：
    # settings_schema：字段 -> {'type', 'min', 'max', 'choices', 'item', 'sensitive'}，保存前由控制台校验；
    # settings_apply：生效方式，immediate（调用 on_settings）/ next（下轮生效）/
    #                 reload（需重载插件）/ restart（需重启）；留空时按是否实现 on_settings 推断。
    settings_schema = {}
    settings_apply = ''

    def __init__(self, ctx):
        self.ctx = ctx
        self.logger = logging.getLogger('ciallo.plugin.%s' % self.name)
        # 统一资源栈：事件监听 / 服务 / 工具 / 命令 / 定时任务 / 自定义清理，
        # teardown 按注册的逆序逐项释放，重复调用安全。
        self._cleanups = []
        # 保留旧属性名，兼容可能有外部代码/测试检查实例.
        self._offs = []
        self._commands = []
        self._jobs = []
        tasks = getattr(self.ctx, 'tasks', None) if hasattr(self, 'ctx') else None
        if tasks is not None and hasattr(tasks, 'release_owner'):
            self.register_cleanup(lambda: tasks.release_owner(self))

    # ---------- 生命周期 ----------
    def setup(self):
        """注册命令、订阅事件、加定时任务都写在这里。"""

    def teardown(self):
        self._release_resources()

    def _release_resources(self):
        cleanups, self._cleanups = self._cleanups, []
        self._offs = []
        self._commands = []
        self._jobs = []
        for cleanup in reversed(cleanups):
            try:
                cleanup()
            except Exception:
                self.logger.debug('插件 %s 资源清理异常', self.name, exc_info=True)

    def register_cleanup(self, fn):
        """登记一个清理动作；teardown 时按注册逆序调用。"""
        if callable(fn):
            self._cleanups.append(fn)
        return fn

    # ---------- 便捷注册 ----------
    def on(self, event, handler, priority=100):
        try:
            off = self.ctx.bus.on(event, handler, priority, owner=self)
        except TypeError:
            off = self.ctx.bus.on(event, handler, priority)
        self._cleanups.append(off)
        return off

    def provide(self, name, obj):
        try:
            self.ctx.provide(name, obj, owner=self)
        except TypeError:
            self.ctx.provide(name, obj)

        def cleanup():
            try:
                self.ctx.unprovide(name, owner=self, obj=obj)
            except TypeError:
                if self.ctx.get(name) is obj:
                    self.ctx.unprovide(name)

        self._cleanups.append(cleanup)
        return obj

    def register_tool(self, tool):
        try:
            self.ctx.tools.register(tool, owner=self)
        except TypeError:
            self.ctx.tools.register(tool)

        def cleanup():
            try:
                self.ctx.tools.unregister(tool.name, owner=self, tool=tool)
            except TypeError:
                self.ctx.tools.unregister(tool.name)

        self._cleanups.append(cleanup)
        return tool

    def command(self, triggers, handler, scope='all', sensitive=False, authority=False):
        # sensitive：日志/归档脱敏（不进普通归档、学习和日志正文）；
        # authority：需要可信主人私聊入口（管理操作），两者独立。
        if isinstance(triggers, str):
            triggers = [triggers]
        for trigger in triggers:
            try:
                self.ctx.register_command(trigger, handler, self.name, scope, owner=self,
                                          sensitive=bool(sensitive), authority=bool(authority))
            except TypeError:
                self.ctx.register_command(trigger, handler, self.name, scope)

            def cleanup(name=trigger, fn=handler):
                try:
                    self.ctx.unregister_command(name, plugin=self.name, handler=fn)
                except TypeError:
                    self.ctx.unregister_command(name, plugin=self.name)

            self._cleanups.append(cleanup)
            self._commands.append(trigger)

    def every(self, name, seconds, fn, immediate=False):
        full = '%s:%s' % (self.name, name)
        try:
            result = self.ctx.scheduler.add(full, seconds, fn, immediate, owner=self)
        except TypeError:
            result = self.ctx.scheduler.add(full, seconds, fn, immediate)

        def cleanup():
            try:
                self.ctx.scheduler.remove(full, owner=self)
            except TypeError:
                self.ctx.scheduler.remove(full)

        self._cleanups.append(cleanup)
        self._jobs.append(full)
        return result

    def reply(self, event, text):
        ok, hits = outbound_check(self.ctx, event, text)
        if not ok:
            self.logger.warning('出站内容命中安全策略，未发送: %s', hits)
            return delivery.make('rejected', reason='safety_blocked', retcode=403)
        result = delivery.send(self.ctx, event, text)
        if result.get('delivery') == 'rejected' and result.get('reason') == 'no_sender':
            raise RuntimeError('没有 sender 服务')
        return result

    def cfg(self, dotted, default=None):
        return self.ctx.config.get(dotted, default)

    # ---------- 有界后台任务 ----------
    def tasks_manager(self):
        """返回上下文的任务管理器；兼容没有 tasks 属性的旧模拟上下文。"""
        ctx = getattr(self, 'ctx', None)
        if ctx is None:
            return None
        mgr = getattr(ctx, 'tasks', None)
        if mgr is None:
            try:
                from .tasks import TaskManager
                mgr = TaskManager(getattr(ctx, 'config', None))
                ctx.tasks = mgr
            except Exception:
                return None
        return mgr

    def submit_task(self, lane, fn, *args, context=None, on_full=None, **kwargs):
        """提交后台任务到有界队列，显式携带可信上下文。

        队列繁忙/已关闭时返回 rejected 结果，调用方据此记录统计并降级；
        没有任务管理器的极端测试上下文退化为同步执行以保持兼容。
        """
        mgr = self.tasks_manager()
        if mgr is None:
            # 兼容没有任务管理器的模拟上下文：同步执行，保持行为可预期。
            try:
                return _DoneHandle(fn(*args, **kwargs))
            except Exception as error:
                return _DoneHandle(None, error)
        if context is None:
            context = mgr.capture()
        wait = float(self.cfg('tasks.wait_seconds', 0.0) or 0.0)
        return mgr.submit(lane, fn, context=context, args=args, kwargs=kwargs,
                          on_full=on_full, wait=wait, owner=self)

    def schedule_task(self, delay, fn, *args, lane='short', context=None, retry=False,
                      on_reject=None, **kwargs):
        """有界延迟调度（替代每会话 Timer）；返回可 cancel 的句柄或 None。

        on_reject 在到期回调被队列拒绝时以固定 reason 调用，不传给业务回调。
        """
        mgr = self.tasks_manager()
        if mgr is None:
            import threading
            def wrapped(*a, **k):
                try:
                    return fn(*a, **k)
                except Exception:
                    if on_reject is not None:
                        on_reject('error')
            handle = threading.Timer(max(0.0, float(delay)), wrapped, args=args, kwargs=kwargs)
            handle.daemon = True
            handle.start()
            return handle
        if context is None:
            context = mgr.capture()
        return mgr.schedule(delay, fn, args=args, kwargs=kwargs, lane=lane,
                            context=context, owner=self, retry=retry,
                            on_reject=on_reject)

    def run_task(self, lane, fn, *args, gate_timeout=None, **kwargs):
        """在当前线程内按 lane 并发闸门执行并返回结果（保留 ContextVar）。

        用于必须同步返回的模型/外部 I/O 调用；超过并发额度时抛 TaskBusy，由调用方降级。
        *args/**kwargs 原样传给 fn，不会被本方法截留。
        """
        mgr = self.tasks_manager()
        if mgr is None:
            return fn(*args, **kwargs)
        if gate_timeout is None:
            try:
                gate_timeout = self.cfg('tasks.run_gate_timeout', None)
            except Exception:
                gate_timeout = None
        return mgr.run_sync(lane, fn, *args, gate_timeout=gate_timeout, **kwargs)

    def model_request(self, fn, *args, **kwargs):
        """模型请求统一入口：受共享并发额度约束并计入全局计量（V10 F1-03）。

        繁忙/超时/每轮限额时抛 TaskBusy 由调用方降级；kind 用于分类统计，
        retry=True 标记自动重试（计入重试放大率）。
        """
        explicit_kind = kwargs.pop('kind', None)
        retry = kwargs.pop('retry', None)
        meter = getattr(getattr(self, 'ctx', None), 'meter', None)
        default_kind = getattr(fn, 'meter_kind', None)
        kind = explicit_kind or default_kind or 'chat'
        if explicit_kind is not None and _accepts_kind(fn):
            kwargs['kind'] = explicit_kind
        if meter is None:
            return self.run_task('model', fn, *args, **kwargs)
        return meter.model_call(self, fn, args, kwargs, kind=kind, retry=retry)

    def model_slot(self, timeout=None):
        """获取模型并发槽位的上下文管理器；无任务管理器时为无害空上下文。"""
        mgr = self.tasks_manager()
        if mgr is None:
            return _NullContext()
        try:
            from . import taskctx
            bg = bool(taskctx.background.get())
        except Exception:
            bg = False
        return mgr.model_gate and _SlotContext(mgr, timeout, bg)


_CO_VARKEYWORDS = 0x08


def _accepts_kind(fn):
    """模型调用函数是否接受 kind 关键字参数；接受时才转发，兼容无 **kwargs 的假模型。

    不导入 inspect（模型工作线程首次导入会阻塞超过毫秒级，影响摘要回调的实时性），
    只读函数对象属性。
    """
    if getattr(fn, 'accepts_kind', False):
        return True
    code = getattr(fn, '__code__', None)
    if code is None:
        return False
    if code.co_flags & _CO_VARKEYWORDS:
        return True
    positional = code.co_varnames[:code.co_argcount + code.co_kwonlyargcount]
    return 'kind' in positional


class _NullContext:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _SlotContext:
    __slots__ = ('mgr', 'timeout', 'background', 'slot')

    def __init__(self, mgr, timeout, background):
        self.mgr = mgr
        self.timeout = timeout
        self.background = bool(background)
        self.slot = None

    def __enter__(self):
        self.slot = self.mgr.model_slot(self.timeout, background=self.background)
        return self.slot.__enter__()

    def __exit__(self, exc_type, exc, tb):
        return self.slot.__exit__(exc_type, exc, tb)


class _DoneHandle:
    """同步退化句柄：兼容没有任务管理器的极小测试上下文。"""
    accepted = True
    reason = ''
    future = None

    def __init__(self, value=None, error=None):
        self._value = value
        self._error = error
        self._done = True

    def __bool__(self):
        return True

    def result(self, timeout=None):
        if self._error is not None:
            raise self._error
        return self._value

    def done(self):
        return self._done

    def cancel(self):
        return False
