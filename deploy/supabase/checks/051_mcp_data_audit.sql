-- Issue #51 + RLS: read-only audit. Run this BEFORE the migrations in ../migrations/.
--
-- It changes nothing: every statement is a SELECT (the transaction is READ ONLY, so a
-- mistake cannot write). Run it in the Supabase SQL editor (project upjxsqjnrnamsexrlkqx)
-- and keep the output: it says which migrations apply as written, and is the "before"
-- picture to compare with after.
--
-- Prepared locally from the tables and columns the MCP server queries; the platform
-- schema itself was not available. Where a check names a column that does not exist,
-- that is a finding too: the migration that needs it will refuse to run.

BEGIN READ ONLY;

-- == 0. Do the tables and columns the migrations assume exist? ==========================
SELECT table_schema, table_name, column_name, data_type
FROM information_schema.columns
WHERE (table_schema, table_name) IN (
        ('bgi_catalog', 'bgi_measures'), ('bgi_catalog', 'measure_policy_context'),
        ('geo_context', 'municipalities'), ('geo_context', 'buurt_indicators'),
        ('geo_context', 'neighborhoods'))
  AND column_name IN ('id', 'name', 'slug', 'status', 'measure_id', 'gemeente_code',
                      'gemeente_name', 'requirement_type', 'requirement_text', 'document_title',
                      'document_date', 'cbs_code', 'province', 'population', 'area_km2',
                      'buurtcode', 'municipality_code', 'valid_until', 'excluded')
ORDER BY 1, 2, 3;

-- Is measure_policy_context a table or a view? (migration mcp_04 needs a table)
SELECT table_schema, table_name, table_type
FROM information_schema.tables
WHERE table_schema = 'bgi_catalog' AND table_name = 'measure_policy_context';

