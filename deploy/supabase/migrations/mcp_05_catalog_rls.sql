-- MCP release checklist (security): row-level security on what the public anon key can read.
--
-- NOT RUN. Prepared locally; Mathis reviews and runs it after mcp_04, and after sections 8a-8e
-- of checks/051_mcp_data_audit.sql. Then copy it into geo-insights-platform/supabase/
-- migrations under the next free number.
--
-- Why: the MCP server reads bgi_catalog with the anon key, and that key is public (the
-- pricing page ships it). Whatever anon may do on bgi_catalog over REST, anyone may do. So:
-- anon must never write, must not see inactive measures or their data, and must not see
-- policy rows marked excluded (mcp_04).
--
-- How, without breaking the platform:
-- 1. anon loses every privilege but SELECT on every bgi_catalog table, view and
--    materialized view. anon never needs them; if the platform wrote through anon, that was
--    the hole. Views count too: a simple view without security_invoker is writable, and a
--    write through it runs with the view owner's rights, past RLS.
-- 2. On tables where RLS is off: RLS goes on, with policies that let through exactly what
--    the grants allowed before (a SELECT policy for anon and authenticated; for
--    authenticated, a write policy only where it already has write grants). Nothing that
--    works today stops working, except anon writes. Tighten the authenticated policies in
--    the platform later; the audit lists them.
-- 3. RESTRICTIVE policies for anon only. Restrictive policies are ANDed with every other
--    policy, so they can only narrow what anon sees, whatever policies exist already:
--      bgi_measures                       status = 'active'
--      tables with measure_id             the measure is active
--      measure_policy_context             not excluded (and its measure, if any, is active)
--    authenticated and service_role are not affected.
--
-- Tables with RLS already on keep their policies; only steps 1 and 3 touch them.

BEGIN;

DO $$
DECLARE
  t record;
  has_auth_write boolean;
BEGIN
  -- 1. anon never writes: tables, views and materialized views.
  FOR t IN
    SELECT c.relname
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'bgi_catalog' AND c.relkind IN ('r', 'p', 'v', 'm')
  LOOP
    EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON bgi_catalog.%I FROM anon',
                   t.relname);
  END LOOP;

  FOR t IN
    SELECT c.oid, c.relname, c.relrowsecurity
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'bgi_catalog' AND c.relkind IN ('r', 'p')
  LOOP

    -- 2. RLS on, with today's access as policies.
    IF NOT t.relrowsecurity THEN
      EXECUTE format('ALTER TABLE bgi_catalog.%I ENABLE ROW LEVEL SECURITY', t.relname);
      EXECUTE format('CREATE POLICY catalog_read ON bgi_catalog.%I FOR SELECT TO anon, authenticated USING (true)',
                     t.relname);
      has_auth_write := has_table_privilege('authenticated', t.oid, 'INSERT')
                     OR has_table_privilege('authenticated', t.oid, 'UPDATE')
                     OR has_table_privilege('authenticated', t.oid, 'DELETE');
      IF has_auth_write THEN
        EXECUTE format('CREATE POLICY catalog_write_authenticated ON bgi_catalog.%I FOR ALL TO authenticated '
                       'USING (true) WITH CHECK (true)', t.relname);
        RAISE NOTICE 'bgi_catalog.%: authenticated keeps its write access (review: should only admins write?)',
                     t.relname;
      END IF;
      RAISE NOTICE 'bgi_catalog.%: RLS enabled', t.relname;
    END IF;
  END LOOP;
END $$;

-- 3. Narrow what anon sees. DROP + CREATE so a rerun replaces rather than duplicates.
DROP POLICY IF EXISTS anon_active_only ON bgi_catalog.bgi_measures;
CREATE POLICY anon_active_only ON bgi_catalog.bgi_measures
  AS RESTRICTIVE FOR SELECT TO anon
  USING (status = 'active');

DO $$
DECLARE
  t record;
