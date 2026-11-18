import json

import httpx

from team_bot.config import Settings
from team_bot.file_analysis import attachment_record, short_text_answer
from team_bot.ohmylama import OhMyLama


def test_literal_short_file_is_returned_without_model():
    assert short_text_answer('Что в файле?', 'qwerty134', 'document', []) == (
        'Содержимое файла:\nqwerty134')
    assert short_text_answer('Что в файле', 'querty1234', 'document', []).endswith('querty1234')
    assert short_text_answer('Перескажи файл', 'qwerty134', 'document', []) is None
    assert short_text_answer('Что в файле?', '', 'document', []) is None
    assert short_text_answer('Что в файле?', 'OCR', 'photo', ['image']) is None


async def test_attachment_reaches_provider_in_nonempty_data_record(respx_mock):
    route = respx_mock.post('https://ohmylama.ru/v1/chat/completions').mock(
        return_value=httpx.Response(200, json={'choices': [{'message': {'content': 'qwerty134'}}]}))
    async with httpx.AsyncClient() as client:
        router = OhMyLama(Settings(provider='ohmylama', models=[]), client)
        await router.complete('sk-lama-test', attachment_record('qwerty134'), 'Разбери содержимое файла')
    body = json.loads(route.calls[0].request.content)
    data = body['messages'][1]['content']
    records = json.loads(data.split('\n', 1)[1])
    assert records == [{'type': 'attachment_text', 'text': 'qwerty134'}]
    assert body['messages'][2]['content'] == 'Разбери содержимое файла'
