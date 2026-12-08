import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from gateway.config import Platform
from gateway.platform_registry import platform_registry
from gateway.session import build_session_key
from hermes_huginn.adapter import HuginnAdapter, MAX_MESSAGE_LENGTH, _env_enablement, _standalone_send, validate_config
from hermes_huginn.client import HuginnAPIError, HuginnClient


def test_real_hermes_registration(config):
    entry = platform_registry.get("huginn")
    assert entry is not None
    assert entry.allowed_users_env == "HUGINN_ALLOWED_USERS"
    assert entry.group_allowed_chats_env == "HUGINN_GROUP_ALLOWED_CHATS"
    assert entry.trusted_inbound is False
    assert entry.validate_config(config)
    assert entry.adapter_factory(config).platform == Platform("huginn")


def test_profile_config_and_env_override(config, monkeypatch):
    assert validate_config(config)
    monkeypatch.setenv("HUGINN_BOT_API_URL", "https://override.test")
    monkeypatch.setenv("HUGINN_BOT_API_TOKEN", "override-token")
    monkeypatch.setenv("HUGINN_HOME_CHANNEL", "alice:key")
    seed = _env_enablement()
    assert seed["home_channel"]["chat_id"] == "alice:key"
    adapter = HuginnAdapter(config)
    assert adapter._url == "https://override.test"
    assert adapter._token == "override-token"
    monkeypatch.setenv("HUGINN_POLL_TIMEOUT", "31")
    assert not validate_config(config)


async def test_routes_signed_sender_same_chat_and_deduplicates(config, incoming):
    adapter = HuginnAdapter(config)
    adapter._username = "hermes"
    adapter.handle_message = AsyncMock()
    await adapter._receive(incoming)
    await adapter._receive(incoming)
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.call_args.args[0]
    assert event.source.chat_id == "alice:signature"
    assert event.source.user_id == "alice:signature"
    assert event.source.user_name == "alice"
    assert event.text == "Привет"
    assert event.timestamp.isoformat() == "2026-12-01T10:00:00+00:00"
    assert event.raw_message is None  # server-local paths/keys never enter the prompt


@pytest.mark.parametrize("with_file", [False, True])
async def test_ordinary_reply_reaches_hermes(config, incoming, with_file):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    incoming["data"]["reply_parameters"] = {"message_id": "original"}
    if with_file:
        incoming["data"].update(text="", files=[{"filename": "report.txt"}])
    await adapter._receive(incoming)
    event = adapter.handle_message.call_args.args[0]
    assert event.reply_to_message_id == "original"
    assert event.message_id == "m1"


async def test_outgoing_text_chunks_and_document_keep_reply(config, tmp_path):
    adapter = HuginnAdapter(config)
    adapter._client = Mock(send_text=AsyncMock(return_value={"status": "ok"}),
                           send_file=AsyncMock(return_value={"status": "ok"}))
    markup = {"inline_keyboard": [[{"text": "OK", "callback_data": "ok"}]]}
    result = await adapter.send("alice:key", "x" * (MAX_MESSAGE_LENGTH + 1), reply_to="original", metadata={"reply_markup": markup})
    assert result.success
    calls = adapter._client.send_text.call_args_list
    assert len(calls) == 2
    assert [c.kwargs["reply_parameters"] for c in calls] == [{"message_id": "original"}] * 2
    assert "reply_markup" not in calls[0].kwargs
    assert calls[1].kwargs["reply_markup"] == markup
    path = str(tmp_path / "reply.txt")
    result = await adapter.send_document("alice:key", path, reply_to="original")
    assert result.success
    adapter._client.send_file.assert_awaited_once_with("alice:key", path, "", None, reply_parameters={"message_id": "original"})


@pytest.mark.parametrize("field,value", [
    ("from", "hermes"), ("from", ""), ("from", None), ("from", "mallory"),
    ("chat_id", "alice"), ("chat_id", "alice:"), ("text", " "),
    ("msg_id", ""), ("send_error", "recipient not found"),
])
async def test_ignores_outgoing_invalid_or_failed_messages(config, incoming, field, value):
    adapter = HuginnAdapter(config)
    adapter._username = "hermes"
    adapter.handle_message = AsyncMock()
    incoming["data"][field] = value
    await adapter._receive(incoming)
    adapter.handle_message.assert_not_awaited()


