# Testing the MCP server locally

Everything here runs on your machine. Nothing is pushed or deployed, and nothing writes to a
remote database. Commands are for PowerShell, run from the repository root.

## 1. Branch, install, test suite

```powershell
cd C:\Users\Iust\OneDrive\Documenten\geo-insights\sensorthings-testbed-connector
git status --short                      # should print nothing
git switch mcp/local-dev-login          # phase 0-4 + the dev login; each branch builds on the previous
.\.venv\Scripts\Activate.ps1            # the server needs Python 3.12; the python on PATH is 3.11
python --version                        # Python 3.12.x
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q              # expect: 2146 passed, 1 skipped, 63 deselected
python -m ruff check app/ tests/ scripts/ mcp_server/
python -m mypy app/ mcp_server/
```

If `.venv` does not exist: `py -3.12 -m venv .venv` (or `uv venv --python 3.12`), then
activate it and install as above.

The tools/list snapshot was refreshed in Phase 4 (`fccbf36`, output fields added only). To
check that refreshing again changes nothing, then re-run the contract tests:

```powershell
$env:MCP_UPDATE_SNAPSHOTS = "1"; python -m pytest tests/mcp_contract -q; Remove-Item Env:MCP_UPDATE_SNAPSHOTS
git status --short tests/snapshots      # should print nothing
python -m pytest tests/mcp_contract -q  # expect: all passed, 1 skipped
git diff main mcp/phase4-migrations-map --stat -- tests/snapshots   # what changed in the snapshot since main
```

## 2. Start the server

### Login for local runs (dev tokens)

While Supabase's OAuth server is off, a local run logs in with a test token signed by a
secret that exists only in your terminal session:

- `MCP_DEV_AUTH_SECRET` switches it on. It has no default and is not in any file in the repo.
- The server **refuses to start** when that secret is set and `MCP_RESOURCE_URL` is not on
  localhost. Production's URL is `https://mcp.geo-insights.nl/mcp`, which is also the default.
