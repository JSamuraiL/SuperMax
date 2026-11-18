"""Set TEST_DATABASE=1 inside an isolated test Compose stack to enable these tests."""
import os
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from team_bot.context import build_context
from team_bot.db import Database, make_engine
from team_bot.models import Group, Scope, Message, Reminder, Outbox, utcnow
from team_bot.runtime import schedule_tick


pytestmark = pytest.mark.skipif(os.getenv('TEST_DATABASE') != '1', reason='isolated PostgreSQL required')


async def test_scope_isolation_and_persistent_schedule():
    engine = make_engine('bot_app')
    db = Database(engine)
    async with db.transaction() as session:
        g = Group(chat_id=-900001)
        session.add(g)
        await session.flush()
        a, b = Scope(group_id=g.id, thread=111), Scope(group_id=g.id, thread=222)
        session.add_all([a, b])
        await session.flush()
        now = utcnow()
        session.add(Message(scope_id=a.id, chat_id=g.chat_id, message_id=1, user_id=1,
            author_kind='user', name='Анна', text='TENANT_CANARY', sent_at=now,
            expires_at=now + timedelta(days=1), attachment={}))
        await session.flush()
        assert 'TENANT_CANARY' not in str(await build_context(session, b.id, 'TENANT_CANARY'))
        assert 'TENANT_CANARY' in str(await build_context(session, a.id, 'TENANT_CANARY'))
        reminder = Reminder(group_id=g.id, scope_id=b.id, owner=1, text='persistent',
            spec={'kind': 'once', 'at': (now - timedelta(seconds=1)).isoformat(), 'zone': 'UTC'},
            next_at=now - timedelta(seconds=1))
        session.add(reminder)
        gid = g.id
    await engine.dispose()  # New DB connections, like after a process restart.
    engine = make_engine('bot_app')
    db = Database(engine)
    await schedule_tick(db)
    await schedule_tick(db)
    async with db.transaction() as session:
        outbox = (await session.scalars(select(Outbox).where(Outbox.group_id == gid))).all()
        assert len(outbox) == 1
        assert outbox[0].thread == 222
        await session.execute(text('DELETE FROM groups WHERE id=:gid'), {'gid': gid})
    await engine.dispose()
