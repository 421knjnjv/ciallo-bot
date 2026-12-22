# -*- coding: utf-8 -*-
"""敏感信息脱敏：日志、聊天归档、异常回复与控制台配置响应的统一出口。

原则：
  · 只按模式/字段名识别，不依赖外部配置，不读取生产密钥；
  · 脱敏是幂等的，重复调用不会继续破坏文本；
  · 敏感字段名按精确名/后缀匹配，避免 max_tokens/token_ttl/token_file 误伤；
  · 配置读取与保存共用同一套字段分类和路径规则。
"""
import copy
import logging
import re

SENSITIVE_MASK = '********'
AUTH_MODES = ('password', 'key', 'totp', 'password+totp')

_PATTERNS = [
    (re.compile(r'sk-[A-Za-z0-9_-]{6,}'), 'sk-***'),
    (re.compile(r'(?i)((?:proxy-)?authorization["\']?\s*[:=：]\s*["\']?)([^\r\n,;"]+)'),
     r'\1***'),
    (re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}'), r'\1***'),
    (re.compile(r'(/令牌\s+)\S+'), r'\1***'),
    (re.compile(
        r'(?i)((?:token|nonce|api[_-]?key|apikey|password|passwd|secret|'
        r'口令|密码|密钥)["\']?\s*(?:[:=：]|是|为)\s*["\']?)([^\s,，;；"\'}{]{3,})'),
     r'\1***'),
    # P1-04：疑似个人敏感信息（手机号、身份证号、银行卡号、邮箱）统一脱敏。
    (re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)'), '***'),
    (re.compile(r'(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])'), '***'),
    (re.compile(r'(?<!\d)\d{16,19}(?!\d)'), '***'),
    (re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'), '***@***'),
]

# 明确不是凭据的参数名：只按精确名放行，不做“带 file/ttl 就安全”的泛化。
NON_SENSITIVE_KEYS = frozenset((
    'max_tokens', 'min_tokens', 'max_input_tokens', 'max_output_tokens',
    'token_ttl', 'token_file', 'token_limit', 'token_budget', 'tokens',
))
_CREDENTIAL_NAMES = frozenset((
    'password', 'passwd', 'secret', 'nonce', 'authorization',
    'proxy_authorization', 'credential', 'credentials', 'token',
    'api_key', 'apikey', 'key',
))
_CREDENTIAL_SUFFIXES = (
    '_token', '_secret', '_password', '_passwd', '_key', '_nonce',
    '_credential', '_credentials',
)


class ConfigUpdateError(ValueError):
    """配置更新无法安全合并（结构冲突或掩码无法可靠对应）。"""


def normalize_key(key):
    return re.sub(r'[\s-]+', '_', str(key or '').strip().lower())


def _is_console_auth(plugin, path, key):
    return normalize_key(key) == 'auth' and plugin == 'console' and tuple(path) == ()


def is_sensitive_key(key, *, plugin=None, path=()):
    name = normalize_key(key)
    if not name:
        return False
    if name in NON_SENSITIVE_KEYS:
        return False
    if name == 'auth':
        # 仅顶层 console.auth 是认证模式；其他位置/插件的 auth 保守掩码。
        return not _is_console_auth(plugin, path, key)
    if name in _CREDENTIAL_NAMES:
        return True
    if any(name.endswith(suffix) for suffix in _CREDENTIAL_SUFFIXES):
        return True
    return False


def is_sensitive_value(value, key, *, plugin=None, path=()):
    if is_sensitive_key(key, plugin=plugin, path=path):
        return True
    if _is_console_auth(plugin, path, key):
        return value not in AUTH_MODES
    return False


def redact(text):
    """把文本里的密钥/口令/一次性令牌等替换成掩码。"""
    body = str(text or '')
    for pattern, repl in _PATTERNS:
        body = pattern.sub(repl, body)
    return body


def has_sensitive(text):
    """文本是否含疑似敏感信息（凭据或个人敏感信息）。"""
    body = str(text or '')
    return bool(body) and redact(body) != body


def redact_obj(value, key=None, *, plugin=None, path=()):
    """递归脱敏：敏感字段整值隐藏，字符串按模式脱敏，其余原样返回。"""
    if key is not None and is_sensitive_value(value, key, plugin=plugin, path=path):
        return SENSITIVE_MASK
    child_path = tuple(path) + (key,) if key is not None else tuple(path)
    if isinstance(value, dict):
        return {k: redact_obj(v, k, plugin=plugin, path=child_path)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v, None, plugin=plugin, path=child_path) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value


def mask_config(value, key=None, *, plugin=None, path=()):
    """控制台配置读取/响应专用：敏感字段返回固定掩码，不暴露是否为空。"""
    if key is not None:
        if is_sensitive_value(value, key, plugin=plugin, path=path):
            return SENSITIVE_MASK
        if _is_console_auth(plugin, path, key):
            return value if value in AUTH_MODES else SENSITIVE_MASK
    child_path = tuple(path) + (key,) if key is not None else tuple(path)
    if isinstance(value, dict):
        return {k: mask_config(v, k, plugin=plugin, path=child_path)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_config(v, None, plugin=plugin, path=child_path) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value


def sensitive_paths(value, *, plugin=None, path=()):
    """列出配置中敏感字段的路径（含嵌套与列表元素），用于控制台提示。"""
    out = []

    def walk(node, plugin_name, ancestors):
        if isinstance(node, dict):
            for k, v in node.items():
                if is_sensitive_value(v, k, plugin=plugin_name, path=ancestors):
                    out.append('.'.join(str(x) for x in tuple(ancestors) + (k,)))
                else:
                    walk(v, plugin_name, tuple(ancestors) + (k,))
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, plugin_name, tuple(ancestors) + ('[]',))

    walk(value, plugin, tuple(path))
    seen = []
    for item in out:
        if item not in seen:
            seen.append(item)
    return seen


def _is_placeholder(value):
    if value is None:
        return True
    if isinstance(value, str):
        body = value.strip()
        return body == '' or set(body) <= {'*'} or body == SENSITIVE_MASK
    return False


def _has_sensitive_fields(value, plugin, path):
    if isinstance(value, dict):
        for k, v in value.items():
            if is_sensitive_key(k, plugin=plugin, path=path):
                return True
            if _has_sensitive_fields(v, plugin, tuple(path) + (k,)):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_sensitive_fields(item, plugin, path) for item in value)
    return False


