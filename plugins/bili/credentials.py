"""仅本地读取受限凭据。对外只暴露固定错误。"""
import contextlib
import contextvars
import json
import logging
import os
import re
import stat
import time
from pathlib import Path

from core import secure

DEFAULT_FILE = 'data/bili-credentials.json'
NAMES = ('SESSDATA', 'bili_jct', 'buvid3', 'buvid4', 'b_lsid')
LIMIT = 16384
_private = contextvars.ContextVar('bili_http', default=False)


def _public_record(record):
    return not _private.get()


@contextlib.contextmanager
def private_http():
    # HTTPX INFO 带完整 URL，httpcore DEBUG 还可能带 Set-Cookie。
    names = ('httpx', 'httpcore', 'httpcore.http11', 'httpcore.http2',
             'httpcore.connection', 'httpcore.proxy', 'httpcore.socks', 'http.cookiejar')
    for name in names:
        logging.getLogger(name).addFilter(_public_record)
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)


def check_folder(folder):
    info = folder.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('凭据目录异常')


def validate(data):
    if not isinstance(data, dict) or not data.get('SESSDATA') or set(data) - set(NAMES) - {'expires'}:
        raise ValueError('凭据格式异常')
    if 'expires' in data and (type(data['expires']) is not int or data['expires'] <= time.time()):
        raise ValueError('凭据失效')
    for key in NAMES:
        if key in data and (not isinstance(data[key], str)
                            or not re.fullmatch(r'[\x21-\x3a\x3c-\x7e]+', data[key])):
            raise ValueError('凭据格式异常')
    if len(json.dumps(data, indent=2)) > LIMIT:
        raise ValueError('凭据过大')
    return data


def load(path=DEFAULT_FILE):
    path = Path(path)
    try:
        check_folder(path.parent)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                    or info.st_size > LIMIT):
                raise ValueError()
            raw = f.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError()
            return validate(json.loads(raw))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise ValueError('凭据不可用') from None


def save(path, data):
    check_folder(Path(path).parent)
    secure.atomic_write_json(str(path), validate(data))


def cookies(data):
    return {k: data[k] for k in NAMES if k in data}
