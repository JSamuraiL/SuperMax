from datetime import datetime, timezone
from types import SimpleNamespace

from team_bot.context import record
from team_bot.routing import request_command


def test_extracted_file_is_in_context_record():
    message = SimpleNamespace(message_id=12, author_kind='user', name='Анна',
        sent_at=datetime.now(timezone.utc), reply_id=None, text='Документ',
        attachment={'name': 'plan.pdf', 'extracted': 'Математика в кабинете 205'})
    result = record(message, 'U1')
    assert result['file'] == 'plan.pdf'
    assert '205' in result['extracted']


def test_explicit_multiple_files_route_to_analysis():
    assert request_command('ask', 'Сравни M123 и M124',
                           SimpleNamespace(reply_to_message=None)) == 'analyze'
