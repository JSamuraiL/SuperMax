"""Operational events only. Never serialize updates, exception bodies or locals."""
import logging
import os
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path


log = logging.getLogger('supermax')


def configure():
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    log.setLevel(logging.INFO)
    path = os.getenv('BOT_LOG_FILE')
    if path:
        try:
            handler = RotatingFileHandler(path, maxBytes=1_048_576, backupCount=3, encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
            log.addHandler(handler)
        except OSError:
            log.warning('log_file_unavailable fallback=stderr')


def failure(event, exc, **fields):
    frames = traceback.extract_tb(exc.__traceback__)
    stack = '>'.join(f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in frames[-8:])
    cause = exc.__cause__ or exc.__context__
    log.error('%s %s type=%s cause=%s stack=%s', event,
              ' '.join(f'{k}={v}' for k, v in fields.items()), type(exc).__name__,
              type(cause).__name__ if cause else '-', stack or '-')
