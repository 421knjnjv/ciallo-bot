# -*- coding: utf-8 -*-
"""大模型服务：插件都通过它要回复，换模型只改配置。"""
import json
import urllib.request

from core.plugin import Plugin
from core.credentials import CredentialError, credential
from core import model_budget, net

# 各类调用的默认单次超时（秒）；显式传入的 timeout 优先，仍受 max_timeout 上限约束。
# chat 不使用本表默认值，始终读取 llm.timeout 配置（保持配置语义）。
TIMEOUT_DEFAULTS = {
    'tools': 120,
    'semantic_route': 5,
    'vision': 20,
    'review': 60,
    'meme-pick': 15,
    'jargon': 30,
    'expressions': 30,
    'grow': 30,
    'summary': 60,
    'digest': 60,
    'diary': 60,
    'proactive': 30,
    'agent': 120,
}


class LLMPlugin(Plugin):
    name = 'llm'
    description = 'DeepSeek / OpenAI 兼容接口'
    version = '0.1'

    def setup(self):
        conf = self.cfg('llm', {}) or {}
        self.api = conf.get('api') or 'https://api.deepseek.com/chat/completions'
        self.model = conf.get('model') or 'deepseek-chat'
        self.temperature = float(conf.get('temperature', 0.9))
        self.max_tokens = int(conf.get('max_tokens', 600))
        # V10 F1-02：宽松的最终请求预算，默认 64k 估算 token，正常聊天不受影响。
        try:
            self.max_context_tokens = max(64, int(conf.get('max_context_tokens', model_budget.DEFAULT_CONTEXT_TOKENS)))
        except (TypeError, ValueError):
            self.max_context_tokens = model_budget.DEFAULT_CONTEXT_TOKENS
        try:
            self.generation_reserve = max(0, int(conf.get('generation_reserve_tokens', 0) or 0))
        except (TypeError, ValueError):
            self.generation_reserve = 0
        self.timeout = int(conf.get('timeout', 90))
        # 上限不低于配置的默认超时，避免显式 timeout 被意外压低；配置值本身生效。
        self.max_timeout = max(self.timeout, int(conf.get('max_timeout', 180) or 180))
        self.key = credential(conf, 'key')
        self.provide('llm', self.chat)
        self.provide('llm:raw', self.call)
        self.provide('llm:vision', self.vision_call)
        self.semantic_model = conf.get('semantic_model') or self.model
        self.provide('llm:semantic', self.classify_thread)
        self.provide('llm:tools', self.chat_with_tools)
        # 截断续写用：返回完整 message（含 finish_reason），不改现有 chat 返回契约。
        self.provide('llm:complete', self.chat_complete)

    def resolve_timeout(self, kind, timeout=None):
        """统一单次超时：未指定时按类别取默认值，并受 max_timeout 上限约束。

        kind 为 chat/None 时沿用 llm.timeout 配置（保持旧配置语义）；
        其他类别取 TIMEOUT_DEFAULTS 中的默认值；显式 timeout 优先。
        """
        kind = str(kind or 'chat')
        if timeout is None:
            timeout = self.timeout if kind == 'chat' else TIMEOUT_DEFAULTS.get(kind, self.timeout)
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            value = float(self.timeout)
        return max(1.0, min(float(self.max_timeout), value))

    def call(self, payload, timeout=None, kind='chat', api=None, key=None):
        """模型调用统一经过并发闸门与全局计量；繁忙时抛 TaskBusy 由上层降级。"""
        meter = getattr(getattr(self, 'ctx', None), 'meter', None)
        if meter is not None and not meter.in_call():
            return meter.model_call(
                self, self._call, (payload,),
                {'timeout': timeout, 'kind': kind, 'api': api, 'key': key},
                kind=kind)
        return self.run_task('model', self._call, payload, timeout=timeout,
                             kind=kind, api=api, key=key)

    def _call(self, payload, timeout=None, kind='chat', api=None, key=None):
        timeout = self.resolve_timeout(kind, timeout)
        # 最终请求统一过预算：正常情况下原样发送，极端超限时按优先级裁剪；
        # 必要内容仍无法容纳时抛 BudgetExceeded，不进入 HTTP 请求。
        if isinstance(payload, dict):
            payload = dict(payload)
            payload = model_budget.fit_payload(
                payload, getattr(self, 'max_context_tokens', model_budget.DEFAULT_CONTEXT_TOKENS),
                getattr(self, 'generation_reserve', 0), kind=kind)
            if isinstance(payload.get('messages'), list):
                payload['messages'] = model_budget.clean_messages(payload['messages'])
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        key = self.key if key is None else key
        if not key and self.ctx.get('persona_card') and not self.cfg('llm.allow_unauthenticated', False):
            raise CredentialError('模型服务缺少凭据')
        if key:
            headers['Authorization'] = 'Bearer ' + key
        request = urllib.request.Request(api or self.api, data=body, headers=headers)
        try:
            if kind == 'vision' and net.media_timeout() is not None:
                data = json.loads(net.media_post(request, timeout).decode('utf-8', 'replace'))
            else:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    data = json.loads(response.read().decode('utf-8', 'replace'))
        except model_budget.BudgetExceeded:
            raise
        except Exception as error:
            # 失败/超时也进入统一用量统计；只写固定枚举，不写异常正文/URL/key。
            error_kind = 'timeout' if _is_timeout_error(error) else 'error'
            self._emit_usage(kind, payload, None, error=error_kind)
            raise
        # 计量：回填原始 usage 给全局计量器（未知用量单独统计）
        try:
            meter = getattr(self.ctx, 'meter', None)
            if meter is not None:
                meter.note_usage(data.get('usage'))
        except Exception:
            pass
        # 记账交给 usage 插件；没有这个插件也不影响调用
        self._emit_usage(kind, payload, data.get('usage'))
        return data

    def _emit_usage(self, kind, payload, usage, error=None):
        try:
            event = {'kind': kind, 'model': payload.get('model'), 'usage': usage}
            if error:
                event['error'] = error
            self.ctx.bus.emit('llm/usage', event)
        except Exception:
            pass

    def vision_call(self, payload, timeout=20):
        conf = self.cfg('vision', {}) or {}
        api = conf.get('api') or self.api
        key = credential(conf, 'key')
        # 只有同一端点可复用聊天凭据。
        if api == self.api and not key:
            key = self.key
        if not key and self.ctx.get('persona_card') and not self.cfg('vision.allow_unauthenticated', False):
            raise CredentialError('视觉服务缺少凭据')
        return self.call(payload, timeout=timeout, kind='vision', api=api, key=key)

    def classify_thread(self, messages, timeout=5):
        payload = {'model': self.semantic_model, 'messages': messages,
                   'temperature': 0, 'max_tokens': 40}
        data = self.call(payload, timeout=timeout, kind='semantic_route')
        return (data.get('choices') or [{}])[0].get('message', {}).get('content', '')

    @staticmethod
    def _choice(data):
        choices = data.get('choices') if isinstance(data, dict) else None
        return choices[0] if choices and isinstance(choices[0], dict) else {}

    def chat_with_tools(self, messages, tools, temperature=None, max_tokens=None,
                        tool_choice=None, kind='chat'):
        """带工具的一轮：返回 message dict（可能含 tool_calls）。

        tool_choice 传 {'type': 'function', 'function': {'name': ...}} 时强制调那个工具，
        用来兜底模型「该搜没搜」的情况。
        返回的 message 额外附带 finish_reason（截断时为 'length'）：兼容旧调用方
        （仍只读 content/tool_calls）；finish_reason=length 时 tool_calls 可能不完整，
        Agent 不得当完整工具调用执行。
        """
        payload = {'model': self.model, 'messages': messages,
                   'temperature': self.temperature if temperature is None else temperature,
                   'max_tokens': self.max_tokens if max_tokens is None else max_tokens}
        if tools:
            payload['tools'] = tools
            payload['tool_choice'] = tool_choice or 'auto'
        # 聊天/工具默认仍保持至少 120 秒；其他类别（如 agent）按类别默认超时解析。
        timeout = max(self.timeout, TIMEOUT_DEFAULTS['tools']) if kind == 'chat' else None
        data = self.call(payload, timeout=timeout, kind=kind)
        choice = self._choice(data)
        message = dict(choice.get('message') or {})
        finish_reason = choice.get('finish_reason')
        if finish_reason is not None:
            message['finish_reason'] = str(finish_reason)
        return message

    def chat(self, messages, temperature=None, max_tokens=None, kind='chat'):
        payload = {'model': self.model, 'messages': messages,
                   'temperature': self.temperature if temperature is None else temperature,
                   'max_tokens': self.max_tokens if max_tokens is None else max_tokens}
        data = self.call(payload, kind=kind)
        content = (self._choice(data).get('message') or {}).get('content')
        return (content or '').strip()

    def chat_complete(self, messages, temperature=None, max_tokens=None, kind='chat'):
        """单轮对话但保留 finish_reason：返回 {'content', 'finish_reason', 'message'}。

        供 persona 判断是否被 max_tokens 截断（finish_reason == 'length'）；
        chat() 的返回类型保持不变。
        """
        payload = {'model': self.model, 'messages': messages,
                   'temperature': self.temperature if temperature is None else temperature,
                   'max_tokens': self.max_tokens if max_tokens is None else max_tokens}
        data = self.call(payload, kind=kind)
        choice = self._choice(data)
        message = choice.get('message') or {}
        finish_reason = choice.get('finish_reason')
        return {
            'content': (message.get('content') or '').strip(),
            'finish_reason': str(finish_reason) if finish_reason is not None else '',
            'message': message,
        }


def _is_timeout_error(error):
    return (isinstance(error, TimeoutError)
            or 'timeout' in type(error).__name__.lower()
            or 'timed out' in str(error).lower())


# 计量元数据：Plugin.model_request 据此识别类别与参数转发方式。
LLMPlugin.call.accepts_kind = True
LLMPlugin.call.meter_kind = 'chat'
LLMPlugin.chat.accepts_kind = True
LLMPlugin.chat.meter_kind = 'chat'
LLMPlugin.chat_with_tools.accepts_kind = True
LLMPlugin.chat_with_tools.meter_kind = 'chat'
LLMPlugin.chat_complete.accepts_kind = True
LLMPlugin.chat_complete.meter_kind = 'chat'
LLMPlugin.classify_thread.meter_kind = 'semantic_route'
LLMPlugin.vision_call.meter_kind = 'vision'

PLUGIN = LLMPlugin
