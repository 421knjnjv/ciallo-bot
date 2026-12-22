"""Resolve service credentials without including secret values or paths in errors."""
import os


class CredentialError(ValueError):
    pass


def credential(config, key, *, legacy=True):
    env = config.get(key + '_env')
    path = config.get(key + '_file')
    if env:
        value = os.environ.get(env, '').strip() if isinstance(env, str) else ''
    elif path:
        try:
            with open(path, encoding='utf-8') as handle:
                value = handle.read(16385).strip()
        except (OSError, UnicodeError, TypeError, ValueError):
            raise CredentialError('凭据文件不可读取') from None
    else:
        value = config.get(key) or '' if legacy else ''
    if not isinstance(value, str) or len(value) > 16384 or '\n' in value or '\r' in value:
        raise CredentialError('凭据格式无效')
    if (env or path) and not value:
        raise CredentialError('配置的凭据来源为空')
    return value
