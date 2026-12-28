-- geo_retention: the keep list and the retention job's own state, in FROST's database (server 2).
--
-- Plan: docs/designs/frost-partition-upkeep.md, Parts B and C (sections 4 and 5).
-- Idempotent: run it again after a change. Apply as the database owner (sensorthings):
--   docker exec -i frost-frost-db-1 sh -c 'exec psql -X -v ON_ERROR_STOP=1 --single-transaction \
--     -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' < deploy/frost/retention/schema.sql
-- Creating it on production is gate G2 (owner OK). It writes nothing outside these three schemas.
--
-- Schemas
--   geo_retention  tiny; in both backup modes; FROST's Liquibase never touches it
--   obs_stage      the keeper being built (excluded from both backup modes, deploy/frost/frost-backup)
--   obs_retired    a slice swapped out, kept until phase 4 (excluded from the meta dump only)

create schema if not exists geo_retention;
create schema if not exists obs_stage;
create schema if not exists obs_retired;
comment on schema geo_retention is 'Keep list and retention state for OBSERVATIONS (docs/designs/frost-partition-upkeep.md)';
comment on schema obs_stage is 'Keeper slices being built by frost-retention; empty between runs';
comment on schema obs_retired is 'Slices swapped out by frost-retention, kept until phase 4 drops them';

-- ------------------------------------------------------------------------------- keep list

-- One row per keep-list sync (server 1, daily 09:00 UTC; deploy/frost/frost-keeplist-sync).
create table if not exists geo_retention.sync_state (
  run_id          bigint generated always as identity primary key,
  started_at      timestamptz not null default now(),
  finished_at     timestamptz,
  status          text not null default 'running' check (status in ('running', 'ok', 'fail')),
  reason          text,
  supabase_ref    text,          -- the Supabase project the links came from (pinned by the sync)
  payload_sha256  text,          -- of the rows as sent, to compare runs
  n_legacy        int,           -- link rows per source, as sent
  n_platform      int,
  n_env           int,
  n_sc_ok         int,           -- verdicts
  n_non_sc        int,
  n_other_server  int,
  n_mismatch      int,
  n_keep          int,           -- keep_stations after this run
  n_added         int,           -- stations this run added
  fullrate_ds     int            -- SC datastreams at the env full-rate stations
);

-- The links one sync read, with the verdict of the identity check (plan section 5).
create table if not exists geo_retention.linked_raw (
  row_id              bigint generated always as identity primary key,
  run_id              bigint not null references geo_retention.sync_state (run_id) on delete cascade,
  source              text not null check (source in ('legacy', 'platform', 'env')),
  project_id          text,
  sensor_id           text,
  ds_id               bigint,    -- the datastream id the link claims, on claimed_server
  claimed_thing_id    bigint,
  claimed_thing_name  text,
  claimed_location    text,      -- SC location id the source names, when it names one
  claimed_server      text,      -- host name only; null = this server
  claimed_source      text,      -- the platform's frost_source
  resolved_location   text,
  resolved_thing_id   bigint,
  resolved_ds_name    text,
  verdict             text       -- sc_ok | non_sc | other_server | mismatch:<why>
);
create index if not exists linked_raw_run on geo_retention.linked_raw (run_id);

-- Stations whose SC rows are never removed. Append-only (D2): a station stays after its link goes.
create table if not exists geo_retention.keep_stations (
  location_id       text primary key check (location_id ~ '^[0-9]+$'),
  thing_id          bigint,
  first_run_id      bigint references geo_retention.sync_state (run_id),
  first_source      text,
  first_project_id  text,
  added_at          timestamptz not null default now(),
  signed_off_at     timestamptz,
  signed_off_by     text
);

create or replace function geo_retention.keep_guard() returns trigger
language plpgsql set search_path = pg_catalog as $fn$
begin
  if coalesce(current_setting('geo_retention.allow_remove', true), '') <> 'on' then
    raise exception using errcode = 'P0001',
      message = 'geo_retention.keep_stations is append-only (decision D2)',
      hint = 'removing a station is a manual owner step: set local geo_retention.allow_remove = on';
  end if;
  return case when tg_op = 'DELETE' then old when tg_op = 'UPDATE' then new else null end;
