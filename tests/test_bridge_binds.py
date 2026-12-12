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
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from bridge import __main__ as bridge_main  # noqa: E402
from bridge import app as bridge_app  # noqa: E402
from bridge import binds  # noqa: E402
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


_SPELLINGS = [
    "0.0.0.0",
    "::",
    "[::]",
    "0",
    "0x0",
    "0.0",
    "0.0.0",
    "000.0.0.0",
    "0x00000000",
    "::0",
    "0:0:0:0:0:0:0:0",
    "::ffff:0.0.0.0",
    " 0.0.0.0 ",
]


@pytest.mark.parametrize("host", _SPELLINGS)
@pytest.mark.parametrize("key", ["grove_host", "as_host"])
def test_every_wildcard_spelling_is_refused_naming_the_key(tmp_path, key, host):
    with pytest.raises(BindRefused) as exc:
        _make(tmp_path, **{key: host})
    assert key in str(exc.value)
    # Windows' resolver doesn't read the inet_aton shorthands ("0", "0x0",
    # "0.0"): there they don't resolve, and are refused as unprovable instead.
    assert "every interface" in str(exc.value) or (
        "does not resolve" in str(exc.value)
        and "cannot prove it is not a wildcard" in str(exc.value)
    )


@pytest.mark.parametrize("host", ["*", "", "  ", "[]"])
@pytest.mark.parametrize("flag", [False, True])
def test_star_and_empty_are_refused_even_with_the_flag(tmp_path, host, flag):
    with pytest.raises(BindRefused) as exc:
        _make(tmp_path, grove_host=host, allow_all_interfaces=flag)
    assert "grove_host" in str(exc.value)


def test_hostname_resolving_to_a_wildcard_is_refused(tmp_path, monkeypatch):
    seen = {}

    real = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host != "lan.example.test":
            return real(host, port, *args, **kwargs)
        seen.update(host=host, port=port, kwargs=kwargs, args=args)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("0.0.0.0", port or 0))]

    monkeypatch.setattr(binds.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(BindRefused) as exc:
        _make(tmp_path, as_host="lan.example.test")
    assert "as_host" in str(exc.value)
    # resolved the way the listeners' bind does
    assert seen["host"] == "lan.example.test"
    assert seen["port"] == 8560
    assert seen["kwargs"]["flags"] == socket.AI_PASSIVE
    assert seen["kwargs"]["type"] == socket.SOCK_STREAM


def test_hostname_with_one_wildcard_result_among_many_is_refused(monkeypatch):
    monkeypatch.setattr(
        binds.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.20", 1)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::", 1, 0, 0)),
        ],
    )
    with pytest.raises(BindRefused):
        binds.resolve_bind_host("grove_host", "dual.example.test", False)


def test_hostname_resolving_to_one_interface_is_allowed(monkeypatch):
    monkeypatch.setattr(
        binds.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.20", 1))
        ],
    )
    assert (
        binds.resolve_bind_host("grove_host", "lan.example.test", False)
        == "lan.example.test"
    )


def test_unresolvable_host_is_refused_loudly_naming_the_key(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(binds.socket, "getaddrinfo", boom)
    with pytest.raises(BindRefused) as exc:
        _make(tmp_path, grove_host="nowhere.example.test", allow_all_interfaces=True)
    assert "grove_host" in str(exc.value)
    assert "does not resolve" in str(exc.value)


_NO_SHORTHAND = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows' resolver doesn't read inet_aton shorthands; refused there as unresolvable",
)


@pytest.mark.parametrize(
    "host",
    [
        pytest.param("0", marks=_NO_SHORTHAND),
        pytest.param("0x0", marks=_NO_SHORTHAND),
        pytest.param("000.0.0.0", marks=_NO_SHORTHAND),
        "::",
        "[::]",
    ],
)
def test_flag_is_the_only_way_past_the_check(tmp_path, monkeypatch, caplog, host):
    monkeypatch.setattr(bridge_app, "_resolve_local_ip", lambda: "127.0.0.1")
    with caplog.at_level(logging.WARNING, logger="bridge.binds"):
        bridge = _make(tmp_path, grove_host=host, allow_all_interfaces=True)
    assert any("grove_host" in r.getMessage() for r in caplog.records)
    # a wildcard bind advertises the probed outbound IP, not the wildcard
    assert bridge._bridge_addr == "grove_bridge@127.0.0.1:8551"


def test_bracketed_wildcard_with_flag_is_bound_without_brackets(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge_app, "_resolve_local_ip", lambda: "127.0.0.1")
    bridge = _make(
        tmp_path, grove_host="[::]", as_host="[::]", allow_all_interfaces=True
    )
    grove, as_ = _drive(bridge, monkeypatch)
    assert (grove, as_) == ("::", "::")


