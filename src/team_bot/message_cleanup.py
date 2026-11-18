"""Best effort persistent cleanup: no raw updates or chat bodies in deletion jobs."""
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
                                TelegramNetworkError, TelegramServerError)

from .models import CleanupMessage, Message, utcnow


async def queue_delete(session, chat_id, message_id, *, after=0, action_id=None):
    now = utcnow()
    await session.execute(insert(CleanupMessage).values(
        chat_id=chat_id, message_id=message_id, action_id=action_id,
        run_after=now + timedelta(seconds=after), attempts=0,
        expires_at=now + timedelta(hours=24)).on_conflict_do_nothing())


async def finish_card(session, chat_id, message_id, action_id):
    await queue_delete(session, chat_id, message_id)
    await session.execute(update(CleanupMessage).where(CleanupMessage.action_id == action_id).values(
        run_after=utcnow()))


async def tick(db, bot):
    # Short transaction serializes local cleanup. Failed requests remain bounded.
    async with db.transaction() as session:
        row = await session.scalar(select(CleanupMessage).where(CleanupMessage.run_after <= utcnow())
            .order_by(CleanupMessage.run_after).with_for_update(skip_locked=True).limit(1))
        if not row:
            return
        if row.attempts >= 4 or row.expires_at <= utcnow():
            await session.delete(row)
            return
        row.attempts += 1
        try:
            await bot.delete_message(row.chat_id, row.message_id)
        except TelegramRetryAfter as exc:
            row.run_after = utcnow() + timedelta(seconds=min(exc.retry_after + 1, 3600))
            return
        except (TelegramNetworkError, TelegramServerError):
            row.run_after = utcnow() + timedelta(seconds=15 * row.attempts)
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            # Missing message, Telegram age limit or missing delete permission: stop retrying.
            await session.delete(row)
            return
        # Legacy conversation entries must not outlive our known Telegram deletion.
        stored = await session.scalar(select(Message).where(Message.chat_id == row.chat_id,
                                                            Message.message_id == row.message_id))
        if stored:
            from .context import invalidate
            from .models import Group, Scope
            scope = await session.get(Scope, stored.scope_id)
            group = await session.get(Group, scope.group_id, with_for_update=True)
            group.epoch += 1
            await invalidate(session, stored.scope_id)
            await session.delete(stored)
        await session.delete(row)
