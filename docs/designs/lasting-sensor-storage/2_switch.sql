\set ON_ERROR_STOP on
\timing on

-- Keep identical to 1_prepare.sql, and run this BEFORE the boundary passes (see that file).
\set boundary '2026-12-22 00:00Z'

select (timestamptz :'boundary' > now()) as boundary_ok \gset
\if :boundary_ok
\else
\warn 'boundary' :boundary 'has already passed - edit \set boundary in BOTH 1_prepare.sql and 2_switch.sql'
do $guard$ begin raise exception 'boundary has already passed; see the warning above'; end $guard$;
\endif

-- Derived bounds: four weekly parts from the boundary, then a catch-all to maxvalue so a
-- reading past the last part cannot 409 and fail a whole CreateObservations batch.
select (timestamptz :'boundary' + interval '21 days')::text as last_week_start,
       (timestamptz :'boundary' + interval '28 days')::text as future_start \gset

-- The platform API reads through the parent as geo_insights_api_ro. The new "OBSERVATIONS" is
-- a fresh table, so the old table's grants do NOT carry over: without this the API loses its
-- read the moment the switch commits. Skipped where the role does not exist (local tests).
select exists(select 1 from pg_roles where rolname='geo_insights_api_ro') as has_api_ro \gset

set statement_timeout='30s'; set lock_timeout='3s';
begin;

-- Take the tables the triggers and foreign keys touch BEFORE "OBSERVATIONS". A concurrent
-- insert locks "OBSERVATIONS" first and then "DATASTREAMS" through datastreams_update_insert,
-- so acquiring them in the other order here is what deadlocked (observed locally: PostgreSQL
-- ended the insert after 1 s). lock_timeout bounds the wait.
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

\if :has_api_ro
grant select on "OBSERVATIONS" to geo_insights_api_ro;
\endif

commit;

\d+ "OBSERVATIONS"
select indexrelid::regclass, indisvalid from pg_index where indrelid='"OBS_OLD"'::regclass;
\if :has_api_ro
select has_table_privilege('geo_insights_api_ro','"OBSERVATIONS"','select') as api_ro_can_read;
\endif
select pg_size_pretty(pg_database_size(current_database()));