end $fn$;

create or replace trigger keep_no_delete before delete on geo_retention.keep_stations
  for each row execute function geo_retention.keep_guard();
create or replace trigger keep_no_rename before update of location_id on geo_retention.keep_stations
  for each row when (old.location_id is distinct from new.location_id)
  execute function geo_retention.keep_guard();
create or replace trigger keep_no_truncate before truncate on geo_retention.keep_stations
  for each statement execute function geo_retention.keep_guard();

-- The owner's sign-off of the resolved station list (plan section 5). Retention compares the
-- keep list with the newest sign-off: until G8 they must be equal, after G8 additions are fine.
create table if not exists geo_retention.signoff (
  id           bigint generated always as identity primary key,
  signed_at    timestamptz not null default now(),
  signed_by    text not null check (signed_by <> ''),
  stations     text[] not null,   -- sorted location ids, exactly as keep_stations held them
  sync_run_id  bigint references geo_retention.sync_state (run_id),
  note         text
);

-- ------------------------------------------------------------------------- retention state

-- One row per source slice that retention has touched (plan 4.4-4.8).
create table if not exists geo_retention.runs (
  slice        text primary key check (slice ~ '^(OBS_[0-9]{8}|OBS_OLD|OBS_[0-9]{8}_[0-9]{8})$'),
  state        text not null check (state in ('copying', 'copied', 'swapped', 'dropped', 'undone')),
  bound_expr   text not null,     -- pg_get_expr(relpartbound) of the source when the copy began
  sync_run_id  bigint references geo_retention.sync_state (run_id),
  signoff_id   bigint references geo_retention.signoff (id),
  started_at   timestamptz not null default now(),
  copied_at    timestamptz,
  swapped_at   timestamptz,
  dropped_at   timestamptz,
  undone_at    timestamptz,
  retired_as   text,              -- obs_retired table name after the swap
  renamed      jsonb not null default '{}',   -- retired index name -> original name
  counts       jsonb not null default '{}',
  updated_at   timestamptz not null default now()
);

-- Datastreams whose rows a slice's copy left out, frozen when the copy began, with the three
-- places their station is written. The swap and the drop check again that none of those
-- stations is on the keep list by then.
create table if not exists geo_retention.drop_ds (
  slice          text not null,
  datastream_id  bigint not null,
  location_id    text not null,   -- from the datastream's name ('' when none)
  site_loc       text,            -- from its site_key
  thing_loc      text,            -- from its Thing
  primary key (slice, datastream_id)
);
alter table geo_retention.drop_ds add column if not exists site_loc text;
alter table geo_retention.drop_ds add column if not exists thing_loc text;

-- Exact list of rows that changed in a slice while it was copied, and after the swap until
-- phase 4 (for an exact undo). Keyed by slice: a swapped slice keeps logging while the next one
-- is copied.
create table if not exists geo_retention.changed (
  slice  text not null,
  id     bigint not null,
  primary key (slice, id)
);

-- Row trigger function for the change log; the slice name is the trigger's argument.
-- "do update", not "do nothing": the writer then holds the log row's lock until it commits, so the
-- job's catch-up (which deletes log rows and then re-reads them from the slice) waits for that
-- writer instead of consuming its entry while the change is still uncommitted and invisible.
create or replace function geo_retention.log_change() returns trigger
language plpgsql set search_path = pg_catalog, geo_retention as $fn$
begin
  if tg_op in ('UPDATE', 'DELETE') then
    insert into geo_retention.changed (slice, id) values (tg_argv[0], old."ID")
      on conflict (slice, id) do update set id = excluded.id;
  end if;
  if tg_op in ('INSERT', 'UPDATE') then
    insert into geo_retention.changed (slice, id) values (tg_argv[0], new."ID")
      on conflict (slice, id) do update set id = excluded.id;
  end if;
  return null;
end $fn$;

-- ---------------------------------------------------------------- the SC classifier (plan 4.2)

