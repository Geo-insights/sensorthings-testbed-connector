-- Tests for geo_retention.apply_sync / sign_off / the keep-list guard (plan test 7).
-- Local stack only, after retention_seed.sql and deploy/frost/retention/schema.sql.
-- Everything runs in one transaction that is rolled back; a failed check raises and stops psql.
--   docker exec -i frost-parttest-db psql -X -v ON_ERROR_STOP=1 -U sensorthings -d sensorthings \
--     < deploy/frost/partition-test/retention_sync_test.sql

begin;

create temp table t_ds as
select k.ds_id, k.thing_id, k.name_loc, k.by_name and k.by_site as sc, k.source
from geo_retention.ds_class() k;

create function pg_temp.ds(p_loc text) returns bigint language sql as
$$ select min(ds_id) from t_ds where name_loc = p_loc $$;

create function pg_temp.check(p_ok boolean, p_what text) returns void language plpgsql as $$
begin
  if p_ok is not true then raise exception 'FAILED: %', p_what; end if;
  raise notice 'ok: %', p_what;
end $$;

create function pg_temp.ours() returns text[] language sql as $$ select array['frost.geo-insights.nl'] $$;
create function pg_temp.foreign() returns text[] language sql as $$ select array['sta.wbd-rd.nl'] $$;

-- A good platform link to SC station 10005 (kept by test 1, so later tests add no station with it).
create function pg_temp.link_10005(p_server text default null) returns jsonb language sql as $$
  select jsonb_build_object('source', 'platform', 'project_id', 'p9', 'sensor_id', 's9', 'ds_id', pg_temp.ds('10005'),
                            'claimed_server', p_server)
$$;

create function pg_temp.env_rows() returns jsonb language sql as $$
  select jsonb_agg(jsonb_build_object('source', 'env', 'claimed_location', l))
  from unnest(array['32961', '40024', '75367', '88723']) l
$$;

-- 1. A clean sync: good SC link, non-SC link, another server's link, a Thing-name link, env.
create temp table r1 as
select geo_retention.apply_sync('local-test', 'sha1',
  jsonb_build_array(
    jsonb_build_object('source', 'platform', 'project_id', 'p1', 'sensor_id', 's1', 'ds_id', pg_temp.ds('10005'),
                       'claimed_thing_id', (select thing_id from t_ds where ds_id = pg_temp.ds('10005')),
                       'claimed_source', 'sensor_community'),
    jsonb_build_object('source', 'platform', 'project_id', 'p1', 'sensor_id', 's2', 'ds_id', pg_temp.ds('260'),
                       'claimed_source', 'knmi_weather'),
    jsonb_build_object('source', 'platform', 'project_id', 'p2', 'sensor_id', 's3', 'ds_id', 999999,
                       'claimed_server', 'sta.wbd-rd.nl', 'claimed_source', 'sensor_community'),
    jsonb_build_object('source', 'platform', 'project_id', 'p2', 'sensor_id', 's4', 'ds_id', pg_temp.ds('10006'),
                       'claimed_server', 'FROST.geo-insights.nl', 'claimed_location', '10006'),
    jsonb_build_object('source', 'legacy', 'project_id', 'p3', 'claimed_thing_name', 'GEO_SensorCommunity 10007'),
    jsonb_build_object('source', 'legacy', 'project_id', 'p3', 'claimed_thing_name', 'GEO_KNMI 348')
  ) || pg_temp.env_rows(),
  pg_temp.ours(), pg_temp.foreign(), 20) as out;

select pg_temp.check((select out ->> 'status' from r1) = 'ok', 'clean sync is ok: ' || (select out::text from r1));
select pg_temp.check((select (out ->> 'n_sc_ok')::int from r1) = 7, '7 sc_ok (3 links + 4 env)');
select pg_temp.check((select (out ->> 'n_non_sc')::int from r1) = 2, '2 non_sc (ds + Thing name)');
select pg_temp.check((select (out ->> 'n_other_server')::int from r1) = 1, '1 other_server');
select pg_temp.check((select (out ->> 'fullrate_ds')::int from r1) = 20, 'fullrate_ds = 20');
select pg_temp.check((select array_agg(location_id order by location_id) from geo_retention.keep_stations)
                     = array['10005', '10006', '10007', '32961', '40024', '75367', '88723'], 'keep list = 7 stations');

-- 2. Sign-off takes the list as it is.
select pg_temp.check((geo_retention.sign_off('owner', 'test') ->> 'n')::int = 7, 'sign_off signs 7 stations');
select pg_temp.check((select count(*) from geo_retention.keep_stations where signed_off_at is null) = 0,
                     'all stations signed');

