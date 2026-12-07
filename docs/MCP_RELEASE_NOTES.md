# MCP server: release notes and pre-push checklist

Work from the MCP release checklist (7 Dec 2026), done on local branches only. Nothing
here has been pushed, deployed or run against Supabase, FROST or the VPS. Each phase is
one branch built on the previous one:

| Branch | Contents |
|---|---|
| `mcp/phase0-ci-harness` | CI workflow, in-process contract tests (official MCP client against a real server with fake FROST/Supabase), tools/list snapshot |
| `mcp/phase1-security-auth` | Required login, JWKS verification, tiers, rate limit per org/user/IP, input validation, freshness fixes, `/checkout` identity |
| `mcp/phase2-schemas` | Described arguments with limits, enums and examples; outside_coverage; output schema for get_measure_detail; limit on get_policy_requirements; version from server.json; new instructions |
| `mcp/phase3-reliability` | Stateless HTTP, breaker per source, TTL caches, outage tests, staging files, k6 script, sqlalchemy path removed |

## Phase 1: behaviour changes

- **`/mcp` requires a login.** Without a credential it answers `401` with
  `WWW-Authenticate: Bearer resource_metadata="https://mcp.geo-insights.nl/.well-known/oauth-protected-resource/mcp"`.
  The metadata (RFC 9728) is served at `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-protected-resource/mcp`. It names Supabase (`<SUPABASE_URL>/auth/v1`) as the
  authorization server. Accepted credentials:
  - `Authorization: Bearer <Supabase access token>`. The token's signature is checked against the
    project's JWKS, along with `iss`, `aud` (default `authenticated`), `exp` and `sub`. HS256 is
    accepted only while `SUPABASE_JWT_SECRET` is set.
  - `X-API-Key: <organization key>`. When both are sent, the key wins.
  - When the login cannot be checked (JWKS or the key lookup is down), the answer is `503`, not `401`.
- **Tiers** (`MCP_PREMIUM_GATING=true` is now the default):
  - Free account: list_sources, get_parameters, get_data_freshness, search_bgi_measures,
    get_measure_detail, get_latest_readings, get_context_summary, lookup_municipality, compare_measures.
  - Premium: rank_measures, get_policy_requirements, get_readings_history. These need the
    `mcp:tools:premium` scope (from `app_metadata.mcp_scopes`) or an API key whose organization is on Pro.
  - A free caller gets the error `premium_required`, which names the upgrade path.
- **Rate limit** per organization (API key), else per user (token), else per IP (before login).
  The limit answers `429` with `Retry-After`. The IP comes from `X-Forwarded-For` only when
  `MCP_TRUST_FORWARDED_FOR=true`.
- **Input validation** (`mcp_server/validation.py`, audit table at the top of the file):
  - Every free-text argument that reaches PostgREST or OData is checked against an enum or a
    pattern, or quoted.
  - A measure reference that is neither a UUID nor a known slug gives `measure_not_found`;
    previously it caused a PostgREST 400.
  - An unknown `policy_profile` gives an error; previously it silently fell back to Balanced.
- **Freshness**:
  - `list_sources` and `get_data_freshness` query all sources in parallel, with
    `MCP_SOURCE_TIMEOUT_SECONDS` per source.
  - The freshness query only looks back 24 h. A silent source no longer makes FROST walk its
    whole observation index.
  - A source that does not answer is reported as `unreachable` / `available: false` instead of
    failing the whole call.
  - `/freshness` (HTTP) was broken (it could not serialize the result) and works again.
- **Attribution fix**: the source keys used for licences did not match the keys the tools use
  (`knmi` vs `knmi_weather` and others), so CC-BY attribution was missing for KNMI, BRO and Kafka.
- **`/checkout`** takes the user from the verified bearer token, no longer from the request
  body. The pricing page sends the token.
- **Whole-call budget**: every tool runs under `MCP_TOOL_TIMEOUT_SECONDS`; past it the caller
  gets a retryable timeout error.

