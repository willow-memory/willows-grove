"""tests/test_bridge_binds.py — the Matrix bridge binds named interfaces.

b17: BRBD1  ΔΣ=42

Neither bridge listener (u2u ``grove_host``, appservice ``as_host``) may listen
on every interface by default. Default is loopback; a wildcard is refused at
startup unless ``allow_all_interfaces`` is set, and that logs a WARNING.
Listeners are stubbed; no sockets are opened.
"""

import ast
import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from bridge import app as bridge_app  # noqa: E402
from bridge.binds import BindRefused  # noqa: E402

BRIDGE_DIR = Path(bridge_app.__file__).parent


def _make(tmp_path, **kw):
    return bridge_app.GroveMatrixBridge(
        homeserver="http://hs.invalid",
        hs_name="hs.invalid",
        as_token="a",
        hs_token="h",
        grove_port=8551,
        as_port=8560,
        identity_path=tmp_path / "identity.json",
        store_path=tmp_path / "bridge.db",
        **kw,
    )


class _StubListener:
    seen: dict = {}

    def __init__(self, **kwargs):
        type(self).seen = kwargs

    @contextlib.asynccontextmanager
    async def serve(self):
        yield


class _StubRunner:
    def __init__(self, app):
        pass

    async def setup(self):
        pass


class _StubSite:
    seen: tuple = ()

    def __init__(self, runner, host, port):
        type(self).seen = (host, port)

    async def start(self):
        pass


def _drive(bridge, monkeypatch):
    """Run both listener coroutines until they park, with stubs in place."""
    monkeypatch.setattr(bridge_app, "U2UListener", _StubListener)
    monkeypatch.setattr(bridge_app.web, "AppRunner", _StubRunner)
    monkeypatch.setattr(bridge_app.web, "TCPSite", _StubSite)

    async def go():
        tasks = [
            asyncio.create_task(bridge._run_grove_listener()),
            asyncio.create_task(bridge._run_as_server()),
        ]
        await asyncio.sleep(0.05)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(go())
    return _StubListener.seen["host"], _StubSite.seen[0]


def test_default_binds_loopback_on_both_listeners(tmp_path, monkeypatch):
    grove, as_ = _drive(_make(tmp_path), monkeypatch)
    assert grove == "127.0.0.1"
    assert as_ == "127.0.0.1"


def test_explicit_lan_interface_is_passed_through(tmp_path, monkeypatch):
    bridge = _make(tmp_path, grove_host="192.168.1.20", as_host="10.0.0.5")
    grove, as_ = _drive(bridge, monkeypatch)
    assert grove == "192.168.1.20"
    assert as_ == "10.0.0.5"
    assert bridge._bridge_addr == "grove_bridge@192.168.1.20:8551"


@pytest.mark.parametrize(
    "kw,key",
    [
        ({"grove_host": "0.0.0.0"}, "grove_host"),
        ({"as_host": "0.0.0.0"}, "as_host"),
        ({"grove_host": "::"}, "grove_host"),
        ({"as_host": "[::]"}, "as_host"),
    ],
)
def test_wildcard_without_flag_is_refused_naming_the_key(tmp_path, kw, key):
    with pytest.raises(BindRefused) as exc:
        _make(tmp_path, **kw)
    assert key in str(exc.value)


def test_wildcard_with_flag_is_allowed_and_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(bridge_app, "_resolve_local_ip", lambda: "127.0.0.1")
    with caplog.at_level(logging.WARNING, logger="bridge.binds"):
        bridge = _make(
            tmp_path, grove_host="0.0.0.0", as_host="::", allow_all_interfaces=True
        )
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("grove_host" in r.getMessage() for r in warned)
    assert any("as_host" in r.getMessage() for r in warned)
    grove, as_ = _drive(bridge, monkeypatch)
    assert (grove, as_) == ("0.0.0.0", "::")


def _wildcard_literals(source: str) -> list[int]:
    """Line numbers of every string literal that is exactly a wildcard host."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and node.value in ("0.0.0.0", "::")
    )


def test_bridge_source_has_no_literal_wildcard_bind():
    offenders = {
        path.name: _wildcard_literals(path.read_text(encoding="utf-8"))
        for path in sorted(BRIDGE_DIR.glob("*.py"))
    }
    offenders = {name: lines for name, lines in offenders.items() if lines}
    assert not offenders, f"literal wildcard bind in bridge/: {offenders}"


def test_the_wildcard_scan_fires_on_a_planted_literal_bind():
    planted = 'site = TCPSite(runner, "0.0.0.0", 1)\nhost = "::"\nok = "127.0.0.1"\n'
    assert _wildcard_literals(planted) == [1, 2]
    assert _wildcard_literals('host = "127.0.0.1"\n') == []