-- 3. A sync with planted mismatches fails, still adds its good stations, and blocks sign-off.
create temp table r2 as
select geo_retention.apply_sync('local-test', 'sha2',
  jsonb_build_array(
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10008')),                          -- good, new
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10009'), 'claimed_thing_id', 1),   -- wrong Thing
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10010'), 'claimed_location', '10011'),
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10012'), 'claimed_source', 'ohnics'),
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('260'), 'claimed_source', 'sensor_community'),
    jsonb_build_object('source', 'platform', 'ds_id', 999999),
    jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10013'), 'claimed_thing_name', 'GEO_SensorCommunity 1'),
    jsonb_build_object('source', 'legacy', 'claimed_thing_name', 'no such thing'),
    jsonb_build_object('source', 'platform', 'project_id', 'empty'),
    jsonb_build_object('source', 'env', 'claimed_location', '99999'),
    jsonb_build_object('source', 'env', 'claimed_location', 'x1')
  ) || pg_temp.env_rows(),
  pg_temp.ours(), pg_temp.foreign(), 20) as out;

select pg_temp.check((select out ->> 'status' from r2) = 'fail', 'mismatch sync fails: ' || (select out ->> 'reason' from r2));
select pg_temp.check((select out -> 'mismatches' from r2) = jsonb_build_object(
  'mismatch:thing', 1, 'mismatch:location', 1, 'mismatch:source', 2, 'mismatch:no_datastream', 1,
  'mismatch:thing_name', 1, 'mismatch:no_thing', 1, 'mismatch:empty', 1, 'mismatch:no_station', 1,
  'mismatch:bad_location', 1), 'each planted mismatch named: ' || (select (out -> 'mismatches')::text from r2));
select pg_temp.check(exists (select 1 from geo_retention.keep_stations where location_id = '10008'),
                     'good station of a failed sync is still kept');
select pg_temp.check(not exists (select 1 from geo_retention.keep_stations where location_id in ('10009', '10010', '10012')),
                     'mismatched links add nothing');
do $$ begin
  perform geo_retention.sign_off('owner');
  raise exception 'FAILED: sign_off after a failed sync';
exception when raise_exception then
  if sqlerrm like 'FAILED:%' then raise; end if;
  raise notice 'ok: sign_off refused (%)', sqlerrm;
end $$;

-- 4. Too few full-rate datastreams, or no env rows, fail.
select pg_temp.check(geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005()) || pg_temp.env_rows(),
                                              pg_temp.ours(), pg_temp.foreign(), 21, true)
                     ->> 'reason' = '20 full-rate SC datastreams, expected at least 21', 'fullrate below minimum fails');
select pg_temp.check(geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005()),
                                              pg_temp.ours(), pg_temp.foreign(), 20, true)
                     ->> 'reason' = 'no full-rate stations were sent; 0 full-rate SC datastreams, expected at least 20',
                     'no env rows fails');
do $$ begin
  perform geo_retention.apply_sync('r', 's', '{}', array['x'], '{}', 20);
  raise exception 'FAILED: non-array rows accepted';
exception when raise_exception then
  if sqlerrm like 'FAILED:%' then raise; end if;
  raise notice 'ok: non-array refused';
end $$;

-- 4b. A server that is neither ours nor a known other one fails and is named; a known other one
--     only when the caller lists it.
create temp table r4 as
select geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005(), pg_temp.link_10005('Evil.example'),
                                                            pg_temp.link_10005('sta.wbd-rd.nl'))
                                          || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign(), 20, true) as out;
select pg_temp.check((select out ->> 'status' from r4) = 'fail' and (select out -> 'mismatches' from r4)
                     = '{"mismatch:unknown_server": 1}' and (select out -> 'unknown_servers' from r4) = '["evil.example"]'
                     and (select (out ->> 'n_other_server')::int from r4) = 1,
                     'unknown server fails and is named: ' || (select out::text from r4));
select pg_temp.check(geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005('sta.wbd-rd.nl'))
                                              || pg_temp.env_rows(), pg_temp.ours(), '{}', 20, true)
                     -> 'unknown_servers' = '["sta.wbd-rd.nl"]', 'a foreign host not listed is unknown');
select pg_temp.check(geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005('frost.geo-insights.nl'))
                                              || pg_temp.env_rows(), pg_temp.ours() || array['sta.wbd-rd.nl'],
                                              pg_temp.foreign(), 20, true) ->> 'status' = 'ok',
                     'our host wins over the foreign list');

-- 4c. An empty or short read of the links fails unless the owner allows fewer. The newest ok run
--     before these is test 4b's last (1 link); a clean 6-link run is made first.
select pg_temp.check(geo_retention.apply_sync('r', 's', (select jsonb_agg(pg_temp.link_10005()) from generate_series(1, 6))
                                              || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign()) ->> 'status' = 'ok',
                     'six links, ok');
select pg_temp.check(geo_retention.apply_sync('r', 's', pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign())
                     ->> 'reason' = 'no legacy or platform links were sent (an empty read?; --allow-fewer after checking)',
                     'an empty read fails');
select pg_temp.check(geo_retention.apply_sync('r', 's', (select jsonb_agg(pg_temp.link_10005()) from generate_series(1, 5))
                                              || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign())
                     ->> 'reason' like '5 legacy + platform links, more than 10% below the 6 of the newest ok run%',
                     'a short read fails');
