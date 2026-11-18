import json

import httpx
import pytest

from team_bot.config import Settings
from team_bot.ohmylama import OhMyLama
from team_bot.openrouter import Unavailable, create_router


async def test_lama_account_and_chat(respx_mock):
    account = respx_mock.get('https://ohmylama.ru/v1/account').mock(
        return_value=httpx.Response(200, json={'balance': 12}))
    chat = respx_mock.post('https://ohmylama.ru/v1/chat/completions').mock(
        return_value=httpx.Response(200, json={'choices': [{'message': {'content': 'Привет'}}]}))
    async with httpx.AsyncClient() as client:
        router = OhMyLama(Settings(provider='ohmylama', models=[]), client)
        await router.validate_key('sk-lama-test')
        assert await router.complete('sk-lama-test', [], 'Вопрос') == 'Привет'
    assert account.called
    body = json.loads(chat.calls[0].request.content)
    assert body['model'] == 'glm-5.2'
    assert 'provider' not in body and 'tools' not in body
    assert 'sk-lama-test' not in chat.calls[0].request.content.decode()


async def test_lama_no_retry_or_cross_provider(respx_mock):
    route = respx_mock.post('https://ohmylama.ru/v1/chat/completions').mock(
        return_value=httpx.Response(503))
    async with httpx.AsyncClient() as client:
        router = OhMyLama(Settings(provider='ohmylama', models=[]), client)
        with pytest.raises(Unavailable):
            await router.complete('sk-or-wrong', [], 'test')
        assert not route.called
        with pytest.raises(Unavailable):
            await router.complete('sk-lama-test', [], 'test')
        assert route.call_count == 1


def test_explicit_provider_selection():
    with pytest.raises(ValueError):
        Settings(provider='unknown', models=[])
    assert create_router(Settings(provider='ohmylama', models=[])).name == 'ohmylama'
