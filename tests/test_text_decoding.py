import pytest

from team_bot.text_decoding import decode_text


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'cp1251', 'utf-16'])
def test_russian_schedule_encodings(encoding):
    text = '10.11.26\nСовременные технологии разработки ПО\n18:00 Лекция 403 В.Н. Лукин'
    assert decode_text(text.encode(encoding)) == text


def test_short_ascii_text_is_unchanged():
    assert decode_text(b'qwerty134') == 'qwerty134'


def test_binary_is_rejected():
    with pytest.raises(ValueError):
        decode_text(b'hello\x00world')