create temp table r5 as
select geo_retention.apply_sync('r', 's', (select jsonb_agg(pg_temp.link_10005()) from generate_series(1, 5))
                                || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign(), 20, true) as out;
select pg_temp.check((select out ->> 'status' from r5) = 'ok' and (select (out ->> 'allow_fewer')::boolean from r5),
                     'allow_fewer accepts it: ' || (select out::text from r5));
select pg_temp.check(geo_retention.apply_sync('r', 's', (select jsonb_agg(pg_temp.link_10005()) from generate_series(1, 5))
                                              || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign()) ->> 'status' = 'ok',
                     'the accepted run is the new baseline');
select pg_temp.check(geo_retention.apply_sync('r', 's', pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign(), 20, true)
                     ->> 'status' = 'ok', 'allow_fewer accepts an empty read');
select pg_temp.check(geo_retention.apply_sync('r', 's', pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign())
                     ->> 'status' = 'ok', 'an empty read after an accepted empty read is ok');

-- 4d. A Thing-name link to a Thing that is not SC by name and properties but holds SC datastreams
--     fails (the drop list is per datastream, so calling it non_sc would let them go).
savepoint k3;
update "THINGS" set "NAME" = 'Plain thing 10014', "PROPERTIES" = "PROPERTIES" || '{"source": "other"}'
  where "ID" = (select thing_id from t_ds where ds_id = pg_temp.ds('10014'));
create temp table r6 as
select geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005(),
                                  jsonb_build_object('source', 'legacy', 'claimed_thing_name', 'Plain thing 10014'))
                                || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign(), 20, true) as out;
select pg_temp.check((select out -> 'mismatches' from r6) = '{"mismatch:thing_has_sc": 1}',
                     'a non-SC Thing holding SC datastreams fails: ' || (select out::text from r6));
rollback to savepoint k3;

-- 4e. A link to a known other server keeps the SC station its id resolves to here, unchecked (its
--     claims describe the other server; the monitoring reads this server by id, owner 12-23).
savepoint k2;
create temp table r7 as
select geo_retention.apply_sync('r', 's', jsonb_build_array(pg_temp.link_10005(),
                                  jsonb_build_object('source', 'platform', 'ds_id', pg_temp.ds('10013'),
                                                     'claimed_server', 'sta.wbd-rd.nl', 'claimed_thing_id', 1,
                                                     'claimed_source', 'ohnics'))
                                || pg_temp.env_rows(), pg_temp.ours(), pg_temp.foreign(), 20, true) as out;
select pg_temp.check((select out ->> 'status' from r7) = 'ok' and (select (out ->> 'n_other_server')::int from r7) = 1
                     and (select (out ->> 'n_other_kept')::int from r7) = 1
                     and exists (select 1 from geo_retention.keep_stations where location_id = '10013'),
                     'a foreign link keeps the station its id points to here: ' || (select out::text from r7));
rollback to savepoint k2;

-- 5. The keep list is append-only.
do $$ begin
  delete from geo_retention.keep_stations where location_id = '10005';
  raise exception 'FAILED: delete allowed';
exception when raise_exception then
  if sqlerrm like 'FAILED:%' then raise; end if;
  raise notice 'ok: delete refused';
end $$;
do $$ begin
  update geo_retention.keep_stations set location_id = '1' where location_id = '10005';
  raise exception 'FAILED: rename allowed';
exception when raise_exception then
  if sqlerrm like 'FAILED:%' then raise; end if;
  raise notice 'ok: rename refused';
end $$;
do $$ begin
  truncate geo_retention.keep_stations cascade;
  raise exception 'FAILED: truncate allowed';
exception when raise_exception then
  if sqlerrm like 'FAILED:%' then raise; end if;
  raise notice 'ok: truncate refused';
end $$;
select pg_temp.check((select count(*) from geo_retention.keep_stations) = 8, 'still 8 stations');
set local geo_retention.allow_remove = on;
delete from geo_retention.keep_stations where location_id = '10008';
select pg_temp.check((select count(*) from geo_retention.keep_stations) = 7, 'owner override removes one');
set local geo_retention.allow_remove = off;

-- 6. Classifier problems are found.
update "DATASTREAMS" set "PROPERTIES" = '{"site_key": "sensor_community_10014"}' where "ID" = pg_temp.ds('10015');
update "DATASTREAMS" set "PROPERTIES" = '{}' where "ID" = pg_temp.ds('10016');
update "THINGS" set "PROPERTIES" = "PROPERTIES" || '{"location_id": "1"}'
  where "ID" = (select thing_id from t_ds where ds_id = pg_temp.ds('10017'));
select pg_temp.check((select array_agg(problem order by problem) from geo_retention.ds_class_problems())
  = array['classifiers disagree'] || array_fill('name and Thing name different stations'::text, array[10])
    || array['name and site_key name different stations'],
  'ds_class_problems: ' || (select string_agg(problem, ', ') from (
     select problem || ' x' || count(*) as problem from geo_retention.ds_class_problems() group by problem) p));

rollback;
