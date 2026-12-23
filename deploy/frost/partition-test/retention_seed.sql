-- Reshape the seeded entities (seed.py) into production's naming for the Part B tests.
-- Local stack only. Run after seed.py and layout.sql; running it again gives the same result.
--
-- Production (read-only check 2026-12-23):
--   Thing      NAME 'GEO_SensorCommunity <loc>', PROPERTIES {site, source, location_id, network}
--   Datastream NAME 'GEO_SensorCommunity <loc> <type> sensor - <property>', PROPERTIES.site_key
--              'sensor_community_<loc>'
--   full-rate stations 32961=5, 40024=5, 75367=2, 88723=8 SC datastreams (20 in all)
--
-- Result here:
--   Things 1-4   the four full-rate stations, with exactly 5, 5, 2 and 8 SC datastreams
--   Things 5-26  SC stations 10005-10026 (Thing 26 also takes the 20 datastreams moved off 1-4)
--   Things 27-28 KNMI (non-SC); Things 29-30 Ohnics (non-SC)
--   The 'deep …' datastreams load.py made on Thing 1 stay as they are: non-SC rows on an SC Thing.

begin;

create temp table st (thing bigint primary key, loc text, src text, keep_sc int) on commit drop;
insert into st values
  (1, '32961', 'sensor_community', 5), (2, '40024', 'sensor_community', 5),
  (3, '75367', 'sensor_community', 2), (4, '88723', 'sensor_community', 8),
  (27, '260', 'knmi_weather', null), (28, '348', 'knmi_weather', null),
  (29, 'ohn1', 'ohnics', null), (30, 'ohn2', 'ohnics', null);
insert into st select g, (10000 + g)::text, 'sensor_community', null from generate_series(5, 26) g;

-- Move the SC datastreams beyond each full-rate station's count to Thing 26.
with sc as (
  select d."ID", row_number() over (partition by d."THING_ID" order by d."ID") as n, s.keep_sc
  from "DATASTREAMS" d join st s on s.thing = d."THING_ID"
  where s.keep_sc is not null and d."NAME" not like 'deep %'
)
update "DATASTREAMS" d set "THING_ID" = 26 from sc where d."ID" = sc."ID" and sc.n > sc.keep_sc;

update "THINGS" t set
  "NAME" = case s.src when 'sensor_community' then 'GEO_SensorCommunity ' || s.loc
                      when 'knmi_weather' then 'GEO_KNMI ' || s.loc
                      else 'GEO_Ohnics ' || s.loc end,
  "PROPERTIES" = case s.src when 'sensor_community' then
                   jsonb_build_object('site', 'sensor_community_' || s.loc, 'source', 'sensor_community',
                                      'location_id', s.loc, 'network', 'Sensor.Community')
                 else jsonb_build_object('site', s.src, 'source', s.src, 'station', s.loc) end
from st s where t."ID" = s.thing;

with ds as (
  select d."ID", s.loc, s.src, row_number() over (partition by d."THING_ID" order by d."ID") as n
  from "DATASTREAMS" d join st s on s.thing = d."THING_ID"
  where d."NAME" not like 'deep %'
)
update "DATASTREAMS" d set
  "NAME" = case ds.src when 'sensor_community' then format('GEO_SensorCommunity %s SDS011 sensor - pm10 %s', ds.loc, ds.n)
                       when 'knmi_weather' then format('GEO_KNMI %s temperature %s', ds.loc, ds.n)
                       else format('GEO_Ohnics %s water level %s', ds.loc, ds.n) end,
  "PROPERTIES" = case ds.src when 'sensor_community' then jsonb_build_object('site_key', 'sensor_community_' || ds.loc)
                 else jsonb_build_object('site_key', ds.src) end
from ds where d."ID" = ds."ID";

commit;

-- What it gave
select s.src, count(distinct d."THING_ID") as things, count(*) as datastreams
from "DATASTREAMS" d join "THINGS" t on t."ID" = d."THING_ID"
cross join lateral (select coalesce(t."PROPERTIES" ->> 'source', '?') as src) s
group by 1 order by 1;
