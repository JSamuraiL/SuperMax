"""Explicit, independently configured Telegram and provider transports."""
import os
import re
import traceback

import httpx
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from .config import secret


def create_bot():
    session = AiohttpSession(proxy=os.getenv('TELEGRAM_PROXY_URL') or None,
                             timeout=60, limit=10)
    if os.getenv('TELEGRAM_FORCE_CLOSE', 'false').lower() == 'true':
        # aiogram 3.31 has no public connector kwargs. Apply AFTER proxy setup,
        # which replaces connector settings. Regression-test on version changes.
        session._connector_init['force_close'] = True
    return Bot(secret('bot_token'), session=session)


def provider_client(timeout):
    proxy = os.getenv('LLM_PROXY_URL') or None
    return httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(timeout, connect=20),
                             follow_redirects=False,
                             limits=httpx.Limits(max_connections=10, max_keepalive_connections=0)
                             if os.getenv('LLM_FORCE_CLOSE', 'false').lower() == 'true'
                             else httpx.Limits(max_connections=10, max_keepalive_connections=5))


def diagnostic_traceback(exc):
    # Full stack/cause chain, but never locals, source lines, raw URLs or tokens.
    output, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        output.extend(f'  {frame.filename}:{frame.lineno} in {frame.name}'
                      for frame in traceback.extract_tb(exc.__traceback__))
        message = str(exc)
        for name in ('bot_token', 'master_key', 'db_bot_password', 'db_admin_password'):
            try:
                value = secret(name)
                if value:
                    message = message.replace(value, '[secret]')
            except OSError:
                pass
        message = re.sub(r'(?:https?|socks5h?)://\S+', '[url]', message)
        message = re.sub(r'\b\d{5,}:[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]+', '[token]', message)
        output.append(f'{type(exc).__name__}: {message[:1000]}')
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return '\n'.join(output)
