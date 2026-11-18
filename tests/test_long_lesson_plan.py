import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from team_bot.lesson_reminders import extract_plan


async def test_large_schedule_is_split_by_dates():
    source = ''.join(f'{day:02}.12.26\n18:00 Предмет кабинет 403\n' + 'Данные ' * 100 + '\n'
                     for day in range(1, 25))
    router = SimpleNamespace(settings=SimpleNamespace(input_chars=12000), complete=AsyncMock(
        return_value=json.dumps({'clarification': '', 'send_time': '09:00:00', 'lessons': []})))
    plan = await extract_plan(router, 'not-a-key', 'Напоминай в 9 утра', source, 'Europe/Moscow',
                              datetime(2026, 11, 10, tzinfo=timezone.utc))
    assert router.complete.await_count >= 2
    assert str(plan.send_time) == '09:00:00'
    prompts = [call.args[2] for call in router.complete.await_args_list]
    assert all(len(p) < 12000 for p in prompts)
    for day in range(1, 25):
        assert any(f'{day:02}.12.26' in p for p in prompts)