def test_bracketed_explicit_interface_is_bound_without_brackets(tmp_path, monkeypatch):
    bridge = _make(tmp_path, grove_host="[::1]", as_host="[::1]")
    grove, as_ = _drive(bridge, monkeypatch)
    assert (grove, as_) == ("::1", "::1")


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


# ── CLI / environment resolution (bridge/__main__.py) ────────────────────────


def _run_main(monkeypatch, tmp_path, argv=(), environ=None, stub=True):
    """Run ``main()`` with a private environment; return what the bridge got."""
    captured: dict = {}

    class _StubBridge:
        _as_host = "stub"
        _grove_host = "stub"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def run(self):
            pass

    if stub:
        monkeypatch.setattr(bridge_main, "GroveMatrixBridge", _StubBridge)
        monkeypatch.setattr(bridge_main.asyncio, "run", lambda coro: coro.close())
    env = {"GROVE_AS_TOKEN": "a", "GROVE_HS_TOKEN": "h", **(environ or {})}
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bridge",
            "--homeserver",
            "http://hs.invalid",
            "--hs-name",
            "hs.invalid",
            "--data-dir",
            str(tmp_path / "data"),
            *argv,
        ],
    )
    bridge_main.main()
    return captured


_ALLOW = "GROVE_BRIDGE_ALLOW_ALL_INTERFACES"


@pytest.mark.parametrize("value", ["false", "0", "", "  ", "no", "off", "False", "NO"])
def test_allow_all_env_falsey_values_do_not_allow(monkeypatch, tmp_path, value):
    got = _run_main(monkeypatch, tmp_path, environ={_ALLOW: value})
    assert got["allow_all_interfaces"] is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "True", " ON "])
def test_allow_all_env_truthy_values_allow(monkeypatch, tmp_path, value):
    got = _run_main(monkeypatch, tmp_path, environ={_ALLOW: value})
    assert got["allow_all_interfaces"] is True


def test_allow_all_unset_does_not_allow(monkeypatch, tmp_path):
    assert _run_main(monkeypatch, tmp_path)["allow_all_interfaces"] is False


def test_allow_all_flag_beats_env(monkeypatch, tmp_path):
    got = _run_main(
        monkeypatch,
        tmp_path,
        argv=["--allow-all-interfaces"],
        environ={_ALLOW: "false"},
    )
    assert got["allow_all_interfaces"] is True


def test_real_env_beats_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / "tokens.env"
    env_file.write_text(
        f"{_ALLOW}=true\nGROVE_BRIDGE_GROVE_HOST=10.9.9.9\nGROVE_BRIDGE_AS_HOST=10.8.8.8\n"
    )
    got = _run_main(
        monkeypatch,
        tmp_path,
        argv=["--env-file", str(env_file)],
        environ={_ALLOW: "false", "GROVE_BRIDGE_GROVE_HOST": "192.168.1.20"},
    )
    assert got["allow_all_interfaces"] is False
    assert got["grove_host"] == "192.168.1.20"  # real env, not the file
    assert got["as_host"] == "10.8.8.8"  # only the file names it


def test_env_file_is_used_when_the_real_env_is_silent(monkeypatch, tmp_path):
    env_file = tmp_path / "tokens.env"
    env_file.write_text(f"{_ALLOW}=true\n")
    got = _run_main(monkeypatch, tmp_path, argv=["--env-file", str(env_file)])
    assert got["allow_all_interfaces"] is True


def test_host_flag_beats_env(monkeypatch, tmp_path):
    got = _run_main(
        monkeypatch,
        tmp_path,
        argv=["--grove-host", "192.168.1.20", "--as-host", "10.0.0.5"],
        environ={
            "GROVE_BRIDGE_GROVE_HOST": "1.1.1.1",
            "GROVE_BRIDGE_AS_HOST": "2.2.2.2",
        },
    )
    assert (got["grove_host"], got["as_host"]) == ("192.168.1.20", "10.0.0.5")


@pytest.mark.parametrize("flag", ["--grove-host", "--as-host"])
def test_empty_host_flag_is_refused_never_a_silent_fall_through(
    monkeypatch, tmp_path, flag
):
    """Chosen behaviour: refuse. An empty flag does not fall to env or default."""
    with pytest.raises(SystemExit) as exc:
        _run_main(
            monkeypatch,
            tmp_path,
            argv=[flag, ""],
            environ={
                "GROVE_BRIDGE_GROVE_HOST": "192.168.1.20",
                "GROVE_BRIDGE_AS_HOST": "192.168.1.21",
            },
            stub=False,
        )
    assert flag.lstrip("-").replace("-", "_") in str(exc.value)
