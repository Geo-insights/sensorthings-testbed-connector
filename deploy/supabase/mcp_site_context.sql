-- MCP server: site context for rank_measures (connector issue #64).
--
-- The function itself is NOT defined here. It lives in the platform repository as
-- migration 071 (geo-insights-platform, supabase/migrations/*_071_mcp_site_context.sql,
-- lane "site", branch feat/mcp-site-context), with its precomputed buurt constraint
-- shares and its tests. A copy here would drift from it. Run that migration on
-- production first (SQL editor, project upjxsqjnrnamsexrlkqx), then run this file: it
-- only reads, and its last SELECT says whether the MCP server can use the function.
--
-- Until the migration runs, rank_measures still answers with a site argument: PostgREST
-- answers 404 / PGRST202 for the missing function, and the server reports
-- context_used.site = 'unavailable' with a caveat (mcp_server/catalog_tools.py).
--
-- The contract the MCP server relies on (agreed between the platform and catalog lanes,
-- 2026-12-10):
--
--   bgi_catalog.mcp_site_context(p_lat double precision DEFAULT NULL,
--                                p_lon double precision DEFAULT NULL,
--                                p_buurt_code text DEFAULT NULL)
--   RETURNS TABLE(buurt_code text, buurt_name text, gemeente_code text, gemeente_name text,
--                 address_density real, address_density_pct real, constraint_code text,
--                 constraint_label text, at_point boolean, buurt_share real,
--                 layer_coverage text, source text)
--
--   - exactly one of (p_lat, p_lon) or p_buurt_code; a point inside the NL bounding box;
--     p_buurt_code ~ '^BU[0-9]{8}$'; anything else raises SQLSTATE 22023 (PostgREST: HTTP
--     400), and a well-formed buurt code that does not exist raises P0002 (PostgREST: HTTP
--     500). The server answers these as invalid_site / invalid_buurt_code and buurt_not_found,
--     and does not count P0002 against its circuit breaker. Amsterdam's 517 lettered codes
--     (BU0363AD01) exist in geo_context.neighborhoods but fail that pattern: the server tells
--     the caller to give a point in the buurt instead, until the function accepts them
--   - one row per whitelisted layer that applies (at_point, or buurt_share > 0 for a buurt;
--     a point also gets the share of its buurt), plus always one row with constraint_code
--     NULL carrying the buurt fields, so "no constraint" differs from "nothing found"
--   - whitelist: national open data only. The contract names natura2000,
--     groundwater_protection, and heritage = only the RCE protected townscapes (beschermde
--     stads- en dorpsgezichten). Migration 071 as committed (78895d3) whitelists natura2000
--     and groundwater_protection only: prod has no national townscape layer (the RCE rows
--     on prod were loaded for one customer's area of interest, and only 3 of the 7 are
--     townscapes), so protected townscapes are not checked anywhere. Never a row derived
--     from areas_of_interest (underground_utilities and the like), so no customer's project
--     area can leak through an anon function
--   - layer_coverage 'national' or 'partial' per layer; the server never claims "no known
--     constraint" where a layer does not reach or is not loaded. It reads the checked layers
--     from bgi_catalog.mcp_site_context_layers() (also in 071); without it, it assumes
--     natura2000 and groundwater_protection national and townscapes not loaded
--     (mcp_server/ranking.py SITE_LAYERS)
--   - address_density_pct: the buurt's percentile among all Dutch buurten, precomputed
--   - buurt_share from a precomputed table (ST_MakeValid, ST_Area), between 0 and 1
--   - STABLE SECURITY DEFINER SET search_path = ''; REVOKE ALL FROM PUBLIC;
--     GRANT EXECUTE TO anon, authenticated, service_role
--
-- Scores: the server never uses the result to exclude a measure or lower its score (owner
-- decision 2026-12-10); it shows "permit_or_assessment_needed" with the catalogue's rule
-- from bgi_catalog.measure_constraints.
--
-- Check (read-only). Expect one row with function_exists, definer, search_path_empty,
-- anon_can_execute and public_cannot_execute all true, lombok_rows >= 1 with
-- lombok_buurt_found true, and buurt_rows >= 1. Before migration 071 this SELECT fails with
-- "function bgi_catalog.mcp_site_context(...) does not exist": run the migration first.
SELECT
  to_regprocedure('bgi_catalog.mcp_site_context(double precision,double precision,text)') IS NOT NULL
    AS function_exists,
  (SELECT p.prosecdef FROM pg_proc AS p
    WHERE p.oid = to_regprocedure('bgi_catalog.mcp_site_context(double precision,double precision,text)'))
    AS definer,
  (SELECT coalesce(p.proconfig, '{}') @> ARRAY['search_path=""'] OR coalesce(p.proconfig, '{}') @> ARRAY['search_path=']
     FROM pg_proc AS p
    WHERE p.oid = to_regprocedure('bgi_catalog.mcp_site_context(double precision,double precision,text)'))
    AS search_path_empty,
  has_function_privilege('anon', 'bgi_catalog.mcp_site_context(double precision,double precision,text)', 'EXECUTE')
    AS anon_can_execute,
  NOT EXISTS (
    SELECT 1 FROM pg_proc AS p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) AS a
    WHERE p.oid = to_regprocedure('bgi_catalog.mcp_site_context(double precision,double precision,text)')
      AND a.grantee = 0 AND a.privilege_type = 'EXECUTE'
  ) AS public_cannot_execute,
  -- Lombok-West, Utrecht (the point of golden question q1).
  (SELECT count(*) FROM bgi_catalog.mcp_site_context(52.0905, 5.0960, NULL)) AS lombok_rows,
  (SELECT bool_or(s.gemeente_code = 'GM0344' AND s.buurt_code IS NOT NULL)
     FROM bgi_catalog.mcp_site_context(52.0905, 5.0960, NULL) AS s) AS lombok_buurt_found,
  (SELECT count(*) FROM bgi_catalog.mcp_site_context(NULL, NULL,
     (SELECT s.buurt_code FROM bgi_catalog.mcp_site_context(52.0905, 5.0960, NULL) AS s
       WHERE s.buurt_code IS NOT NULL LIMIT 1))) AS buurt_rows;
