# Supabase SQL for the MCP server

SQL for the Supabase project behind the MCP server (`upjxsqjnrnamsexrlkqx`). Nothing in
`checks/` or `migrations/` has been run on production. It was written from the tables and
columns the MCP server queries, then tested on a local database with every platform
migration up to 060 (`geo-insights-platform` `scripts/db-local.sh`), with seeded rows:
each migration twice, then the platform's own SQL tests (332 checks, all pass). Mathis
runs it, in this order:

| Step | File | What it does | Changes data |
|---|---|---|---|
| 0 | `mcp_geo_context.sql` | `mcp_find_municipalities`, `mcp_context_at`, GiST index. Already applied on prod by hand (2026-12-04) | — |
| 1 | `checks/051_mcp_data_audit.sql` | Read-only audit of everything below, as one SELECT (the SQL editor shows only the last result); export the result and keep it | no (one SELECT) |
| 2 | `migrations/mcp_01_measure_slugs.sql` | Slugs for the 14 active measures without one; a trigger fills a missing slug on every insert (measure_miner inserts none); well-formed and required | yes |
| 3 | `migrations/mcp_02_municipality_aliases.sql` | Alias table ("Den Haag" → GM0518); the lookup searches it, ignores accents and takes "Friesland" for Fryslân | yes (new table) |
| 4 | `data/cbs_municipality_figures_2024.sql`, then `migrations/mcp_03_municipality_backfill.sql` | CBS 2024 figures (342 municipalities) into a staging table, then province, population and land area from it | yes |
| 5 | `migrations/mcp_04_policy_quality.sql` | `excluded` / `valid_until` columns; marks unrelated policy rows (graves, lighting), now and on every insert (trigger) | yes (marks, deletes nothing) |
| 6 | `migrations/mcp_05_catalog_rls.sql` | RLS: anon never writes (tables and views) and sees only active measures and non-excluded policy rows | yes (permissions) |
| 7 | `data/cbs_buurt_indicators_2024_1.sql` … `_4.sql` | CBS 2024 key figures (WOZ, income, density) for all 14,574 buurten in `geo_context.buurt_indicators`; any time, any order, each part about 1 s | yes (upsert) |

How every migration behaves:

- **It checks its assumptions first.** If a table or column it expects is not there, it
  stops with a message saying what it expected. The transaction rolls back and nothing
  changes.
- **It can run twice.** Every step uses `IF NOT EXISTS`, only fills empty values, or drops
  and recreates its own policies.
- **It ends with one check.** The last statement is a SELECT that says whether it worked
  (the SQL editor shows only the last result). Each file's comment says what to expect.
- **It belongs in the platform repo** (`geo-insights-platform/supabase/migrations`,
  under the next free numbers; 060 is taken by Plan R1), so a fresh database gets it
  too. This applies to `mcp_geo_context.sql` as well.

## Found when testing on the platform schema (2026-12-07)

- **mcp_01** made `slug` required for active measures, but measure_miner's discovery
  pipeline (`discovery/migration.py`) inserts measures with neither slug nor status, and
  `status` defaults to `'active'`. Every discovered measure would have been refused, and
  the platform test for migration 048 failed. That pipeline is also how the 14 measures
  lost their slug. The migration now adds a trigger that derives a missing slug from the
  name (`-2`, `-3` when taken). Slugs were already unique (`bgi_measures_slug_key`).
- **mcp_04** marked "sloten graven" and "het graven van een wadi" (the verb *graven*), and
  a minimum distance between a street tree and a lamp post, as unrelated; it missed
  "grafvakken". The rule now leaves out the bare word *graven* and covers the compounds
  (grafvak, grafveld, urnenmuur). Audit section 5 and the migration share the rule; a test
  checks it. (The prod audit refined it once more; see below.)
- **mcp_05** revoked anon's writes on tables only. anon also held INSERT/UPDATE/DELETE on
  views such as `published_measures`; a write through a simple view without
  `security_invoker` runs with the owner's rights, past RLS. It now revokes everything but
  SELECT on tables, views and materialized views. Every bgi_catalog table already has RLS
  on, so its step 2 (RLS on where off) changes nothing on the platform schema.
