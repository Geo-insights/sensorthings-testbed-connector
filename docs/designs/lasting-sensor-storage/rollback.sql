\set ON_ERROR_STOP on
set statement_timeout='60s'; set lock_timeout='3s';
select count(*) before_rollback from "OBSERVATIONS";
\timing on
begin;
alter table "OBSERVATIONS" detach partition "OBS_OLD";
alter table "OBS_OLD" drop constraint obs_old_range;
insert into "OBS_OLD" overriding system value select * from "OBSERVATIONS";
alter table "OBSERVATIONS" rename to "OBS_PARTED";
alter table "OBS_OLD" rename to "OBSERVATIONS";
alter index "OBS_DS_PHENTIME" rename to "OBS_PARTED_DS_PHENTIME";
alter index "OBS_OLD_DS_PHENTIME" rename to "OBS_DS_PHENTIME";
drop table "OBS_PARTED";
create or replace trigger datastreams_actualization_insert after insert on "OBSERVATIONS" for each row execute function datastreams_update_insert();
create or replace trigger datastreams_actualization_update after update on "OBSERVATIONS" for each row execute function datastreams_update_update();
create or replace trigger datastreams_actualization_delete after delete on "OBSERVATIONS" for each row execute function datastreams_update_delete();
select setval(pg_get_serial_sequence('"OBSERVATIONS"','ID'), (select max("ID") from "OBSERVATIONS"));
commit;
\timing off
select count(*) after_rollback from "OBSERVATIONS";
