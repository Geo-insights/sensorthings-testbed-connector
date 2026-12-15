\set ON_ERROR_STOP on
\timing on

-- The boundary between the present table (which becomes the first partition, unscanned) and
-- the new weekly parts.
--
-- It MUST lie in the future when this runs, and 2_switch.sql MUST run before it passes:
-- between the two scripts every incoming row has to satisfy the CHECK below, and a row
-- carries its own observation time. Keep this value identical in 2_switch.sql.
\set boundary '2026-12-22 00:00Z'

-- Refuse a boundary that has already passed: validate would read 36 GB and then fail on the
-- rows that arrived since. (The first version of this file hardcoded 2026-12-14, which went
-- stale before it was ever run.)
select (timestamptz :'boundary' > now()) as boundary_ok \gset
\if :boundary_ok
\else
\warn 'boundary' :boundary 'has already passed - edit \set boundary in BOTH 1_prepare.sql and 2_switch.sql'
do $guard$ begin raise exception 'boundary has already passed; see the warning above'; end $guard$;
\endif

set statement_timeout=0; set lock_timeout='3s';
alter table "OBSERVATIONS" add constraint obs_old_range check ("PHENOMENON_TIME_START" is not null and "PHENOMENON_TIME_START" < :'boundary') not valid;
alter table "OBSERVATIONS" validate constraint obs_old_range;
