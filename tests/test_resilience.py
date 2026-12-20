from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from team_bot.main import process_event


@asynccontextmanager
async def transaction(value=None):
    yield value


async def test_poison_event_is_bounded_and_does_not_leak_text(caplog):
    session = SimpleNamespace(get=AsyncMock(return_value=None), begin_nested=transaction,
                              add=Mock(), flush=AsyncMock())
    service = SimpleNamespace(handle=AsyncMock(side_effect=TypeError('secret-canary')))
    db = SimpleNamespace(transaction=lambda: transaction(session))
    event = SimpleNamespace(update_id=777)
    attempts = {}
    for _ in range(2):
        with pytest.raises(TypeError):
            await process_event(db, service, event, attempts)
    session.add.assert_not_called()
    await process_event(db, service, event, attempts)
    assert 'update_quarantined' in caplog.text and 'secret-canary' not in caplog.text
    assert session.add.call_args.args[0].update_id == 777
    service.handle.side_effect = None
    await process_event(db, service, SimpleNamespace(update_id=778), attempts)
    assert session.add.call_args.args[0].update_id == 778
    assert not attempts


async def test_database_outage_is_not_acknowledged():
    session = SimpleNamespace(get=AsyncMock(return_value=None), begin_nested=transaction, add=Mock())
    service = SimpleNamespace(handle=AsyncMock(side_effect=ConnectionError()))
    for _ in range(4):
        with pytest.raises(ConnectionError):
            await process_event(SimpleNamespace(transaction=lambda: transaction(session)), service,
                                SimpleNamespace(update_id=1), {})
    session.add.assert_not_called()