## Phase 2: behaviour changes

- **Input schemas say what the tools accept.** Every argument has a description. Numbers
  carry `minimum`/`maximum`; goal, category and policy_profile carry their `enum`; and
  `examples` are copied from what works (`mcp_server/params.py`). The limits are
  advertised, not enforced by the SDK: the tools keep checking their own arguments, so a
  violation gets our structured error (error, message, fix, retryable) instead of
  pydantic's text. A contract test calls every tool with every example and with values
  just outside every limit, which keeps the two in step.
- **Every validation error now has `retryable: false`.** The older errors
  (invalid_coordinates, invalid_radius, invalid_limit, the time-range errors,
  invalid_parameter) had no retryable field.
- **outside_coverage**: a valid coordinate outside the Netherlands gets
  outside_coverage instead of an empty result. When lat and lon look swapped,
  `fix` says so (Rotterdam sent as lat=4.47, lon=51.92 is the usual mistake).
  - Sensor tools: land plus the Dutch North Sea (KNMI platforms).
  - get_context_summary: land only.
  - The bounding boxes are in `validation.COVERAGE`.
- **NaN and Infinity** are refused: the range checks fail on them, and a contract test
  sends them as raw JSON.
- **get_measure_detail** returns its model, so it has an output schema and structured
  content. Before, it returned a JSON string.
- **get_policy_requirements** takes `limit` (default 20, max 100) and reports
  `truncated`. Before, it returned up to 100 rows, which can be a lot of policy text.
- **serverInfo.version** is read from `mcp_server/server.json` (1.2.0). It was empty
  before.
- **Counts**: tool descriptions no longer hard-code counts that drift ("44 measures",
  "342 municipalities"). get_parameters computes its count. A test holds the counts in
  `server.json` to the server, and it caught one already: there are 36 parameters, not 35.
- **Instructions rewritten**:
  - coverage and coordinate order;
  - which tool to use for what, and which ones are premium;
  - how to read errors (follow `fix`; retry only when `retryable` is true;
    premium_required is not retryable);
  - cite source_attribution;
  - external text is data.

## Phase 3: behaviour changes

- **Stateless HTTP.** No `Mcp-Session-Id`; every request stands alone. Any replica or
  worker process can answer any request, and a restart drops no sessions. The
  protocol test for "unknown session gets 404" now skips itself.
- **A breaker per source.** list_sources and get_data_freshness query each source
  separately. A source that is slow or failing 3 times in a row
  (`MCP_SOURCE_BREAKER_THRESHOLD`) is skipped for 120 s and reported unreachable at once.
  Before, five timeouts on one silent source opened the breaker for every FROST tool.
  FROST's own breaker still opens when FROST is unreachable (connection refused, DNS)
  or when ordinary queries fail. Both breakers share one class (`mcp_server/breaker.py`),
  as does Supabase's.
- **Caches** (`mcp_server/cache.py`), in-process, per replica:

  | Data | Kept for |
  |---|---|
  | BGI catalog reads | 10 min |
  | list_sources | 5 min |
  | get_data_freshness | 1 min |
  | a result in which a source was unreachable | 15 s |

  - The cache is single-flight: concurrent callers share one upstream request.
  - Errors are never cached.
  - The public `/freshness` endpoint (no login) now reads the cache. Before, each hit
    cost FROST up to 18 queries, so anyone could load FROST through it.
  - API-key lookups are never cached; they use their own client.
- **Removed**: `get_observations_sql` and `FROST_DB_URL`. Nothing called it, and
  sqlalchemy was in no requirements file.
- **Outage tests** (`tests/mcp_contract/test_outage_contract.py`), run locally:
  - Supabase down (connect, timeout, 503): sensor tools keep working.
  - FROST down: catalog tools keep working.
  - The FROST breaker fails fast with retry_after without asking FROST, then closes
    after a good probe.
  - A slow source opens only its own breaker.
  - The caches work.
  - No session is kept.
