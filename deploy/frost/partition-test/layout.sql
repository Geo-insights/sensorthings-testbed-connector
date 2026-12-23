-- Rebuild production's OBSERVATIONS layout of 2026-12-22 on the local FROST database:
-- OBS_OLD (minvalue -> 2026-12-22) with obs_old_range, four weekly slices, OBS_FUTURE from
-- 2027-01-19. The switch below is docs/designs/lasting-sensor-storage/2_switch.sql without its
-- "boundary must be in the future" guard. Bulk rows skip triggers (test only).
-- Run once, after seed.py:  docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings < layout.sql
\set ON_ERROR_STOP on
\set boundary '2026-12-22 00:00Z'
\set rows_old 2000000
\set rows_week 300000

do $$ begin create role geo_insights_api_ro nologin; exception when duplicate_object then null; end $$;
alter database sensorthings set statement_timeout = '60s';

set session_replication_role = replica;
insert into "OBSERVATIONS" ("PHENOMENON_TIME_START","PHENOMENON_TIME_END","RESULT_TYPE","RESULT_NUMBER","DATASTREAM_ID","FEATURE_ID")
select t, t, 0, random()*50, 1 + (g % 300), 1 + (g % 30)
from generate_series(1, :rows_old) g, lateral (select timestamptz '2026-11-01' + (g * (interval '50 days' / :rows_old)) as t) x;
reset session_replication_role;

create index "OBS_DS_PHENTIME" on "OBSERVATIONS" ("DATASTREAM_ID","PHENOMENON_TIME_START" desc);
alter table "OBSERVATIONS" add constraint obs_old_range check ("PHENOMENON_TIME_START" is not null and "PHENOMENON_TIME_START" < :'boundary') not valid;
alter table "OBSERVATIONS" validate constraint obs_old_range;

select (timestamptz :'boundary' + interval '21 days')::text as last_week_start,
       (timestamptz :'boundary' + interval '28 days')::text as future_start \gset
set statement_timeout='30s'; set lock_timeout='3s';
begin;
lock table "DATASTREAMS", "FEATURES" in share row exclusive mode;
alter table "OBSERVATIONS" rename to "OBS_OLD";
alter index "OBS_DS_PHENTIME" rename to "OBS_OLD_DS_PHENTIME";
drop trigger datastreams_actualization_insert on "OBS_OLD";
drop trigger datastreams_actualization_update on "OBS_OLD";
drop trigger datastreams_actualization_delete on "OBS_OLD";
create table "OBSERVATIONS" (like "OBS_OLD") partition by range ("PHENOMENON_TIME_START");
create sequence "OBSERVATIONS_ID_PSEQ" owned by "OBSERVATIONS"."ID";
select setval('"OBSERVATIONS_ID_PSEQ"', (select max("ID")+1000000 from "OBS_OLD"));
alter table "OBSERVATIONS" alter "ID" set default nextval('"OBSERVATIONS_ID_PSEQ"');
alter table "OBSERVATIONS" add constraint "OBS_DS_FKEY" foreign key ("DATASTREAM_ID") references "DATASTREAMS"("ID") on update cascade on delete cascade,
 add constraint "OBS_FEATURE_FKEY" foreign key ("FEATURE_ID") references "FEATURES"("ID") on update cascade on delete cascade;
create index "OBS_DS_PHENTIME" on "OBSERVATIONS" ("DATASTREAM_ID","PHENOMENON_TIME_START" desc);
create trigger datastreams_actualization_insert after insert on "OBSERVATIONS" for each row execute function datastreams_update_insert();
create trigger datastreams_actualization_update after update on "OBSERVATIONS" for each row execute function datastreams_update_update();
create trigger datastreams_actualization_delete after delete on "OBSERVATIONS" for each row execute function datastreams_update_delete();
alter table "OBSERVATIONS" attach partition "OBS_OLD" for values from (minvalue) to (:'boundary');
select format('create table %I partition of "OBSERVATIONS" for values from (%L) to (%L)', 'OBS_'||to_char(d at time zone 'UTC','YYYYMMDD'), d, d+interval '7 days') from generate_series(timestamptz :'boundary', timestamptz :'last_week_start', interval '7 days') d \gexec
create table "OBS_FUTURE" partition of "OBSERVATIONS" for values from (:'future_start') to (maxvalue);
select format('alter table %I add primary key ("ID")', c.relname), format('create index on %I ("FEATURE_ID")', c.relname) from pg_inherits i join pg_class c on c.oid=i.inhrelid where i.inhparent='"OBSERVATIONS"'::regclass and c.relname<>'OBS_OLD' \gexec
grant select on "OBSERVATIONS" to geo_insights_api_ro;
commit;
reset statement_timeout; reset lock_timeout;

-- rows in the weeks up to 2027-01-12 (the state of the first supervised run), none in OBS_FUTURE
set session_replication_role = replica;
insert into "OBSERVATIONS" ("PHENOMENON_TIME_START","PHENOMENON_TIME_END","RESULT_TYPE","RESULT_NUMBER","DATASTREAM_ID","FEATURE_ID")
select t, t, 0, random()*50, 1 + (g % 300), 1 + (g % 30)
from generate_series(1, 4 * :rows_week) g, lateral (select timestamptz '2026-12-22' + (g * (interval '27 days' / (4 * :rows_week))) as t) x;
reset session_replication_role;
analyze "OBSERVATIONS";
\d+ "OBSERVATIONS"