-- Every datastream with both SC classifiers and the three places its station is written.
-- A datastream counts as SC only when both classifiers agree; the job STOPs when they disagree
-- or when an SC datastream's station differs between its name, its site_key and its Thing.
-- Functions, not views: a view on FROST's tables would block a later FROST (Liquibase) change to
-- those columns, and FROST would then fail to boot. A function body records no dependency.
create or replace function geo_retention.ds_class()
returns table (ds_id bigint, thing_id bigint, source text, by_name boolean, by_site boolean,
               name_loc text, site_loc text, thing_loc text)
language sql stable set search_path = pg_catalog, pg_temp as $fn$
  select d."ID", d."THING_ID", split_part(d."NAME", ' ', 1),
         (d."NAME" like 'GEO!_SensorCommunity%' escape '!'),
         (coalesce(d."PROPERTIES" ->> 'site_key', '') like 'sensor!_community!_%' escape '!'),
         nullif(split_part(d."NAME", ' ', 2), ''),
         substr(d."PROPERTIES" ->> 'site_key', length('sensor_community_') + 1),
         t."PROPERTIES" ->> 'location_id'
  from public."DATASTREAMS" d
  left join public."THINGS" t on t."ID" = d."THING_ID"
$fn$;

create or replace function geo_retention.ds_class_problems()
returns table (ds_id bigint, problem text)
language sql stable set search_path = pg_catalog, pg_temp as $fn$
  select k.ds_id,
         case when k.by_name <> k.by_site then 'classifiers disagree'
              when k.name_loc is null or k.name_loc !~ '^[0-9]+$' then 'no numeric station in the name'
              when k.name_loc is distinct from k.site_loc then 'name and site_key name different stations'
              else 'name and Thing name different stations'
         end
  from geo_retention.ds_class() k
  where (k.by_name or k.by_site)
    and (k.by_name <> k.by_site or k.name_loc is null or k.name_loc !~ '^[0-9]+$'
         or k.name_loc is distinct from k.site_loc or k.name_loc is distinct from k.thing_loc)
$fn$;

-- ------------------------------------------------------------- identity check (plan section 5)

-- Called by the keep-list sync with the links it read, as a JSON array of objects with the keys
-- of linked_raw (source, project_id, sensor_id, ds_id, claimed_thing_id, claimed_thing_name,
-- claimed_location, claimed_server, claimed_source). Resolves each link against THIS server,
-- appends the stations of good SC links to keep_stations (even when other links fail: keeping
-- more is the safe side) and returns a summary. A link to a known other server (other_server)
-- also keeps the SC station its id or Thing name resolves to HERE, without the identity check
-- (its claims describe the other server): the monitoring reads this server by datastream id
-- whatever server the link names (owner, 12-23). It may keep a station nobody uses; never the
-- reverse. The run is 'fail', which stops retention until
-- a later sync is clean, when:
--   - any link fails the identity check, including a link to a server that is neither ours
--     (p_our_hosts) nor a known other one (p_foreign_hosts): 'mismatch:unknown_server';
--   - no full-rate stations were sent, or too few full-rate SC datastreams resolve;
--   - a link names a Thing that is not SC by name and properties but holds SC datastreams
--     ('mismatch:thing_has_sc');
--   - no legacy or platform links were sent (unless the newest ok run also had none), or more
--     than 10% fewer than the newest ok run (a short read looks like a clean run that keeps
--     less), unless p_allow_fewer (an owner, after checking that links really were removed:
--     frost-keeplist-sync --allow-fewer). An accepted run is the next run's baseline.
drop function if exists geo_retention.apply_sync(text, text, jsonb, text[], int);
create or replace function geo_retention.apply_sync(
  p_ref text, p_sha text, p_rows jsonb, p_our_hosts text[], p_foreign_hosts text[],
  p_min_fullrate_ds int default 20, p_allow_fewer boolean default false)
returns jsonb
language plpgsql set search_path = pg_catalog, pg_temp as $fn$
declare
  v_run bigint;
  v_added int;
  v_out jsonb;
  v_reason text[] := '{}';
  v_prev int;
  v_links int;
