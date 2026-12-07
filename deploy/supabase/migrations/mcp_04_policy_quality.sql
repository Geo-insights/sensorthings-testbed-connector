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
-- 2. Rows whose text is about graves, cremation or street lighting are marked excluded,
--    unless they are also about trees, planting or wildlife (old trees on a cemetery,
--    bat-friendly lighting). On prod (audit 2026-12-07) that marks 7 of the 12 candidate
--    rows: 5 Rotterdam, 1 Bergeijk, 1 Molenlanden. Nothing is deleted:
--    `UPDATE ... SET excluded = false WHERE id = ...` undoes it for one row.
--    The rule lives in one function, bgi_catalog.policy_row_is_unrelated, and a trigger
--    applies it to every new row, so the policy miner cannot bring such rows back. Only on
--    INSERT: a row someone set back to excluded = false stays that way, also when the miner
--    upserts it again (its upsert does not send `excluded`).
-- 3. valid_until is left empty: end dates must come from the documents. The MCP server of
--    PR #52 reports a subsidy without valid_until as "end date unknown", never as open.
--
-- Duplicate links (one rule linked to several measures) are not changed: that can be
-- right. The MCP server of PR #52 shows such a rule once, with all its measures.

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

-- The rule. Same as section 5 of the audit (a test checks they are identical). \m and \M
-- are word boundaries, so "graf" does not match "grafiek" or "fotografie" and "urn" does not
-- match "turnen". Tested on sentences such as "sloten graven" and "het graven van een wadi"
-- (kept), "grafvakken worden geruimd" and "urnenmuur" (marked), and on the 12 prod rows the
-- audit listed on 2026-12-07 ("bomen op begraafplaatsen behouden", "vleermuisvriendelijke
-- verlichting" kept).
CREATE OR REPLACE FUNCTION bgi_catalog.policy_row_is_unrelated(requirement_text text, document_title text)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
SET search_path = ''
AS $$
  SELECT coalesce(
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
  , false);
$$;

COMMENT ON FUNCTION bgi_catalog.policy_row_is_unrelated(text, text) IS
  'True for a policy row about graves, cremation or street lighting that is not also about '
  'trees, planting or wildlife: a wrong match by the policy miner (issue #51, mcp_04).';

UPDATE bgi_catalog.measure_policy_context
SET excluded = true,
    exclusion_reason = 'mcp_04 (#51): about graves, cremation or street lighting, not BGI'
WHERE NOT excluded
  AND bgi_catalog.policy_row_is_unrelated(requirement_text, document_title);

-- New rows: the same rule, as they come in.
CREATE OR REPLACE FUNCTION bgi_catalog.measure_policy_context_mark_unrelated()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
  IF bgi_catalog.policy_row_is_unrelated(NEW.requirement_text, NEW.document_title) THEN
    NEW.excluded := true;
    NEW.exclusion_reason := coalesce(NEW.exclusion_reason,
      'mcp_04 trigger (#51): about graves, cremation or street lighting, not BGI');
  END IF;
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS measure_policy_context_mark_unrelated ON bgi_catalog.measure_policy_context;
CREATE TRIGGER measure_policy_context_mark_unrelated
  BEFORE INSERT ON bgi_catalog.measure_policy_context
  FOR EACH ROW EXECUTE FUNCTION bgi_catalog.measure_policy_context_mark_unrelated();

CREATE INDEX IF NOT EXISTS measure_policy_context_gemeente_visible_idx
  ON bgi_catalog.measure_policy_context (gemeente_code) WHERE NOT excluded;

COMMIT;

-- Check (one result): the rows now excluded. On prod (audit 2026-12-07) expect 7:
-- Rotterdam 5, Bergeijk 1, Molenlanden 1.
SELECT gemeente_name, requirement_type, left(requirement_text, 120) AS text
FROM bgi_catalog.measure_policy_context
WHERE excluded
ORDER BY gemeente_name, requirement_text;
