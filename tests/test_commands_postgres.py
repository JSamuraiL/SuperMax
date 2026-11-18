import base64
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import os
import pytest
from aiogram.types import Message as TelegramMessage, Update, User, Chat
from sqlalchemy import select, text

from team_bot.config import Settings
from team_bot.db import Database, make_engine
from team_bot.models import Group, Scope, Pending, Reminder, Outbox, Key, Job, CleanupMessage, utcnow
from team_bot.security import Vault
from team_bot.service import Service


pytestmark = pytest.mark.skipif(os.getenv('TEST_DATABASE') != '1', reason='isolated PostgreSQL required')


async def test_setup_capture_confirm_and_reminder():
    engine = make_engine('bot_app')
    db = Database(engine)
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status='administrator')),
                          answer_callback_query=AsyncMock())
    service = Service(db, bot, None, Vault(base64.urlsafe_b64encode(b'x' * 32).decode()),
                      Settings(models=['x:free']), SimpleNamespace(id=999, username='test_bot'))
    user = User(id=123, is_bot=False, first_name='Анна')
    chat = Chat(id=-900002, type='supergroup', title='Test', is_forum=True)
    def msg(number, value):
        return TelegramMessage(message_id=number, date=utcnow(), chat=chat, from_user=user,
                               message_thread_id=10, is_topic_message=True, text=value)
    for number, value in enumerate(['/setup', '/config set timezone Europe/Moscow', '/context enable'], 1):
        async with db.transaction() as session:
            await service.handle(session, Update(update_id=number, message=msg(number, value)))
    async with db.transaction() as session:
        group = await session.scalar(select(Group).where(Group.chat_id == chat.id))
        assert await session.scalar(select(CleanupMessage.id).where(
            CleanupMessage.chat_id == chat.id, CleanupMessage.message_id == 1))
        scope = await session.scalar(select(Scope).where(Scope.group_id == group.id, Scope.thread == 10))
        pending = await session.scalar(select(Pending).where(Pending.group_id == group.id))
        assert pending.kind == 'capture' and not group.capture
        callback = SimpleNamespace(id='cb', data='yes:' + pending.id, from_user=user,
                                   message=msg(100, 'confirmation'))
        service.update_id = 100
        await service.callback(session, callback)
        assert group.capture
    async with db.transaction() as session:
        service.update_id = 200
        async def reply(body):
            await service.enqueue(session, msg(200, ''), body, group=group, scope=scope)
        await service.reminder_command(session, msg(200, ''), group, scope, 123, True,
                                       'remind', 'через 40 минут | Тест', reply)
    async with db.transaction() as session:
        pending = await session.scalar(select(Pending).where(Pending.group_id == group.id))
        assert pending.kind == 'reminder'
        service.update_id = 201
        await service.callback(session, SimpleNamespace(id='cb2', data='yes:' + pending.id,
                              from_user=user, message=msg(201, 'confirmation')))
        await session.flush()
        reminder = await session.scalar(select(Reminder).where(Reminder.group_id == group.id))
        assert reminder.owner == 123 and reminder.scope_id == scope.id
        assert reminder.next_at > utcnow() + timedelta(minutes=39)
    async with db.transaction() as session:
        await service.handle(session, Update(update_id=300, message=msg(300, '/context purge')))
    async with db.transaction() as session:
        pending = await session.scalar(select(Pending).where(Pending.group_id == group.id))
        service.update_id = 301
        await service.callback(session, SimpleNamespace(id='cb3', data='yes:' + pending.id,
            from_user=user, message=msg(301, 'confirmation')))
    async with db.transaction() as session:
        assert await session.scalar(select(Outbox.id).where(Outbox.group_id == group.id))
        await session.execute(text('DELETE FROM groups WHERE id=:gid'), {'gid': group.id})
    await engine.dispose()


