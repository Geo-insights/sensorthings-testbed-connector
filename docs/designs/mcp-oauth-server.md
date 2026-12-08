# MCP server as its own OAuth 2.1 authorization server

Part of #50. Stacked on #52 (`mcp/local-dev-login`). Decided 2026-12-08 by Mathis; architecture review by Iust.

## Context

Anyone can use the MCP server's free tools without an account. Paid tools need a Geo Insights account with premium, bought through Stripe on mcp.geo-insights.nl. "Linking" that account to Claude or another MCP client is an OAuth login. The MCP spec has the client find the authorization server through the resource's metadata, register itself (dynamic client registration), and send the user to a login and consent page.

Until now Supabase's OAuth 2.1 server issued the tokens. A Supabase token is a key to the whole account. Hook 069 (geo-insights-platform PR #22) closes the platform API, monitoring and PostgREST to it. Supabase's own Auth API stays open:

- On 2026-12-08, `GET /auth/v1/user` answered 200 with such a token, in a live test.
- Supabase's docs say: "All OAuth access tokens have full access to user data (same as regular session tokens)".

So with dynamic registration on, any app a user clicks Allow for could read the user's email address and change their password. Dynamic registration is what lets a user add the connector in claude.ai without typing a client ID, so it has to be on.

## Current state (PR #52 head a14e589, 2026-12-08)

| Part | Where | State |
|---|---|---|
| Anonymous `/mcp`, free tools | `mcp_server/middleware.py` | stays |
| `/mcp/premium`: 401 + `WWW-Authenticate resource_metadata=...` | `middleware.py` `www_authenticate()` | stays; the metadata changes |
| Protected resource metadata, `authorization_servers` = Supabase `/auth/v1` | `server.py`, `config.py` `oauth_issuer` | becomes `https://mcp.geo-insights.nl` |
| Token kinds: Supabase JWT with hook `aud` (OAuth) or `aud authenticated` (session) | `auth.py` `JwtVerifier`, `Authenticator` | replaced by our own tokens; session tokens off |
| Premium from the token's `app_metadata.mcp_scopes` | `auth.py` `_context_from_claims` | looked up per request |
| Organization API keys (`X-API-Key`) | `auth.py` `ApiKeyResolver` | unchanged |
| Consent page for Supabase's flow | `mcp_server/consent_page.py` (`/oauth/consent`) | replaced by our login + consent page |
| `/auth` shows "Your Access Token (JWT)" with a copy button | `mcp_server/pages.py:131` | removed; tells users to add the connector and log in |

## Proposed change

```
claude.ai ──GET /mcp/premium──▶ 401 + resource_metadata
claude.ai ──GET /.well-known/oauth-protected-resource/mcp/premium──▶ authorization_servers: [https://mcp.geo-insights.nl]
claude.ai ──GET /.well-known/oauth-authorization-server──▶ endpoints
claude.ai ──POST /register──▶ client_id                         (dynamic registration, open)
browser   ──GET /authorize?client_id&redirect_uri&code_challenge&state&resource──▶ 302 /oauth/consent?request=<id>
browser   ── our page: Supabase sign-in (supabase-js), app name, return host, Allow ──▶
              POST /oauth/consent/decision  Authorization: Bearer <Supabase session token>
              server checks the Supabase token once (HS256, aud authenticated), takes sub
              ◀── {redirect: redirect_uri?code&state}
claude.ai ──POST /token (code + PKCE verifier)──▶ access token (1 h) + refresh token (30 d)
claude.ai ──/mcp/premium + Bearer <our token>──▶ tools; premium if the user's app_metadata says so
```

### Endpoints (mcp SDK 2.3.0 `mcp.server.auth`)

- `create_auth_routes(provider, issuer_url="https://mcp.geo-insights.nl", client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=["mcp:tools"], default_scopes=["mcp:tools"]), revocation_options=RevocationOptions(enabled=True))` serves:
  - `/.well-known/oauth-authorization-server`
  - `/authorize`
  - `/token`
  - `/register`
  - `/revoke`
- `create_protected_resource_routes(resource_url=<premium URL>, authorization_servers=["https://mcp.geo-insights.nl"], scopes_supported=["mcp:tools"])` replaces the PRM route of #52.

