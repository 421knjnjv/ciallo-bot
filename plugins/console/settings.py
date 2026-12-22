# -*- coding: utf-8 -*-
"""控制台配置接口：读取脱敏、版本冲突保护、校验与生效状态（V10 F2-02）。

原逻辑从 plugins/console/__init__.py 拆出，返回结构与生效状态判定保持兼容。
"""
from core.config import (ConfigConflictError, ConfigError, ConfigValidationError,
                         validate_schema)
from core.redact import (ConfigUpdateError, SENSITIVE_MASK, mask_config,
                         merge_masked_config, sensitive_paths)


class ConfigMixin:
    def _config_view(self, key, values):
        masked = mask_config(values, plugin=key)
        if key == 'persona':
            for field in ('card', 'cards_dir', 'file'):
                if field in masked:
                    masked[field] = SENSITIVE_MASK
        sensitive_fields = sorted(k for k, v in values.items()
                                  if mask_config(v, k, plugin=key) == SENSITIVE_MASK)
        return masked, sensitive_fields

    @staticmethod
    def _apply_mode(instance):
        mode = str(getattr(instance, 'settings_apply', '') or '').strip().lower()
        if mode in ('immediate', 'next', 'reload', 'restart'):
            return mode
        hook = getattr(instance, 'on_settings', None)
        return 'immediate' if callable(hook) else 'restart'

    def settings_get(self, key):
        if key not in self.ctx.plugins:
            return {'ok': False, 'error': '插件未加载：%s' % key}
        values = self.ctx.config.get(key) or {}
        if not isinstance(values, dict):
            values = {'value': values}
        # 敏感字段默认隐藏：读取接口只返回掩码（与保存共用同一套字段分类）。
        masked, sensitive_fields = self._config_view(key, values)
        instance = self.ctx.plugins.get(key)
        return {'ok': True, 'values': masked, 'plugin': key,
                'version': self.ctx.config.section_version(key),
                'apply_mode': self._apply_mode(instance),
                'sensitive_fields': sensitive_fields,
                'sensitive_paths': sensitive_paths(values, plugin=key)}

    def settings_save(self, key, values, expected_version=None):
        if key not in self.ctx.plugins:
            return {'ok': False, 'error': '插件未加载：%s' % key}
        if not isinstance(values, dict):
            return {'ok': False, 'error': '配置必须是 JSON 对象'}
        if key == 'persona' and self.ctx.get('persona_card'):
            sources = {'card', 'cards_dir', 'file', 'active'}
            if any(field in values and values[field] not in (SENSITIVE_MASK, self.cfg('persona.' + field))
                   for field in sources):
                return {'ok': False, 'error': '人格卡来源需要离线修改并重启'}
            values = {field: value for field, value in values.items() if field not in sources}
        instance = self.ctx.plugins.get(key)

        class _Rejected(Exception):
            def __init__(self, message, code='invalid'):
                super().__init__(message)
                self.code = code

        def apply(candidate):
            current = candidate.get(key)
            if not isinstance(current, dict):
                current = {}
            try:
                merged = merge_masked_config(current, values, plugin=key)
            except ConfigUpdateError as error:
                raise _Rejected(str(error))
            schema = getattr(instance, 'settings_schema', None) or {}
            problems = validate_schema(merged, schema)
            if problems:
                raise _Rejected('; '.join(problems))
            candidate[key] = merged
            return merged

        with self._elevate_lock:
            old = self.ctx.config.get(key)
            try:
                # 锁内基于最新候选副本合并、校验并原子保存；版本不一致时拒绝覆盖。
                merged = self.ctx.config.mutate(apply, expected_version=expected_version,
                                                section=key)
            except ConfigConflictError:
                self.logger.warning('拒绝配置更新 %s（版本冲突）', key)
                return {'ok': False, 'code': 'conflict', 'http_status': 409,
                        'error': '配置已被其他操作修改，请刷新后重试',
                        'version': self.ctx.config.section_version(key)}
            except _Rejected as error:
                self.logger.warning('拒绝配置更新 %s（%s）', key, error)
                return {'ok': False, 'code': error.code, 'http_status': 400,
                        'error': str(error)}
            except ConfigValidationError as error:
                self.logger.warning('拒绝配置更新 %s（字段校验失败）', key)
                return {'ok': False, 'code': 'invalid', 'http_status': 400,
                        'error': str(error)}
            except ConfigError as error:
                self.logger.warning('拒绝配置更新 %s（%s）', key, type(error).__name__)
                return {'ok': False, 'code': 'save_failed', 'http_status': 500,
                        'error': '保存配置失败'}
            except Exception as error:
                self.logger.warning('保存插件配置失败 %s（%s）', key, type(error).__name__)
                return {'ok': False, 'code': 'save_failed', 'http_status': 500,
                        'error': '保存配置失败'}

        mode = self._apply_mode(instance)
        applied = False
        warning = ''
        apply_status = 'restart_required'
        hook = getattr(instance, 'on_settings', None)
        if mode == 'immediate':
            if callable(hook):
                try:
                    hook(merged)
                    applied = True
                    apply_status = 'applied'
                except Exception as error:
                    apply_status = 'apply_failed'
                    warning = '配置已保存，但插件应用失败'
                    self.logger.warning('插件 %s 应用配置失败（%s）', key, type(error).__name__)
            else:
                apply_status = 'reload_required'
                warning = '配置已保存，需重载插件后生效'
        elif mode == 'next':
            apply_status = 'next'
            warning = '配置已保存，将在下一轮生效'
        elif mode == 'reload':
            apply_status = 'reload_required'
            warning = '配置已保存，需重载插件后生效'
        else:
            apply_status = 'restart_required'
            warning = '配置已保存，需重启服务后生效'
        if key == 'console' and any(
                merged.get(name) != old.get(name) if isinstance(old, dict) else True
                for name in ('password', 'auth', 'tls_cert', 'tls_key')):
            if apply_status != 'apply_failed':
                apply_status = 'restart_required'
            warning = (warning + '；' if warning else '') + '认证配置需重启服务后生效'
        try:
            masked, _fields = self._config_view(key, merged)
            self.ctx.bus.emit('settings.changed', {'plugin': key, 'values': masked,
                                                   'version': self.ctx.config.section_version(key)})
        except Exception:
            self.logger.warning('广播 settings.changed 失败', exc_info=True)
        self.logger.info('控制台修改插件配置：%s（%s）', key, apply_status)
        change = self._diag_note_config(key, apply_status, mode)
        try:
            change['fields'] = sorted(str(name) for name in values.keys())
        except Exception:
            pass
        masked, sensitive_fields = self._config_view(key, merged)
        return {'ok': True, 'values': masked, 'warning': warning,
                'applied': applied, 'apply_status': apply_status, 'apply_mode': mode,
                'version': self.ctx.config.section_version(key),
                'sensitive_fields': sensitive_fields,
                'sensitive_paths': sensitive_paths(merged, plugin=key),
                'restart_required': apply_status == 'restart_required'}
