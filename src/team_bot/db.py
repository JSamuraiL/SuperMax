from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .config import database_url


def make_engine(role=None):
    return create_async_engine(database_url(role), echo=False, hide_parameters=True,
                               pool_pre_ping=True, pool_size=4, max_overflow=2)


class Database:
    def __init__(self, engine):
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self):
        async with self.sessions() as session, session.begin():
            yield session
