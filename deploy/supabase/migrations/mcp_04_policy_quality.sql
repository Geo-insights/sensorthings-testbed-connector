-- MCP / issue #51 items 5 and 6: unrelated policy rows, and subsidies without an end date.
--
-- NOT RUN. Prepared locally; Mathis reviews and runs it, after looking at section 5 of
-- checks/051_mcp_data_audit.sql (the rows this marks). Then copy it into
-- geo-insights-platform/supabase/migrations under the next free number.
--
-- Why: get_policy_requirements for Rotterdam lists rules about grave plots, lamp posts and
-- cremation ovens under "straatbomen" (wrong matches from the policy miner), and 2021/2022
-- subsidies with no end date look open.
--
-- What:
-- 1. measure_policy_context gets three columns:
--      excluded boolean NOT NULL DEFAULT false   -- hidden from the MCP (mcp_05 adds the policy)
--      exclusion_reason text                     -- why, for the record and for undoing
--      valid_until date                          -- end of a subsidy or rule, when known
-- 2. Rows whose text is about graves, cremation or street lighting are marked excluded.
--    Nothing is deleted: `UPDATE ... SET excluded = false WHERE exclusion_reason = ...`
--    undoes it. The policy miner should learn the same exclusions (platform side).
-- 3. valid_until is left empty: end dates must come from the documents. The MCP server
--    reports a subsidy without valid_until as "end date unknown", never as open.
--
-- Duplicate links (one rule linked to several measures) are not changed: that can be
-- right. The MCP server now shows such a rule once, with all its measures.

BEGIN;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                 WHERE table_schema = 'bgi_catalog' AND table_name = 'measure_policy_context'
                   AND table_type = 'BASE TABLE') THEN
    RAISE EXCEPTION 'bgi_catalog.measure_policy_context is not a table (a view?): add these columns to the table behind it instead';
  END IF;
END $$;

ALTER TABLE bgi_catalog.measure_policy_context
  ADD COLUMN IF NOT EXISTS excluded boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS exclusion_reason text,
  ADD COLUMN IF NOT EXISTS valid_until date;

COMMENT ON COLUMN bgi_catalog.measure_policy_context.excluded IS
  'Hidden from public readers (MCP): a wrong match by the policy miner. See exclusion_reason.';
COMMENT ON COLUMN bgi_catalog.measure_policy_context.valid_until IS
  'Last day the subsidy or rule applies, when the document says. NULL: unknown, not open-ended.';

-- Same patterns as section 5 of the audit. \m and \M are word boundaries, so "graf" does
-- not match "grafiek" or "fotografie" and "urn" does not match "turn".
UPDATE bgi_catalog.measure_policy_context
SET excluded = true,
    exclusion_reason = 'mcp_04 (#51): about graves, cremation or street lighting, not BGI'
WHERE NOT excluded
  AND (requirement_text ~* '(\mgraf\M|\mgraven\M|begraaf|begraven|lantaarn|lichtmast|crematie|crematori|\murn\M|asbus|grafmonument)'
       OR document_title ~* '(begraafplaats|crematori|lijkbezorging|openbare verlichting)');

CREATE INDEX IF NOT EXISTS measure_policy_context_gemeente_visible_idx
  ON bgi_catalog.measure_policy_context (gemeente_code) WHERE NOT excluded;

COMMIT;

-- Checks: how many rows were marked, per municipality; and Rotterdam's remaining rows.
SELECT gemeente_code, gemeente_name, count(*) AS excluded_rows
FROM bgi_catalog.measure_policy_context WHERE excluded GROUP BY 1, 2 ORDER BY 3 DESC;
SELECT requirement_type, left(requirement_text, 120) AS text
FROM bgi_catalog.measure_policy_context
WHERE gemeente_code = 'GM0599' AND NOT excluded
ORDER BY requirement_type LIMIT 50;