begin
  if jsonb_typeof(p_rows) is distinct from 'array' then
    raise exception 'apply_sync: rows must be a JSON array';
  end if;
  insert into geo_retention.sync_state (supabase_ref, payload_sha256)
    values (p_ref, p_sha) returning run_id into v_run;

  insert into geo_retention.linked_raw (run_id, source, project_id, sensor_id, ds_id, claimed_thing_id,
                                        claimed_thing_name, claimed_location, claimed_server, claimed_source)
  select v_run, r.source, nullif(r.project_id, ''), nullif(r.sensor_id, ''), r.ds_id, r.claimed_thing_id,
         nullif(r.claimed_thing_name, ''), nullif(r.claimed_location, ''),
         nullif(lower(r.claimed_server), ''), nullif(r.claimed_source, '')
  from jsonb_to_recordset(p_rows) as r (source text, project_id text, sensor_id text, ds_id bigint,
       claimed_thing_id bigint, claimed_thing_name text, claimed_location text, claimed_server text,
       claimed_source text);

  -- Links by datastream id (legacy and platform).
  update geo_retention.linked_raw l set
    resolved_ds_name = c.d_name,
    resolved_thing_id = c.thing_id,
    resolved_location = case when c.by_name and c.by_site then c.name_loc end,
    verdict = case
      when l.claimed_server is not null and not (l.claimed_server = any (p_our_hosts))
           and l.claimed_server = any (p_foreign_hosts) then 'other_server'
      when l.claimed_server is not null and not (l.claimed_server = any (p_our_hosts)) then 'mismatch:unknown_server'
      when c.ds_id is null then 'mismatch:no_datastream'
      when c.by_name <> c.by_site then 'mismatch:classifier'
      when l.claimed_thing_id is not null and l.claimed_thing_id is distinct from c.thing_id then 'mismatch:thing'
      when l.claimed_thing_name is not null and l.claimed_thing_name is distinct from c.t_name then 'mismatch:thing_name'
      when c.by_name and (c.name_loc is null or c.name_loc !~ '^[0-9]+$' or c.name_loc is distinct from c.site_loc
                          or c.name_loc is distinct from c.thing_loc) then 'mismatch:station'
      when c.by_name and l.claimed_location is not null and l.claimed_location is distinct from c.name_loc then 'mismatch:location'
      when c.by_name and l.claimed_source is not null and l.claimed_source <> 'sensor_community' then 'mismatch:source'
      when c.by_name then 'sc_ok'
      when l.claimed_source = 'sensor_community' then 'mismatch:source'
      else 'non_sc'
    end
  from (
    select l2.row_id, k.ds_id, k.thing_id, k.by_name, k.by_site, k.name_loc, k.site_loc, k.thing_loc,
           d."NAME" as d_name, t."NAME" as t_name
    from geo_retention.linked_raw l2
    left join geo_retention.ds_class() k on k.ds_id = l2.ds_id
    left join public."DATASTREAMS" d on d."ID" = k.ds_id
    left join public."THINGS" t on t."ID" = k.thing_id
    where l2.run_id = v_run and l2.source in ('legacy', 'platform') and l2.ds_id is not null
  ) c
  where l.row_id = c.row_id;

  -- Links by Thing name only (legacy monitoring.frost_project_mappings).
  update geo_retention.linked_raw l set
    resolved_thing_id = c.t_id,
    resolved_location = case when c.sc_name and c.sc_props then c.t_loc end,
    verdict = case
      when l.claimed_server is not null and not (l.claimed_server = any (p_our_hosts))
           and l.claimed_server = any (p_foreign_hosts) then 'other_server'
      when l.claimed_server is not null and not (l.claimed_server = any (p_our_hosts)) then 'mismatch:unknown_server'
      when c.n = 0 then 'mismatch:no_thing'
      when c.n > 1 then 'mismatch:ambiguous_thing'
      when c.sc_name <> c.sc_props then 'mismatch:classifier'
      -- a Thing that is not SC by its name and properties but holds SC datastreams: the drop list
      -- is made per datastream, so calling the link non_sc would let those datastreams go
      when not c.sc_name and coalesce(c.sc_ds, false) then 'mismatch:thing_has_sc'
      when c.sc_name and (c.t_loc is null or c.t_loc !~ '^[0-9]+$' or c.t_loc is distinct from c.name_loc) then 'mismatch:station'
      when c.sc_name and l.claimed_location is not null and l.claimed_location is distinct from c.t_loc then 'mismatch:location'
      when c.sc_name then 'sc_ok'
      else 'non_sc'
    end
  from (
    select l2.row_id, m.n, m.t_id, m.t_loc, m.name_loc, m.sc_name, m.sc_props, d.sc_ds
    from geo_retention.linked_raw l2
    left join lateral (
      select count(*) as n, min(t."ID") as t_id,
             min(t."PROPERTIES" ->> 'location_id') as t_loc,
             min(nullif(split_part(t."NAME", ' ', 2), '')) as name_loc,
             bool_or(t."NAME" like 'GEO!_SensorCommunity %' escape '!') as sc_name,
             bool_or(coalesce(t."PROPERTIES" ->> 'source', '') = 'sensor_community') as sc_props
      from public."THINGS" t where t."NAME" = l2.claimed_thing_name
    ) m on true
    left join (select k.thing_id, bool_or(k.by_name or k.by_site) as sc_ds
               from geo_retention.ds_class() k group by k.thing_id) d on m.n = 1 and d.thing_id = m.t_id
    where l2.run_id = v_run and l2.source in ('legacy', 'platform') and l2.ds_id is null
      and l2.claimed_thing_name is not null
  ) c
  where l.row_id = c.row_id;

  -- The env full-rate stations: must exist here as SC stations.
  update geo_retention.linked_raw l set
    resolved_location = case when c.n > 0 then l.claimed_location end,
    verdict = case when l.claimed_location is null or l.claimed_location !~ '^[0-9]+$' then 'mismatch:bad_location'
                   when c.n = 0 then 'mismatch:no_station'
                   else 'sc_ok' end
  from (
    select l2.row_id, (select count(*) from geo_retention.ds_class() k
                       where k.by_name and k.by_site and k.name_loc = l2.claimed_location) as n
    from geo_retention.linked_raw l2 where l2.run_id = v_run and l2.source = 'env'
  ) c
  where l.row_id = c.row_id;

  update geo_retention.linked_raw set verdict = 'mismatch:empty'
  where run_id = v_run and verdict is null;

  insert into geo_retention.keep_stations (location_id, thing_id, first_run_id, first_source, first_project_id)
  select distinct on (resolved_location) resolved_location, resolved_thing_id, v_run, source, project_id
  from geo_retention.linked_raw
  where run_id = v_run
    and (verdict = 'sc_ok' or (verdict = 'other_server' and resolved_location ~ '^[0-9]+$'))
  order by resolved_location, source, project_id
  on conflict (location_id) do nothing;
  get diagnostics v_added = row_count;

  update geo_retention.sync_state s set
    n_legacy = c.n_legacy, n_platform = c.n_platform, n_env = c.n_env,
    n_sc_ok = c.n_sc_ok, n_non_sc = c.n_non_sc, n_other_server = c.n_other, n_mismatch = c.n_mismatch,
    n_added = v_added,
    n_keep = (select count(*) from geo_retention.keep_stations),
    fullrate_ds = (select count(*) from geo_retention.ds_class() k
                   where k.by_name and k.by_site and k.name_loc in (
                     select claimed_location from geo_retention.linked_raw
                     where run_id = v_run and source = 'env' and verdict = 'sc_ok'))
  from (
    select count(*) filter (where source = 'legacy') as n_legacy,
           count(*) filter (where source = 'platform') as n_platform,
           count(*) filter (where source = 'env') as n_env,
           count(*) filter (where verdict = 'sc_ok') as n_sc_ok,
           count(*) filter (where verdict = 'non_sc') as n_non_sc,
           count(*) filter (where verdict = 'other_server') as n_other,
           count(*) filter (where verdict like 'mismatch:%') as n_mismatch
    from geo_retention.linked_raw where run_id = v_run
  ) c
  where s.run_id = v_run;

  select coalesce(n_legacy, 0) + coalesce(n_platform, 0) into v_links
  from geo_retention.sync_state where run_id = v_run;
  select coalesce(n_legacy, 0) + coalesce(n_platform, 0) into v_prev
  from geo_retention.sync_state where run_id < v_run and status = 'ok' order by run_id desc limit 1;

  select case when n_mismatch > 0 then array[n_mismatch || ' link(s) failed the identity check'] else '{}' end
         || case when n_env = 0 then array['no full-rate stations were sent'] else '{}' end
         || case when fullrate_ds < p_min_fullrate_ds
                 then array[format('%s full-rate SC datastreams, expected at least %s', fullrate_ds, p_min_fullrate_ds)]
                 else '{}' end
         || case when p_allow_fewer then '{}'
                 -- zero after zero is fine: the first zero needed --allow-fewer, so a person accepted it
                 when v_links = 0 and v_prev is distinct from 0
                 then array['no legacy or platform links were sent (an empty read?; --allow-fewer after checking)']
                 when v_prev is not null and v_links < v_prev * 0.9
                 then array[format('%s legacy + platform links, more than 10%% below the %s of the newest ok run '
                                   '(a short read?; --allow-fewer after checking)', v_links, v_prev)]
                 else '{}' end
    into v_reason
  from geo_retention.sync_state where run_id = v_run;

  update geo_retention.sync_state set
    finished_at = now(),
    status = case when cardinality(v_reason) = 0 then 'ok' else 'fail' end,
    reason = nullif(array_to_string(v_reason, '; '), '')
  where run_id = v_run;

  select jsonb_build_object(
           'run_id', s.run_id, 'status', s.status, 'reason', s.reason,
           'n_legacy', s.n_legacy, 'n_platform', s.n_platform, 'n_env', s.n_env,
           'n_sc_ok', s.n_sc_ok, 'n_non_sc', s.n_non_sc, 'n_other_server', s.n_other_server,
           'n_other_kept', (select count(*) from geo_retention.linked_raw
               where run_id = v_run and verdict = 'other_server' and resolved_location ~ '^[0-9]+$'),
           'n_mismatch', s.n_mismatch, 'n_keep', s.n_keep, 'n_added', s.n_added, 'fullrate_ds', s.fullrate_ds,
           'mismatches', coalesce((select jsonb_object_agg(verdict, n) from (
               select verdict, count(*) as n from geo_retention.linked_raw
               where run_id = v_run and verdict like 'mismatch:%' group by verdict) m), '{}'),
           'unknown_servers', coalesce((select jsonb_agg(distinct claimed_server) from geo_retention.linked_raw
               where run_id = v_run and verdict = 'mismatch:unknown_server'), '[]'),
           'allow_fewer', p_allow_fewer)
    into v_out
  from geo_retention.sync_state s where s.run_id = v_run;
  return v_out;
