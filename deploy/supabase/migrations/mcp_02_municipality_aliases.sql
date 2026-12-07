-- MCP / issue #51 item 2: common municipality names ("Den Haag") find the municipality.
--
-- NOT RUN. Prepared locally; Mathis reviews and runs it after mcp_geo_context.sql (it
-- replaces bgi_catalog.mcp_find_municipalities from that file). Then copy it into
-- geo-insights-platform/supabase/migrations under the next free number.
--
-- Why: geo_context.municipalities holds the CBS names, so lookup_municipality("Den Haag")
-- finds nothing ('s-Gravenhage), "Sudwest-Fryslan" without accents misses Súdwest-Fryslân,
-- and province "Friesland" or "Fryslan" misses Fryslân. Agents use the everyday spelling.
--
-- What:
-- 1. geo_context.municipality_aliases(alias, cbs_code): other names a municipality goes by.
--    Seeded with the names below; an alias whose code is not in municipalities is skipped
--    (and listed by the check at the bottom), so a wrong code cannot point anywhere.
-- 2. mcp_find_municipalities also matches aliases, ignores accents, takes "Friesland" for
--    the province Fryslân, and ranks an exact name or exact alias
--    first. Same signature, same columns: the MCP server needs no change.
--
-- The alias table lives in geo_context (not exposed over REST); only the function, which
-- returns public CBS data, can read it.

BEGIN;

CREATE TABLE IF NOT EXISTS geo_context.municipality_aliases (
  alias     text PRIMARY KEY,
  cbs_code  text NOT NULL REFERENCES geo_context.municipalities (cbs_code) ON DELETE CASCADE,
  note      text
);
CREATE INDEX IF NOT EXISTS municipality_aliases_cbs_code_idx ON geo_context.municipality_aliases (cbs_code);
CREATE UNIQUE INDEX IF NOT EXISTS municipality_aliases_alias_lower_idx ON geo_context.municipality_aliases (lower(alias));

-- The codes below are CBS gemeentecodes; verify any you doubt against the municipalities
-- table (the check at the bottom lists aliases that were skipped).
INSERT INTO geo_context.municipality_aliases (alias, cbs_code, note)
SELECT v.alias, v.cbs_code, v.note
FROM (VALUES
  ('Den Haag',           'GM0518', 'everyday name of ''s-Gravenhage'),
  ('The Hague',          'GM0518', 'English name of ''s-Gravenhage'),
  ('Den Bosch',          'GM0796', 'everyday name of ''s-Hertogenbosch')
) AS v(alias, cbs_code, note)
WHERE EXISTS (SELECT 1 FROM geo_context.municipalities m WHERE m.cbs_code = v.cbs_code)
ON CONFLICT (alias) DO NOTHING;

CREATE OR REPLACE FUNCTION bgi_catalog.mcp_find_municipalities(
  p_name     text    DEFAULT NULL,
  p_province text    DEFAULT NULL,
  p_code     text    DEFAULT NULL,
  p_limit    integer DEFAULT 20
)
RETURNS TABLE (cbs_code text, name text, province text, population integer, area_km2 numeric)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
  -- Accents do not count (Súdwest-Fryslân = Sudwest-Fryslan), and the province Fryslân is
  -- also found as Friesland: agents type the everyday spelling.
  WITH q AS (
    SELECT translate(lower(nullif(trim(p_name), '')), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') AS name,
           CASE WHEN lower(trim(p_province)) = 'friesland' THEN 'fryslan'
                ELSE translate(lower(nullif(trim(p_province), '')), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') END AS province
  )
  SELECT m.cbs_code, m.name, m.province, m.population, m.area_km2
  FROM geo_context.municipalities AS m, q
  WHERE (p_code IS NULL OR m.cbs_code = upper(p_code))
    AND (q.name IS NULL
         OR translate(lower(m.name), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') LIKE '%' || q.name || '%'
         OR EXISTS (SELECT 1 FROM geo_context.municipality_aliases AS a
                    WHERE a.cbs_code = m.cbs_code AND translate(lower(a.alias), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') LIKE '%' || q.name || '%'))
    AND (q.province IS NULL OR translate(lower(m.province), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') LIKE '%' || q.province || '%')
  -- An exact name or alias first ("Bergen (NH)" vs "Bergen (L)", "Den Haag" vs "Den Helder").
  ORDER BY (q.name IS NOT NULL AND (
              translate(lower(m.name), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') = q.name
              OR EXISTS (SELECT 1 FROM geo_context.municipality_aliases AS a
                         WHERE a.cbs_code = m.cbs_code AND translate(lower(a.alias), 'áàâäéèêëíìîïóòôöúùûüý', 'aaaaeeeeiiiioooouuuuy') = q.name))) DESC,
           m.name
  LIMIT least(greatest(coalesce(p_limit, 20), 1), 50);
$$;

COMMENT ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer) IS
  'MCP server: municipalities by partial name or alias, province or CBS code (public CBS data). '
  'In bgi_catalog because only that schema is exposed over REST.';

-- CREATE OR REPLACE keeps the grants of the existing function; restated for a fresh database.
REVOKE ALL ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer)
  TO anon, authenticated, service_role;

COMMIT;

NOTIFY pgrst, 'reload schema';

-- Check (one result, the SQL editor shows only the last): 'Den Haag' finds GM0518 first,
-- and aliases_skipped (codes not in geo_context.municipalities) is 0.
SELECT f.cbs_code, f.name,
       (SELECT count(*) FROM (VALUES ('Den Haag'), ('The Hague'), ('Den Bosch')) AS v(alias)
        WHERE NOT EXISTS (SELECT 1 FROM geo_context.municipality_aliases a WHERE a.alias = v.alias))
         AS aliases_skipped
FROM bgi_catalog.mcp_find_municipalities('Den Haag') AS f;
