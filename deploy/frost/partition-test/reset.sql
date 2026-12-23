-- Undo a local top-up: drop every slice from 2027-01-19 on and put OBS_FUTURE back at 2027-01-19.
\set ON_ERROR_STOP on
select format('drop table public.%I', c.relname) from pg_inherits i join pg_class c on c.oid = i.inhrelid
 where i.inhparent = 'public."OBSERVATIONS"'::regclass and c.relname ~ '^OBS_(2027(0119|01[2-3]|0[2-9])|FUTURE)' \gexec
create table "OBS_FUTURE" partition of "OBSERVATIONS" for values from ('2027-01-19 00:00+00') to (maxvalue);
alter table "OBS_FUTURE" add primary key ("ID"); create index on "OBS_FUTURE" ("FEATURE_ID");