end $fn$;

-- The owner's sign-off of the keep list exactly as it is now (plan section 5, D4). Refuses
-- when the newest sync did not pass.
create or replace function geo_retention.sign_off(p_by text, p_note text default null)
returns jsonb
language plpgsql set search_path = pg_catalog, pg_temp as $fn$
declare
  v_sync geo_retention.sync_state;
  v_id bigint;
  v_stations text[];
begin
  select * into v_sync from geo_retention.sync_state order by run_id desc limit 1;
  if v_sync.run_id is null or v_sync.status <> 'ok' then
    raise exception 'sign_off: the newest keep-list sync did not pass (%), nothing signed',
      coalesce(v_sync.status || ': ' || coalesce(v_sync.reason, ''), 'no sync yet');
  end if;
  select coalesce(array_agg(location_id order by location_id), '{}') into v_stations
  from geo_retention.keep_stations;
  insert into geo_retention.signoff (signed_by, stations, sync_run_id, note)
    values (p_by, v_stations, v_sync.run_id, p_note) returning id into v_id;
  update geo_retention.keep_stations set signed_off_at = now(), signed_off_by = p_by
  where signed_off_at is null;
  return jsonb_build_object('signoff_id', v_id, 'sync_run_id', v_sync.run_id,
                            'n', cardinality(v_stations), 'stations', to_jsonb(v_stations));
end $fn$;

-- Keep the change log out of reach of the read-only API role (it has no business there).
revoke all on all tables in schema geo_retention from public;
revoke all on schema geo_retention, obs_stage, obs_retired from public;
