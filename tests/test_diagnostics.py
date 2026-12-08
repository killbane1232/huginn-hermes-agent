import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import hermes_huginn
from gateway.config import GatewayConfig, Platform
from gateway.config_env import _enable_plugin_platform
from gateway.platform_registry import platform_registry
from hermes_logging import _ComponentFilter
from hermes_huginn.adapter import HuginnAdapter, _env_enablement, logger, validate_config
from hermes_huginn.client import HuginnClient


async def test_lifecycle_and_message_diagnostics_reach_gateway_file(config, incoming, tmp_path, monkeypatch):
    # Exercise the actual Hermes filter, including older gateway-only routing.
    file = tmp_path / "gateway.log"
    handler = logging.FileHandler(file)
    handler.addFilter(_ComponentFilter(("gateway",)))
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    adapter = HuginnAdapter(config)
    adapter.handle_message = AsyncMock()
    poll_started = asyncio.Event()
    poll_count = 0

    async def route(request):
        nonlocal poll_count
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"username": "hermes", "peer_id": "hermes:private-key"})
        poll_count += 1
        if poll_count == 1:
            return httpx.Response(200, json={"event": None})
        poll_started.set()
        await asyncio.Event().wait()

    client = HuginnClient("http://bot.test", "test-secret", transport=httpx.MockTransport(route))
    monkeypatch.setattr(adapter, "_make_client", lambda: client)
    try:
        hermes_huginn.register(Mock())
        assert await adapter.connect()
        await asyncio.wait_for(poll_started.wait(), 2)
        await adapter._receive(incoming)
        await adapter._receive(incoming)
        incoming["data"]["from"] = "hermes"
        await adapter._receive(incoming)
    finally:
        await adapter.disconnect()
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        handler.close()
    log = file.read_text()
    for expected in (f"plugin loading (version {hermes_huginn.__version__})", "platform registered", "connecting to Bot API",
                     "authentication succeeded", "polling active", "incoming message (dm)",
                     "duplicate msg_id", "own outgoing message", "Huginn disconnected"):
        assert expected in log
    for secret in ("test-secret", "private-key", "alice:signature", "Привет", "http://bot.test"):
        assert secret not in log
    assert log.count("polling active") == 1


def test_registration_failure_is_visible_before_adapter_can_load(monkeypatch, caplog):
    def fail(ctx):
        raise TypeError("Unsupported Hermes registration field")

    monkeypatch.setattr("hermes_huginn.adapter.register", fail)
    with caplog.at_level(logging.INFO, logger=logger.name), pytest.raises(TypeError):
        hermes_huginn.register(Mock())
    assert "plugin loading" in caplog.text
    assert "plugin registration failed" in caplog.text
    assert "Unsupported Hermes registration field" in caplog.text
    assert "platform registered" not in caplog.text


@pytest.mark.parametrize("key,value,parameter", [
    ("token", "", "HUGINN_BOT_API_TOKEN"),
    ("base_url", "", "HUGINN_BOT_API_URL"),
    ("base_url", "https://bot.test:private-secret", "HUGINN_BOT_API_URL"),
    ("poll_timeout", "private-secret", "HUGINN_POLL_TIMEOUT"),
    ("request_timeout", "private-secret", "HUGINN_REQUEST_TIMEOUT"),
])
def test_invalid_config_names_parameter_without_logging_value(config, caplog, key, value, parameter):
    config.extra[key] = value
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert not validate_config(config)
    assert "Huginn configuration rejected" in caplog.text
    assert parameter in caplog.text
    assert "private-secret" not in caplog.text
    assert "test-secret" not in caplog.text


def test_missing_environment_is_reported_without_claiming_yaml_disabled(monkeypatch, caplog):
    monkeypatch.setenv("HUGINN_BOT_API_TOKEN", "private-secret")
    with caplog.at_level(logging.INFO, logger=logger.name):
        assert _env_enablement() is None
    assert "missing HUGINN_BOT_API_URL" in caplog.text
    assert "YAML configuration may still enable" in caplog.text
    assert "private-secret" not in caplog.text


def test_configured_plugin_activation_uses_actual_hermes_gate(monkeypatch):
    entry = platform_registry.get("huginn")
    gateway = GatewayConfig()
    platform = Platform("huginn")
    _enable_plugin_platform(gateway, entry)
    assert platform not in gateway.get_connected_platforms()
    monkeypatch.setenv("HUGINN_BOT_API_URL", "http://bot.test")
    monkeypatch.setenv("HUGINN_BOT_API_TOKEN", "private-secret")
    _enable_plugin_platform(gateway, entry)
    assert gateway.platforms[platform].enabled
    assert platform in gateway.get_connected_platforms()


async def test_fatal_poll_error_is_logged(config, caplog):
    adapter = HuginnAdapter(config)
    client = HuginnClient("http://bot.test", "test-secret", transport=httpx.MockTransport(
        lambda r: httpx.Response(401, text="test-secret")))
    adapter._client = client
    adapter._mark_connected()
    with caplog.at_level(logging.INFO, logger=logger.name):
        await adapter._poll()
    assert "Huginn polling stopped" in caplog.text
    assert "HTTP 401" in caplog.text
    assert "test-secret" not in caplog.text
    assert client._http.is_closed
