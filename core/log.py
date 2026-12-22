# -*- coding: utf-8 -*-
"""统一日志：控制台 + 文件，带轮转。"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from .redact import redact

_READY = {'done': False}


class RedactFilter(logging.Filter):
    """统一日志脱敏：凭据/令牌/异常正文在写出前替换为掩码。"""

    def filter(self, record):
        try:
            message = record.getMessage()
            cleaned = redact(message)
            if cleaned != message:
                record.msg = cleaned
                record.args = ()
            if record.exc_info and not record.exc_text:
                record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
        except Exception:
            pass
        return True


def setup(logfile=None, level=logging.INFO, name='ciallo'):
    logger = logging.getLogger(name)
    if _READY['done']:
        return logger
    logger.setLevel(level)
    fmt = logging.Formatter('%(asctime)s %(levelname)-5s %(name)s: %(message)s', '%Y-%m-%d %H:%M:%S')

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.addFilter(RedactFilter())
    logger.addHandler(console)

    if logfile:
        try:
            os.makedirs(os.path.dirname(logfile) or '.', exist_ok=True)
            handler = RotatingFileHandler(logfile, maxBytes=8 * 1024 * 1024, backupCount=3, encoding='utf-8')
            handler.setFormatter(fmt)
            handler.addFilter(RedactFilter())
            logger.addHandler(handler)
        except Exception as error:
            logger.warning('日志文件不可用: %s', error)

    _READY['done'] = True
    return logger


def get(name='ciallo'):
    return logging.getLogger(name)
