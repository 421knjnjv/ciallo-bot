# -*- coding: utf-8 -*-
"""工具注册表：模型只能调用这里登记过的东西，每个工具声明危险等级。"""
import logging

from . import turn
from .policy import is_trusted_actor

logger = logging.getLogger('ciallo.tools')
_MISSING = object()
EXTERNAL_TOOLS = frozenset(('web_search', 'read_url', 'search_meme_wiki', 'agent_search'))


class Tool:
    def __init__(self, name, description, parameters, handler, danger='low', scope='all'):
        self.name = name
        self.description = description
        self.parameters = parameters or {'type': 'object', 'properties': {}}
        self.handler = handler
        self.danger = danger          # low / medium / high
        self.scope = scope            # all / private / group

    def spec(self):
        return {'type': 'function', 'function': {
            'name': self.name, 'description': self.description, 'parameters': self.parameters}}


class ToolRegistry:
    def __init__(self, ctx=None):
        self.tools = {}
        self._owners = {}
        self.ctx = ctx

    def register(self, tool, owner=None):
        self.tools[tool.name] = tool
        self._owners[tool.name] = owner
        logger.info('注册工具: %s（%s）', tool.name, tool.danger)
        return tool

    EXTERNAL_TOOLS = EXTERNAL_TOOLS

    def unregister(self, name, owner=_MISSING, tool=_MISSING):
        current = self.tools.get(name)
        if current is None:
            return False
        if tool is not _MISSING and current is not tool:
            return False
        if owner is not _MISSING and self._owners.get(name) is not owner:
            return False
        self.tools.pop(name, None)
        self._owners.pop(name, None)
        return True

    def get(self, name):
        return self.tools.get(name)

    def specs(self, allowed=None, scope='all'):
        out = []
        for name, tool in self.tools.items():
            if allowed is not None and name not in allowed:
                continue
            if tool.scope != 'all' and tool.scope != scope:
                continue
            out.append(tool.spec())
        return out

    def call(self, name, args, allowed=None, scope='all'):
        if allowed is not None and name not in allowed:
            logger.warning('拒绝未授权工具: %s', name)
            return {'ok': False, 'error': '没有这个工具: %s' % name}
        tool = self.tools.get(name)
        if tool is None:
            return {'ok': False, 'error': '没有这个工具: %s' % name}
        if tool.scope != 'all' and tool.scope != scope:
            logger.warning('拒绝越权工具: %s（scope=%s）', name, scope)
            return {'ok': False, 'error': '没有这个工具: %s' % name}
        if tool.danger == 'high':
            # 高权限工具必须由宿主入口显式授予可信主体（主人私聊命令），
            # 群消息、非主人或外部引用资料触发的调用一律拒绝。
            actor = turn.actor.get()
            if turn.external.get():
                logger.warning('外部资料轮次拒绝高权限工具: %s', name)
                return {'ok': False, 'error': '没有权限调用这个工具'}
            if self.ctx is None or not is_trusted_actor(self.ctx, actor):
                logger.warning('拒绝未授权高权限工具: %s', name)
                return {'ok': False, 'error': '没有权限调用这个工具'}
        try:
            result = tool.handler(**(args or {}))
        except TypeError:
            return {'ok': False, 'error': '工具参数不对'}
        except Exception as error:
            logger.warning('工具 %s 执行失败（%s）', name, type(error).__name__)
            return {'ok': False, 'error': '工具执行失败'}
        if name in EXTERNAL_TOOLS:
            # 工具输出来自外部资料：本轮后续动作权限降级。
            turn.external.set(True)
        if isinstance(result, dict):
            return result
        return {'ok': True, 'result': result}
