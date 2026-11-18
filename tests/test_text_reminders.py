import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from team_bot.routing import request_command
from team_bot.text_reminders import simple_relative, propose


def test_text_reminders_do_not_require_attachment():
    message = SimpleNamespace(reply_to_message=None)
    assert request_command('ask', 'сделай напоминания на 8 утра 15-16 декабря', message) == 'create_reminders'
    assert request_command('ask', 'Напоминание через час, заказать пиццу', message) == 'create_reminders'
    assert simple_relative('Напоминание через час, заказать пиццу') == 'через 1 час | заказать пиццу'


async def test_proposed_dates_are_validated_and_context_passed():
    router = SimpleNamespace(complete=AsyncMock(return_value=json.dumps({'clarification': '', 'items': [
        {'at': '2026-12-15T08:00:00', 'text': 'Тест'}]})))
    records = [{'text': 'Тест 15 декабря'}]
    items = await propose(router, 'key', records, 'напомни', 'Europe/Moscow',
                          datetime(2026, 11, 18, tzinfo=timezone.utc))
    assert items[0]['spec']['at'].startswith('2026-12-15T05:00:00')
    assert router.complete.call_args.args[1] == records
    router.complete.return_value = json.dumps({'clarification': 'Какого месяца экзамен 18-го?', 'items': []})
    with pytest.raises(ValueError, match='месяца'):
        await propose(router, 'key', records, 'напомни', 'Europe/Moscow', datetime.now(timezone.utc))
