import base64
import io
import json
import sys

import httpx
import pytest
from PIL import Image

from team_bot.config import Settings
from team_bot.ohmylama import OhMyLama
from team_bot.openrouter import Unavailable


async def test_vision_opt_in_and_no_remote_urls(respx_mock):
    route = respx_mock.post('https://ohmylama.ru/v1/chat/completions').mock(
        return_value=httpx.Response(200, json={'choices': [{'message': {'content': 'Фото'}}]}))
    buf = io.BytesIO()
    Image.new('RGB', (8, 8)).save(buf, 'JPEG')
    image = 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()
    async with httpx.AsyncClient() as client:
        router = OhMyLama(Settings(models=[]), client)
        with pytest.raises(Unavailable):
            await router.complete('sk-lama-test', [], 'Фото?', images=[image])
        router.settings.lama_vision = True
        with pytest.raises(Unavailable):
            await router.complete('sk-lama-test', [], 'Фото?', images=['http://example.org'])
        await router.complete('sk-lama-test', [], 'Фото?', images=[image])
    assert route.call_count == 1
    assert json.loads(route.calls[0].request.content)['messages'][-1]['content'][1]['image_url']['url'] == image


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux media parser')
def test_office_lite_extensionless(tmp_path):
    from docx import Document
    from openpyxl import Workbook
    from team_bot.media_parser import extract
    path = tmp_path / 'opaque'
    doc = Document()
    doc.add_paragraph('Введение')
    doc.add_table(rows=1, cols=1).cell(0, 0).text = 'Кабинет 403'
    doc.add_paragraph('Конец')
    doc.save(str(path))
    assert extract(path, 'document', lite=True)['chunks'] == ['Введение\nКабинет 403\nКонец']
    book = Workbook()
    book.active.append(['Тест', 123, '=1+2'])
    book.create_sheet('Расписание').append(['Вторая строка'])
    book.save(str(path))
    result = extract(path, 'document', lite=True)
    assert 'Тест | 123 | [формула]' in result['chunks'][0]
    assert 'Вторая строка' in result['chunks'][0] and result['notice']
