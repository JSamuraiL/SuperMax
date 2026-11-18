import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, delete

from team_bot.db import Database, make_engine
from team_bot.models import CleanupMessage, utcnow
from team_bot.message_cleanup import queue_delete, finish_card, tick


pytestmark = pytest.mark.skipif(os.getenv('TEST_DATABASE') != '1', reason='isolated PostgreSQL required')


async def test_persistent_cleanup_and_finished_card():
    engine = make_engine('bot_app')
    db = Database(engine)
    bot = SimpleNamespace(delete_message=AsyncMock())
    async with db.transaction() as session:
        await session.execute(delete(CleanupMessage))
        await queue_delete(session, -987654, 1, after=600, action_id='test-card')
        await queue_delete(session, -987654, 1, after=600, action_id='test-card')
    await tick(db, bot)
    bot.delete_message.assert_not_called()
    async with db.transaction() as session:
        await finish_card(session, -987654, 1, 'test-card')
    await tick(db, bot)
    bot.delete_message.assert_awaited_once_with(-987654, 1)
    async with db.transaction() as session:
        assert not await session.scalar(select(CleanupMessage.id).where(CleanupMessage.chat_id == -987654))
        await session.execute(delete(CleanupMessage).where(CleanupMessage.expires_at < utcnow() - timedelta(days=1)))
    await engine.dispose()