-- == 1. Municipalities: province, population, area (#51 item 1) ========================
SELECT count(*) AS municipalities,
       count(province) AS with_province,
       count(population) AS with_population,
       count(area_km2) AS with_area
FROM geo_context.municipalities;

-- == 2. Common names (#51 item 2): expect 0 rows today for 'Den Haag' ===================
SELECT cbs_code, name FROM geo_context.municipalities
WHERE name ILIKE '%Den Haag%' OR name ILIKE '%s-Gravenhage%' OR name ILIKE '%Hertogenbosch%'
   OR name ILIKE '%Fryslân%' OR name ILIKE '%Fryslan%';

-- == 3. buurt_indicators coverage (#51 item 3) =========================================
-- Rows, and how many join to a neighbourhood. Few joins but many rows: the codes are from
-- another CBS year than geo_context.neighborhoods.
SELECT (SELECT count(*) FROM geo_context.neighborhoods) AS neighborhoods,
       (SELECT count(*) FROM geo_context.buurt_indicators) AS indicator_rows,
       (SELECT count(*) FROM geo_context.buurt_indicators bi
          JOIN geo_context.neighborhoods n ON n.cbs_code = bi.buurtcode) AS indicator_rows_that_join,
       (SELECT count(*) FROM geo_context.buurt_indicators
          WHERE population_density IS NOT NULL OR good_health_pct IS NOT NULL) AS rows_with_any_value;

-- Code format on both sides (a year mismatch often shows as different prefixes or lengths).
SELECT 'neighborhoods' AS side, left(cbs_code, 2) AS prefix, length(cbs_code) AS len, count(*)
FROM geo_context.neighborhoods GROUP BY 1, 2, 3
UNION ALL
SELECT 'buurt_indicators', left(buurtcode, 2), length(buurtcode), count(*)
FROM geo_context.buurt_indicators GROUP BY 1, 2, 3
ORDER BY 1, 4 DESC;

-- Sample buurten from the "done when" list of #51: do they have indicators?
SELECT n.cbs_code, n.name, n.municipality_code,
       bi.buurtcode IS NOT NULL AS has_row, bi.population_density, bi.good_health_pct
FROM geo_context.neighborhoods n
LEFT JOIN geo_context.buurt_indicators bi ON bi.buurtcode = n.cbs_code
WHERE n.municipality_code IN ('GM0599', 'GM0363', 'GM0344', 'GM0518', 'GM0772', 'GM0014')
ORDER BY n.municipality_code, n.cbs_code
LIMIT 60;

-- == 4. Active measures without a slug (#51 item 4) ====================================
SELECT id, name, name_nl, status, slug
FROM bgi_catalog.bgi_measures
WHERE status = 'active' AND (slug IS NULL OR slug = '')
ORDER BY name;

-- Slugs that would collide (must be 0 rows before mcp_01 adds a unique index).
SELECT slug, count(*) FROM bgi_catalog.bgi_measures
WHERE slug IS NOT NULL GROUP BY slug HAVING count(*) > 1;

-- == 5. Unrelated policy rows (#51 item 5): what mcp_04 would mark as excluded ===========
-- Review this list. Every row here disappears from the MCP after mcp_04 + mcp_05.
SELECT gemeente_code, gemeente_name, requirement_type, left(requirement_text, 160) AS text,
       document_title
FROM bgi_catalog.measure_policy_context
WHERE requirement_text ~* '(\mgraf\M|\mgraven\M|begraaf|begraven|lantaarn|lichtmast|crematie|crematori|\murn\M|asbus|grafmonument)'
   OR document_title ~* '(begraafplaats|crematori|lijkbezorging|openbare verlichting)'
ORDER BY gemeente_code, document_title
LIMIT 200;

-- == 6. Same rule linked to several measures (#51 item 6) ================================
-- Not always wrong (one subsidy can cover green roofs and facade gardens), so mcp_04 does
-- not change these; the MCP now shows such a rule once with all its measures.
SELECT gemeente_code, document_title, left(requirement_text, 120) AS text,
       count(DISTINCT measure_id) AS measures
FROM bgi_catalog.measure_policy_context
GROUP BY gemeente_code, document_title, requirement_text
HAVING count(DISTINCT measure_id) > 1
ORDER BY measures DESC
LIMIT 100;

-- Subsidies with no end date, by publication year (2021/2022 ones look open today).
SELECT extract(year FROM document_date) AS year, count(*) AS subsidies
FROM bgi_catalog.measure_policy_context
WHERE requirement_type ILIKE '%subsid%'
GROUP BY 1 ORDER BY 1;

-- == 7. Implausible ranges (#51 item 7): green roof cooling and cost ======================
SELECT m.slug, p.parameter_key, p.value_min, p.value_typical, p.value_max, p.confidence
FROM bgi_catalog.measure_performance p JOIN bgi_catalog.bgi_measures m ON m.id = p.measure_id
WHERE m.slug LIKE '%green-roof%' ORDER BY m.slug, p.parameter_key;

SELECT m.slug, c.cost_type, c.value_low, c.value_typical, c.value_high, c.unit_basis, c.currency
FROM bgi_catalog.measure_costs c JOIN bgi_catalog.bgi_measures m ON m.id = c.measure_id
WHERE m.slug LIKE '%green-roof%' ORDER BY m.slug, c.cost_type;

-- Any range whose high end is more than 50x its low end, across all measures.
SELECT m.slug, c.cost_type, c.value_low, c.value_high, c.unit_basis
FROM bgi_catalog.measure_costs c JOIN bgi_catalog.bgi_measures m ON m.id = c.measure_id
WHERE c.value_low > 0 AND c.value_high / c.value_low > 50
ORDER BY c.value_high / c.value_low DESC;

-- == 8. RLS and grants on everything the MCP reads with the (public) anon key ==========
-- Tables in bgi_catalog: is RLS on, and which policies exist?
SELECT c.relname AS table_name, c.relrowsecurity AS rls_enabled, c.relforcerowsecurity AS rls_forced,
       coalesce(string_agg(p.polname || ' (' ||
                CASE p.polcmd WHEN 'r' THEN 'select' WHEN 'a' THEN 'insert' WHEN 'w' THEN 'update'
                              WHEN 'd' THEN 'delete' ELSE 'all' END ||
                CASE WHEN p.polpermissive THEN '' ELSE ', restrictive' END || ')', ', '), '') AS policies
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_policy p ON p.polrelid = c.oid
WHERE n.nspname = 'bgi_catalog' AND c.relkind IN ('r', 'p')
GROUP BY c.relname, c.relrowsecurity, c.relforcerowsecurity
ORDER BY rls_enabled, table_name;

-- What anon and authenticated may do on bgi_catalog tables and views. anon should only
-- ever SELECT; any INSERT/UPDATE/DELETE here is open to anyone holding the public key.
SELECT grantee, table_name, string_agg(privilege_type, ', ' ORDER BY privilege_type) AS privileges
FROM information_schema.role_table_grants
WHERE table_schema = 'bgi_catalog' AND grantee IN ('anon', 'authenticated')
GROUP BY grantee, table_name
ORDER BY grantee, table_name;

-- Can anon read an inactive measure today? (rows here = yes, through the REST API)
SELECT status, count(*) FROM bgi_catalog.bgi_measures GROUP BY status;

-- SECURITY DEFINER functions in bgi_catalog: each must pin search_path, or a caller can
-- shadow the objects it uses.
SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args, p.prosecdef AS security_definer,
       p.proconfig AS settings,
       has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_can_execute
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'bgi_catalog'
ORDER BY p.prosecdef DESC, p.proname;

ROLLBACK;
