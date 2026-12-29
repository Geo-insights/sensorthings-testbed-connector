# MCP server: release notes and pre-push checklist

Work from the MCP release checklist (7 Dec 2026). It is draft PR #52, rebased on `main` on
8 Dec 2026; nothing here has been deployed or run against Supabase, FROST or the VPS. The
phases below were built as one branch each; the PR carries them all, plus the commits
under "After the #52 review", which change the login model of Phase 1.

| Branch | Contents |
|---|---|
| `mcp/phase0-ci-harness` | CI workflow, in-process contract tests (official MCP client against a real server with fake FROST/Supabase), tools/list snapshot |
| `mcp/phase1-security-auth` | Required login, JWKS verification, tiers, rate limit per org/user/IP, input validation, freshness fixes, `/checkout` identity |
| `mcp/phase2-schemas` | Described arguments with limits, enums and examples; outside_coverage; output schema for get_measure_detail; limit on get_policy_requirements; version from server.json; new instructions |
| `mcp/phase3-reliability` | Stateless HTTP, breaker per source, TTL caches, outage tests, staging files, k6 script, sqlalchemy path removed |

## 1.6.6: only figures get_context_summary can deliver (29 Dec 2026)

The connector half of #72 (platform issue geo-insights-platform#256). **Removed from the answer
of `get_context_summary`**, so a client that reads one of these keys no longer finds it:

