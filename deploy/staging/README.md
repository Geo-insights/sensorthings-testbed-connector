# MCP staging (mcp-staging.geo-insights.nl)

A second MCP container on the FROST VPS (49.12.222.122), next to production, for testing
a branch against real FROST and Supabase data before it reaches `mcp.geo-insights.nl`.

**Nothing here has been applied.** These files were prepared locally. Setting up staging
changes the VPS, DNS, Caddy and Supabase, so Mathis does it, or reviews it first.

| File | Goes to |
|---|---|
| `docker-compose.mcp-staging.yml` | `/opt/mcp-staging/`, used as an override of `/opt/frost/docker-compose.yml` |
| `Caddyfile.mcp-staging` | appended to the FROST VPS Caddyfile |
| `mcp-staging.env.example` | `/opt/mcp-staging/mcp-staging.env`, with the secrets filled in |

## Setting it up

1. **DNS**: an A record `mcp-staging.geo-insights.nl` pointing at `49.12.222.122`.
2. **Code**: a checkout of this repository in `/opt/mcp-staging/src`, at the branch under
   test. It is separate from production's checkout.
3. **Env**: copy `mcp-staging.env.example` to `/opt/mcp-staging/mcp-staging.env` and fill
   in the FROST and Supabase credentials. Use Stripe test-mode keys or none. Check that
   `FROST_BASE_URL` uses the FROST service name from `/opt/frost/docker-compose.yml`.
4. **Supabase**: add `https://mcp-staging.geo-insights.nl` to the OAuth redirect URLs
   (once the OAuth server is enabled; see `docs/MCP_RELEASE_NOTES.md`).
5. **Container**:
   ```bash
   cd /opt/frost
   docker compose -f docker-compose.yml -f /opt/mcp-staging/docker-compose.mcp-staging.yml \
     up -d --build mcp-staging
   ```
6. **Caddy**: append `Caddyfile.mcp-staging` and reload Caddy.
7. **Check**:
   ```bash
   curl -s https://mcp-staging.geo-insights.nl/health        # {"status":"ok"}
   curl -si https://mcp-staging.geo-insights.nl/mcp | head -5  # 401 + WWW-Authenticate
   ```

## Testing against it

The contract tests run against any deployed server. Give them a free account's access
token and, optionally, a premium one:

```bash
MCP_CONTRACT_URL=https://mcp-staging.geo-insights.nl/mcp \
MCP_CONTRACT_TOKEN=<free token> MCP_CONTRACT_PREMIUM_TOKEN=<premium token> \
python -m pytest tests/mcp_contract -q
```

Tests that need the fakes (injected outages, exact fake data) skip themselves. CI can run
the same tests from the `contract-staging` job (workflow_dispatch). For a load test, see
`tests/load/README.md`. Keep load small: staging shares FROST with production.

## Updating and removing

Update: `git -C /opt/mcp-staging/src pull`, then repeat step 5.

Remove: `docker compose ... rm -sf mcp-staging`, delete the Caddy block, and delete the
DNS record.
