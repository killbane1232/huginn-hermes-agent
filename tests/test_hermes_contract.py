"""Exercise the upstream directory loader, config, and authorization boundary."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import Platform
from gateway.platform_registry import platform_registry
from gateway.outbound.targets import _parse_target_ref as parse_explicit_target
from gateway.session import SessionSource
from hermes_cli.plugins import PluginContext, PluginManager
from hermes_cli.plugins_manifest import parse_manifest_file
from hermes_huginn.adapter import HuginnAdapter


def test_real_directory_loader(config):
    root = Path(__file__).resolve().parents[1]
    manifest = parse_manifest_file(root / "plugin.yaml", root, "user", "")
    assert manifest is not None
    assert manifest.name == "huginn" and manifest.kind == "platform"
    manager = PluginManager()
    module = manager._load_directory_module(manifest)
    module.register(PluginContext(manifest, manager))
    entry = platform_registry.get("huginn")
    assert entry.validate_config(config)
    adapter = entry.adapter_factory(config)
    assert adapter.platform.value == "huginn"


@pytest.mark.parametrize("allowlist,user_id,expected", [
    ("alice:trusted-key", "alice:trusted-key", True),
    ("alice:trusted-key", "alice:other-key", False),
    ("alice", "alice:trusted-key", False),
    ("", "alice:trusted-key", False),
])
def test_actual_hermes_authorization_checks_full_peer_key(monkeypatch, allowlist, user_id, expected):
    runner = GatewayAuthorizationMixin()
    runner.pairing_store = None
    monkeypatch.setenv("HUGINN_ALLOWED_USERS", allowlist)
    source = SessionSource(platform=Platform("huginn"), chat_id=user_id,
                           user_id=user_id, user_name="alice", chat_type="dm")
    assert runner._is_user_authorized(source) is expected


def test_group_grant_does_not_authorize_unrelated_groups_or_dms(monkeypatch):
    runner = GatewayAuthorizationMixin()
    runner.pairing_store = None
    group_id = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setenv("HUGINN_GROUP_ALLOWED_CHATS", group_id)
    source = SessionSource(platform=Platform("huginn"), chat_id=group_id,
                           user_id="alice", user_name="alice", chat_type="group")
    assert runner._is_user_authorized(source)
    source.chat_id = "22222222-2222-4333-8444-555555555555"
    assert not runner._is_user_authorized(source)
    source.chat_type = "dm"
    source.chat_id = "alice:trusted-key"
    source.user_id = "alice:trusted-key"
    assert not runner._is_user_authorized(source)


async def test_profile_provenance_is_preserved(config, incoming):
    adapter = HuginnAdapter(config)
    adapter._owner_profile = "work"
    adapter.handle_message = AsyncMock()
    await adapter._receive(incoming)
    event = adapter.handle_message.call_args.args[0]
    assert event.source.profile == "work"
    assert event.source._transport_adapter_ref() is adapter


@pytest.mark.parametrize("target", ["alice:signature+/=", "11111111-2222-4333-8444-555555555555"])
def test_native_outbound_targets(target):
    assert parse_explicit_target("huginn", target) == (target, None, True)