| Field | Buurten with a value, of 14,574 (#72, 14 Dec 2026) |
|---|---|
| `dist_green_km`, `dist_park_km`, `dist_water_km` | 0: no source |
| `good_health_pct`, `overweight_pct` | 16, repeating a regional figure (the database half, geo-insights-platform#229, has since run on production) |
| `leefbaarometer_fysiek` | 15 |
| `last_updated` | never filled: `mcp_context_at` does not return it |

- The tool's description no longer names them.
- `bgi_catalog.mcp_context_at` is unchanged and still returns its columns; the server ignores them.
- Version 1.6.6 in `server.json`; the tools/list snapshot changes with the description and the
  output schema. Not deployed.

## 1.6.5: rules about measures first (26 Dec 2026)

Seen live on 26 Dec 2026, after 1.6.4 was deployed: Rotterdam's (GM0599) first 9 rules, the
current ones, are from gmb-2024-170067, and 8 of them are about other things (`applies_to`
other_activity: maintenance standards, budgets, "Geen regel: ..." statements). Its one rule
about a measure (natuurvriendelijke oevers) came 7th. Owner decision of the same day. Code only;
no data touched.

- **`get_policy_requirements`**: within each issuer and validity band (both unchanged, and still
  first), rules are ordered by `applies_to`: measures, then whole_scheme and project_type, then
  null (not reviewed), then other_activity. Within each of those the order is as before: by
  type, newest document first. `applies_to` never moves an expired rule ahead of a current one,
  or another authority's rule ahead of the municipality's own. Rotterdam now shows its oevers
  rule first, then the 8 other current rules; the 11 expired rules shown after them (default
  limit 20) are now all about measures (before: 8 of 11, with 2 other_activity and 1
  whole_scheme).
- other_activity rules are not dropped: without `measure_slug` they come last in their band,
  with `measure_slug` they stay left out, as before. `expired_left_out`, `issuer_counts` and
  `truncated` are unchanged, because the validity band still comes before `applies_to`.
- Null before other_activity, checked on production: 12,015 of the 12,037 rules without
  `applies_to` are in 17 municipalities with no reviewed rule or only one or two (Eindhoven
  3,040, GM1724 1,403); of the 2,059 reviewed rules 78% concern measures (973 measures, 539
  whole_scheme, 86 project_type, 461 other_activity). No municipality has both null and
  other_activity rules, so this choice changes no answer today. Six gemeente codes (one is
  UNKNOWN) mix null with measure or scheme rules: there the reviewed rules now come first
  within a band.
- Version 1.6.5 in `server.json`; the tools/list snapshot changes with the descriptions. Registry
  publish: owner.

## 1.6.4: current policy rules first (26 Dec 2026)

Seen live on 26 Dec 2026, after #97 was deployed: Rotterdam's answer (GM0599, default limit 20)
held only expired rules. Code only; no data touched.

- **`get_policy_requirements`**: within each issuer (the municipality's own rules still first),
  current rules come first: `validity` valid, then unknown, then unknown with a
  `validity_warning` (probably or possibly expired), then expired. Within each of those the order
  is as before: by type, newest document first. Before, the type order alone decided, and
  `incentive` sorts before `mandate`: Rotterdam's 31 expired 2020/2021 subsidy rules came before
  its 9 rules of 2024 (no end date), so the 20 shown were 15 expired rules of 2021 and 5 of 2020.
  Now the 9 come first, then 11 of the 2021 rules.
- **New in the answer**: `expired_left_out`, how many of the rules the limit left out have
  expired. Rotterdam: 30 left out, all 30 expired. It is `null` when the read hit its cap of
  1,000 rows (then rules that were never read, current ones too, are not counted; five
  municipalities hit the cap today). `issuer_counts` and `truncated` are unchanged.
- When the check for possibly expired rules cannot run (`validity_note` set), a rule that is
  really possibly expired has no `validity_warning` and is sorted with the other unknown rules.
- Issuer before validity, checked on production: Utrecht (GM0344) has 67 valid provincial rules
  and 78 of its own without an end date. Validity first would fill the default 20 with the
  province's rules. No municipality has expired rules of its own next to current rules of
  another authority, so the issuer order hides no current rule today.
- The database read keeps its order (type, newest document) and its cap of 1,000 rows.
  Ordering it by `valid_until` was checked and not done: nulls first would cut Eindhoven's
  (GM0772) 10 valid rows behind its 4,374 rows without an end date; nulls last would read GM1724's
  1,208 expired rows before its 435 rows without one (rows, not rules: one rule has a row per
  linked measure).
- Version 1.6.4 in `server.json`; the tools/list snapshot changes with the descriptions and the
  new output field. Registry publish: owner.

## 1.6.3: a value without a confirmed source is "low" at most (24 Dec 2026)

From Iust's MCP test of 24 Dec 2026 (point 5). Code only; no data touched.

- **`get_measure_detail`, `compare_measures`**: a value the miner extracted before 11 Dec 2026
  (methodology `measure_miner_llm_extraction`) cites its run's first source, not its own, so
  its source was already hidden. Its stored confidence was still shown and still ranked first:
  the extensive green roof showed 40 dB of noise reduction (sound insulation of the roof, from a
  stormwater manual) and 15 degrees of indoor cooling as "high". Such a value now counts, and
  shows, as `low` at most. `estimated` stays `estimated`. measure_miner applies the same rule
  (branch `fix/pick-uncited-mined-low`), so the value shown stays the value scored once the
  goal scores are recomputed.
- On production (read 24 Dec): 268 such rows, 249 of them above low; 18 shown values change on
  13 measures (extensive green roof noise 40 -> 6 dB, Hamburg). The stored goal scores do not
  change with this release: 12 of them on 8 measures would change on a recompute, which is
  the owner's decision.

## 1.6.2: freshness by each source's own delay (24 Dec 2026)

From Iust's MCP test of 24 Dec 2026 (points 3 and 4). Code only; no data touched.

- **`get_data_freshness`**: a source is judged by its normal delay (`mcp_server/sources.py`),
  not by one 1-hour/24-hour rule. Fresh within: 1 hour for KNMI, Sensor.Community, Ohnics and
  TGV; 3 hours for Luchtmeetnet and Meet je Stad; 6 hours for Samen Meten and Levellog;
  90 days for BRO groundwater. Offline after 24 hours, BRO after 365 days. Each entry now
  carries `fresh_within_seconds`, `offline_after_seconds` and, for slow sources, `delay_note`.
  Before, Luchtmeetnet and Samen Meten read stale an hour after their last value, which is
  normal for them.
- **The latest date, however old.** A source with nothing in the last 24 hours is looked up
  in its Datastreams (`phenomenonTime`, which FROST keeps as the span of the observations;
  at most 6 pages of 1,000, no Observations query). Before, Kafka (last value 27 Nov) and
  BRO (488 stations, newest level 9 Dec) showed `latest_observation: null`, as if FROST held
  nothing. Checked on production 24 Dec: a page takes about 0.05 s.
- **`get_latest_readings`**: the `stale` flag uses the source's offline limit, so a BRO level
  of a few weeks is no longer flagged; one older than a year is. The empty-result message
  names a source's last date when it is offline.
- Version 1.6.2 in `server.json`; the tools/list snapshot changes with the descriptions and
  the new output fields. Registry publish: owner.

## 1.6.1: category permeable_surfaces (17 Dec 2026)

Fix 15 of the Provincie Zuid-Holland walkthrough, owner decisions of 17 Dec 2026. Platform
migration 088 moves grass pavers (`grass-paver-grid`), permeable parking (`permeable-parking`)
and permeable paving (`permeable-pavement`) from surface_water to permeable_surfaces, and the
facade garden (`depaved-garden`) to biodiversity.

- **`search_bgi_measures`**: `category` accepts `permeable_surfaces` (tools/list enum and
  input check). Without it no client could filter on those three measures. Before 088 runs
  the filter finds nothing; the other categories are unchanged.
- Nothing else in the server names categories: the ranking works on goal scores, and the
  surface each measure needs (`MEASURE_SURFACE`) is by slug.
- 088 also renames `stormwater-planter`'s Dutch name to "Infiltrerende plantenbak". The
  keyword search matches name, name_nl and description, not `aliases`, so "regenwaterbak"
  no longer finds it by name.
- `tests/mcp_eval/catalog_snapshot.json` stays the 11 Dec production copy.

## 1.6.0: the order follows the place, policy rules say what they are about (12 Dec 2026)

Owner decisions of 12 Dec 2026: the ranking should differ per place, and a condition of a whole
subsidy scheme does not count against the limit of five measures per rule. Still in force from
10 Dec: a protected area never blocks a measure or lowers its score.

- **`rank_measures` is now rank-v3** (`mcp_server/place_need.py`). The place is the buurt of a
  site, else the average resident's surroundings in the municipality. Two effects:
  - *Need.* Heat, flood and biodiversity weigh 0.67 to 1.5 times as much, by the place's
    percentile among the inhabited Dutch buurten (perceived temperature and urban heat island;
    sealed surface and buildings flooded in a cloudburst; tree canopy), and all weights are scaled
    to 1 again: a need gains weight when it is above the median and above the other needs here.
    Drought and cost have no need data and count as the median, so they gain where all three needs
    are low: with Balanced, even the greatest need loses some weight in 1 of 14 buurten. The median buurt changes nothing, and the goal the caller asks
    for never weighs less than without the place.
  - *Space.* A measure that has to be built in paving or in open ground loses up to about 10
    points where that is scarcer than in the median buurt. Never a bonus, never a block. Which
    measure needs which surface is `MEASURE_SURFACE` (signed off by the owner on 13 Dec 2026).
- **New in the answer**: `place` (facts, percentiles, sources, what changed), per measure
  `rank_without_place`, `final_score_without_place` and `place_adjustment`, per weight
  `need_multiplier` and `weight_without_place`, and `context_used.place_need`. Nothing was removed.
  The contributions plus `place_adjustment.points` add up to `final_score`.
- **How much it changes**: some. Compared with the national order, a place usually changes one or
  two of the top 10 and moves several others. Two places still look alike: with the Balanced
  profile an inner-city buurt and a leafy suburb share 9 of their top 10, in another order (tree
  trenches first in the city, a retention pond first in the suburb). Most scores lie close together.
- **Not in it, for lack of data per place**: sewers, soil, groundwater depth, cables, and whether
  there is a ditch, canal or bus stop. The answer says so.
- **`get_policy_requirements`**: each rule has `applies_to` (measures, whole_scheme, project_type,
  other_activity; null = not reviewed) and `activity`, the Dutch name of what it is about. A rule
  about something that is no measure names no measures and is left out under `measure_slug`.
- Amsterdam's lettered buurt codes (BU0363AD01) work in the site check; the text said they did not.

**Order of work.** The server can be deployed first: without the database parts the order is the
national one and says so (`place_need: no_data`), and `applies_to` is null. To switch them on, the
owner runs, in any order: platform migration 074 and its data load (`mcp_place_need`), and
measure_miner `reports/policy_scope/apply_policy_scope.sql`. Answers are cached for a few minutes.
Then drop the live `known_bad` markers of q2 and q4 in `tests/mcp_eval/questions.yaml`.

## #54: the MCP server as its own OAuth server (stacked on #52)

Why: Supabase's Auth API accepts tokens of Supabase's OAuth server (`GET /auth/v1/user` gave
200 with a hook-shaped token on 2026-12-08), so a client the user clicked Allow for could
change their password. Hook 069 changes `aud` and `role`, not that. Design: issue #54,
`docs/designs/mcp-oauth-server.md`.

- **Authorization server here** (`mcp_server/oauth_server.py`, on the mcp SDK's
  `mcp.server.auth`): `/.well-known/oauth-authorization-server`, `/authorize`, `/token`,
  `/register` (open dynamic registration, 10 per IP per hour, 5000 clients at most),
  `/revoke`. PKCE S256 required. Issuer: the origin of `MCP_RESOURCE_URL`; the premium
  endpoint's metadata now says `authorization_servers = ["https://mcp.geo-insights.nl/"]`.
- **Consent** (`/oauth/consent?request=...`): the user signs in with supabase-js on the page
  as before; Allow/Deny is a POST to `/oauth/consent/decision` with the Supabase session
  token in the header. That token is checked and dropped; the client never sees it.
- **Tokens** are random strings (`gimcp_at_...`, `gimcp_rt_...`), stored as SHA-256 in SQLite
  (`MCP_OAUTH_DB`, default `/app/data/oauth.sqlite3`). Access 1 h, refresh 30 days with
  rotation; a code or refresh token used twice ends the whole grant, as does `/revoke`.
- **Premium per request**: our tokens carry no app_metadata, so `app_metadata.mcp_scopes`
  is read through the Admin API (service role key), cached 60 s. Lookup down: free tools
  work, premium tools answer `auth_unavailable` (retry). Deleted user: token invalid,
  grant revoked. A scope the client asks for is a label, never premium.
- **Supabase tokens are no login on /mcp or /mcp/premium any more**: neither session
  tokens nor tokens of Supabase's OAuth server. Session tokens are still checked for the
  consent decision and `/checkout`. `MCP_OAUTH_AUDIENCE` is gone. The /auth page no longer
  shows a token to copy; it says to add the premium URL as a connector.
- **Checked locally** with the mcp SDK's own OAuth client against the server under uvicorn
  (Supabase simulated with a local HS256 secret): discovery from the 401, registration,
  authorize with `resource`, consent, token, 12 tools on /mcp/premium, refresh rotation,
  replay revocation, a session token refused. Not yet with claude.ai or a real Supabase
  login: that needs the deploy.
- **Deploy** (production compose lives in `/opt/frost`, not in this repo): add
  `volumes: [mcp_data:/app/data]` to the `mcp` service and `mcp_data:` under `volumes:`;
  add `MCP_OAUTH_DB=/app/data/oauth.sqlite3`, remove `MCP_OAUTH_AUDIENCE` from `mcp.env`.
  `SUPABASE_SERVICE_ROLE_KEY` must be set (premium lookup). Caddy must pass the whole host
  (the new paths above included). After claude.ai works end to end: turn off Supabase's
  OAuth server in the dashboard; hook 069 can go later.
- **Known**: mcp SDK 2.3.0's `/revoke` wants a `client_secret` form field even for public
  clients (an empty one is fine). CIMD (client ID metadata documents) is not offered yet.

## After the #52 review (8 Dec 2026)

Mathis's review and the decisions taken with it change the login model. This section
replaces Phase 1's "`/mcp` requires a login" and the "Token audience" section below.

- **Rebased on `main`.** `deploy/supabase/` is gone from this PR: `main` has the reviewed
  versions that ran on production on 12-07 (506f086), and a second copy would drift.
  `tests/test_supabase_sql.py` and the `pglast` dev dependency are `main`'s too. The
  consent page from #53 is wired into `build_app()` with the other routes.
- **Keyword filter.** The injection fix that is live (2a6eed8, the quoted `or=(...)` value)
  was already in this stack's base. `validation.check_keyword` only trims, caps at 100
  characters and refuses control characters before `_pgrst_quoted` quotes once, so
  they do not overlap. Its tests and the injection contract test pass.
- **Two endpoints, one server** (`mcp_server/middleware.py`):

  | | `/mcp` | `/mcp/premium` (`MCP_PREMIUM_PATH`) |
  |---|---|---|
  | No credentials | served, free tools | 401 + `WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp/premium"` |
  | Invalid or expired token / key | 401 `invalid_token`, no metadata (so a client can refresh) | 401 `invalid_token` + metadata |
  | OAuth token (hook-shaped) | yes | yes |
  | Session token (`aud: authenticated`) | yes | **no** (401 `invalid_token`: not issued for this server) |
  | Organization API key | yes | yes |
  | Rate limit without a login | per IP, `MCP_RATE_LIMIT_ANONYMOUS_RPM` (120) | same |

  Protected resource metadata exists only for the premium endpoint
  (`resource` = `https://mcp.geo-insights.nl/mcp/premium`, `authorization_servers` =
  `[<SUPABASE_URL>/auth/v1]`; since #54 this server itself). The bare `/.well-known/oauth-protected-resource` and the
  `/mcp` form are 404, so nothing sends a `/mcp` client into a login. `MCP_REQUIRE_AUTH` is gone.
- **Anonymous rate limit: 120 per minute per IP** (`MCP_RATE_LIMIT_ANONYMOUS_RPM`; staging 60).
  First set to 30, then raised: government users sit behind shared office IPs, so one IP
  can be a whole municipality, and 30/min would throttle all of them together. It now
  applies on its own; `MCP_RATE_LIMIT_RPM` is the fallback when it is 0 and still turns
  all limits off at 0. Logins are limited per user or organization (500), not per IP. If a
  municipality still hits 120, the answer is an organization API key, not a higher IP limit.
- **Token kinds** (superseded by #54, above: Supabase tokens are no login on the MCP endpoints). `aud` and `role` must belong together:
  - `aud` = `MCP_OAUTH_AUDIENCE` (`https://mcp.geo-insights.nl`), `role: anon` and a
    `client_id` claim: an OAuth token, as the access token hook shapes it.
  - `aud` in `MCP_SESSION_AUDIENCE` (`authenticated`) with `role: authenticated`: a session token.
  - Anything else (our aud with role `authenticated`, no `client_id`, `service_role`, a
    session aud with role `anon`) is invalid. `MCP_JWT_AUDIENCE` is replaced by these two.
  - `MCP_SESSION_AUDIENCE=` (empty) turns session tokens off. That is the plan once OAuth via
    claude.ai works, since the MCP spec wants tokens issued for this server.
- **Premium only from `app_metadata.mcp_scopes`.** The token's `scope`/`scp` claims (what
  an OAuth client asks for) and `user_metadata` (which the user can write) are never read.
  Tested at the verifier and end to end.
- **`premium_required` points at the premium endpoint**: a new `login_url` field
  (`https://mcp.geo-insights.nl/mcp/premium`), and for a caller without a login the `fix`
  says to connect there. The server instructions say so too.
- **HS256.** The project signs with the legacy secret (Mathis: JWKS empty), so
  `SUPABASE_JWT_SECRET` stays set. Whoever has it can sign any token of the project,
  `service_role` included. The server logs a warning at start while it is set, and the env
  examples say to treat the host and its env as critical. See item 26 for the plan.
- **Consent page**: a test now holds that the consent view shows the client name and the
  redirect host (and full URI) before the Allow button.
- **Hook tests that need the real project** (removed with #54): `tests/mcp_contract/test_oauth_hook_live.py`,
  skipped unless its `MCP_LIVE_*` variables are set (not run by me). It checks that a
  refreshed OAuth token still has `aud` = `https://mcp.geo-insights.nl` and `role: anon`, and
  that the platform API and monitoring refuse a hook-issued token.

## Phase 1: behaviour changes

- **`/mcp` requires a login** (superseded: see "After the #52 review"). Without a credential it answers `401` with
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

- **SQL**: the audit and five migrations written here were reviewed, changed and run on
  production by Mathis on 12-07. They are on `main` under `deploy/supabase/` (506f086) and
  no longer part of this PR.
- **Policy rules** (`get_policy_requirements`): one rule linked to several measures is returned
  once with `measure_names`; new `valid_until` and `validity` (valid / expired / unknown).
  Works before and after `mcp_04` (the columns are read only when present).
- **Readings result** gained `center_lat`, `center_lon`, `radius_km` (the request echoed back).
  Snapshot refreshed; the change only adds fields.
- **Map MCP App** (`mcp_server/ui/readings_map.html`), behind `MCP_MAP_APP_ENABLED=false`:
  markers coloured by value per parameter, tooltips, zoom and pan, attribution. No libraries;
  the only external load is PDOK base-map tiles as images, declared as the resource's CSP
  `resourceDomains`. With the flag off, nothing changes in tools/list or resources/list.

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

Settled in the #52 review: the custom access token hook gives OAuth tokens their own
audience (`https://mcp.geo-insights.nl`) and role `anon`, and the server tells them apart
from session tokens by `aud` + `role` (see "After the #52 review"). The `client_id`
allowlist proposed here before is not needed. Dev tokens keep `aud` = `MCP_RESOURCE_URL`.

## For Mathis: status and what is left

Items 1–3, 8, 9 and 16–19 were answered in the #52 review (12-07); they stay here, marked,
so the numbers in older comments still match.

### Supabase (dashboard, not in code; I changed nothing there)
1. **Done (Mathis).** OAuth 2.1 server on, authorization path `/oauth/consent` (#53).
   Dynamic registration stays off until the hook is live; clients are registered by hand,
   so the Inspector needs a client ID until then. Site URL moves to
   `https://mcp.geo-insights.nl` after #53 is deployed.
2. **Answered.** `iss` = `<SUPABASE_URL>/auth/v1`; `aud`/`role` were `authenticated`; `client_id`
   is a claim; `app_metadata` comes through whole. Led to the hook (item 23).
3. **Answered.** HS256, JWKS empty: `SUPABASE_JWT_SECRET` stays set (item 26).
4. Check the enums in `mcp_server/validation.py` against the database. The values come from
   the tool docstrings, not from the schema:
   ```sql
   select distinct category from bgi_measures;
   select name from policy_profiles;
   ```

### Deploy (env and proxy; none of it applied)
5. Variables in `deploy/mcp.env.example`: `MCP_RESOURCE_URL`, `MCP_PREMIUM_PATH`,
   `MCP_OAUTH_ISSUER`, `MCP_JWKS_URL`, `MCP_OAUTH_DB` (#54), `MCP_SESSION_AUDIENCE`,
   `MCP_RATE_LIMIT_ANONYMOUS_RPM`, `MCP_TRUST_FORWARDED_FOR` (true behind Caddy),
   `MCP_SOURCE_TIMEOUT_SECONDS`, `MCP_TOOL_TIMEOUT_SECONDS`. Gone: `MCP_REQUIRE_AUTH`,
   `MCP_JWT_AUDIENCE`, `MCP_OAUTH_AUDIENCE` (remove them from the server's env). `MCP_PREMIUM_GATING` now defaults to `true`.
6. `deploy/docker-compose.yml` (the connector VPS) still defines an `mcp` service whose
   healthcheck calls `/freshness`. Production MCP runs on the FROST VPS from `/opt/frost`, so
   this service looks stale: remove it, or switch its healthcheck to `/health` as staging does.
   `/freshness` is cached now, so it is cheap, but it still depends on FROST.
7. Caddy must pass `/mcp/premium` and `/.well-known/oauth-protected-resource/mcp/premium`
   through to the MCP container (the staging block proxies the whole host, so it does).

### Product decisions
8. **Decided: the anonymous free tier stays.** `server.json` now says "Free tools without
   login; premium with a login." (it said "Free login required." since Phase 2). Re-publish
   the registry listing after deploy.
9. **Decided** with 8: nobody loses access on deploy.

### Repository
10. Run **gitleaks** over the full history. I could not download it here; CI runs it, but
    Actions has not run on this repo yet (no runs at all, also after a re-trigger). Check the
    org and repo Actions settings.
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
16–18. **Done (Mathis, 12-07)**: audit run, migrations reviewed, changed and run on production;
    on `main` under `deploy/supabase/`.
19. **Answered**: `mcp_05` does not block the platform app (1,367 API tests and 354 SQL checks
    pass with 068; production has run with it since 12-07).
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

### OAuth go-live, in order (#50)
23. **Hook** (Mathis, platform migration + dashboard setting): every token with a `client_id`
    gets `aud` = `https://mcp.geo-insights.nl` and `role` = `anon`. It must apply to
    refreshed tokens too.
24. Run `tests/mcp_contract/test_oauth_hook_live.py` with a test client (variables in its
    docstring): a refreshed token keeps aud + role, and the platform API and monitoring
    answer 401/403 to it. Check the token endpoint path it uses
    (`<SUPABASE_URL>/auth/v1/oauth/token`).
25. **Before dynamic registration goes on**: the consent page shows the client name and
    redirect host (in #53; now held by a test). Then DCR on, then the end-to-end login from
    claude.ai against `/mcp/premium`.
26. **Asymmetric signing keys.** With HS256, the MCP host's `SUPABASE_JWT_SECRET` can sign any
    token, `service_role` included (the host also holds `SUPABASE_SERVICE_ROLE_KEY` for API
    keys, so it is critical either way, but the secret also lets its holder be any user on
    every service). Plan: create an asymmetric (ES256/RS256) signing key in Supabase, let the
    JWKS publish it, rotate it in as the signing key, wait out the longest token lifetime,
    then unset `SUPABASE_JWT_SECRET` here. This server already verifies through the JWKS
    (`MCP_JWKS_URL`), so no code change; monitoring and the platform API need the same switch.
27. Once OAuth via claude.ai works: consider `MCP_SESSION_AUDIENCE=` (empty), so `/mcp` also
    accepts only tokens issued for it. The /auth page and `/checkout` keep using session tokens.

28. **The MCP server should not hold the service_role key.** What it uses Supabase for
    today (from the code, 8 Dec 2026):

    | Use | Credential today | Kind | Where |
    |---|---|---|---|
    | Catalog tables (schema `bgi_catalog`): `bgi_measures`, `bgi_measure_scores`, `measure_performance`, `parameter_units`, `measure_costs`, `measure_co_benefits`, `measure_constraints`, `measure_site_requirements`, `measure_evidence`, `measure_policy_context`, `policy_profiles`, `policy_weights` | anon key | read (GET) | `catalog_tools.py` via `SupabaseReadClient` |
    | RPCs `bgi_catalog.mcp_find_municipalities`, `bgi_catalog.mcp_context_at` | anon key | read (functions) | `catalog_tools.py` |
    | RPC `bgi_catalog.resolve_mcp_access(p_key_hash)`: API key → organization → `api` plan | **service_role** | read (executable by service_role only) | `auth.ApiKeyResolver` |
    | Auth Admin API `GET`/`PUT /auth/v1/admin/users/{id}`: add or remove `mcp:tools:premium` in `app_metadata.mcp_scopes` | **service_role** | **write**, the only one | `payments.py`, called from the Stripe webhook |
    | Sensor data | none (FROST, GET only) | read | `frost_client.py` |

    No usage or request logging goes to the database: `RequestLogger` writes JSON lines to
    stdout. No other table is written.

    So the catalog side already needs nothing more than anon + RLS (`mcp_05` / 068 is live).
    Proposal for the two service_role uses:
    - **API key lookup → a dedicated role with one grant.** A `LOGIN` Postgres role
      (say `mcp_key_resolver`, connecting through the pooler) with `EXECUTE` on
      `bgi_catalog.resolve_mcp_access` and nothing else: no table grants, no schema usage
      beyond that function. That works if the function is `SECURITY DEFINER` (it wraps
      `public.resolve_api_key` and the plan tables); it is defined in platform migration 049,
      which is not in this repo, so check that first. Cost here: a small Postgres client (asyncpg) for that
      one call instead of PostgREST. Not `GRANT ... TO anon`: anyone could then probe the
      function, and the per-IP limit is the only brake.
    - **Premium grants → off the MCP host.** Move the Stripe webhook (and the
      `app_metadata` write) to the platform, which already owns billing and organization
      plans, or to a Supabase Edge Function that holds the key. A smaller step that keeps
      the webhook here: write subscriptions to a table through a `SECURITY DEFINER`
      function granted to the same dedicated role, and let the access token hook
      (item 23) put `mcp_scopes` into the token from that table. Then no code anywhere
      needs to write `app_metadata`.
    - Afterwards: unset `SUPABASE_SERVICE_ROLE_KEY` on the MCP host; with item 26 (JWKS),
      the host then holds no secret that can act for the whole project. `/checkout` needs
      only the Stripe key.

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
| After the #52 review (rebase + login model) | 2246 passed, 4 skipped (3 live hook tests, opt-in) | clean | clean |
| Anonymous limit 120, service_role audit | 2247 passed, 4 skipped | clean | clean |

The Phase 1 xfail was `get_measure_detail`'s missing output schema. Phase 2 closed it.
The Phase 3 skip is the unknown-session test, which does not apply to a stateless server.