def _has_placeholder(value, plugin, path):
    if isinstance(value, dict):
        for k, v in value.items():
            if is_sensitive_key(k, plugin=plugin, path=path) and _is_placeholder(v):
                return True
            if _has_placeholder(v, plugin, tuple(path) + (k,)):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_placeholder(item, plugin, path) for item in value)
    return False


def _merge_list(old, new, plugin, path):
    if not _has_placeholder(new, plugin, path):
        return copy.deepcopy(new)
    if len(old) != len(new):
        raise ConfigUpdateError('列表含受保护字段且长度变化，无法可靠对应')
    if all(isinstance(item, dict) for item in old) and all(isinstance(item, dict) for item in new):
        id_key = None
        for candidate in ('id', 'name', 'key', 'uid', 'gid', 'slug'):
            if all(candidate in item for item in old) and all(candidate in item for item in new):
                old_ids = [str(item.get(candidate)) for item in old]
                new_ids = [str(item.get(candidate)) for item in new]
                if len(set(old_ids)) == len(old_ids) and len(set(new_ids)) == len(new_ids):
                    if set(old_ids) != set(new_ids):
                        raise ConfigUpdateError('列表元素标识变化，无法可靠对应')
                    id_key = candidate
                    break
        if id_key is not None:
            by_id = {str(item.get(id_key)): item for item in old}
            return [_merge_dict(by_id[str(item.get(id_key))], item, plugin, path)
                    for item in new]
        for old_item, new_item in zip(old, new):
            if set(old_item.keys()) != set(new_item.keys()):
                raise ConfigUpdateError('列表结构变化，无法可靠对应')
            for k in old_item:
                if is_sensitive_key(k, plugin=plugin, path=path):
                    continue
                if old_item[k] != new_item[k]:
                    raise ConfigUpdateError('列表重排或变更，无法可靠对应')
        return [_merge_dict(old_item, new_item, plugin, path)
                for old_item, new_item in zip(old, new)]
    raise ConfigUpdateError('列表含受保护字段且无法可靠对应')


