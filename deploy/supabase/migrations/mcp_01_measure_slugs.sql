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
-- 2. Any other active measure still without a slug gets one derived from its name.
-- 3. Slugs become unique, well-formed, and required for active measures, so this cannot
--    come back. The MCP server accepts exactly this format (mcp_server/validation.py:
--    ^[a-z0-9]+(-[a-z0-9]+)*$, at most 80 characters).
--
-- Safe to run twice: it only fills empty slugs, and the constraints are created only if
-- missing. It stops (and changes nothing) if two measures would get the same slug.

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

-- 2. Anything else: lower case, accents folded, runs of other characters to one hyphen.
UPDATE bgi_catalog.bgi_measures
SET slug = left(trim(BOTH '-' FROM regexp_replace(
             translate(lower(name), 'áàâäãåéèêëíìîïóòôöõúùûüçñýÿ', 'aaaaaaeeeeiiiiooooouuuucnyy'),
             '[^a-z0-9]+', '-', 'g')), 80)
WHERE status = 'active' AND (slug IS NULL OR slug = '');

-- 3. Stop on duplicates before the unique index would.
DO $$
DECLARE dup text;
BEGIN
  SELECT string_agg(slug, ', ') INTO dup FROM (
    SELECT slug FROM bgi_catalog.bgi_measures WHERE slug IS NOT NULL GROUP BY slug HAVING count(*) > 1
  ) d;
  IF dup IS NOT NULL THEN
    RAISE EXCEPTION 'duplicate slugs after the update: %. Give these measures distinct slugs by hand, then rerun.', dup;
  END IF;
  IF EXISTS (SELECT 1 FROM bgi_catalog.bgi_measures
             WHERE slug IS NOT NULL AND slug !~ '^[a-z0-9]+(-[a-z0-9]+)*$') THEN
    RAISE EXCEPTION 'some slugs do not match ^[a-z0-9]+(-[a-z0-9]+)*$: fix them by hand, then rerun';
  END IF;
END $$;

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

-- Check: expect 0 rows, then the 14 measures from #51 with their new slugs.
SELECT id, name FROM bgi_catalog.bgi_measures WHERE status = 'active' AND slug IS NULL;
SELECT name, slug FROM bgi_catalog.bgi_measures
WHERE slug IN ('rooftop-agriculture', 'riparian-buffer-wetland', 'fen-meadow-rewetting', 'dune-nourishment',
               'managed-salt-marsh', 'peatland-restoration', 'water-meadow', 'floodplain-reconnection',
               'dynamic-dune-landscape', 'brackish-transition-zone', 'terraced-retention-landscape',
               'allotment-garden', 'vegetated-slope-stabilisation', 'side-channel-restoration')
ORDER BY name;
