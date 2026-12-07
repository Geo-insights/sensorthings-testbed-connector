"""Run the MCP server locally against the fake FROST and Supabase, for load tests.

The same fakes the contract tests use (tests/mcp_contract/mcp_fakes.py), with an added
latency per upstream request, so the numbers reflect the server rather than a real
FROST. Prints the tokens to pass to k6 as MCP_TOKENS.

    python tests/load/serve_fakes.py --port 8031 --latency-ms 40 --users 20

No network access beyond 127.0.0.1: the fakes answer in-process.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8031)
    parser.add_argument("--latency-ms", type=float, default=40.0, help="added to every fake upstream request")
    parser.add_argument("--users", type=int, default=20, help="distinct user tokens to print")
    parser.add_argument("--premium", action="store_true", help="tokens with the premium scope")
    parser.add_argument("--tokens-file", type=Path, help="also write the tokens here, comma separated")
    args = parser.parse_args()

    # Settings are read at import: set them before the server is imported.
    os.environ.setdefault("MCP_RATE_LIMIT_AUTHENTICATED_RPM", "100000")
    os.environ.setdefault("MCP_RATE_LIMIT_RPM", "100000")
    sys.path[:0] = [str(ROOT), str(ROOT / "tests" / "mcp_contract")]

    import mcp_fakes
    import uvicorn
    from conftest import install_fakes

    from mcp_server import server

    frost, supabase = install_fakes()
    for upstream in (frost, supabase):
        upstream.delays.append(("", args.latency_ms / 1000))

    tokens = [mcp_fakes.issue_token(f"load-user-{i}", premium=args.premium) for i in range(args.users)]
    joined = ",".join(tokens)
    if args.tokens_file:
        args.tokens_file.write_text(joined, encoding="utf-8")
    print(f"MCP_URL=http://127.0.0.1:{args.port}/mcp")
    print(f"MCP_TOKENS={joined}", flush=True)

    uvicorn.run(server.build_app(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