> **As built (2026-12-08):** scopes stay `mcp:tools:free` and `mcp:tools:premium` (what #52 already
> advertises); registration has no `valid_scopes` and `RegisteredClient.validate_scope` narrows any
> request to those two, since a scope is a label and premium comes from the account. The PRM route of
> #52 stays, with `authorization_servers = ["https://mcp.geo-insights.nl/"]` (trailing slash: how the
> SDK's metadata writes the issuer; the two must be identical).
- Ours:
  - `GET /oauth/consent?request=<id>`: the page.
  - `GET /oauth/consent/request?id=<id>`: the details the page shows.
  - `POST /oauth/consent/decision`: Allow or Deny.
- The issuer comes from `MCP_OAUTH_ISSUER`, default `https://mcp.geo-insights.nl`. The old meaning, Supabase's issuer, goes.

### Provider (`mcp_server/oauth_server.py`) and store (`mcp_server/oauth_store.py`)

SQLite at `MCP_OAUTH_DB` (default `/app/data/oauth.sqlite3`), WAL, on a docker volume `mcp_data`. Tables:

```sql
CREATE TABLE clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at INTEGER NOT NULL,
                      last_used_at INTEGER, registered_ip TEXT);
CREATE TABLE pending (id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE codes (code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, subject TEXT NOT NULL, data TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, grant_id TEXT NOT NULL);
CREATE TABLE grants (grant_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, subject TEXT NOT NULL,
                     created_at INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE refresh_tokens (token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, data TEXT NOT NULL,
                             expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE access_tokens (token_hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, data TEXT NOT NULL, expires_at INTEGER NOT NULL);
```

- **Tokens and codes** are `secrets.token_urlsafe(32)` (256 bits). Only their SHA-256 is stored.
- **Lifetimes:**
  - pending request: 30 min (10 at first: too short for a sign-up with email confirmation);
  - code: 5 min, single use;
  - access token: 1 h;
  - refresh token: 30 d.
- **Refresh rotation and reuse:**
  - Every refresh issues a new refresh token and marks the old one used.
  - An already-used refresh token, or a code that was already used, revokes the whole grant: all of its access and refresh tokens.
- **A grant ends when** it is revoked through `/revoke`, or when its refresh token expires.
- **Housekeeping**, hourly in a background task:
  - delete rows that have expired;
  - delete clients that never got a token after 7 days, or have not been used for 90 days.

### Registration rules (`register_client`)

- Open, with no initial access token.
- At most 10 registrations per IP per hour, and at most 5000 clients in total. Above that the server answers `429` or `400 invalid_client_metadata`.
- `client_name`: at most 100 characters, control characters stripped. The page always shows it as "not verified".
- `redirect_uris`: 1 to 10. Each is one of:
  - `https://` with any host;
  - `http://` on `127.0.0.1`, `[::1]` or `localhost`, where any port matches when authorizing (RFC 8252 §7.3);
  - a private-use scheme, such as `cursor://` or `vscode://`.
- Refused redirect URIs:
  - `javascript:`, `data:`, `vbscript:`, `file:`, `blob:`, `about:`;
  - `http:` on any other host;
  - a fragment.
- Auth method `none` (public client, PKCE required) or `client_secret_post`/`client_secret_basic`.

### Consent page (`mcp_server/consent_page.py`, rewritten)

Keeps the hardening of #53:
- CSP with hashes;
- supabase-js pinned with SRI;
- `frame-ancestors 'none'`;
- text set only with `textContent`;
- `no-store`, `no-referrer`.

The flow:

1. The page loads the pending request: client name, redirect URI and host, scopes.
2. It signs the user in with supabase-js `signInWithPassword` (the anon key, as `/auth` does). "No account yet?" links to `/auth`.
3. Allow or Deny posts the request id and the decision, with `Authorization: Bearer <Supabase access token>`.
4. The server checks that token with `SUPABASE_JWT_SECRET` (HS256, `aud authenticated`, not expired), takes `sub`, and deletes the pending request.
   - On Allow, it creates a code and a grant, and answers `{"redirect": "<redirect_uri>?code=…&state=…"}`.
   - On Deny, it answers `{"redirect": "<redirect_uri>?error=access_denied&state=…"}`.
5. The page follows the redirect.

Unknown or expired request ids answer 400, and the page shows an error. It never redirects then.

### Resource server side

