"""Mint a local test token for the MCP server's dev login (never for production).

The server accepts these only when MCP_DEV_AUTH_SECRET is set, MCP_RESOURCE_URL is on
localhost, and the request comes from this machine (see mcp_server/auth.py, "Local
development login"). The secret stays in your shell; nothing is written to disk.

    python scripts/mcp_dev_token.py --new-secret          # print a fresh secret
    python scripts/mcp_dev_token.py --tier free           # token for a free account
    python scripts/mcp_dev_token.py --tier premium --user alice --hours 8
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from pathlib import Path

import jwt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server.auth import (
    DEV_ISSUER,
    DEV_SECRET_MIN_LENGTH,
    SCOPE_FREE,
    SCOPE_PREMIUM,
)


def mint(secret: str, *, user: str, tier: str, hours: float, audience: str) -> str:
    now = int(time.time())
    scopes = [SCOPE_FREE, SCOPE_PREMIUM] if tier == "premium" else [SCOPE_FREE]
    claims = {
        "sub": f"dev-{user}",
        "email": f"{user}@localhost.test",
        "role": "authenticated",
        "aud": audience,
        "iss": DEV_ISSUER,
        "iat": now,
        "exp": now + int(hours * 3600),
        "app_metadata": {"mcp_scopes": scopes},
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--new-secret", action="store_true", help="print a fresh secret and exit")
    parser.add_argument("--tier", choices=["free", "premium"], default="free")
    parser.add_argument("--user", default="tester", help="becomes sub=dev-<user>")
    parser.add_argument("--hours", type=float, default=8.0, help="lifetime (max 24)")
    args = parser.parse_args()

    if args.new_secret:
        print(secrets.token_urlsafe(48))
        return 0

    secret = os.environ.get("MCP_DEV_AUTH_SECRET", "")
    if len(secret) < DEV_SECRET_MIN_LENGTH:
        print("Set MCP_DEV_AUTH_SECRET first (at least 32 characters; --new-secret makes one).",
              file=sys.stderr)
        return 2
    if not 0 < args.hours <= 24:
        print("--hours must be between 0 and 24.", file=sys.stderr)
        return 2
    # Valid for this one server: the resource URL the server was started with.
    audience = os.environ.get("MCP_RESOURCE_URL", "http://127.0.0.1:8030/mcp")
    print(mint(secret, user=args.user, tier=args.tier, hours=args.hours, audience=audience))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
