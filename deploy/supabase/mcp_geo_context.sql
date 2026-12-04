-- MCP server: municipality lookup and point context from geo_context, through the one
-- schema this project's PostgREST exposes (bgi_catalog). Same pattern as platform
-- migration 049 (bgi_catalog.resolve_mcp_access).
--
-- Why: lookup_municipality, get_context_summary and rank_measures queried geo_context
-- over REST and got PGRST106 "Invalid schema: geo_context" (HTTP 406) on every call
-- (Iust's MCP test report, 2026-12-04). Exposing geo_context would open all of its
-- tables to the REST API; two narrow read-only functions do not.
--
-- What: public CBS data only (names, codes, population, area, buurt indicators), fixed
-- columns, read-only. Callable by anon because the MCP server reads the catalog with
-- the anon key. mcp_context_at finds the buurt that contains the point (geometry is
-- EPSG:28992), falling back to the nearest buurt within 2 km (a point in water).
--
-- Apply: run this whole file in the Supabase SQL editor (project upjxsqjnrnamsexrlkqx).
-- Then add it to geo-insights-platform/supabase/migrations under the next free number,
-- so a fresh database gets it too. The checks at the bottom say whether it worked.

BEGIN;

-- Point-in-polygon lookups; geo_context.neighborhoods had no spatial index.
CREATE INDEX IF NOT EXISTS idx_neighborhoods_geom
  ON geo_context.neighborhoods USING gist (geom);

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
  SELECT m.cbs_code, m.name, m.province, m.population, m.area_km2
  FROM geo_context.municipalities AS m
  WHERE (p_code IS NULL OR m.cbs_code = upper(p_code))
    AND (p_name IS NULL OR m.name ILIKE '%' || p_name || '%')
    AND (p_province IS NULL OR m.province ILIKE '%' || p_province || '%')
  -- An exact name first ("Bergen (NH)" vs "Bergen (L)", "Den Haag" vs "Den Helder").
  ORDER BY (p_name IS NOT NULL AND lower(m.name) = lower(p_name)) DESC, m.name
  LIMIT least(greatest(coalesce(p_limit, 20), 1), 50);
$$;

COMMENT ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer) IS
  'MCP server: municipalities by partial name, province or CBS code (public CBS data). '
  'In bgi_catalog because only that schema is exposed over REST.';

CREATE OR REPLACE FUNCTION bgi_catalog.mcp_context_at(p_lat double precision, p_lon double precision)
RETURNS TABLE (
  buurt_code text, buurt_name text, wijk_code text, gemeente_code text, gemeente_name text,
  population_density real, dist_green_km real, dist_park_km real, dist_water_km real,
  good_health_pct real, overweight_pct real, leefbaarometer_fysiek real,
  woz_value real, avg_income real, match text
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
  WITH pt AS (
    SELECT public.ST_Transform(public.ST_SetSRID(public.ST_MakePoint(p_lon, p_lat), 4326), 28992) AS g
  ),
  hit AS (
    SELECT n.cbs_code, n.name, n.wijk_code, n.municipality_code,
           'contains'::text AS match, 0::double precision AS d
    FROM geo_context.neighborhoods AS n, pt
    WHERE public.ST_Contains(n.geom, pt.g)
    UNION ALL
    SELECT n.cbs_code, n.name, n.wijk_code, n.municipality_code,
           'nearest'::text, public.ST_Distance(n.geom, pt.g)
    FROM geo_context.neighborhoods AS n, pt
    WHERE public.ST_DWithin(n.geom, pt.g, 2000)
  )
  SELECT h.cbs_code, h.name, h.wijk_code, h.municipality_code, m.name,
         bi.population_density, bi.dist_green_km, bi.dist_park_km, bi.dist_water_km,
         bi.good_health_pct, bi.overweight_pct, bi.leefbaarometer_fysiek,
         bi.woz_value, bi.avg_income, h.match
  FROM hit AS h
  LEFT JOIN geo_context.municipalities AS m ON m.cbs_code = h.municipality_code
  LEFT JOIN geo_context.buurt_indicators AS bi ON bi.buurtcode = h.cbs_code
  ORDER BY h.d
  LIMIT 1;
$$;

COMMENT ON FUNCTION bgi_catalog.mcp_context_at(double precision, double precision) IS
  'MCP server: the buurt containing a WGS84 point (else nearest within 2 km), its '
  'municipality and CBS indicators. In bgi_catalog because only that schema is exposed over REST.';

REVOKE ALL ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION bgi_catalog.mcp_context_at(double precision, double precision) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION bgi_catalog.mcp_find_municipalities(text, text, text, integer)
  TO anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION bgi_catalog.mcp_context_at(double precision, double precision)
  TO anon, authenticated, service_role;

COMMIT;

-- Let PostgREST see the new functions now instead of at its next schema reload.
NOTIFY pgrst, 'reload schema';

-- Checks: expect Rotterdam GM0599 first, then one buurt in Rotterdam with match 'contains'.
SELECT * FROM bgi_catalog.mcp_find_municipalities('Rotterdam');
SELECT buurt_code, buurt_name, gemeente_code, gemeente_name, match
FROM bgi_catalog.mcp_context_at(51.92, 4.48);
