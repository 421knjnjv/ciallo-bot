# -*- coding: utf-8 -*-
"""配置：JSON 存储，点路径读写，缺失时回默认值，保存走原子替换。

加载状态区分：
  ok        正常读取并通过结构校验
  missing   首次无配置文件（允许，但调用方可据此降级）
  corrupt   JSON 解析失败
  permission 无权限读取
  read_error 其他读取错误
  invalid   字段类型/范围不合法
损坏或不合法的配置不会静默合并成“全量默认配置”并被当作健康配置使用。

并发保护（V10 F1-05）：
  · 所有写入在同一把可重入锁内完成；保存时再加跨进程文件锁；
  · 保存前校验候选副本，校验失败不落盘；
  · 记录磁盘内容签名，发现文件被其他进程/外部修改时拒绝覆盖；
  · 维护全局版本与按配置段版本，控制台带上版本号保存可检测冲突。
"""
import copy
import hashlib
import json
import math
import os
import tempfile
import threading

from . import secure
from .redact import AUTH_MODES


class ConfigError(RuntimeError):
    """配置不可用（损坏、无权限、字段不合法或禁止覆盖写回）。"""


class ConfigLoadError(ConfigError):
    def __init__(self, status, path, errors=None):
        self.status = status
        self.path = path
        self.errors = list(errors or [])
        super().__init__('配置加载失败（%s）: %s' % (status, '; '.join(self.errors) or '未知错误'))


class ConfigConflictError(ConfigError):
    """配置在读取之后被其他操作修改，拒绝静默覆盖。"""


class ConfigValidationError(ConfigError):
    """待保存的配置未通过字段校验。"""

    def __init__(self, errors, path=None):
        self.errors = [str(x) for x in (errors or [])]
        self.path = path
        super().__init__('配置校验失败: %s' % ('; '.join(self.errors) or '字段不合法'))


def _deep_merge(base, extra):
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    if _is_int(value):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _is_port(value):
    if _is_int(value):
        return 1 <= value <= 65535
    if isinstance(value, str) and value.isdigit():
        return 1 <= int(value) <= 65535
    return False


def _validate(raw):
    """校验关键字段结构；只返回字段名/类型问题，不携带字段值。"""
    errors = []
    if not isinstance(raw, dict):
        return ['配置根节点必须是 JSON 对象']

    if 'app' in raw:
        app = raw['app']
        if not isinstance(app, dict):
            errors.append('app 必须是 JSON 对象')
        else:
            for key in ('name', 'log_file', 'log_level', 'data_dir'):
                if key in app and not isinstance(app[key], str):
                    errors.append('app.%s 必须是字符串' % key)

    if 'plugins' in raw:
        plugins = raw['plugins']
        if not isinstance(plugins, dict):
            errors.append('plugins 必须是 JSON 对象')
        else:
            for key in ('enabled', 'disabled'):
                if key in plugins:
                    value = plugins[key]
                    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
                        errors.append('plugins.%s 必须是字符串列表' % key)

    if 'onebot' in raw:
        onebot = raw['onebot']
        if not isinstance(onebot, dict):
            errors.append('onebot 必须是 JSON 对象')
        else:
            if 'receive' in onebot and not isinstance(onebot['receive'], bool):
                errors.append('onebot.receive 必须是布尔值')
            if 'listen_host' in onebot and not isinstance(onebot['listen_host'], str):
                errors.append('onebot.listen_host 必须是字符串')
            if 'listen_port' in onebot and not _is_port(onebot['listen_port']):
                errors.append('onebot.listen_port 必须是 1-65535 的端口')
            if 'api' in onebot and not isinstance(onebot['api'], str):
                errors.append('onebot.api 必须是字符串')
            for key in ('dedup_seconds', 'max_body_bytes'):
                if key in onebot:
                    value = onebot[key]
                    if not _is_number(value) or value < 0:
                        errors.append('onebot.%s 必须是非负数字' % key)
            for key in ('token', 'receive_token'):
                if key in onebot and not isinstance(onebot[key], str):
                    errors.append('onebot.%s 必须是字符串' % key)

    if 'console' in raw:
        console = raw['console']
        if not isinstance(console, dict):
            errors.append('console 必须是 JSON 对象')
        else:
            if 'enabled' in console and not isinstance(console['enabled'], bool):
                errors.append('console.enabled 必须是布尔值')
            if 'host' in console and not isinstance(console['host'], str):
                errors.append('console.host 必须是字符串')
            if 'port' in console and not _is_port(console['port']):
                errors.append('console.port 必须是 1-65535 的端口')
            if 'auth' in console:
                if not isinstance(console['auth'], str):
                    errors.append('console.auth 必须是字符串')
                elif console['auth'] not in AUTH_MODES:
                    errors.append('console.auth 必须是 %s 之一' % '/'.join(AUTH_MODES))
            for key in ('password', 'tls_cert', 'tls_key'):
                if key in console and not isinstance(console[key], str):
                    errors.append('console.%s 必须是字符串' % key)
            for key in ('session_days', 'link_ttl', 'max_body_bytes', 'token_ttl'):
                if key in console:
                    value = console[key]
                    if not _is_int(value) or value < 0:
                        errors.append('console.%s 必须是非负整数' % key)
    return errors


