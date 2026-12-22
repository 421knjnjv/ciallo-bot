"""Resolve service credentials without including secret values or paths in errors."""
import os
import stat


class CredentialError(ValueError):
    pass


def credential(config, key, *, legacy=True):
    env = config.get(key + '_env')
    path = config.get(key + '_file')
    if env:
        value = os.environ.get(env, '').strip() if isinstance(env, str) else ''
    elif path:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise CredentialError('凭据文件必须是普通文件')
                raw = handle.read(65540)
            if len(raw) == 65540:
                raise CredentialError('凭据格式无效')
            text = raw.decode('utf-8')
            if len(text) > 16386:
                raise CredentialError('凭据格式无效')
            value = text.strip()
        except CredentialError:
            raise
        except (OSError, UnicodeError, TypeError, ValueError):
            raise CredentialError('凭据文件不可读取') from None
    else:
        value = (config.get(key) or '') if legacy else ''
    if not isinstance(value, str) or len(value) > 16384 or any(char in value for char in '\n\r\0'):
        raise CredentialError('凭据格式无效')
    if (env or path) and not value:
        raise CredentialError('配置的凭据来源为空')
    return value
