import base64
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from team_bot.config import Settings
from team_bot.formatting import chunks, plain
from team_bot.openrouter import free_model, OpenRouter, Unavailable
from team_bot.schedules import localize, next_run, parse_schedule
from team_bot.security import Vault, author, redact


def test_vault_tenant_binding():
    vault = Vault(base64.urlsafe_b64encode(b'x' * 32).decode())
    value = vault.encrypt(11, 'canary-secret')
    assert b'canary-secret' not in value
    assert vault.decrypt(11, value) == 'canary-secret'
    with pytest.raises(Exception):
        vault.decrypt(12, value)


def test_formatting_safe_and_bounded():
    original = '<script>& " 😁\n' * 1000
    parts = chunks(original)
    assert ''.join(plain(p) for p in parts) == original
    assert all('<script>' not in p for p in parts)
    assert all(len(plain(p).encode('utf-16-le')) // 2 <= 4096 for p in parts)
    code = chunks('```python\nprint("<x>")\n```\n')
    assert code[0].startswith('<pre>') and code[0].endswith('</pre>')


def test_redaction():
    key = 'sk-or-v1-' + 'a' * 64
    assert key not in redact(key)


def test_sender_chat_not_fake_user():
    msg = SimpleNamespace(sender_chat=SimpleNamespace(id=-10, title='Team', username=None),
                          chat=SimpleNamespace(id=-10), from_user=SimpleNamespace(id=123))
    result = author(msg)
    assert result['user_id'] is None
    assert result['author_kind'] == 'anonymous_admin'


def test_free_all_price_components():
    model = {'id': 'a:free', 'pricing': {'prompt': '0', 'completion': '0'}}
    assert free_model(model)
    assert not free_model({**model, 'id': 'a'})
    assert not free_model({**model, 'pricing': {**model['pricing'], 'image': '0.001'}})
    assert not free_model({**model, 'pricing': {}})


def test_relative_and_monthly():
    now = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
    spec, body, at = parse_schedule('через 40 минут | отчёт', 'Europe/Moscow', now)
    assert at.minute == 40 and body == 'отчёт'
    spec, _, at = parse_schedule('ежемесячно 31 09:00 | отчёт', 'UTC', now)
    assert at.month == 12 and at.day == 31


def test_dst_gap_and_fold():
    with pytest.raises(ValueError):
        localize(datetime(2026, 3, 29, 2, 30), 'Europe/Berlin')
    at = localize(datetime(2026, 3, 29, 2, 30), 'Europe/Berlin', recurring=True)
    assert at.hour == 1 and at.minute == 0  # 03:00 CEST
    with pytest.raises(ValueError):
        localize(datetime(2026, 10, 25, 2, 30), 'Europe/Berlin')
    first = localize(datetime(2026, 10, 25, 2, 30), 'Europe/Berlin', recurring=True)
    assert first.hour == 0
    following = next_run({'kind': 'daily', 'time': '02:30', 'zone': 'Europe/Berlin'}, first)
    assert following.day == 26


def test_ambiguous_input_rejected():
    with pytest.raises(ValueError):
        parse_schedule('05/06 | встреча', 'UTC', datetime.now(timezone.utc))


async def test_openrouter_never_paid(respx_mock):
    import httpx
    settings = Settings(models=['approved:free'])
    respx_mock.get('https://openrouter.ai/api/v1/models').mock(return_value=httpx.Response(200, json={
        'data': [{'id': 'approved:free', 'pricing': {'prompt': '1', 'completion': '0'},
                  'context_length': 100000}]}))
    completions = respx_mock.post('https://openrouter.ai/api/v1/chat/completions')
    async with httpx.AsyncClient() as client:
        router = OpenRouter(settings, client)
        with pytest.raises(Unavailable):
            await router.complete('fake', [], 'hello')
    assert not completions.called


async def test_provider_policy_and_secrets_not_in_prompt(respx_mock):
    import httpx
    respx_mock.get('https://openrouter.ai/api/v1/models').mock(return_value=httpx.Response(200, json={
        'data': [{'id': 'approved:free', 'pricing': {'prompt': '0', 'completion': '0'},
                  'context_length': 100000}]}))
    route = respx_mock.post('https://openrouter.ai/api/v1/chat/completions').mock(
        return_value=httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}]}))
    async with httpx.AsyncClient() as client:
        router = OpenRouter(Settings(models=['approved:free']), client)
        assert await router.complete('PRIVATE_KEY', [], 'question') == 'ok'
    request = route.calls[0].request
    assert b'PRIVATE_KEY' not in request.content
    assert b'"data_collection":"deny"' in request.content
    assert b'"max_price"' in request.content