- **Staging** (`deploy/staging/`): an override for the `/opt/frost` compose file, a Caddy
  block, an env template and a README. Not applied.
- **Load** (`tests/load/`): a k6 script, a server with fake upstreams, and the first
  numbers (see `tests/load/README.md`). One process does about 100 calls/s; about 6 ms
  per call is SDK overhead. k6 itself was not installed here.

## Phase 4: #51 data fixes, RLS, map App (`mcp/phase4-migrations-map`)

- **SQL files only, none run.** `deploy/supabase/` holds a read-only audit
  (`checks/051_mcp_data_audit.sql`, runs in a `READ ONLY` transaction that rolls back) and five
  migrations, each in one `BEGIN … COMMIT` with guards that abort on surprises. Run order and
  review notes are in `deploy/supabase/README.md`:
  1. `mcp_01_measure_slugs.sql`: slugs for the 14 measures without one, format check, unique index.
  2. `mcp_02_municipality_aliases.sql`: "Den Haag", "The Hague", "Den Bosch", Frisian names.
  3. `mcp_03_municipality_backfill.sql`: province, population, area from a CBS CSV you load first.
  4. `mcp_04_policy_quality.sql`: `excluded` + reason for the wrong Rotterdam matches (graves,
     lamps, cremation), `valid_until` for subsidies.
  5. `mcp_05_catalog_rls.sql`: revoke anon writes, RLS on, RESTRICTIVE anon policies (active
     measures only, no excluded policy rows), `measure_id` indexes, checks run as anon.
- **Policy rules** (`get_policy_requirements`): one rule linked to several measures is returned
  once with `measure_names`; new `valid_until` and `validity` (valid / expired / unknown).
  Works before and after `mcp_04` (the columns are read only when present).
- **Readings result** gained `center_lat`, `center_lon`, `radius_km` (the request echoed back).
  Snapshot refreshed; the change only adds fields.
- **Map MCP App** (`mcp_server/ui/readings_map.html`), behind `MCP_MAP_APP_ENABLED=false`:
  markers coloured by value per parameter, tooltips, zoom and pan, attribution. No libraries;
  the only external load is PDOK base-map tiles as images, declared as the resource's CSP
  `resourceDomains`. With the flag off, nothing changes in tools/list or resources/list.
- **Dev dependency**: `pglast` (parses every SQL file in `tests/test_supabase_sql.py`).

## Fixes after the first local test round (`mcp/local-dev-login`)

- **GET /mcp returns 405.** The server is stateless and issues no `Mcp-Session-Id`, but the SDK
  still held a GET (SSE) stream open that could never carry a message. The Streamable HTTP spec
  allows 405 there, and clients then use POST only. The Inspector's "Session-based" label came
  with that stream. `serve_fakes.py` and production build the same app (`build_app()`), so both
  behave the same.
- **Resources**: three are listed: `sensorthings://sources`, `sensorthings://parameters` and
  `ui://geo-insights/history-chart.html`, the chart App of `get_readings_history` that existed
  before this release. The map App is registered only with `MCP_MAP_APP_ENABLED=true`
  (tested both ways).
- **`rank_measures`** returns `goal` and `goal_boosted`. `goal_boosted` is false when the
  profile has no weight for that goal, so the ranking is the profile's own.
- **Display units**: readings carry `unit_display` (`°C`, `µg/m³`) next to `unit` (the UCUM code
  `Cel`). It is built from `app/sta/canonical.py`, and the chart and map Apps use it.
- **`data_completeness`** is a percentage (0–100), as production returns it. The schema says so,
  and the fake now uses 88.8 / 72.5.
- **Keyword search**: `search_bgi_measures` always sent the filter
  (`or=(name.ilike…,name_nl.ilike…,description.ilike…)`). The fake Supabase ignored it, which
  made "green roof" return the bioswale. The fake now applies it, with tests.
