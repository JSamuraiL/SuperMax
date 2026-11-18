from xml.etree import ElementTree

from team_bot.formatting import chunks, plain
from team_bot.openrouter import SYSTEM


def test_telegram_supported_entities():
    rendered = ''.join(chunks('**Иванов** — посуда; __курсив__ ~~нет~~ `x<y` ||секрет||\n> Цитата\n'))
    for tag in ('b', 'i', 's', 'code', 'tg-spoiler', 'blockquote'):
        assert f'<{tag}>' in rendered
    assert 'x&lt;y' in rendered
    assert '**' not in rendered and '~~' not in rendered
    ElementTree.fromstring('<root>' + rendered + '</root>')


def test_tables_become_lists_and_code_opaque():
    output = ''.join(chunks('| Кто | Обязанность |\n|---|---|\n| Иванов | моет посуду |\n'))
    assert plain(output) == '• Иванов — моет посуду\n'
    assert chunks('```\n**literal** | x\n```')[0] == '<pre>**literal** | x\n</pre>'


def test_long_formatted_messages_balanced_and_escaped():
    body = '**' + '😁<&' * 2000 + '**'
    parts = chunks(body)
    assert ''.join(plain(part) for part in parts) == '😁<&' * 2000
    for part in parts:
        ElementTree.fromstring('<root>' + part + '</root>')
        assert len(plain(part).encode('utf-16-le')) // 2 <= 4096
    malicious = '<b>not markup</b> <script>bad</script>'
    assert plain(''.join(chunks(malicious))) == malicious
    assert '<script>' not in ''.join(chunks(malicious))


def test_unmatched_and_nested_markers():
    assert plain(''.join(chunks('**unclosed'))) == '**unclosed'
    assert '<b>bold <i>italic</i></b>' == ''.join(chunks('**bold __italic__**'))


def test_prompt_does_not_request_technical_citations():
    assert 'Ссылайся на M-ID' not in SYSTEM
    assert 'НИКОГДА не используй Markdown-таблицы' in SYSTEM
    assert 'Для оформления списка верни только оформленный список' in SYSTEM


def test_exact_telegram_boundary_without_data_loss():
    assert chunks('x' * 4096) == ['x' * 4096]
    assert list(map(len, chunks('x' * 4097))) == [4096, 1]
    text = '😁' * 2049
    parts = chunks(text)
    assert ''.join(map(plain, parts)) == text
    assert len(plain(parts[0]).encode('utf-16-le')) // 2 == 4096
