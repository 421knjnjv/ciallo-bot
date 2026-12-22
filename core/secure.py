# -*- coding: utf-8 -*-
"""一次性授权与敏感文件的原子操作辅助。

多个进程/线程可能同时消费同一个一次性令牌（控制台签发、/令牌 执行），
这里统一用文件锁 + 原子替换保证「重复提交只生效一次」。
"""
import contextlib
import fcntl
import json
import os
import tempfile


@contextlib.contextmanager
def file_lock(path):
    """对 path.lock 加排他文件锁；锁文件权限 0600。"""
    lock_path = path + '.lock'
    folder = os.path.dirname(lock_path) or '.'
    os.makedirs(folder, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def atomic_write_json(path, data, mode=0o600):
    folder = os.path.dirname(path) or '.'
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.' + os.path.basename(path) + '.',
                               suffix='.tmp')
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def audit_append(path, event, **fields):
    """脱敏审计：只写事件名与白名单字段，不写令牌/命令正文。"""
    import time
    row = {'ts': int(time.time()), 'event': str(event)}
    for key in ('rid', 'kind', 'result', 'reason'):
        if key in fields and fields[key] is not None:
            row[key] = fields[key]
    try:
        folder = os.path.dirname(path) or '.'
        os.makedirs(folder, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + chr(10))
    except OSError:
        pass
