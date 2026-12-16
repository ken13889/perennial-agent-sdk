"""``python -m perennial_agent.manage serve``: the administration page and API.

Configuration comes from the environment (the database as for every other command):

- ``PERENNIAL_SECRETS_KEY_FILE``: the master key of the vendors' API keys.
- ``PERENNIAL_ADMIN_TOKEN_FILE``: a file holding the bearer token. Without it a new token
  is made at each start and printed with the address.
- ``PERENNIAL_ADMIN_ALLOWED_HOSTS``: comma-separated ``Host`` values to serve, needed
  when listening on another address than this machine's.
- ``PERENNIAL_WEBHOOK_URL``: where notifications are posted.

The Claude accounts appear when the ``claude-code`` extra is installed.
``--accounts-only`` serves just them, without a database.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
from pathlib import Path

from .admin_http import AdminApp
from .config import ClaudeCodeSettings, SDKConfig
from .errors import ConfigurationError
from .platform import Perennial

_LOCAL = {"127.0.0.1", "::1", "localhost"}


def _token() -> str | None:
    path = os.getenv("PERENNIAL_ADMIN_TOKEN_FILE", "").strip()
    if not path:
        return None
    try:
        # utf-8-sig: Windows editors and shells may start the file with a byte order mark.
        token = Path(path).read_text(encoding="utf-8-sig").strip()
    except OSError:
        raise ConfigurationError("The admin token file cannot be read") from None
    if len(token) < 16 or not token.isascii() or not token.isprintable():
        raise ConfigurationError("The admin token is at least 16 printable ASCII characters")
    return token


async def _serve(host: str, port: int, *, claude: bool, platform: bool) -> None:
    import uvicorn

    hosts = tuple(filter(None, (h.strip() for h in
                                os.getenv("PERENNIAL_ADMIN_ALLOWED_HOSTS", "").split(","))))
    if host not in _LOCAL and not hosts:
        raise ConfigurationError("Listening beyond this machine needs PERENNIAL_ADMIN_ALLOWED_HOSTS")
    token = _token()
    webhook = os.getenv("PERENNIAL_WEBHOOK_URL", "").strip() or None
    accounts = None
    if claude and importlib.util.find_spec("claude_agent_sdk") is not None:
        from .claude_service import ClaudeAccountsService
        accounts = ClaudeAccountsService(ClaudeCodeSettings(), webhook_url=webhook)
    opened = Perennial(SDKConfig.from_env(), webhook_url=webhook) if platform else None
    async with opened or contextlib.nullcontext():
        app = AdminApp(opened, accounts, token=token, allowed_hosts=hosts)
        shown = f"http://127.0.0.1:{port}/"
        # A token from a file is the operator's: it is not written to the logs.
        print(f"Open {shown}#token={app.token}" if token is None
              else f"Listening on {host}:{port}; open the page with #token=<your token>", flush=True)
        await uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                            proxy_headers=False)).serve()


USAGE = ("usage: python -m perennial_agent.manage serve [--host HOST] [--port PORT] "
         "[--no-claude | --accounts-only]")


def _options(arguments: list[str]) -> tuple[str, int, bool, bool] | None:
    """(host, port, no_claude, accounts_only), or ``None`` for anything else."""
    host, port, flags = "127.0.0.1", "8766", set[str]()
    rest = list(arguments)
    while rest:
        name = rest.pop(0)
        if name in ("--no-claude", "--accounts-only"):
            flags.add(name)
        elif name == "--host" and rest:
            host = rest.pop(0)
        elif name == "--port" and rest:
            port = rest.pop(0)
        else:
            return None
    if len(flags) > 1 or not port.isdecimal() or not 0 < int(port) < 65536:
        return None
    return host, int(port), "--no-claude" in flags, "--accounts-only" in flags


def serve_command(arguments: list[str]) -> int:
    if arguments in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    options = _options(arguments)
    if options is None:
        print(USAGE)
        return 2
    host, port, no_claude, accounts_only = options
    if importlib.util.find_spec("uvicorn") is None:
        print("serve needs uvicorn: pip install 'perennial-agent-sdk[responses]'")
        return 1
    if accounts_only and importlib.util.find_spec("claude_agent_sdk") is None:
        print("--accounts-only needs the extra: pip install 'perennial-agent-sdk[claude-code]'")
        return 1
    asyncio.run(_serve(host, port, claude=not no_claude, platform=not accounts_only))
    return 0