validate_config = _validate


def validate_schema(values, schema, prefix=''):
    """按插件声明的 settings_schema 校验值；只返回字段与规则，不携带值。

    schema 形如 {字段: {'type': 'int'|'number'|'bool'|'str'|'list'|'choice'|'port'|'dict',
                         'min': ..., 'max': ..., 'choices': (...), 'item': 'str'|'int'|...,
                         'sensitive': True(仅声明用)}}。
    """
    errors = []
    if not isinstance(schema, dict) or not schema or not isinstance(values, dict):
        return errors
    prefix = (prefix + '.') if prefix else ''

    def child_path(key):
        return '%s%s' % (prefix, key)

    def check_scalar(value, spec, name):
        kind = str(spec.get('type') or 'str').lower()
        label = {
            'bool': '布尔值', 'int': '整数', 'number': '数字', 'float': '数字',
            'str': '字符串', 'string': '字符串', 'text': '字符串',
            'list': '列表', 'choice': '可选项', 'port': '端口', 'dict': '对象',
        }.get(kind, '合法值')
        if kind == 'bool':
            if not isinstance(value, bool):
                errors.append('%s 必须是%s' % (name, label))
                return
        elif kind == 'int':
            if not _is_int(value):
                errors.append('%s 必须是%s' % (name, label))
                return
        elif kind in ('number', 'float'):
            if not _is_number(value):
                errors.append('%s 必须是%s' % (name, label))
                return
        elif kind in ('str', 'string', 'text'):
            if not isinstance(value, str):
                errors.append('%s 必须是%s' % (name, label))
                return
        elif kind == 'port':
            if not _is_port(value):
                errors.append('%s 必须是 1-65535 的%s' % (name, label))
                return
        elif kind == 'choice':
            choices = tuple(spec.get('choices') or ())
            if value not in choices:
                errors.append('%s 必须是允许的%s之一' % (name, label))
                return
        elif kind == 'dict':
            if not isinstance(value, dict):
                errors.append('%s 必须是%s' % (name, label))
                return
        elif kind == 'list':
            if not isinstance(value, list):
                errors.append('%s 必须是%s' % (name, label))
                return
            item_spec = spec.get('item')
            if item_spec:
                item_kind = item_spec if isinstance(item_spec, str) else item_spec.get('type', 'str')
                for index, item in enumerate(value):
                    item_name = '%s[%d]' % (name, index)
                    check_scalar(item, {'type': item_kind,
                                        **(item_spec if isinstance(item_spec, dict) else {})},
                                 item_name)
                if errors:
                    return
        else:
            return
        if kind in ('int', 'number', 'float', 'port') and _is_number(value):
            minimum, maximum = spec.get('min'), spec.get('max')
            if minimum is not None and value < minimum:
                errors.append('%s 不能小于 %s' % (name, minimum))
            if maximum is not None and value > maximum:
                errors.append('%s 不能大于 %s' % (name, maximum))

    for key, spec in schema.items():
        if key not in values:
            continue
        if not isinstance(spec, dict):
            continue
        check_scalar(values[key], spec, child_path(key))
    return errors


def _file_signature(path):
    """返回 (sha256, 是否存在)。不存在返回 (None, False)。"""
    try:
        with open(path, 'rb') as handle:
            payload = handle.read()
    except FileNotFoundError:
        return None, False
    return hashlib.sha256(payload).hexdigest(), True