- A dev token counts only on a request from `127.0.0.1`/`::1` with a localhost `Host`
  header and no proxy headers (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`). Behind Caddy that
  never holds, even if the secret were set by mistake.
- `/checkout` and every path that cannot see the client address refuse dev tokens.
- Tokens use their own issuer (`urn:geo-insights:mcp:local-dev`), so the dev secret cannot
  sign a token that passes as a Supabase login.

Code: `mcp_server/auth.py`, "Local development login". Token script:
`scripts/mcp_dev_token.py`. Tests: `tests/test_mcp_dev_auth.py`.

### Option A, fake data (offline; the test script in section 5 assumes this)

Terminal 1:

```powershell
.\.venv\Scripts\Activate.ps1
$env:MCP_DEV_AUTH_SECRET = python scripts/mcp_dev_token.py --new-secret
$env:MCP_RESOURCE_URL = "http://127.0.0.1:8030/mcp"
$env:FREE = python scripts/mcp_dev_token.py --tier free          # valid 8 hours
$env:PREMIUM = python scripts/mcp_dev_token.py --tier premium
"FREE=$env:FREE"; "PREMIUM=$env:PREMIUM"                          # copy these
python tests/load/serve_fakes.py --port 8030 --latency-ms 0 --users 1
```

You should see the warning `MCP_DEV_AUTH_SECRET is set: local test tokens are accepted from
this machine`. The `MCP_TOKENS=` line it prints is a token for the fake Supabase. You
can ignore it. The fakes answer inside the process, and nothing leaves the machine.

### Option B, real data (read-only)

The same terminal setup, then:

```powershell
$env:FROST_BASE_URL = "<public FROST URL>/FROST-Server/v1.1"   # production uses http://frost:8080/... inside Docker
$env:SUPABASE_ANON_KEY = "<anon key>"                          # the public key; never the service-role key
python -m uvicorn mcp_server.server:app --host 127.0.0.1 --port 8030
```

This mode only reads: FROST over GET, and Supabase through the anon key (selects and
read-only functions). Leave `STRIPE_*` unset so `/checkout` does not exist.
`mcp_server/config.py` loads a `.env` from the current directory, so check that you don't have
one with production values. I have not run this option.

**URLs:** `http://127.0.0.1:8030/mcp` (anonymous allowed, a token optional) and
`http://127.0.0.1:8030/mcp/premium` (a token required). Also `/health`, `/freshness` and
`/.well-known/oauth-protected-resource/mcp/premium`.

Tokens die when you restart with a new secret. A token is also bound to the
`MCP_RESOURCE_URL` it was minted with (its `aud`), so mint tokens after setting that variable.

**Check the refusal:**

```powershell
Remove-Item Env:MCP_RESOURCE_URL
python -m uvicorn mcp_server.server:app --host 127.0.0.1 --port 8030
# -> DevAuthConfigError: MCP_DEV_AUTH_SECRET is set, but MCP_RESOURCE_URL (https://mcp.geo-insights.nl/mcp) is not on localhost
```

## 3. Connecting clients

### MCP Inspector

```powershell
npx @modelcontextprotocol/inspector
```

In the browser tab it opens:
1. Set Transport Type to **Streamable HTTP** and the URL to `http://127.0.0.1:8030/mcp`.
2. Under **Authentication** (or **Custom Headers** in newer versions), set header name
   `Authorization` and value `Bearer <FREE or PREMIUM token>`.
3. Click **Connect**, then use **Tools → List Tools**.

To switch tiers, change the token and reconnect. If a fresh token gives 401 `invalid_token`,
the Inspector's proxy is adding a forwarding header. Pick connection type **Direct** in that
case.

CLI form (recent Inspector versions):

```powershell
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8030/mcp --transport http `
  --header "Authorization: Bearer $env:FREE" --method tools/list
```

### Claude Code

```powershell
claude mcp add --transport http geo-insights-local http://127.0.0.1:8030/mcp --header "Authorization: Bearer $env:PREMIUM"
```

- This uses the default local scope, which stores the token in your user config
  (`~/.claude.json`), not in the repo. Don't use `--scope project`: that writes `.mcp.json`
  into the repo, and `.mcp.json` is not gitignored.
- Start Claude Code and run `/mcp` to see whether it is connected.
- When the token expires or the server restarts with a new secret, run
  `claude mcp remove geo-insights-local` and add it again.

### Raw check without a client (200 on /mcp, 401 on /mcp/premium)

```powershell
$h = @{ Accept = "application/json, text/event-stream" }
$body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"raw","version":"0"}}}'
(Invoke-WebRequest http://127.0.0.1:8030/mcp -Method Post -ContentType application/json -Headers $h -Body $body).StatusCode
try { Invoke-WebRequest http://127.0.0.1:8030/mcp/premium -Method Post -ContentType application/json -Headers $h -Body $body }
catch { $_.Exception.Response.StatusCode; $_.Exception.Response.Headers["WWW-Authenticate"] }
```

## 4. Manual test script (fake data, Option A)

Use the Inspector's Tools tab with the token named in the "Token" column. All results
below were checked against the fake server on 2026-12-07. For `start`, use yesterday's
date.

| # | Token | Call | What you should see |
|---|---|---|---|
| 1 | none | Connect to `/mcp/premium`, or the raw check above | **401** `unauthorized`, header `WWW-Authenticate: Bearer resource_metadata="http://127.0.0.1:8030/.well-known/oauth-protected-resource/mcp/premium", scope="mcp:tools:free"` |
| 1a | none | Connect to `/mcp`, `get_parameters` `{}`, then `rank_measures` `{"gemeente_code":"GM0599"}` | Connects; the parameter list; then `premium_required` with `login_url: "http://127.0.0.1:8030/mcp/premium"` |
| 2 | `Bearer junk` | Connect to `/mcp` and to `/mcp/premium` | **401** on both, header has `error="invalid_token"`; only the premium one names `resource_metadata` |
| 3 | FREE | List Tools | 12 tools |
| 4 | FREE | `get_data_freshness` `{}` | luchtmeetnet and knmi_weather `fresh`, sensor_community `offline`, the other sources `no_data` |
| 5 | FREE | `get_latest_readings` `{"lat":51.93,"lon":4.45,"radius_km":5}` | Readings nearest first, Rotterdam-Statenweg first, each with `source_attribution` and `unit_display` (`µg/m³`); plus `center_lat`, `center_lon` and `radius_km` |
| 6 | FREE | `get_latest_readings` `{"lat":4.45,"lon":51.93}` | Error `outside_coverage`, fix: "lat and lon look swapped: try lat=51.93, lon=4.45" |
| 7 | FREE | `get_latest_readings` `{"lat":51.93,"lon":4.45,"radius_km":500}` | Error `invalid_radius`, "at most 50 km" |
| 8 | FREE | `get_latest_readings` `{"lat":51.93,"lon":4.45,"parameter":"unobtainium"}` | Error `invalid_parameter` with `valid_values` |
| 9 | FREE | `search_bgi_measures` `{"keyword":"green roof"}` | Only "Extensive green roof", slug `extensive-green-roof` |
| 10 | FREE | `get_measure_detail` `{"measure_id_or_slug":"does-not-exist"}` | Error `measure_not_found` |
| 11 | FREE | `compare_measures` `{"measure_slugs":["extensive-green-roof"]}` | Error `invalid_input`: a comparison needs 2 to 5 slugs |
| 12 | FREE | `lookup_municipality` `{"name":"%"}` | Error `invalid_name` (no wildcards) |
| 13 | FREE | `rank_measures` `{"gemeente_code":"GM0599","goal":"heat"}` | Error `premium_required`, with `required_scope: mcp:tools:premium` |
| 14 | PREMIUM | the same call as 13 | A ranked list for Rotterdam, rank 1 "Extensive green roof", with `goal: "heat"` and `goal_boosted: true` |
| 15 | PREMIUM | `get_policy_requirements` `{"gemeente_code_or_name":"Rotterdam"}` | A subsidy rule with `measure_names`, `valid_until` and `validity` |
| 16 | PREMIUM | `get_readings_history` `{"lat":51.93,"lon":4.45,"parameter":"pm25","start":"<yesterday>T00:00:00Z"}` | Rotterdam-Statenweg with its readings in time order. With `start` 2026-10-01: error `time_window_too_large` |

Extra checks:
- **Proxy spoof.** Add the header `X-Forwarded-For: 1.2.3.4` next to a valid token. You should get 401.
- **"Den Haag".** `lookup_municipality` `{"name":"Den Haag"}` returns nothing in the fakes. On
  the real database `mcp_02_municipality_aliases.sql` has run (12-07), so it should work there.
- **Session vs OAuth tokens.** Dev tokens count as logins on both endpoints. The rule that a
  Supabase session token works on `/mcp` but not on `/mcp/premium` is covered by the
  contract tests (`tests/mcp_contract/test_auth_contract.py`), not by this script.
- **Map App.** Restart with `$env:MCP_MAP_APP_ENABLED = "true"`. `get_latest_readings` then
  carries `_meta.ui.resourceUri`. The map renders only in hosts that support MCP Apps; the
  Inspector shows the resource under Resources.