- `Authenticator` takes our access token: look it up by hash, check that it has not expired, that its grant is not revoked, and that its `resource` is the premium URL or `/mcp`.
- Identity is the token's `subject`, the Supabase user id.
- Premium is `mcp:tools:premium` in the user's `app_metadata.mcp_scopes`. The server reads it through the Supabase Admin API (`GET /auth/v1/admin/users/{id}`, service role key, as `payments.py` already does) and caches it per user for 60 s. If the lookup fails with nothing cached, a premium tool answers the existing "could not check" error; free tools keep working.
- Supabase JWTs are no longer accepted on the MCP server: neither session tokens nor tokens shaped by hook 069. `MCP_SESSION_AUDIENCE` and `MCP_OAUTH_AUDIENCE` go. `SUPABASE_JWT_SECRET` stays, for the consent decision only.
- API keys: unchanged.

### `/auth` page

The JWT box and its copy button go. In their place: "Add `https://mcp.geo-insights.nl/mcp/premium` as a connector in your MCP client and log in."

## Acceptance criteria

1. `GET /.well-known/oauth-authorization-server` returns `issuer https://mcp.geo-insights.nl`, `registration_endpoint`, `code_challenge_methods_supported ["S256"]` and grant types `authorization_code` and `refresh_token`.
2. `GET /.well-known/oauth-protected-resource/mcp/premium` returns `authorization_servers ["https://mcp.geo-insights.nl"]`.
3. Registration, authorize, consent and token with a test Supabase token give an access token. `tools/list` on `/mcp/premium` with it answers 200.
4. A free user's token runs free tools and gets `premium_required` on a premium tool. With `mcp:tools:premium` in `app_metadata`, the premium tool runs within 60 s of the change.
5. A code used twice: the second exchange fails, and the access token from the first stops working.
6. A refresh token used twice: the second use fails, and every token of that grant stops working.
7. `/revoke` of a refresh token ends the grant.
8. Expired access token → 401. Unknown token → 401. A Supabase session JWT on `/mcp/premium` or `/mcp` → 401.
9. Registration refuses `javascript:`, `data:` and non-loopback `http:` redirect URIs (400). The 11th registration from one IP within an hour gets 429.
10. Authorize with a loopback redirect on another port than the registered one works. A different path or host is refused, without a redirect.
11. The consent decision without a valid Supabase token answers 401, and with an unknown or expired request id 400. Neither redirects.
12. The consent page keeps the CSP, SRI and frame checks of `tests/test_mcp_consent_page.py`.
13. Restarting the container keeps clients and grants: SQLite is on the `mcp_data` volume.
14. Done-gate passes: `pytest tests/ -q`, `ruff check app/ tests/ scripts/`, `mypy app/`, plus `mypy --strict` on the new modules.
15. Live, after deploy:
    - the MCP Inspector and claude.ai log in through `/mcp/premium` and run a tool;
    - Supabase `GET /auth/v1/user` with our token answers 401.

## Testing plan

| Layer | What | Count |
|---|---|---|
| Unit | store: hashing, expiry, single-use code, rotation, reuse revokes the grant, housekeeping | +10 |
| Unit | redirect URI rules, registration limits, loopback port matching | +8 |
| Unit | premium lookup and cache, failure path | +4 |
| Integration | full flow on the Starlette app: register → authorize → consent → token → tools/list → refresh → revoke | +6 |
| Integration | consent page: CSP hashes, SRI, no reflection, decision errors | +5 |
| Live | MCP Inspector against a local server with a real Supabase login, then claude.ai after deploy | manual |

## Rollback

- Redeploy the previous image. Our tokens then stop working, and users log in again once the fix is live.
- Supabase's OAuth server stays on until this works live; turning it off is the last step.
- The SQLite file can be deleted at any time. Users then log in again, and clients register again by themselves.

## Out of scope

- CIMD, claude.ai's "published identity". Clients fall back to dynamic registration while we don't advertise it. Follow-up.
- Buying premium inside the platform app.
- Removing hook 069. It is inert once Supabase's OAuth server is off.
- Remembering consent per user and client. The page asks every time.
- OpenID Connect, ID tokens, userinfo, token introspection.

## Effort

- Store and provider: 2.5 h
- Consent page and decision: 1.5 h
- Resource-side token and premium lookup: 1 h
- Config, deploy and `/auth`: 0.5 h
- Tests: 2 h
- Local live test: 0.5 h

About 8 h in all.
