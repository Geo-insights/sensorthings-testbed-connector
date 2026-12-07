-- MCP / issue #51 item 4: every active BGI measure gets a slug.
--
-- NOT RUN. Prepared locally; Mathis reviews and runs it (Supabase SQL editor, project
-- upjxsqjnrnamsexrlkqx), after checks/051_mcp_data_audit.sql. Then copy it into
-- geo-insights-platform/supabase/migrations under the next free number.
--
-- Why: 14 active measures have no slug, so agents can reach them only by UUID, and
-- compare_measures / get_policy_requirements(measure_slug=...) cannot name them at all.
--
-- What:
-- 1. The 14 measures listed in #51 get the slugs below (by name prefix).
-- 2. A trigger gives every new or updated measure without a slug one derived from its
--    name (with -2, -3 ... if that slug is taken). measure_miner's discovery pipeline
--    (discovery/migration.py) inserts measures with neither slug nor status, and status
--    defaults to 'active': that is how the 14 lost theirs, and without the trigger the
--    constraint in step 3 would refuse every measure it discovers.
-- 3. Any other active measure still without a slug gets one through that trigger.
-- 4. Slugs become well-formed and required for active measures, so this cannot come back.
--    They are unique already (constraint bgi_measures_slug_key in the baseline). The slug
--    check PR #52 adds to the MCP server accepts exactly this format
--    (^[a-z0-9]+(-[a-z0-9]+)*$, at most 80 characters).
--
-- Safe to run twice: it only fills empty slugs, and the trigger and constraints are
-- replaced or created only if missing. It stops (and changes nothing) if an existing slug
-- is malformed.
--
-- Tested on a local database with every platform migration up to 060
-- (geo-insights-platform scripts/db-local.sh), then the platform's SQL tests.

BEGIN;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'bgi_catalog' AND table_name = 'bgi_measures'
                   AND column_name IN ('slug', 'status', 'name')
                 GROUP BY table_name HAVING count(*) = 3) THEN
    RAISE EXCEPTION 'bgi_catalog.bgi_measures lacks slug, status or name: this migration does not apply as written';
  END IF;
END $$;

-- 1. The measures named in #51. Name prefixes, so "Dune Nourishment (Zandsuppletie)" and
--    "Dune Nourishment" both match.
UPDATE bgi_catalog.bgi_measures AS m
SET slug = v.slug
FROM (VALUES
  ('Rooftop Agriculture',            'rooftop-agriculture'),
  ('Riparian Buffer Wetland',        'riparian-buffer-wetland'),
  ('Fen Meadow Rewetting',           'fen-meadow-rewetting'),
  ('Dune Nourishment',               'dune-nourishment'),
  ('Managed Salt Marsh',             'managed-salt-marsh'),
  ('Peatland Restoration',           'peatland-restoration'),
  ('Water Meadow',                   'water-meadow'),
  ('Floodplain Reconnection',        'floodplain-reconnection'),
  ('Dynamic Dune Landscape',         'dynamic-dune-landscape'),
  ('Brackish Transition Zone',       'brackish-transition-zone'),
  ('Terraced Retention Landscape',   'terraced-retention-landscape'),
  ('Allotment Garden',               'allotment-garden'),
  ('Vegetated Slope Stabilisation',  'vegetated-slope-stabilisation'),
  ('Side Channel Restoration',       'side-channel-restoration')
) AS v(name_prefix, slug)
WHERE (m.slug IS NULL OR m.slug = '')
  AND m.name ILIKE v.name_prefix || '%'
  AND NOT EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures o WHERE o.slug = v.slug);

-- 2. A slug from a name: lower case, accents folded, runs of other characters to one
--    hyphen, at most 76 characters so a "-NN" suffix still fits in 80.
CREATE OR REPLACE FUNCTION bgi_catalog.measure_slug_from_name(p_name text)
RETURNS text
LANGUAGE sql
IMMUTABLE
SET search_path = ''
AS $$
  SELECT coalesce(nullif(trim(BOTH '-' FROM left(trim(BOTH '-' FROM regexp_replace(
           translate(lower(coalesce(p_name, '')), 'áàâäãåéèêëíìîïóòôöõúùûüçñýÿ', 'aaaaaaeeeeiiiiooooouuuucnyy'),
           '[^a-z0-9]+', '-', 'g')), 76)), ''), 'measure');
