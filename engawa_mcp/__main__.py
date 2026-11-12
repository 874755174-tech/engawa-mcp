"""CLI entry point.

    engawa-mcp              # stdio transport (Claude Code / Claude Desktop)
    engawa-mcp --http       # streamable-http on ENGAWA_HOST:ENGAWA_PORT (/mcp)
    engawa-mcp --check      # offline self-check (tool registry + local almanac)
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime


def _check() -> int:
    """Offline smoke: the tool registry loads and the almanac computes.
    No network, no key, exits non-zero on failure."""
    import inspect

    from . import config, sky
    from .server import mcp

    tools = mcp.list_tools()
    if inspect.iscoroutine(tools):
        tools = asyncio.run(tools)
    names = sorted(t.name for t in tools)
    today = datetime.now(config.local_tz()).date()
    almanac = sky.compute(today)
    print(f"engawa-mcp: {len(names)} tools registered: {', '.join(names)}")
    print(f"sky check ({today}, lat={config.LAT} lon={config.LON}): "
          f"{almanac['moon_phase']} {almanac['moon_illumination']}, "
          f"sunset {almanac['sunset']}")
    return 0 if len(names) == 15 else 1


def _serve_http(mcp, config) -> None:
    """Serve streamable-http, optionally gated by ENGAWA_TOKEN.

    engawa ships no authentication of its own. For a public endpoint we bolt
    a tiny pure-ASGI middleware in front of the MCP app: every request must
    carry `Authorization: Bearer <ENGAWA_TOKEN>` or it gets a 401. The gate
    only reads the header and never touches the response body, so it is safe
    for the streamable-http SSE responses. When ENGAWA_TOKEN is empty the
    endpoint stays open — acceptable on localhost, never on the internet.
    """
    import uvicorn
    from starlette.responses import JSONResponse

    app = mcp.streamable_http_app(streamable_http_path="/mcp",
                                  host=config.HOST)

    token = config.ENGAWA_TOKEN
    if token:
        class _BearerGate:
            def __init__(self, app, token):
                self.app = app
                self.token = token

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http":
                    headers = dict(scope.get("headers") or [])
                    auth = headers.get(b"authorization", b"").decode(
                        "latin-1", "ignore")
                    if auth != f"Bearer {self.token}":
                        resp = JSONResponse({"error": "unauthorized"},
                                            status_code=401)
                        await resp(scope, receive, send)
                        return
                await self.app(scope, receive, send)

        app = _BearerGate(app, token)

    uvicorn.run(app, host=config.HOST, port=config.PORT)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engawa-mcp", description=__doc__)
    parser.add_argument("--http", action="store_true",
                        help="serve streamable-http instead of stdio")
    parser.add_argument("--check", action="store_true",
                        help="offline self-check, then exit")
    args = parser.parse_args(argv)

    if args.check:
        return _check()

    # httpx logs every request URL at INFO; in stdio mode the host captures
    # stderr to disk, so that would write a browsing trail — off-message for a
    # tool whose whole point is "no history". Quiet it at run time only, never
    # at import (a library shouldn't reconfigure someone else's logging).
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from . import config
    from .server import mcp
    if args.http:
        _serve_http(mcp, config)
    else:
        mcp.run()  # stdio
    return 0


if __name__ == "__main__":
    sys.exit(main())
