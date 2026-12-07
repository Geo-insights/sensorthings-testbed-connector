-- MCP / issue #51 item 1: province, population and area for every municipality.
--
-- NOT RUN. Prepared locally; Mathis reviews and runs it. It needs data first (step 0).
-- Then copy it into geo-insights-platform/supabase/migrations under the next free number
-- (the data load itself is not a migration; record where the CSV came from instead).
--
-- Why: geo_context.municipalities has no province, population or area_km2 in any row, so
-- lookup_municipality(province="Zeeland") returns nothing and every result shows nulls.
--
-- Step 0, by hand: the numbers come from CBS, not from this file.
--   Download CBS "Kerncijfers wijken en buurten" at gemeente level, for the same year as
--   the municipality geometry (so the codes match), with the columns gemeentecode,
--   provincie (name), aantal inwoners and oppervlakte land (km2 or ha; convert to km2).
--   Load it into the staging table below with the Supabase table editor (Import CSV):
--     cbs_code text      e.g. GM0599
--     province text      e.g. Zuid-Holland
--     population integer
--     area_km2 numeric   land area in km2
--
-- What this file does: creates the staging table (if missing), refuses to run if it looks
-- incomplete or its codes do not match, fills the three columns, and keeps the staging
-- table for the record (drop it once the platform migration notes the source).

BEGIN;

CREATE TABLE IF NOT EXISTS geo_context.cbs_municipality_figures_staging (
  cbs_code   text PRIMARY KEY,
  province   text NOT NULL,
  population integer,
  area_km2   numeric
);

DO $$
DECLARE
  staged int; matched int; total int; bad_province int;
BEGIN
  SELECT count(*) INTO staged FROM geo_context.cbs_municipality_figures_staging;
  SELECT count(*) INTO total FROM geo_context.municipalities;
  SELECT count(*) INTO matched FROM geo_context.cbs_municipality_figures_staging s
    JOIN geo_context.municipalities m ON m.cbs_code = upper(trim(s.cbs_code));
  SELECT count(*) INTO bad_province FROM geo_context.cbs_municipality_figures_staging
    WHERE trim(province) NOT IN ('Groningen', 'Fryslân', 'Friesland', 'Drenthe', 'Overijssel', 'Flevoland',
                                 'Gelderland', 'Utrecht', 'Noord-Holland', 'Zuid-Holland', 'Zeeland',
                                 'Noord-Brabant', 'Limburg');
  IF staged = 0 THEN
    -- COMMIT below still creates the empty staging table, so it can be filled.
    RAISE NOTICE 'staging table is empty: load the CBS CSV into geo_context.cbs_municipality_figures_staging, then rerun';
    RETURN;
  END IF;
  IF matched < total * 0.95 THEN
    RAISE EXCEPTION 'only % of % municipalities have a staged row (% staged): wrong CBS year?', matched, total, staged;
  END IF;
  IF bad_province > 0 THEN
    RAISE EXCEPTION '% staged rows have a province that is not one of the 12', bad_province;
  END IF;
  IF EXISTS (SELECT 1 FROM geo_context.cbs_municipality_figures_staging
             WHERE population < 0 OR area_km2 <= 0 OR area_km2 > 2000) THEN
    RAISE EXCEPTION 'implausible population or area in the staging table (area must be km2, 0 < area <= 2000)';
  END IF;

  UPDATE geo_context.municipalities AS m
  SET province   = trim(s.province),
      population = s.population,
      area_km2   = s.area_km2
  FROM geo_context.cbs_municipality_figures_staging AS s
  WHERE m.cbs_code = upper(trim(s.cbs_code));
  RAISE NOTICE 'updated % of % municipalities', matched, total;
END $$;

COMMIT;

-- Checks: Zeeland's municipalities with figures; municipalities still without a province.
SELECT * FROM bgi_catalog.mcp_find_municipalities(NULL, 'Zeeland', NULL, 50);
SELECT cbs_code, name FROM geo_context.municipalities WHERE province IS NULL ORDER BY cbs_code;
