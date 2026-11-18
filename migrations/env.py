import asyncio
from alembic import context
from team_bot.db import make_engine
from team_bot.models import Base


def migration(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def main():
    engine = make_engine("postgres")
    async with engine.connect() as connection:
        await connection.run_sync(migration)
    await engine.dispose()


asyncio.run(main())
