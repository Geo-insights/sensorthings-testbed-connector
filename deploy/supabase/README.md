# Supabase SQL for the MCP server

SQL for the Supabase project behind the MCP server (`upjxsqjnrnamsexrlkqx`). Nothing in
`checks/` or `migrations/` has been run. It was written locally from the tables and
columns the MCP server queries; the platform schema was not available. Mathis reviews it
and runs it, in this order:

| Step | File | What it does | Changes data |
|---|---|---|---|
| 0 | `mcp_geo_context.sql` | `mcp_find_municipalities`, `mcp_context_at`, GiST index. Already applied on prod by hand (2026-12-04) | — |
| 1 | `checks/051_mcp_data_audit.sql` | Read-only audit of everything below; run it first and keep the output | no (READ ONLY) |
| 2 | `migrations/mcp_01_measure_slugs.sql` | Slugs for the 14 active measures without one; unique, well-formed, required | yes |
| 3 | `migrations/mcp_02_municipality_aliases.sql` | Alias table ("Den Haag" → GM0518); the lookup searches it | yes (new table) |
| 4 | `migrations/mcp_03_municipality_backfill.sql` | Province, population, area from a CBS CSV you load first | yes, after a manual load |
| 5 | `migrations/mcp_04_policy_quality.sql` | `excluded` / `valid_until` columns; marks unrelated policy rows (graves, lighting) | yes (marks, deletes nothing) |
| 6 | `migrations/mcp_05_catalog_rls.sql` | RLS: anon never writes and sees only active measures and non-excluded policy rows | yes (permissions) |

How every migration behaves:

- **It checks its assumptions first.** If a table or column it expects is not there, it
  stops with a message saying what it expected. The transaction rolls back and nothing
  changes.
- **It can run twice.** Every step uses `IF NOT EXISTS`, only fills empty values, or drops
  and recreates its own policies.
- **It ends with checks.** SELECTs after the `COMMIT` say whether it worked.
- **It belongs in the platform repo** (`geo-insights-platform/supabase/migrations`,
  under the next free numbers; 060 is taken by Plan R1), so a fresh database gets it
  too. This applies to `mcp_geo_context.sql` as well.

## What is not covered here (issue #51)

- **`buurt_indicators` is mostly empty** (item 3). Section 3 of the audit tells whether
  rows are missing or the buurt codes come from another CBS year. The fix is a data load
  either way, with the codes of the same year as `geo_context.neighborhoods`.
- **The policy miner** (item 5) needs the same exclusions as mcp_04, or it will add such
  rows again.
- **End dates** (item 6) must come from the documents. mcp_04 adds `valid_until`; the MCP
  server reports a subsidy without one as `validity: "unknown"`, never as open.
- **Rules linked to several measures** (item 6) can be right, so they are not changed. The
  MCP server now shows such a rule once, with all its measures in `measure_names`.
- **Green roof ranges** (item 7) need checking against the sources. Section 7 of the audit
  lists them, plus every cost range whose high end is more than 50× its low end.
- **Freshness speed** (item 8) is fixed in the MCP server: the query looks back 24 h only,
  sources run in parallel, and each source has its own breaker. No index is needed.

## RLS: what to review in mcp_05

- On bgi_catalog tables where RLS was off, RLS goes on, with policies that reproduce
  today's access. The one change is that anon can no longer write. Where `authenticated`
  had write grants, it keeps them through a `catalog_write_authenticated` policy, and the
  migration prints a NOTICE for each such table. Decide whether only admins should write
  there.
- The narrowing for anon uses RESTRICTIVE policies. Those are ANDed with all other
  policies, so they can only remove rows from what anon sees.
- Rows with `measure_id` NULL become invisible to anon in every table except
  `measure_policy_context`. Check section 8 of the audit for tables where that matters.
- Tests in the repo (`tests/test_supabase_sql.py`) only check that this SQL parses, and
  that the audit and the migrations agree. They do not run it.
