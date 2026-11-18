from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from team_bot.reminder_management import management_intent, edited_spec, propose


def test_edit_keeps_date_and_source():
    row = SimpleNamespace(spec={'kind': 'once', 'at': '2027-01-15T05:00:00+00:00',
                                'zone': 'Europe/Moscow', 'source_message': 123})
    spec = edited_spec(row, '09:00:00')
    assert datetime.fromisoformat(spec['at']) == datetime(2027, 1, 15, 6, tzinfo=timezone.utc)
    assert spec['source_message'] == 123
    assert row.spec['at'] == '2027-01-15T05:00:00+00:00'
    assert management_intent('удали все напоминания')
    assert management_intent('перенеси напоминания на 9 утра')
    assert not management_intent('сделай напоминание на дни занятий')


async def test_model_cannot_select_unavailable_id():
    router = SimpleNamespace(complete=AsyncMock(return_value=(
        '{"clarification":"","action":"delete","ids":[999]}')))
    row = SimpleNamespace(id=1, text='Test', spec={}, status='active')
    with pytest.raises(ValueError):
        await propose(router, 'key', 'удали все', [row])