class Config:
    def __init__(self, path, defaults=None):
        self.path = path
        self.defaults = defaults or {}
        self.data = {}
        self.status = 'unloaded'
        self.errors = []
        self.version = 0
        self._section_versions = {}
        self._saved_data = None
        self._disk_signature = None
        self._file_present = False
        self._loaded = False
        self._lock = threading.RLock()

    @property
    def ok(self):
        return self.status in ('ok', 'missing', 'unloaded') and not self.errors

    @property
    def missing(self):
        return self.status == 'missing'

    def load(self, strict=False):
        with self._lock:
            self.status = 'ok'
            self.errors = []
            raw = {}
            raw_bytes = None
            try:
                with open(self.path, 'rb') as handle:
                    raw_bytes = handle.read()
                raw = json.loads(raw_bytes.decode('utf-8'))
            except FileNotFoundError:
                self.status = 'missing'
                raw = {}
            except PermissionError as error:
                self.status = 'permission'
                self.errors = ['配置文件无权限读取（%s）' % (getattr(error, 'strerror', '') or 'PermissionError')]
            except (ValueError, UnicodeError) as error:
                self.status = 'corrupt'
                line = getattr(error, 'lineno', None)
                col = getattr(error, 'colno', None)
                where = ('第 %s 行第 %s 列' % (line, col)) if line is not None and col is not None else '格式错误'
                self.errors = ['配置文件 JSON 损坏（%s）' % where]
            except OSError as error:
                self.status = 'read_error'
                self.errors = ['配置文件读取失败（%s）' % (getattr(error, 'strerror', '') or type(error).__name__)]
            except Exception as error:
                self.status = 'read_error'
                self.errors = ['配置文件读取失败（%s）' % type(error).__name__]

            if not self.errors:
                problems = _validate(raw)
                if problems:
                    self.status = 'invalid'
                    self.errors = problems
            self._loaded = True
            if self.errors:
                # 不可信配置不合并进运行数据，避免损坏内容改变插件加载模式。
                self.data = copy.deepcopy(self.defaults)
                self._saved_data = None
                self._disk_signature = None
                self._file_present = raw_bytes is not None
                if strict:
                    raise ConfigLoadError(self.status, self.path, self.errors)
                return self
            self.data = _deep_merge(self.defaults, raw)
            self._saved_data = copy.deepcopy(self.data)
            self._section_versions = {}
            self._disk_signature = (hashlib.sha256(raw_bytes).hexdigest()
                                    if raw_bytes is not None else None)
            self._file_present = raw_bytes is not None
            self.version += 1
            return self

    def get(self, dotted, default=None):
        with self._lock:
            node = self.data
            for part in str(dotted).split('.'):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return node

    @staticmethod
    def _set_dotted(root, dotted, value):
        parts = str(dotted).split('.')
        node = root
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = value

    def set(self, dotted, value):
        with self._lock:
            self._set_dotted(self.data, dotted, value)
        return self

    def section_version(self, section):
        with self._lock:
            return int(self._section_versions.get(section, 0) or 0)

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self.data)

    def mutate(self, mutator, expected_version=None, section=None):
        """在锁内基于最新候选副本执行修改、校验并原子保存。

        expected_version：传入时校验当前版本；section 指定时按该配置段版本比较，
        否则按全局版本比较。冲突/校验失败时内存与磁盘均不变，返回 mutator 的结果。
        """
        with self._lock:
            if expected_version is not None:
                actual = self.section_version(section) if section is not None else self.version
                if expected_version != actual:
                    raise ConfigConflictError('配置版本已变化，拒绝静默覆盖')
            old_data = self.data
            candidate = copy.deepcopy(self.data)
            result = mutator(candidate)
            self.data = candidate
            try:
                # 通过实例方法保存，保持既有对 config.save 的测试钩子/拦截有效。
                self.save()
            except Exception:
                self.data = old_data
                raise
            return result

    def update(self, dotted, value, expected_version=None):
        """原子执行 set(dotted, value) 并保存，避免并发读改写丢失。"""
        section = str(dotted).split('.')[0]

        def apply(candidate):
            self._set_dotted(candidate, dotted, copy.deepcopy(value))

        self.mutate(apply, expected_version=expected_version, section=section)
        return self

    def _check_disk_unchanged(self):
        if not self._loaded and self.status == 'unloaded':
            return
        current_sig, exists = _file_signature(self.path)
        if self._file_present:
            if not exists or current_sig != self._disk_signature:
                raise ConfigConflictError('配置文件已被其他操作修改，拒绝覆盖')
        elif exists:
            raise ConfigConflictError('配置文件已被其他操作创建，拒绝覆盖')

    def save(self, expected_version=None):
        with self._lock:
            if expected_version is not None and expected_version != self.version:
                raise ConfigConflictError('配置版本已变化，拒绝静默覆盖')
            if self.status in ('corrupt', 'permission', 'read_error', 'invalid'):
                raise ConfigError('配置加载异常，拒绝覆盖写回（%s）' % self.status)
            problems = _validate(self.data)
            if problems:
                raise ConfigValidationError(problems, self.path)
            folder = os.path.dirname(self.path) or '.'
            os.makedirs(folder, exist_ok=True)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2).encode('utf-8')
            with secure.file_lock(self.path):
                self._check_disk_unchanged()
                fd, tmp = tempfile.mkstemp(dir=folder, prefix='.cfg', suffix='.tmp')
                try:
                    with os.fdopen(fd, 'wb') as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, self.path)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            new_saved = copy.deepcopy(self.data)
            if isinstance(new_saved, dict):
                old_saved = self._saved_data if isinstance(self._saved_data, dict) else {}
                for key in set(old_saved) | set(new_saved):
                    if old_saved.get(key) != new_saved.get(key):
                        self._section_versions[key] = self._section_versions.get(key, 0) + 1
            self._saved_data = new_saved
            self._disk_signature = hashlib.sha256(payload).hexdigest()
            self._file_present = True
            self._loaded = True
            self.version += 1
            if self.status == 'missing':
                self.status = 'ok'
            return self