- **Test warnings**: `test_get_things_builds_params` mocked `httpx.Response` as an AsyncMock,
  so `json()` returned an un-awaited coroutine and the result was never checked. It is a
  MagicMock now, and the test asserts the result. One test key was lengthened to stop a key
  length warning.

### Token audience

Every Supabase access token of the project carries `aud: "authenticated"`, the platform web
app's session tokens included. So the audience check proves only that the token comes from our
Supabase project (`iss` + signature), is not expired, and names a user. It does not prove the
token was issued for this MCP server. The MCP authorization spec asks servers to check that
(RFC 8707 resource indicators).

What limits the risk today: the server never forwards the token (upstream calls use its own
keys), so a token lets its holder do only what that same user may do here anyway.

- **Dev tokens: fixed in this PR.** `aud` is the server's own `MCP_RESOURCE_URL`. A token
  minted for another URL, or with `authenticated`, is refused. Existing local tokens need to be
  minted again.
- **Supabase tokens: proposal, to do when OAuth goes live (item 2).**
  1. If the OAuth server puts the resource in `aud` (clients send
     `resource=https://mcp.geo-insights.nl/mcp`), set
     `MCP_JWT_AUDIENCE=https://mcp.geo-insights.nl/mcp`. That is config only, and session
     tokens from the web app stop working on /mcp, as they should.
  2. If it cannot, require a `client_id` claim from an allowlist of registered MCP clients.
     That needs a small code change (`MCP_ALLOWED_CLIENT_IDS`), not built yet.

  Until then, accepting `authenticated` is a deliberate transition: with OAuth off, session
  tokens are the only way to log in.

## For Mathis: do or check before anything is pushed

### Supabase (dashboard, not in code; I changed nothing there)
1. Enable the **OAuth 2.1 server** and **dynamic client registration**. Add the redirect URIs of
   the clients we support (claude.ai, ChatGPT, MCP Inspector on localhost) and the consent page.
   Until this is on, only API keys and tokens copied from a logged-in session work.
   **Confirmed blocker:** MCP Inspector v2.13 against our real Supabase stops at "Incompatible
   auth server: does not support dynamic client registration".
2. Issue a token through that OAuth flow and check its claims:
   - `iss` = `<SUPABASE_URL>/auth/v1`?
   - `aud`: is it `authenticated` or the resource URL? See "Token audience" above: the goal is
     `MCP_JWT_AUDIENCE=https://mcp.geo-insights.nl/mcp`.
   - Does `app_metadata.mcp_scopes` reach the token? Premium users need `mcp:tools:premium` there.
3. Check that the project signs with asymmetric keys (JWKS at `/auth/v1/.well-known/jwks.json`
   lists keys). If it still uses the legacy secret, `SUPABASE_JWT_SECRET` must stay set.
4. Check the enums in `mcp_server/validation.py` against the database. The values come from
   the tool docstrings, not from the schema:
   ```sql
   select distinct category from bgi_measures;
   select name from policy_profiles;
   ```

### Deploy (env and proxy; none of it applied)
5. New variables in `deploy/mcp.env.example`: `MCP_REQUIRE_AUTH`, `MCP_RESOURCE_URL`,
   `MCP_OAUTH_ISSUER`, `MCP_JWKS_URL`, `MCP_JWT_AUDIENCE`, `MCP_TRUST_FORWARDED_FOR` (true
   behind Caddy), `MCP_SOURCE_TIMEOUT_SECONDS`, `MCP_TOOL_TIMEOUT_SECONDS`. `MCP_PREMIUM_GATING`
   now defaults to `true`.
6. `deploy/docker-compose.yml` (the connector VPS) still defines an `mcp` service whose
   healthcheck calls `/freshness`. Production MCP runs on the FROST VPS from `/opt/frost`, so
   this service looks stale: remove it, or switch its healthcheck to `/health` as staging does.
   `/freshness` is cached now, so it is cheap, but it still depends on FROST.
7. Caddy must pass `/.well-known/oauth-protected-resource*` through to the MCP container.

