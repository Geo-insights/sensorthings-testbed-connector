-- Test 5 (part): the relation locks each Part A statement takes, on its own, in PostgreSQL 16.
-- Each block runs in its own transaction and is rolled back; nothing changes.
\set ON_ERROR_STOP on
\pset footer off
create temp view my_locks as
  select coalesce(c.relname, l.relation::text) as rel, l.mode
  from pg_locks l left join pg_class c on c.oid = l.relation
  where l.pid = pg_backend_pid() and l.locktype = 'relation' and l.granted
    and c.relname in ('OBSERVATIONS','DATASTREAMS','FEATURES','OBS_FUTURE','OBS_20270112','OBS_20270119')
  order by 1, 2;

\echo '== drop table OBS_FUTURE (empty)'
begin; drop table "OBS_FUTURE"; table my_locks; rollback;

\echo '== create table OBS_20270119 partition of OBSERVATIONS'
begin; drop table "OBS_FUTURE";
create table "OBS_20270119" partition of "OBSERVATIONS" for values from ('2027-01-19 00:00+00') to ('2027-01-26 00:00+00');
table my_locks; rollback;

\echo '== create partition only (OBS_FUTURE untouched -> overlaps, so use detach-free bound check: none)'
\echo '== alter table OBS_20270112 add primary key / create index (existing empty-ish slice stand-in)'
begin; create table "OBS_20270119" (like "OBSERVATIONS");
alter table "OBS_20270119" add primary key ("ID"); create index on "OBS_20270119" ("FEATURE_ID");
table my_locks; rollback;

\echo '== detach partition OBS_FUTURE'
begin; alter table "OBSERVATIONS" detach partition "OBS_FUTURE"; table my_locks; rollback;

\echo '== attach partition (prebuilt, option 2)'
begin; drop table "OBS_FUTURE";
create table "OBS_20270119" (like "OBSERVATIONS" including defaults);
alter table "OBS_20270119" add constraint c check ("PHENOMENON_TIME_START" is not null and "PHENOMENON_TIME_START" >= '2027-01-19 00:00+00' and "PHENOMENON_TIME_START" < '2027-01-26 00:00+00');
commit;
begin; alter table "OBSERVATIONS" attach partition "OBS_20270119" for values from ('2027-01-19 00:00+00') to ('2027-01-26 00:00+00');
table my_locks; rollback;
drop table "OBS_20270119";
create table "OBS_FUTURE" partition of "OBSERVATIONS" for values from ('2027-01-19 00:00+00') to (maxvalue);
alter table "OBS_FUTURE" add primary key ("ID"); create index on "OBS_FUTURE" ("FEATURE_ID");