@pytest.mark.parametrize('kind', ['photo', 'txt', 'pdf'])
@pytest.mark.parametrize('schedule', [False, True])
async def test_member_can_analyze_caption_attachment(kind, schedule):
    from aiogram.types import PhotoSize, Document
    engine = make_engine('bot_app')
    db = Database(engine)
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(
        status='administrator' if schedule else 'member')))
    service = Service(db, bot, None, None, Settings(models=[], media=True),
                      SimpleNamespace(id=999, username='test_bot'))
    chat = Chat(id=-910010, type='supergroup', title='Files')
    user = User(id=555, is_bot=False, first_name='Member')
    async with db.transaction() as session:
        group, scope = await service.resolve(session, chat.id)
        group.active = True
        group.timezone = 'Europe/Moscow'
        group.settings = {'external_media': True}
        session.add(Key(group_id=group.id, ciphertext=b'not-used', bound_by=456))
        gid = group.id
    attachment = ({'photo': [PhotoSize(file_id='test-image', file_unique_id='unique',
                    width=100, height=100, file_size=123)]} if kind == 'photo' else
                  {'document': Document(file_id='test-file', file_unique_id='unique',
                                        file_name='file.' + kind, file_size=10)})
    async with db.transaction() as session:
        message = TelegramMessage(message_id=900, date=utcnow(), chat=chat, from_user=user,
                                  caption=('@test_bot создай напоминания по расписанию в 9 утра' if schedule
                                           else '@test_bot что в файле?'), **attachment)
        await service.handle(session, Update(update_id=9900, message=message))
    async with db.transaction() as session:
        job = await session.scalar(select(Job).where(Job.group_id == gid))
        assert job and job.kind == ('lesson_plan' if schedule else 'analyze')
        assert job.payload['file_id'] == ('test-image' if kind == 'photo' else 'test-file')
        assert not await session.scalar(select(CleanupMessage.id).where(CleanupMessage.chat_id == chat.id))
        await session.execute(text('DELETE FROM groups WHERE id=:gid'), {'gid': gid})
    await engine.dispose()


async def test_worker_has_no_access_to_secrets():
    engine = make_engine('media_worker')
    from sqlalchemy.exc import DBAPIError
    async with engine.connect() as connection:
        with pytest.raises(DBAPIError):
            await connection.execute(text('SELECT * FROM group_secrets'))
        await connection.rollback()
        await connection.execute(text('SELECT * FROM media_tasks LIMIT 1'))
    await engine.dispose()


async def test_member_cannot_configure_and_jobs_are_silent():
    engine = make_engine('bot_app')
    db = Database(engine)
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status='member')))
    service = Service(db, bot, SimpleNamespace(name='ohmylama'), None,
                      Settings(provider='ohmylama', models=[]), SimpleNamespace(id=999, username='test_bot'))
    user = User(id=123, is_bot=False, first_name='Member')
    chat = Chat(id=-900003, type='supergroup', title='Test')
    async with db.transaction() as session:
        group, scope = await service.resolve(session, chat.id)
        session.add(Key(group_id=group.id, ciphertext=b'not-used', bound_by=456))
        gid = group.id
    for index, command in enumerate(['/config set role hacked', '/config reset', '/key disconnect',
                                      '/context enable', '/context disable', '/context purge',
                                      '/context import 1', '/data delete_group', '/setup', '/ask привет'], 500):
        async with db.transaction() as session:
            message = TelegramMessage(message_id=index, date=utcnow(), chat=chat, from_user=user, text=command)
            await service.handle(session, Update(update_id=index, message=message))
    async with db.transaction() as session:
        group = await session.get(Group, gid)
        assert group.settings == {} and not group.capture
        assert await session.get(Key, gid)
        assert not await session.scalar(select(Pending.id).where(Pending.group_id == gid))
        assert not await session.scalar(select(CleanupMessage.id).where(CleanupMessage.chat_id == chat.id))
        assert await session.scalar(select(Job.id).where(Job.group_id == gid))
        assert not await session.scalar(select(Outbox.id).where(Outbox.dedup.like('u:509:%')))
        await session.execute(text('DELETE FROM groups WHERE id=:gid'), {'gid': gid})
    await engine.dispose()