$$;

-- Fills a missing slug on every insert and update. SECURITY DEFINER so the "is it taken"
-- check sees every measure, also ones the writer's own RLS hides (drafts of another org).
CREATE OR REPLACE FUNCTION bgi_catalog.bgi_measures_fill_slug()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
  base text;
  candidate text;
  n integer := 1;
BEGIN
  IF NEW.slug IS NULL OR NEW.slug = '' THEN
    base := bgi_catalog.measure_slug_from_name(NEW.name);
    candidate := base;
    WHILE EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures AS m
                  WHERE m.slug = candidate AND m.id IS DISTINCT FROM NEW.id) LOOP
      n := n + 1;
      candidate := base || '-' || n;
    END LOOP;
    NEW.slug := candidate;
  END IF;
  RETURN NEW;
END $$;

REVOKE ALL ON FUNCTION bgi_catalog.bgi_measures_fill_slug() FROM PUBLIC;

DROP TRIGGER IF EXISTS bgi_measures_fill_slug ON bgi_catalog.bgi_measures;
CREATE TRIGGER bgi_measures_fill_slug
  BEFORE INSERT OR UPDATE ON bgi_catalog.bgi_measures
  FOR EACH ROW EXECUTE FUNCTION bgi_catalog.bgi_measures_fill_slug();

-- 3. Anything else still without a slug: one UPDATE per row, so each one sees the slugs
--    the previous ones took. The trigger does the work.
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT id FROM bgi_catalog.bgi_measures
           WHERE status = 'active' AND (slug IS NULL OR slug = '') ORDER BY name LOOP
    UPDATE bgi_catalog.bgi_measures SET slug = NULL WHERE id = r.id;
  END LOOP;
END $$;

-- 4. Well-formed slugs only. Uniqueness is already enforced by bgi_measures_slug_key.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures
             WHERE slug IS NOT NULL AND slug !~ '^[a-z0-9]+(-[a-z0-9]+)*$') THEN
    RAISE EXCEPTION 'some slugs do not match ^[a-z0-9]+(-[a-z0-9]+)*$: fix them by hand, then rerun';
  END IF;
END $$;

-- On production this exists already (the baseline's unique constraint has this name).
CREATE UNIQUE INDEX IF NOT EXISTS bgi_measures_slug_key ON bgi_catalog.bgi_measures (slug);

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bgi_measures_slug_format') THEN
    ALTER TABLE bgi_catalog.bgi_measures
      ADD CONSTRAINT bgi_measures_slug_format CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND length(slug) <= 80);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bgi_measures_active_has_slug') THEN
    ALTER TABLE bgi_catalog.bgi_measures
      ADD CONSTRAINT bgi_measures_active_has_slug CHECK (status <> 'active' OR slug IS NOT NULL);
  END IF;
END $$;

COMMIT;

-- Check: the 14 measures from #51 with their new slugs, and no active measure without
-- one (that count is in every row). The SQL editor shows only this last result.
SELECT name, slug,
       (SELECT count(*) FROM bgi_catalog.bgi_measures WHERE status = 'active' AND slug IS NULL)
         AS active_without_slug
FROM bgi_catalog.bgi_measures
WHERE slug IN ('rooftop-agriculture', 'riparian-buffer-wetland', 'fen-meadow-rewetting', 'dune-nourishment',
               'managed-salt-marsh', 'peatland-restoration', 'water-meadow', 'floodplain-reconnection',
               'dynamic-dune-landscape', 'brackish-transition-zone', 'terraced-retention-landscape',
               'allotment-garden', 'vegetated-slope-stabilisation', 'side-channel-restoration')
ORDER BY name;