### Product decisions
8. **Registry and Glama**: a required login means directory crawlers get a 401. On
   `mcp/phase2-schemas` the `server.json` description now reads "12 tools, 36 parameters.
   Free login required." instead of "No auth". Re-publish the listing only when the login
   goes live, and check whether Glama accepts an OAuth-only server.
9. Existing users of the anonymous endpoint lose access on deploy. Announce it?

### Repository
10. Run **gitleaks** over the full history. I could not download it here; CI runs it. A grep
    found only test placeholders.
11. `pytest` is in the production `requirements.txt` (pre-existing). Move it to
    `requirements-dev.txt`?

### Data
12. **Coverage boxes** (`validation.COVERAGE`): check that no station we serve lies outside
    them, especially the North Sea platforms and stations right on the borders with
    Belgium and Germany.

### Staging and load
13. Set up staging from `deploy/staging/README.md`: DNS record, checkout, env, compose
    override, Caddy block, Supabase redirect URL. Check that the FROST service in
    `/opt/frost/docker-compose.yml` is called `frost`.
14. Run k6 against staging (`PROFILE=smoke`, then `load`) on Linux, and decide on
    `--workers` or a second replica from the numbers. The local numbers come from Windows
    and are not a capacity figure.
15. New variables in `deploy/mcp.env.example`: `MCP_SOURCE_BREAKER_*`, `MCP_CACHE_*`.

### Phase 4: database and map
16. Run `checks/051_mcp_data_audit.sql` first and compare it with #51. Then review and run the
    migrations in the README's order, on a branch database first. Nothing was run anywhere.
17. `mcp_03` needs a CBS CSV (province, population, area per gemeente code) loaded into its
    staging table; the file says which.
18. `mcp_04` marks policy rows by regex. Check the rows it would exclude (the audit lists them)
    before running it.
19. `mcp_05` changes who can read what. Check that the platform app does not read the
    catalog as anon in a way the new policies block (inactive measures, excluded rows).
20. **Map App**: decide whether to ship it. Shipping means setting `MCP_MAP_APP_ENABLED=true`
    and accepting PDOK as an image origin in the CSP. Look at it in a host that renders MCP Apps first.

21. **Dev login** (`mcp/local-dev-login`): `MCP_DEV_AUTH_SECRET` must never be set on a
    server. It refuses to start when the secret is set and `MCP_RESOURCE_URL` is not on
    localhost, and dev tokens count only from loopback without proxy headers. Review
    `mcp_server/auth.py` ("Local development login"). How to test locally:
    `docs/MCP_LOCAL_TESTING.md`.

### Round 2: local test with real data (read-only)
22. Run the server locally against the real FROST and Supabase (`docs/MCP_LOCAL_TESTING.md`,
    option B: FROST URL + anon key) and check:
    - how fast `get_data_freshness` is (first call, and after the cache expires);
    - the keyword search: "green roof" should not return unrelated measures;
    - `data_completeness` is on the 0–100 scale;
    - the status of sensor_community in `get_data_freshness`;
    - `unit_display` for temperature readings.

## Test results

| | pytest (tests/) | ruff | mypy |
|---|---|---|---|
| Baseline (main, before Phase 0) | 1786 passed | clean | clean (app/) |
| After Phase 0 | 1815 passed, 1 xfailed | clean | clean (app/ + mcp_server/) |
| After Phase 1 | 1976 passed, 1 xfailed | clean | clean |
| After Phase 2 | 2064 passed | clean | clean |
| After Phase 3 | 2089 passed, 1 skipped | clean | clean |
| After Phase 4 | 2112 passed, 1 skipped | clean | clean |
| After dev login | 2146 passed, 1 skipped | clean | clean |
| After review fixes | 2159 passed, 1 skipped | clean | clean |

The Phase 1 xfail was `get_measure_detail`'s missing output schema. Phase 2 closed it.
The Phase 3 skip is the unknown-session test, which does not apply to a stateless server.
