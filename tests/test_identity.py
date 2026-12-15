"""Keep a queued command and its duplicate history with their original bot."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hermes_huginn.adapter import HuginnAdapter
from hermes_huginn.client import HuginnAPIError


BOT = {"username": "hermes", "peer_id": "device", "peer_key": "hermes:first"}


def client_for(identity):
    async def idle(timeout):
        await asyncio.Event().wait()

    return Mock(get_me=AsyncMock(return_value=identity), get_update=AsyncMock(side_effect=idle),
                close=AsyncMock())


@pytest.mark.parametrize("original,current,same", [
    (BOT, BOT, True),
    (BOT, {**BOT, "peer_key": "hermes:second"}, False),
    ({"username": "hermes", "id": "legacy"}, {"username": "hermes", "id": "legacy"}, True),
    ({"username": "hermes", "id": "legacy"}, {"username": "hermes", "id": "other"}, False),
])
async def test_reconnect_keeps_only_the_same_bots_queue_and_seen(
    config, incoming, monkeypatch, original, current, same
):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    clients = [client_for(original), client_for(current)]
    monkeypatch.setattr(adapter, "_make_client", Mock(side_effect=clients))
    assert await adapter.connect()
    try:
        await adapter._receive(incoming)
        adapter.handle_message.reset_mock()
        queued = {"type": "message", "data": {**incoming["data"], "msg_id": "pending"}}
        adapter._queue.put_nowait(queued)
        await adapter.disconnect()
        assert await adapter.connect(is_reconnect=True)
        await asyncio.wait_for(adapter._queue.join(), timeout=2)
        await adapter._receive(incoming)
        adapter.handle_message.assert_awaited_once()
        assert adapter.handle_message.call_args.args[0].message_id == ("pending" if same else "m1")
    finally:
        await adapter.disconnect()


async def test_failed_connection_does_not_replace_queue(config, incoming, monkeypatch):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    clients = [client_for(BOT), client_for({**BOT, "peer_key": "other"}), client_for(BOT)]
    monkeypatch.setattr(adapter, "_make_client", Mock(side_effect=clients))
    assert await adapter.connect()
    try:
        adapter._queue.put_nowait(incoming)
        await adapter.disconnect()
        with monkeypatch.context() as blocked:
            blocked.setattr(adapter, "_acquire_platform_lock", Mock(return_value=False))
            assert not await adapter.connect(is_reconnect=True)
        assert await adapter.connect(is_reconnect=True)
        await asyncio.wait_for(adapter._queue.join(), timeout=2)
        adapter.handle_message.assert_awaited_once()
    finally:
        await adapter.disconnect()


async def test_poll_recovery_checks_owner_before_resuming_worker(config, incoming, monkeypatch):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    first = client_for(BOT)
    first.get_me.side_effect = [BOT, {**BOT, "peer_key": "hermes:other"}]
    first.get_update.side_effect = [incoming, HuginnAPIError("offline", status_code=502)]
    monkeypatch.setattr(adapter, "_make_client", Mock(side_effect=[first, client_for(BOT)]))
    sleep = asyncio.sleep

    async def yield_to_worker(delay):
        await sleep(0)

    monkeypatch.setattr("hermes_huginn.adapter.asyncio.sleep", yield_to_worker)
    assert await adapter.connect()
    try:
        await asyncio.wait_for(adapter._poll_task, timeout=2)
        assert adapter.has_fatal_error and not adapter._running
        assert first.get_update.await_count == 2
        adapter.handle_message.assert_not_awaited()
        assert await adapter.connect(is_reconnect=True)
        await asyncio.wait_for(adapter._queue.join(), timeout=2)
        adapter.handle_message.assert_awaited_once()
    finally:
        await adapter.disconnect()


async def test_poll_rechecks_until_same_bot_is_available(config, incoming, monkeypatch):
    adapter = HuginnAdapter(config)
    resumed = asyncio.Event()
    adapter.handle_message = AsyncMock(side_effect=lambda _: resumed.set())
    client = client_for(BOT)
    client.get_me.side_effect = [BOT, HuginnAPIError("offline"), BOT]

    async def updates(timeout):
        if client.get_update.await_count == 1:
            return incoming
        if client.get_update.await_count == 2:
            raise HuginnAPIError("offline")
        await asyncio.Event().wait()

    client.get_update = AsyncMock(side_effect=updates)
    monkeypatch.setattr(adapter, "_make_client", lambda: client)
    monkeypatch.setattr("hermes_huginn.adapter.asyncio.sleep", AsyncMock())
    assert await adapter.connect()
    try:
        await asyncio.wait_for(resumed.wait(), timeout=2)
        assert client.get_me.await_count == 3
        assert client.get_update.await_count == 3
        adapter.handle_message.assert_awaited_once()
    finally:
        await adapter.disconnect()