async def test_group_session_and_attachment_metadata(config, incoming):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    await adapter._receive(incoming)
    dm = adapter.handle_message.call_args.args[0]
    incoming["data"].update(chat_id="11111111-2222-4333-8444-555555555555", text="", files=[
        {"file_path": "/etc/private-secret", "decryption_key": "secret-key", "filename": "file"},
    ])
    await adapter._receive(incoming)
    group = adapter.handle_message.call_args.args[0]
    assert group.source.chat_type == "group"
    assert group.source.user_id == "alice"
    assert build_session_key(dm.source) != build_session_key(group.source)
    assert "Вложение Huginn" in group.text
    assert not group.media_urls
    assert "secret" not in repr(group)


async def test_non_message_events_do_not_reach_agent(config):
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    for event in ({"type": "peers", "data": []}, {"type": "file_ready", "data": {}}, {"type": "message", "data": []}):
        await adapter._receive(event)
    adapter.handle_message.assert_not_awaited()


async def test_long_send_and_partial_failure(config):
    adapter = HuginnAdapter(config)
    adapter._client = Mock(send_text=AsyncMock(return_value={"status": "ok"}))
    text = "я" * (MAX_MESSAGE_LENGTH + 1)
    result = await adapter.send("alice:key", text)
    assert result.success and result.message_id is None
    assert "".join(c.args[1] for c in adapter._client.send_text.call_args_list) == text
    adapter._client.send_text.side_effect = [{"status": "ok"}, HuginnAPIError("timeout")]
    result = await adapter.send("alice:key", text)
    assert not result.success and not result.retryable
    assert result.raw_response["accepted_chunks"] == 1


async def test_poll_continues_while_handler_waits_and_disconnect_closes(config, incoming, monkeypatch):
    adapter = HuginnAdapter(config)
    waiting = asyncio.Event()
    polled_again = asyncio.Event()
    closed = asyncio.Event()
    calls = []

    async def route(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"username": "hermes", "peer_id": "hermes:key"})
        if calls.count("/api/v1/updates") == 1:
            return httpx.Response(200, json={"event": incoming})
        polled_again.set()
        await closed.wait()
        return httpx.Response(200, json={"event": None})

    client = HuginnClient("http://bot.test", "secret", transport=httpx.MockTransport(route))
    monkeypatch.setattr(adapter, "_make_client", lambda: client)
    adapter.handle_message = AsyncMock(side_effect=lambda e: None)

    async def handle(event):
        waiting.set()
        await closed.wait()

    adapter.handle_message.side_effect = handle
    assert await adapter.connect()
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.wait_for(polled_again.wait(), 2)
        assert await adapter.connect()  # idempotent; no second /me or consumer
        assert calls.count("/api/v1/me") == 1
    finally:
        await adapter.disconnect()
    assert client._http.is_closed
    assert adapter._poll_task is None and adapter._worker_task is None
    assert not adapter._running


async def test_fatal_poll_auth_error_stops_adapter(config):
    adapter = HuginnAdapter(config)
    adapter._client = Mock(get_update=AsyncMock(side_effect=HuginnAPIError("unauthorized", status_code=401)), close=AsyncMock())
    client = adapter._client
    adapter._mark_connected()
    await adapter._poll()
    assert adapter.has_fatal_error
    assert not adapter._running
    client.get_update.assert_awaited_once()
    client.close.assert_awaited_once()


async def test_transient_poll_error_recovers(config, incoming, monkeypatch):
    adapter = HuginnAdapter(config)
    done = asyncio.Event()

    async def update(timeout):
        if adapter._client.get_update.await_count == 1:
            raise HuginnAPIError("temporary failure", status_code=502)
        adapter._running = False
        done.set()
        return incoming

    adapter._client = Mock(get_update=AsyncMock(side_effect=update))
    adapter._running = True
    sleep = AsyncMock()
    monkeypatch.setattr("hermes_huginn.adapter.asyncio.sleep", sleep)
    await asyncio.wait_for(adapter._poll(), 2)
    assert done.is_set()
    sleep.assert_awaited_once_with(1)
    assert adapter._queue.get_nowait() == incoming


async def test_standalone_sends_files_without_consuming_updates(config, tmp_path, monkeypatch):
    client = Mock(send_text=AsyncMock(return_value={"status": "ok"}),
                  send_file=AsyncMock(return_value={"status": "ok"}), close=AsyncMock(), get_update=AsyncMock())
    monkeypatch.setattr(HuginnAdapter, "_make_client", lambda self: client)
    path = str(tmp_path / "report.txt")
    result = await _standalone_send(config, "alice:key", "hello", media_files=[(path, False)])
    assert result["success"]
    client.send_file.assert_awaited_once_with("alice:key", path, "", None)
    client.get_update.assert_not_awaited()
    client.close.assert_awaited_once()
