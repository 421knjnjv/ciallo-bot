# -*- coding: utf-8 -*-
"""Agent 循环：模型决定调哪个工具，执行完把结果喂回去，直到它给出最终回复。"""
import json
import logging

from . import turn
from . import model_budget

logger = logging.getLogger('ciallo.agent')


class Agent:
    def __init__(self, chat_with_tools, tools, max_steps=4,
                 max_context_tokens=None, reserve_tokens=None):
        self.chat_with_tools = chat_with_tools
        self.tools = tools
        self.max_steps = max_steps
        # V10 F1-02：工具历史追加后仍按宽松预算发送；None 用默认 64k 估算。
        self.max_context_tokens = max_context_tokens
        self.reserve_tokens = reserve_tokens

    @staticmethod
    def _tool_content(result):
        body = json.dumps(result, ensure_ascii=False, default=str)
        if len(body) <= 4000:
            return body
        # Never feed the model syntactically broken JSON after truncation.
        preview = body[:3500]
        while len(json.dumps({'truncated': True, 'preview': preview}, ensure_ascii=False)) > 4000:
            preview = preview[:len(preview)//2]
        return json.dumps({'truncated': True, 'preview': preview}, ensure_ascii=False)

    def run(self, messages, allowed=None, scope='all', temperature=None, max_tokens=None,
            force_tool=None, meta=None):
        """返回 (回复文本, 执行轨迹)。轨迹里记录每次工具调用，便于审计和调参。

        force_tool：第一步强制调指定工具，用来兜底「该搜没搜」。
        只锁第一步，拿到结果后放开全部工具，模型想继续查还能继续。
        meta：可选 dict，写入最后一轮的 finish_reason 与 truncated_tools
        （finish_reason=length 且带 tool_calls 时工具调用可能不完整，不得执行）。
        """
        all_specs = self.tools.specs(allowed=allowed, scope=scope)
        excluded = set()
        specs = all_specs
        force = None
        if force_tool:
            forced = [s for s in all_specs
                      if (s.get('function') or {}).get('name') == force_tool]
            if forced:
                specs = forced
                force = {'type': 'function', 'function': {'name': force_tool}}
        trace = []
        history = list(messages)
        context_tokens = self.max_context_tokens
        if context_tokens is None:
            context_tokens = model_budget.DEFAULT_CONTEXT_TOKENS
        reserve = self.reserve_tokens
        if reserve is None:
            reserve = max_tokens if max_tokens else 1024
        finish_reason = None
        for step in range(self.max_steps):
            try:
                fitted = model_budget.fit_payload(
                    {'messages': history, 'tools': specs,
                     'max_tokens': max_tokens or 0, 'tool_choice': force},
                    context_tokens, reserve, kind='tools')
                message = self.chat_with_tools(
                    model_budget.clean_messages(fitted['messages']),
                    fitted.get('tools', specs),
                    temperature=temperature,
                    max_tokens=max_tokens, tool_choice=force)
            except model_budget.BudgetExceeded as error:
                logger.warning('模型请求超出上下文预算，已受控降级（%s）', error.reason)
                return '', trace
            except Exception as error:
                logger.warning('模型调用失败（%s）', type(error).__name__)
                return '', trace
            if message is None:
                return '', trace
            finish = str(message.get('finish_reason') or '') or None
            finish_reason = finish
            calls = message.get('tool_calls') or []
            if finish == 'length' and calls:
                # 输出被 max_tokens 截断时 tool_calls 可能不完整：不得当完整工具调用执行。
                if isinstance(meta, dict):
                    meta['finish_reason'] = finish
                    meta['truncated_tools'] = True
                logger.warning('模型输出被截断且工具调用不完整，未执行工具（%d 个）', len(calls))
                return (message.get('content') or '').strip(), trace
            if not calls:
                content = message.get('content') or ''
                if isinstance(meta, dict):
                    meta['finish_reason'] = finish
                    if finish == 'length':
                        # 继续使用最终真正送给模型的历史，包含已执行工具的结果。
                        # 仅作为本轮内存状态，不修改调用者消息、不重放工具。
                        meta['continuation_history'] = model_budget.clean_messages(fitted['messages'])
                        return content, trace
                return content.strip(), trace
            # 强制只作用在第一步；后面放开，避免每一步都被按着搜
            specs = all_specs
            force = None
            history.append({'role': 'assistant', 'content': message.get('content') or '',
                            'tool_calls': calls})
            for call in calls:
                fn = (call.get('function') or {})
                name = fn.get('name') or ''
                raw_args = fn.get('arguments') or '{}'
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except (ValueError, TypeError):
                    args = None
                if not isinstance(args, dict):
                    result = {'ok': False, 'error': '工具参数必须是 JSON 对象'}
                else:
                    token = turn.model_tools.set(True)
                    try:
                        result = self.tools.call(name, args, allowed=allowed, scope=scope)
                    finally:
                        turn.model_tools.reset(token)
                if name in getattr(self.tools, 'EXTERNAL_TOOLS', ('web_search', 'read_url', 'search_meme_wiki', 'agent_search')):
                    excluded.add(name)
                trace.append({'tool': name, 'args': args, 'result': result})
                ok = bool(result.get('ok')) if isinstance(result, dict) else True
                meter = getattr(getattr(self.tools, 'ctx', None), 'meter', None)
                if meter is not None:
                    try:
                        meter.record_tool_call(ok)
                    except Exception:
                        pass
                logger.info('工具调用 %s ok=%s chars=%d', name, ok, len(str(result)))
                history.append({'role': 'tool', 'tool_call_id': call.get('id') or name,
                                'content': self._tool_content(result)})
            # 外部资料进入后，下一次模型请求不再展示高权限工具说明。
            if turn.external.get():
                getter = getattr(self.tools, 'get', None)
                def _danger(spec):
                    fname = (spec.get('function') or {}).get('name') or ''
                    tool = getter(fname) if callable(getter) else None
                    return str(getattr(tool, 'danger', 'low'))
                all_specs = [s for s in all_specs if _danger(s) != 'high']
                specs = all_specs
        logger.info('达到最大步数 %d，返回空', self.max_steps)
        if isinstance(meta, dict):
            meta['finish_reason'] = finish_reason
        return '', trace