- `bgi_measures` has `visibility` (published, draft, org_only, archived) next to `status`;
  migration 048 already limits anon to `status = 'active' AND visibility = 'published'`.
  mcp_05's policies on other tables look measures up as anon, so they inherit that.
- `measure_policy_context.measure_id` is NOT NULL, and the table already has
  `legal_status` (active, draft, expired): an expired subsidy can be marked there too.

## What the prod audit showed (2026-12-07)

- Items 1, 2 and 4 are as #51 says: 342 municipalities with 2024 codes but no province,
  population or area (mcp_03 fills them); CBS names only (mcp_02); the 14 active measures
  without a slug are the 14 that mcp_01 names.
- Item 5: the first rule marked 12 rows, and 5 of them are BGI rules: old trees on
  cemeteries (Zaanstad ×2), bat-friendly lighting (Wijchen), animal-friendly lighting
  (Zwijndrecht, Molenlanden). The exception for trees, planting and wildlife now covers
  graves too, and knows *vleermuis*, *diervriendelijk*, *ecodynamisch* and the like. It
  marks 7: Rotterdam ×5 (lamp posts, cremation ovens, LED lifetimes, grave plots, 95% of
  lights burning), Bergeijk (Besluit op de lijkbezorging), Molenlanden (energy norm). Tested
  on those rows and on the sentences above.
- Section 6b counted `requirement_type ILIKE '%subsid%'`, a value the CHECK does not allow.
  Subsidies are `'incentive'`; it now counts those per year and `legal_status`.
- anon holds only SELECT on prod, so mcp_05 step 1 changes nothing there. authenticated
  holds INSERT/UPDATE on 5 bgi_catalog tables; RLS blocks those writes (hardening only).

## What is not covered here (issue #51)

- **`buurt_indicators` held 16 rows** (item 3): the MVP backend filled it per area of
  interest, on request, from CBS 85618NED (2023, not 2024 as its code says). Step 7 loads
  every buurt from 85984NED, the 2024 division that `geo_context.neighborhoods` uses (same
  14,574 codes). WOZ for 12,781 buurten, density for 13,829, income for 11,779 (9,829 of
  them from the 2023 table: CBS has 2024 income for only 1,950 buurten so far). Rebuild the
  files with `python scripts/build_cbs_buurt_indicators_sql.py`. Only the MCP server and the
  suspended MVP backend (`compute_location_multipliers`) read this table.
- **Distances to green, park and water stay empty.** CBS leaves them empty in its proximity
  tables (86134NED for 2024, and every edition back to 2020). They need another source,
  for example our own distances to BGT/Top10NL green. Since 1.6.6 (#72) the MCP server no
  longer offers them: a source also has to add them back to `ContextSummary` and
  `get_context_summary`. The MVP loader wrote `dist_public_green_km`.
- **Health and Leefbaarometer per buurt** are not loaded: CBS health figures exist per
  municipality only (Gezondheidsmonitor), and Leefbaarometer is a grid.
- **The policy miner** (item 5) no longer needs its own copy of the rule: mcp_04 puts it in
  `bgi_catalog.policy_row_is_unrelated` and a BEFORE INSERT trigger marks every new row it
  matches. Only on insert, so a row set back to `excluded = false` by hand stays visible
  when the miner upserts it again (`supabase/write_back.py` does not send `excluded`).
  The miner still spends LLM calls on such rows; filtering them before extraction is a
  cost question, not a data one.
- **End dates** (item 6) must come from the documents. mcp_04 adds `valid_until`; the MCP
  server of PR #52 reports a subsidy without one as `validity: "unknown"`, never as open.
- **Rules linked to several measures** (item 6) can be right, so they are not changed. The
  MCP server of PR #52 shows such a rule once, with all its measures in `measure_names`.
- **Green roof ranges** (item 7) need checking against the sources. Section 7 of the audit
  lists them, plus every cost range whose high end is more than 50× its low end.
- **Freshness speed** (item 8) is fixed in the MCP server of PR #52: the query looks back 24 h only,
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
  `measure_policy_context`. Audit section 8d counts them per table.
- Tests in the repo (`tests/test_supabase_sql.py`) check that this SQL parses, and that
  the audit and mcp_04 share one exclusion rule. They do not run it; the local platform
  database above did.