BEGIN
  FOR t IN
    SELECT c.table_name
    FROM information_schema.columns c
    JOIN information_schema.tables tb
      ON tb.table_schema = c.table_schema AND tb.table_name = c.table_name AND tb.table_type = 'BASE TABLE'
    WHERE c.table_schema = 'bgi_catalog' AND c.column_name = 'measure_id'
      AND c.table_name <> 'measure_policy_context'
  LOOP
    EXECUTE format('DROP POLICY IF EXISTS anon_active_measure_only ON bgi_catalog.%I', t.table_name);
    -- The subquery reads bgi_measures as anon, so anon_active_only applies inside it too.
    EXECUTE format('CREATE POLICY anon_active_measure_only ON bgi_catalog.%I AS RESTRICTIVE FOR SELECT TO anon '
                   'USING (EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures m '
                   'WHERE m.id = measure_id AND m.status = ''active''))', t.table_name);
    RAISE NOTICE 'bgi_catalog.%: anon sees rows of active measures only', t.table_name;
  END LOOP;
END $$;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema = 'bgi_catalog' AND table_name = 'measure_policy_context'
               AND column_name = 'excluded') THEN
    DROP POLICY IF EXISTS anon_visible_policy_rows ON bgi_catalog.measure_policy_context;
    CREATE POLICY anon_visible_policy_rows ON bgi_catalog.measure_policy_context
      AS RESTRICTIVE FOR SELECT TO anon
      USING (NOT excluded
             AND (measure_id IS NULL
                  OR EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures m
                             WHERE m.id = measure_id AND m.status = 'active')));
  ELSE
    RAISE EXCEPTION 'measure_policy_context has no excluded column: run mcp_04 first';
  END IF;
END $$;

-- The policies look rows up by measure id; make sure that is an index scan.
DO $$
DECLARE
  t record;
BEGIN
  FOR t IN
    SELECT c.table_name FROM information_schema.columns c
    JOIN information_schema.tables tb
      ON tb.table_schema = c.table_schema AND tb.table_name = c.table_name AND tb.table_type = 'BASE TABLE'
    WHERE c.table_schema = 'bgi_catalog' AND c.column_name = 'measure_id'
  LOOP
    EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON bgi_catalog.%I (measure_id)',
                   t.table_name || '_measure_id_idx', t.table_name);
  END LOOP;
END $$;

COMMIT;

-- Checks as anon (the role the MCP server and the public key use); psql shows them, the
-- SQL editor does not. Expect only 'active', 0 cost rows of inactive measures, 0 excluded
-- policy rows.
BEGIN READ ONLY;
SET LOCAL ROLE anon;
SELECT status, count(*) FROM bgi_catalog.bgi_measures GROUP BY status;
SELECT count(*) AS inactive_cost_rows FROM bgi_catalog.measure_costs c
  WHERE NOT EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures m WHERE m.id = c.measure_id);
SELECT count(*) AS excluded_rows_visible FROM bgi_catalog.measure_policy_context WHERE excluded;
RESET ROLE;
ROLLBACK;

-- Check (one result, what the SQL editor shows). Expect anon_write_grants 0,
-- tables_without_rls 0, anon_policies = 1 + the number of tables with measure_id.
SELECT
  (SELECT count(*) FROM information_schema.role_table_grants
    WHERE table_schema = 'bgi_catalog' AND grantee = 'anon' AND privilege_type <> 'SELECT')
    AS anon_write_grants,
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'bgi_catalog' AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity)
    AS tables_without_rls,
  (SELECT count(*) FROM pg_policies
    WHERE schemaname = 'bgi_catalog' AND policyname IN ('anon_active_only', 'anon_active_measure_only',
                                                         'anon_visible_policy_rows'))
    AS anon_policies,
  (SELECT count(DISTINCT c.table_name) FROM information_schema.columns c
    JOIN information_schema.tables t
      ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
    WHERE c.table_schema = 'bgi_catalog' AND c.column_name = 'measure_id')
    AS tables_with_measure_id;