def _merge_dict(old, new, plugin, path):
    out = copy.deepcopy(old)
    for key, value in new.items():
        if key not in out:
            if _is_console_auth(plugin, path, key):
                if value not in AUTH_MODES:
                    raise ConfigUpdateError('认证模式不合法')
                out[key] = value
            elif is_sensitive_key(key, plugin=plugin, path=path):
                if not _is_placeholder(value):
                    out[key] = copy.deepcopy(value)
            elif isinstance(value, dict):
                out[key] = _merge_dict({}, value, plugin, tuple(path) + (key,))
            elif isinstance(value, list):
                if _has_placeholder(value, plugin, tuple(path) + (key,)):
                    raise ConfigUpdateError('列表结构无法对应')
                out[key] = copy.deepcopy(value)
            else:
                out[key] = copy.deepcopy(value)
        else:
            out[key] = _merge_value(out[key], value, key, plugin, path)
    return out


def _merge_value(old, new, key, plugin, path):
    child_path = tuple(path) + (key,)
    if _is_console_auth(plugin, path, key):
        if new not in AUTH_MODES:
            raise ConfigUpdateError('认证模式不合法')
        return new
    if is_sensitive_key(key, plugin=plugin, path=path):
        if _is_placeholder(new):
            return copy.deepcopy(old)
        return copy.deepcopy(new)
    if isinstance(old, dict):
        if isinstance(new, dict):
            return _merge_dict(old, new, plugin, child_path)
        if _has_sensitive_fields(old, plugin, child_path):
            raise ConfigUpdateError('不能覆盖包含受保护字段的对象')
        return copy.deepcopy(new)
    if isinstance(old, list):
        if isinstance(new, list):
            return _merge_list(old, new, plugin, child_path)
        if _has_sensitive_fields(old, plugin, child_path):
            raise ConfigUpdateError('不能覆盖包含受保护字段的列表')
        return copy.deepcopy(new)
    if isinstance(new, dict):
        if _has_placeholder(new, plugin, child_path):
            raise ConfigUpdateError('无法与现有标量合并受保护配置')
        return _merge_dict({}, new, plugin, child_path)
    if isinstance(new, list):
        if _has_placeholder(new, plugin, child_path):
            raise ConfigUpdateError('无法与现有标量合并受保护配置')
        return copy.deepcopy(new)
    if isinstance(old, str) and isinstance(new, str) and new != old and new == redact(old):
        return old
    return copy.deepcopy(new)


def merge_masked_config(current, incoming, *, plugin, path=()):
    """按字段分类递归合并配置，返回新对象，不修改 current。

    敏感字段提交掩码/空值/全星号时保留原值，提交有效新值才明确替换；
    无法可靠对应的受保护列表变更抛出 ConfigUpdateError。
    """
    if not isinstance(incoming, dict):
        raise ConfigUpdateError('配置必须是 JSON 对象')
    if current is None:
        current = {}
    if not isinstance(current, dict):
        if _has_placeholder(incoming, plugin, path):
            raise ConfigUpdateError('配置结构不匹配')
        current = {}
    return _merge_dict(current, incoming, plugin, tuple(path))


class _RedactedRecord(logging.LogRecord):
    def getMessage(self):
        return redact(super().getMessage())


_INSTALLED = {'done': False}


def install_log_redaction():
    """全局日志脱敏：所有 logging 记录在格式化前统一替换敏感值（幂等）。"""
    if _INSTALLED['done']:
        return
    _INSTALLED['done'] = True
    previous = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            record.__class__ = _RedactedRecord
        except Exception:
            pass
        return record

    logging.setLogRecordFactory(factory)
    original_format = logging.Formatter.formatException

    def format_exception(self, ei):
        return redact(original_format(self, ei))

    try:
        logging.Formatter.formatException = format_exception
    except Exception:
        pass
