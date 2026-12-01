"""Use real Hermes APIs, with an isolated home and a local HTTP transport."""

import importlib.util
import os
from pathlib import Path
import sys
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
_home = tempfile.TemporaryDirectory(prefix="hermes-huginn-tests-")
os.environ["HERMES_HOME"] = _home.name
os.environ["HERMES_GATEWAY_LOCK_DIR"] = str(Path(_home.name) / "locks")
for name in list(os.environ):
    if name.startswith(("HUGINN_", "GATEWAY_")):
        os.environ.pop(name)
if upstream := os.environ.get("HERMES_AGENT_PATH"):
    sys.path.insert(0, upstream)
try:
    from gateway.config import PlatformConfig
    from hermes_cli.plugins import PluginContext, PluginManager
    from hermes_cli.plugins_manifest import parse_manifest_file
except ImportError as exc:
    raise pytest.UsageError("Set HERMES_AGENT_PATH to a Hermes Agent checkout: " + str(exc)) from exc

spec = importlib.util.spec_from_file_location("hermes_huginn", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)
manager = PluginManager(owner_home=Path(_home.name))
manifest = parse_manifest_file(ROOT / "plugin.yaml", ROOT, "user", "")
assert manifest is not None
plugin.register(PluginContext(manifest, manager))


@pytest.fixture
def config():
    return PlatformConfig(enabled=True, extra={"base_url": "http://bot.test", "token": "test-secret"})


@pytest.fixture
def incoming():
    return {"type": "message", "data": {
        "from": "alice", "chat_id": "alice:signature", "text": "Привет", "msg_id": "m1",
        "timestamp": "2026-12-01T10:00:00Z",
    }}
