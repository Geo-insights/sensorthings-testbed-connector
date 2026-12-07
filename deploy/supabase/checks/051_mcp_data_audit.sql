-- Issue #51 + RLS: read-only audit. Run this BEFORE the migrations in ../migrations/.
--
-- One SELECT, so the Supabase SQL editor (which shows only the last statement's result)
-- shows all of it, and a SELECT cannot write. Run it in the SQL editor (project
-- upjxsqjnrnamsexrlkqx), then export the result (CSV or JSON) and keep it: it says which
-- migrations apply as written, and is the "before" picture to compare with after.
--
-- Every row is (section, n, finding): the section number matches the migration it informs,
-- n numbers the rows within a section, finding is the row as JSON.
--
-- Tested on a local database with every platform migration up to 060
-- (geo-insights-platform scripts/db-local.sh), with and without data.

WITH
-- == 0. Do the tables and columns the migrations assume exist? =========================
s0_columns AS (
  SELECT table_schema, table_name, column_name, data_type
  FROM information_schema.columns
  WHERE (table_schema, table_name) IN (
          ('bgi_catalog', 'bgi_measures'), ('bgi_catalog', 'measure_policy_context'),
          ('geo_context', 'municipalities'), ('geo_context', 'buurt_indicators'),
          ('geo_context', 'neighborhoods'))
    AND column_name IN ('id', 'name', 'slug', 'status', 'visibility', 'measure_id', 'gemeente_code',
                        'gemeente_name', 'requirement_type', 'requirement_text', 'document_title',
                        'document_date', 'cbs_code', 'province', 'population', 'area_km2',
                        'buurtcode', 'municipality_code', 'valid_until', 'excluded')
  ORDER BY 1, 2, 3
),
-- mcp_04 needs measure_policy_context to be a table, not a view
s0_policy_table AS (
  SELECT table_schema, table_name, table_type
  FROM information_schema.tables
  WHERE table_schema = 'bgi_catalog' AND table_name = 'measure_policy_context'
),
-- == 1. Municipalities: province, population, area (#51 item 1) =======================
s1 AS (
  SELECT count(*) AS municipalities, count(province) AS with_province,
         count(population) AS with_population, count(area_km2) AS with_area,
         -- the CBS year shows in which merged municipalities exist
         bool_or(cbs_code = 'GM1992') AS has_voorne_aan_zee_2023,
         bool_or(cbs_code = 'GM0501') AS has_brielle_before_2023
  FROM geo_context.municipalities
),
-- == 2. Common names (#51 item 2): expect no 'Den Haag' today ===========================
s2 AS (
  SELECT cbs_code, name FROM geo_context.municipalities
  WHERE name ILIKE '%Den Haag%' OR name ILIKE '%s-Gravenhage%' OR name ILIKE '%Hertogenbosch%'
     OR name ILIKE '%Fryslân%' OR name ILIKE '%Fryslan%'
  ORDER BY cbs_code
),
-- == 3. buurt_indicators coverage (#51 item 3) ========================================
-- Few joins but many rows: the codes are from another CBS year than neighborhoods.
s3_coverage AS (
  SELECT (SELECT count(*) FROM geo_context.neighborhoods) AS neighborhoods,
         (SELECT count(*) FROM geo_context.buurt_indicators) AS indicator_rows,
         (SELECT count(*) FROM geo_context.buurt_indicators bi
            JOIN geo_context.neighborhoods n ON n.cbs_code = bi.buurtcode) AS indicator_rows_that_join,
         (SELECT count(*) FROM geo_context.buurt_indicators
            WHERE population_density IS NOT NULL OR good_health_pct IS NOT NULL
               OR dist_green_km IS NOT NULL) AS rows_with_any_value,
         (SELECT min(fetched_at) FROM geo_context.buurt_indicators) AS first_fetched,
         (SELECT max(fetched_at) FROM geo_context.buurt_indicators) AS last_fetched,
         (SELECT string_agg(DISTINCT source, ', ') FROM geo_context.buurt_indicators) AS sources
),
-- Code format on both sides (a year mismatch often shows as different prefixes or lengths).
s3_codes AS (
  SELECT * FROM (
    SELECT 'neighborhoods' AS side, left(cbs_code, 2) AS prefix, length(cbs_code) AS len, count(*) AS rows
    FROM geo_context.neighborhoods GROUP BY 1, 2, 3
    UNION ALL
    SELECT 'buurt_indicators', left(buurtcode, 2), length(buurtcode), count(*)
    FROM geo_context.buurt_indicators GROUP BY 1, 2, 3
  ) c ORDER BY side, rows DESC
),
-- The municipalities from the "done when" list of #51: buurten, and how many have values.
s3_sample AS (
  SELECT n.municipality_code,
         count(*) AS buurten,
         count(bi.buurtcode) AS with_indicator_row,
         count(bi.population_density) AS with_population_density,
         count(bi.dist_green_km) AS with_dist_green,
         count(bi.good_health_pct) AS with_good_health
  FROM geo_context.neighborhoods n
  LEFT JOIN geo_context.buurt_indicators bi ON bi.buurtcode = n.cbs_code
  WHERE n.municipality_code IN ('GM0599', 'GM0363', 'GM0344', 'GM0518', 'GM0772', 'GM0014')
  GROUP BY n.municipality_code ORDER BY n.municipality_code
),
-- == 4. Measure slugs (#51 item 4) ======================================================
s4_missing AS (
  SELECT id, name, name_nl, status, visibility, slug
  FROM bgi_catalog.bgi_measures
  WHERE status = 'active' AND (slug IS NULL OR slug = '')
  ORDER BY name
),
-- mcp_01 stops if any slug is malformed
s4_malformed AS (
  SELECT id, name, slug FROM bgi_catalog.bgi_measures
  WHERE slug IS NOT NULL AND slug !~ '^[a-z0-9]+(-[a-z0-9]+)*$'
  ORDER BY slug
),
-- == 5. Unrelated policy rows (#51 item 5): what mcp_04 would mark as excluded ==========
-- Review this list. Every row here disappears from the MCP after mcp_04 + mcp_05.
s5 AS (
  SELECT gemeente_code, gemeente_name, requirement_type, left(requirement_text, 300) AS text,
         document_title
  FROM bgi_catalog.measure_policy_context
  WHERE
    -- exclusion rule: keep identical in checks/051_mcp_data_audit.sql and migrations/mcp_04_policy_quality.sql
    (   (   -- graves and cremation. Not the bare word "graven": it is also the verb (sloten graven,
            -- een wadi graven), and those are BGI rules. \m is a word start, \M a word end.
            requirement_text ~* '(begraaf|begrav|\mgraf\M|\mgraf(vak|veld|monument|recht|ruiming|kelder|steen|bedekking)|\murn\M|\murnen|asbus|asverstrooi|crematie|crematori|lijkbezorging)'
         OR document_title ~* '(begraafplaats|crematori|lijkbezorging)'
            -- street lighting
         OR requirement_text ~* '(lichtmast|lantaarn|verlichting)'
         OR document_title ~* 'openbare verlichting')
        -- unless the rule is also about trees, planting or wildlife: old trees on a cemetery, the
        -- distance between a street tree and a lamp post, bat-friendly lighting (prod, 2026-12-07)
     AND requirement_text !~* '(boom|bomen|groen|beplant|planten|vegetatie|natuur|ecolog|ecodynam|fauna|vleermuis|insect|diervriendelijk|foerageer)')
    -- end exclusion rule
  ORDER BY gemeente_code, document_title
  LIMIT 200
),
-- == 6. Same rule linked to several measures; subsidies without an end date (#51 item 6)
s6_shared AS (
  SELECT gemeente_code, document_title, left(requirement_text, 120) AS text,
         count(DISTINCT measure_id) AS measures
  FROM bgi_catalog.measure_policy_context
  GROUP BY gemeente_code, document_title, requirement_text
  HAVING count(DISTINCT measure_id) > 1
  ORDER BY measures DESC
  LIMIT 100
),
-- Subsidies are requirement_type 'incentive' (the CHECK allows mandate, recommendation,
-- incentive). Old years with legal_status 'active' are the ones #51 means.
s6_subsidies AS (
  SELECT extract(year FROM document_date) AS year, legal_status, count(*) AS incentive_rows
  FROM bgi_catalog.measure_policy_context
  WHERE requirement_type = 'incentive'
  GROUP BY 1, 2 ORDER BY 1, 2
),
-- == 7. Implausible ranges (#51 item 7) ================================================
s7_green_roof_performance AS (
  SELECT m.slug, p.parameter_key, p.value_min, p.value_typical, p.value_max, p.confidence
  FROM bgi_catalog.measure_performance p JOIN bgi_catalog.bgi_measures m ON m.id = p.measure_id
  WHERE m.slug LIKE '%green-roof%' ORDER BY m.slug, p.parameter_key
),
s7_green_roof_costs AS (
  SELECT m.slug, c.cost_type, c.value_low, c.value_typical, c.value_high, c.unit_basis, c.currency
  FROM bgi_catalog.measure_costs c JOIN bgi_catalog.bgi_measures m ON m.id = c.measure_id
  WHERE m.slug LIKE '%green-roof%' ORDER BY m.slug, c.cost_type
),
-- any cost range whose high end is more than 50x its low end
s7_wide_costs AS (
  SELECT m.slug, m.name, c.cost_type, c.value_low, c.value_high, c.unit_basis
  FROM bgi_catalog.measure_costs c JOIN bgi_catalog.bgi_measures m ON m.id = c.measure_id
  WHERE c.value_low > 0 AND c.value_high / c.value_low > 50
  ORDER BY c.value_high / c.value_low DESC
),
-- == 8. RLS and grants on what the MCP reads with the (public) anon key ================
s8_rls AS (
  SELECT c.relname AS table_name, c.relrowsecurity AS rls_enabled, c.relforcerowsecurity AS rls_forced,
         coalesce(string_agg(p.polname || ' (' ||
                  CASE p.polcmd WHEN 'r' THEN 'select' WHEN 'a' THEN 'insert' WHEN 'w' THEN 'update'
                                WHEN 'd' THEN 'delete' ELSE 'all' END ||
                  CASE WHEN p.polpermissive THEN '' ELSE ', restrictive' END || ')', ', '
                  ORDER BY p.polname), '') AS policies
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_policy p ON p.polrelid = c.oid
  WHERE n.nspname = 'bgi_catalog' AND c.relkind IN ('r', 'p')
  GROUP BY c.relname, c.relrowsecurity, c.relforcerowsecurity
  ORDER BY rls_enabled, table_name
),
-- anon should only ever SELECT; any INSERT/UPDATE/DELETE is open to anyone with the key
s8_grants AS (
  SELECT grantee, table_name, string_agg(privilege_type, ', ' ORDER BY privilege_type) AS privileges
  FROM information_schema.role_table_grants
  WHERE table_schema = 'bgi_catalog' AND grantee IN ('anon', 'authenticated')
  GROUP BY grantee, table_name
  ORDER BY grantee, table_name
),
s8_measures AS (
  SELECT status, visibility, count(*) AS measures
  FROM bgi_catalog.bgi_measures GROUP BY 1, 2 ORDER BY 1, 2
),
-- mcp_05 hides rows without a measure_id from anon in every table but
-- measure_policy_context: how many are there?
s8_null_measure_id AS (
  SELECT c.table_name,
         (xpath('/row/n/text()', query_to_xml(format(
            'SELECT count(*) AS n FROM bgi_catalog.%I WHERE measure_id IS NULL', c.table_name),
            false, true, '')))[1]::text::bigint AS rows_without_measure_id
  FROM information_schema.columns c
  JOIN information_schema.tables t
    ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
  WHERE c.table_schema = 'bgi_catalog' AND c.column_name = 'measure_id'
  ORDER BY c.table_name
),
-- SECURITY DEFINER functions must pin search_path, or a caller can shadow what they use
s8_functions AS (
  SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args, p.prosecdef AS security_definer,
         p.proconfig AS settings, has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_can_execute
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname = 'bgi_catalog' AND p.prosecdef
  ORDER BY p.proname
)
SELECT section, n, finding FROM (
            SELECT '0a columns' AS section, row_number() OVER () AS n, to_jsonb(x) AS finding FROM s0_columns x
  UNION ALL SELECT '0b policy table', row_number() OVER (), to_jsonb(x) FROM s0_policy_table x
  UNION ALL SELECT '1 municipalities', row_number() OVER (), to_jsonb(x) FROM s1 x
  UNION ALL SELECT '2 common names', row_number() OVER (), to_jsonb(x) FROM s2 x
  UNION ALL SELECT '3a indicator coverage', row_number() OVER (), to_jsonb(x) FROM s3_coverage x
  UNION ALL SELECT '3b buurt code formats', row_number() OVER (), to_jsonb(x) FROM s3_codes x
  UNION ALL SELECT '3c indicators per municipality', row_number() OVER (), to_jsonb(x) FROM s3_sample x
  UNION ALL SELECT '4a active without slug', row_number() OVER (), to_jsonb(x) FROM s4_missing x
  UNION ALL SELECT '4b malformed slugs', row_number() OVER (), to_jsonb(x) FROM s4_malformed x
  UNION ALL SELECT '5 rows mcp_04 marks', row_number() OVER (), to_jsonb(x) FROM s5 x
  UNION ALL SELECT '6a rule on several measures', row_number() OVER (), to_jsonb(x) FROM s6_shared x
  UNION ALL SELECT '6b incentive rows per year', row_number() OVER (), to_jsonb(x) FROM s6_subsidies x
  UNION ALL SELECT '7a green roof performance', row_number() OVER (), to_jsonb(x) FROM s7_green_roof_performance x
  UNION ALL SELECT '7b green roof costs', row_number() OVER (), to_jsonb(x) FROM s7_green_roof_costs x
  UNION ALL SELECT '7c cost ranges over 50x', row_number() OVER (), to_jsonb(x) FROM s7_wide_costs x
  UNION ALL SELECT '8a rls and policies', row_number() OVER (), to_jsonb(x) FROM s8_rls x
  UNION ALL SELECT '8b anon and authenticated grants', row_number() OVER (), to_jsonb(x) FROM s8_grants x
  UNION ALL SELECT '8c measures by status', row_number() OVER (), to_jsonb(x) FROM s8_measures x
  UNION ALL SELECT '8d rows without measure_id', row_number() OVER (), to_jsonb(x) FROM s8_null_measure_id x
  UNION ALL SELECT '8e security definer functions', row_number() OVER (), to_jsonb(x) FROM s8_functions x
) audit
ORDER BY section, n;
