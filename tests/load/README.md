# MCP load tests

`mcp_load.js` is a [k6](https://k6.io) script. Each iteration is one `tools/call` from a
weighted mix of tools, with no session (the server is stateless). Thresholds, the release
gate: under 1% failed calls, p95 under 1.5 s per call.

## Locally, against fake upstreams (no FROST, no Supabase)

```bash
# terminal 1: the server, with the contract tests' fakes and 40 ms added per upstream request
python tests/load/serve_fakes.py --port 8031 --latency-ms 40 --users 20 --tokens-file tokens.txt

# terminal 2
k6 run -e MCP_URL=http://127.0.0.1:8031/mcp -e MCP_TOKENS=$(cat tokens.txt) -e PROFILE=load tests/load/mcp_load.js
```

`--users` sets how many distinct tokens to issue. The rate limit is per user, so give k6
one token per virtual user, or the test measures the rate limiter instead of the server.

## Against staging

Use `PROFILE=smoke` or `PROFILE=load` only, with real access tokens. Staging shares FROST
with production; a spike test there loads production's database. Staging also has lower
rate limits (`deploy/staging/mcp-staging.env.example`).

## Results so far (2026-12-07, Windows laptop, fake upstreams)

k6 was not installed on the machine these were made on. The numbers come from a small
Python generator with the same mix, and the k6 script was only syntax-checked. Run k6 on
Linux (staging) before using any of this as a capacity figure.

| Users | Calls/s | p50 | p95 | p99 | Failures |
|---|---|---|---|---|---|
| 5 | 93 | 47 ms | 94 ms | 110 ms | 0 |
| 10 | 83 | 93 ms | 328 ms | 594 ms | 0 |
| 20 | 64 | 171 ms | 1047 ms | 1520 ms | 0 |

- **One process does about 100 calls/s.** In-process, without sockets, a call costs
  about 10 ms of CPU, and that holds from 1 to 50 concurrent calls (94, 105, 102 and 92
  calls/s). About 6 ms of it is the SDK's per-request setup for a stateless request
  (`ping` alone costs 5.8 ms); the rest is the tool, the login check and serialization.
- **Over sockets on Windows, throughput fell as concurrency rose**, and the tail grew
  long. It happens with a tool that never calls an upstream (get_parameters alone: 88
  calls/s at 5 users, 50 at 20). The server code does not degrade in-process, so this
  is the socket path on this machine (uvicorn on the Windows Proactor loop), with the
  load generator on the same machine. Re-measure on Linux.
- **More capacity**: the server is now stateless, so uvicorn can run several worker
  processes (`--workers 2`), or a second container can sit behind Caddy. Each process
  keeps its own caches.
