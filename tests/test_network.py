import pytest

from team_bot.network import create_bot, diagnostic_traceback, provider_client


async def test_force_close_session(monkeypatch, tmp_path):
    (tmp_path / 'bot_token.txt').write_text('123456:ABCDEF')
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path))
    monkeypatch.setenv('TELEGRAM_FORCE_CLOSE', 'true')
    monkeypatch.delenv('TELEGRAM_PROXY_URL', raising=False)
    bot = create_bot()
    session = await bot.session.create_session()
    assert session.connector.force_close
    await bot.session.close()


def test_traceback_redacts_urls_and_secret(monkeypatch, tmp_path):
    (tmp_path / 'bot_token.txt').write_text('123456:ABCDEF')
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path))
    try:
        raise RuntimeError('123456:ABCDEF https://user:password@host/path sk-lama-private')
    except RuntimeError as exc:
        result = diagnostic_traceback(exc)
    assert 'RuntimeError' in result and 'test_traceback' in result
    assert 'ABCDEF' not in result and 'password' not in result and 'sk-lama-private' not in result


async def test_provider_force_close(monkeypatch):
    monkeypatch.setenv('LLM_FORCE_CLOSE', 'true')
    async with provider_client(90) as client:
        assert client.timeout.connect == 20


async def test_proxy_connector_force_close(monkeypatch, tmp_path):
    pytest.importorskip('aiohttp_socks')
    (tmp_path / 'bot_token.txt').write_text('123456:ABCDEF')
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path))
    monkeypatch.setenv('TELEGRAM_PROXY_URL', 'socks5://127.0.0.1:10808')
    monkeypatch.setenv('TELEGRAM_FORCE_CLOSE', 'true')
    bot = create_bot()
    session = await bot.session.create_session()
    assert session.connector.force_close
    await bot.session.close()
