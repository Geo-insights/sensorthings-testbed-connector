-- A committed keep-list sync and sign-off for rehearsing frost-retention on the local stack.
-- Local stack only, after retention_seed.sql and deploy/frost/retention/schema.sql. On the server the
-- list comes from frost-keeplist-sync instead; this stands in for it.
--   docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings \
--     < deploy/frost/partition-test/retention_rehearsal_sync.sql
--
-- Keep list: SC station 10005 (a platform link by datastream id), 10007 (a legacy link by Thing
-- name) and the four full-rate stations 32961, 40024, 75367, 88723 (20 SC datastreams).
-- Prints 'ok' and the number of signed-off stations (6).

\set ON_ERROR_STOP on
create temp table t_ds as select k.ds_id, k.thing_id, k.name_loc from geo_retention.ds_class() k;
select geo_retention.apply_sync('local-rehearsal', 'rehearsal',
  jsonb_build_array(
    jsonb_build_object('source', 'platform', 'project_id', 'p1', 'sensor_id', 's1',
                       'ds_id', (select min(ds_id) from t_ds where name_loc = '10005'),
                       'claimed_thing_id', (select thing_id from t_ds
                                            where ds_id = (select min(ds_id) from t_ds where name_loc = '10005')),
                       'claimed_source', 'sensor_community'),
    jsonb_build_object('source', 'legacy', 'project_id', 'p3', 'claimed_thing_name', 'GEO_SensorCommunity 10007'))
  || (select jsonb_agg(jsonb_build_object('source', 'env', 'claimed_location', l))
      from unnest(array['32961', '40024', '75367', '88723']) l),
  array['frost.geo-insights.nl'], array['sta.wbd-rd.nl'], 20) ->> 'status';
select geo_retention.sign_off('owner', 'rehearsal') ->> 'n';
