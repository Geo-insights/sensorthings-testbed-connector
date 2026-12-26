-- An independent check of a swapped slice, written apart from frost-retention's own checks.
-- Local stack only: it scans the old and the new slice, which is too heavy for production.
--   docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings \
--     -v slice=OBS_20261222 -v retired=OBS_20261222_retired_20270203 \
--     < deploy/frost/partition-test/retention_verify.sql
--
-- Expect 0 for missing_in_new, ranges_wrong and keep_ds_with_rows_missing. drop_rows_in_new counts
-- rows of dropped datastreams that arrived after the swap; changed_since_swap must log every one.

\set ON_ERROR_STOP on
\pset footer off
select 'missing_in_new' as k, count(*) from obs_retired.:"retired" r
 where not exists (select 1 from geo_retention.drop_ds x where x.slice = :'slice' and x.datastream_id = r."DATASTREAM_ID")
   and not exists (select 1 from only public.:"slice" n where n."ID" = r."ID")
union all
select 'drop_rows_in_new', count(*) from only public.:"slice" n
  join geo_retention.drop_ds x on x.slice = :'slice' and x.datastream_id = n."DATASTREAM_ID"
union all
select 'changed_since_swap', count(*) from geo_retention.changed where slice = :'slice'
union all
select 'ranges_wrong', count(*) from public."DATASTREAMS" d
  join geo_retention.drop_ds x on x.slice = :'slice' and x.datastream_id = d."ID"
  left join lateral (select min(o."PHENOMENON_TIME_START") as ps,
                            max(coalesce(o."PHENOMENON_TIME_END", o."PHENOMENON_TIME_START")) as pe
                     from public."OBSERVATIONS" o where o."DATASTREAM_ID" = d."ID") a on true
 where (d."PHENOMENON_TIME_START", d."PHENOMENON_TIME_END") is distinct from (a.ps, a.pe)
union all
select 'keep_ds_with_rows_missing', count(*)
  from (select distinct "DATASTREAM_ID" from obs_retired.:"retired") r
 where not exists (select 1 from geo_retention.drop_ds x where x.slice = :'slice' and x.datastream_id = r."DATASTREAM_ID")
   and not exists (select 1 from only public.:"slice" n where n."DATASTREAM_ID" = r."DATASTREAM_ID");

-- Shape: where each table sits, its bound, constraints, triggers and index names.
select c.relname, n.nspname, c.relispartition, pg_get_expr(c.relpartbound, c.oid) as bound
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relname in (:'slice', :'retired') and c.relkind = 'r';
select conrelid::regclass, conname, contype, conparentid <> 0 as inherited from pg_constraint
 where conrelid in (format('public.%I', :'slice')::regclass, format('obs_retired.%I', :'retired')::regclass)
 order by 1, 2;
select tgrelid::regclass, tgname from pg_trigger
 where tgrelid in (format('public.%I', :'slice')::regclass, format('obs_retired.%I', :'retired')::regclass)
   and not tgisinternal order by 1, 2;
select indexrelid::regclass from pg_index
 where indrelid in (format('public.%I', :'slice')::regclass, format('obs_retired.%I', :'retired')::regclass)
 order by 1;
select slice, state, retired_as, renamed, counts -> 'compare' -> 'kept' as kept from geo_retention.runs;
