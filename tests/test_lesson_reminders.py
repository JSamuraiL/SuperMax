from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from team_bot.lesson_reminders import Plan, digests, extract_plan, is_schedule_request


def sample():
    return {"clarification": "", "send_time": "08:00:00", "lessons": [
        {"day": "2027-01-15", "start": "09:00:00", "title": "Математика",
         "room": "205", "format": "очно", "evidence": "15.01.2027 09:00 Математика 205 очно"},
        {"day": "2027-01-15", "start": "11:00:00", "title": "Физика",
         "room": "не указан", "format": "онлайн", "evidence": "15.01.2027 11:00 Физика онлайн"}]}


def test_intent_and_daily_digest():
    assert is_schedule_request('сделай напоминание на дни занятий в 8 часов утра')
    assert not is_schedule_request('оформи обязанности каждого человека')
    items = digests(Plan.model_validate(sample()), 'Europe/Moscow',
                    datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert len(items) == 1
    assert items[0][0].hour == 5  # 08:00 Moscow, not lesson start
    assert '09:00' in items[0][1] and '11:00' in items[0][1] and '205' in items[0][1]


async def test_plan_evidence_and_clarification():
    data = sample()
    source = '\n'.join(item['evidence'] for item in data['lessons'])
    router = SimpleNamespace(settings=SimpleNamespace(input_chars=12000),
                             complete=AsyncMock(return_value=json.dumps(data)))
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert len((await extract_plan(router, 'key', 'в 8 утра', source, 'UTC', now)).lessons) == 2
    with pytest.raises(ValueError):
        await extract_plan(router, 'key', 'в 8 утра', 'Другой документ', 'UTC', now)
    router.complete.return_value = json.dumps({'clarification': 'Для какой группы?',
                                             'send_time': None, 'lessons': []})
    with pytest.raises(ValueError, match='Для какой группы'):
        await extract_plan(router, 'key', 'в 8 утра', source, 'UTC', now)
