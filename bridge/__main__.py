"""
Grove ↔ Matrix bridge.

Tokens are never passed as CLI args — they live in an env file or environment
variables so they stay out of shell history and process listings.

Usage:
  # Generate tokens once:
  python3 -c "import secrets; print(secrets.token_hex(32))"   # as_token
  python3 -c "import secrets; print(secrets.token_hex(32))"   # hs_token

  # Write to ~/.willow/bridge/tokens.env (chmod 600):
  GROVE_AS_TOKEN=<as_token>
  GROVE_HS_TOKEN=<hs_token>

  # Run:
  python3 -m bridge \\
    --homeserver https://matrix.example.com \\
    --hs-name    example.com \\
    --env-file   ~/.willow/bridge/tokens.env

  # Or via environment directly (e.g. systemd EnvironmentFile):
  GROVE_AS_TOKEN=... GROVE_HS_TOKEN=... python3 -m bridge ...

Both listeners bind 127.0.0.1 by default. --grove-host (u2u) and --as-host
(appservice), or GROVE_BRIDGE_GROVE_HOST / GROVE_BRIDGE_AS_HOST, name the
interface to bind; LAN use needs an explicit interface address (one-box D8).
Any host that resolves to a wildcard (0.0.0.0, ::, 0, 0x0, a name that resolves
to one, ...) is refused at startup unless --allow-all-interfaces (env
GROVE_BRIDGE_ALLOW_ALL_INTERFACES=true) is set, which logs a WARNING each start.
An empty --grove-host / --as-host is refused, not defaulted.

Then copy bridge/registration.yaml to your Synapse config dir and add it to
homeserver.yaml under `app_service_config_files`.
"""

import argparse
import asyncio
import logging
import os
from pathlib import Path

from .app import GroveMatrixBridge
from .binds import BindRefused

_TRUTHY = {"1", "true", "yes", "on"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(name)-22s  %(levelname)s  %(message)s",
)


def _load_env_file(path: Path) -> None:
    """Parse a simple KEY=VALUE env file into os.environ. Ignores comments and blanks."""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            f"Error: {name} is not set.\n"
            f"Add it to your --env-file or set it as an environment variable."
        )
    return value


def main() -> None:
    p = argparse.ArgumentParser(
        description="Grove ↔ Matrix bridge",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--homeserver", required=True, help="Matrix homeserver URL")
    p.add_argument(
        "--hs-name", required=True, help="Homeserver name (e.g. example.com)"
    )
    p.add_argument(
        "--env-file", default=None, help="Path to KEY=VALUE env file for tokens"
    )
    p.add_argument(
        "--grove-port", type=int, default=8551, help="u2u listen port (default 8551)"
    )
    p.add_argument(
        "--as-port", type=int, default=8560, help="AS HTTP server port (default 8560)"
    )
    p.add_argument(
        "--grove-host",
        default=None,
        help="interface the u2u listener binds (env GROVE_BRIDGE_GROVE_HOST; "
        "default 127.0.0.1). LAN use needs an explicit interface address (D8).",
    )
    p.add_argument(
        "--as-host",
        default=None,
        help="interface the AS HTTP server binds (env GROVE_BRIDGE_AS_HOST; "
        "default 127.0.0.1)",
    )
    p.add_argument(
        "--allow-all-interfaces",
        action="store_true",
        default=None,
        help="accept 0.0.0.0 / :: for either host (env "
        "GROVE_BRIDGE_ALLOW_ALL_INTERFACES=true); logs a WARNING on every start",
    )
    p.add_argument("--data-dir", default="~/.willow/bridge", help="State directory")
    args = p.parse_args()

    if args.env_file:
        env_path = Path(args.env_file).expanduser()
        if not env_path.exists():
            raise SystemExit(f"Error: env file not found: {env_path}")
        _load_env_file(env_path)

    as_token = _require_env("GROVE_AS_TOKEN")
    hs_token = _require_env("GROVE_HS_TOKEN")

    # An explicitly passed flag wins even when empty: `--grove-host ""` reaches
    # resolve_bind_host and is refused, never silently replaced by the env or
    # the default. Only an absent flag falls through to the environment.
    grove_host = (
        args.grove_host
        if args.grove_host is not None
        else os.environ.get("GROVE_BRIDGE_GROVE_HOST")
    )
    as_host = (
        args.as_host
        if args.as_host is not None
        else os.environ.get("GROVE_BRIDGE_AS_HOST")
    )
    allow_all = bool(args.allow_all_interfaces) or (
        os.environ.get("GROVE_BRIDGE_ALLOW_ALL_INTERFACES", "").strip().lower()
        in _TRUTHY
    )

    data = Path(args.data_dir).expanduser()
    data.mkdir(parents=True, exist_ok=True)

    try:
        bridge = GroveMatrixBridge(
            homeserver=args.homeserver,
            hs_name=args.hs_name,
            as_token=as_token,
            hs_token=hs_token,
            grove_port=args.grove_port,
            as_port=args.as_port,
            identity_path=data / "identity.json",
            store_path=data / "bridge.db",
            grove_host=grove_host,
            as_host=as_host,
            allow_all_interfaces=allow_all,
        )
    except BindRefused as exc:
        raise SystemExit(f"Error: {exc}") from exc

    print("Grove ↔ Matrix bridge starting")
    print(f"  homeserver  → {args.homeserver}")
    print(f"  AS server   → http://{bridge._as_host}:{args.as_port}")
    print(f"  u2u         → {bridge._grove_host}:{args.grove_port}")
    print(f"  data dir    → {data}")
    print()

    asyncio.run(bridge.run())


if __name__ == "__main__":
    main()
