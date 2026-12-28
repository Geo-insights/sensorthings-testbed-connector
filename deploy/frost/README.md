# FROST database: what FROST-Server does not create

The FROST stack (`frost.geo-insights.nl`: services `frost-server`, `frost-db`, `mcp`, `caddy`)
runs from `/opt/frost` on 49.12.222.122. That directory is not a git checkout: its
`docker-compose.yml`, `Caddyfile`, `.env` and `mcp.env` are kept by hand on the server, and
its one checkout, `/opt/frost/sensorthings-testbed-connector`, is this repository (the MCP
server's build context). FROST-Server creates its own tables and indexes (Liquibase) when it
starts on an empty database; whatever else that database needs is kept here, so it can be put
back after a rebuild.

| File | What it does |
|------|--------------|
| [`obs_ds_phentime.sql`](obs_ds_phentime.sql) | Builds the index `OBS_DS_PHENTIME`. Writes; idempotent. |
| [`check_obs_ds_phentime.sql`](check_obs_ds_phentime.sql) | Is the index there, valid and used? Read-only. |
| [`progress.sql`](progress.sql) | A running build and the session it waits for. Read-only. |
| [`frost-backup`](frost-backup) | Dumps this database, run **on server 1** so nothing is written here. |
| [`frost-restore-test`](frost-restore-test) | Restores the newest meta dump into a throwaway PostgreSQL and counts it. |
| [`frost-log-cleanup`](frost-log-cleanup) | Deletes FROST request logs older than 7 days (`-mtime +6`), daily. |
| [`frost-offsite`](frost-offsite) | Pushes the backups to the Hetzner Storage Box with restic, run **on server 1**. |
| [`frost-partitions`](frost-partitions) | Adds weekly `OBSERVATIONS` slices ahead of time, daily at 09:30 UTC from [`frost-partitions.cron`](frost-partitions.cron). Dry run unless `--execute`. |
| [`frost-keeplist-sync`](frost-keeplist-sync) | Sends the project links that keep Sensor.Community stations to `geo_retention`, run **on server 1**, daily at 09:00 UTC from [`frost-keeplist-sync.cron`](frost-keeplist-sync.cron), with [`keeplist_read.py`](keeplist_read.py). Dry run unless `--execute`. Not installed yet (gate G2). |
| [`frost-retention`](frost-retention) | Removes Sensor.Community rows of stations no project uses from weeks 35 days old, by copy and swap, with the schema in [`retention/schema.sql`](retention/schema.sql). Tuesdays at 09:45 UTC from [`frost-retention.cron`](frost-retention.cron), a recorded dry run until gate G8. Not installed yet (gates G2 and G4). |
| [`partition-test/`](partition-test/README.md) | A local copy of this stack to test `frost-partitions` and `frost-retention` under load, with the results. |
| [`rescale-runbook.md`](rescale-runbook.md) | How to move this server to a bigger disk: decisions, the clean stop, the console steps, verification. |

## Weekly partitions: `frost-partitions`

`"OBSERVATIONS"` is split into weekly slices plus an empty catch-all `OBS_FUTURE`. A row whose time falls in no slice would be rejected, and rows in `OBS_FUTURE` make it hard to split later, so weeks must exist before their data arrives. [`frost-partitions`](frost-partitions) keeps at least 42 days of weekly slices ready.
- When fewer are ready, it adds weeks (at most 6 a run) until at least 70 days are ready.
- It does that in one transaction of under a second: lock, drop the empty `OBS_FUTURE`, create the weeks, create `OBS_FUTURE` again.
- On most days it does nothing.

The plan, with what each check guards against, is [`docs/designs/frost-partition-upkeep.md`](../../docs/designs/frost-partition-upkeep.md), Part A. Local test results are in [`partition-test/`](partition-test/README.md).

It skips (exit 0, status SKIP) at these times:
- between 02:45 and 06:30 UTC;
- while a `pg_dump` runs;
- within 10 minutes of a FROST start;
- while Liquibase holds its lock.

It ends with FAIL (exit 1, also without `--execute`) in these cases, and changes nothing:
- the layout is not what it expects;
- `OBS_FUTURE` holds rows (plan §3.4 says what to do then);
- the locks are not granted within 10 tries, 60 s apart.

When psql or docker ends without a clear answer (a lost connection, a killed `docker exec`, a timeout), the job does not claim "nothing changed". It reads the catalog, reports OK if the new slices are there, and FAIL with what it found if not. After a timeout only the docker CLI is killed: psql may still run inside the container and commit later. The FAIL then says so, and the next day's run reads the catalog again (NOOP if it did commit).

Each `--execute` run writes `/var/lib/frost-upkeep/partitions.json`, which the `partitions` check of [`server_health.py`](../server_health.py) reads. A dry run only prints, so looking after a FAIL does not clear it. The file also keeps when the job first ran, when it last finished a run (OK or NOOP), and a FAIL that only SKIPs have followed; the health check reports a FAIL, and three days without a finished run.

**Install order on server 2** (as root; the server clock is UTC). Each step needs the owner's OK, because `--execute` writes to the FROST database:

```bash
git -C /opt/frost/sensorthings-testbed-connector pull --ff-only
cd /opt/frost/sensorthings-testbed-connector/deploy/frost
install -m 755 frost-partitions /usr/local/sbin/frost-partitions
install -d -m 755 /var/lib/frost-upkeep
frost-partitions                     # dry run: prints what it would add; changes nothing
frost-partitions --execute           # the first top-up, owner watching (plan gate G1)
install -m 644 frost-partitions.cron /etc/cron.d/frost-partitions
```

Install the job first and the `partitions` health check (a new `server_health.py`) after its first `--execute` run. Today's slices end on 2027-01-19, so before the first top-up the check reports "slices end in N days" from 2026-12-29 on, and once `/var/lib/frost-upkeep` exists it reports "has never run" until that run. Installing the job before 2027-01-12 is safe, but it adds weeks at once: fewer than 42 days are ready from now on.

Results: `journalctl -t frost-partitions`, and the status file.

## Keep list: `frost-keeplist-sync` (not installed yet, gate G2)

Retention (plan Part B) removes old Sensor.Community rows except for stations a project uses. Which stations those are is kept in FROST's own database, schema `geo_retention` (table `keep_stations`, append-only). [`frost-keeplist-sync`](frost-keeplist-sync) fills it from server 1, where the link sources are. The plan is [`docs/designs/frost-partition-upkeep.md`](../../docs/designs/frost-partition-upkeep.md), sections 5 and 6.

What it reads, on server 1 (compose project `/opt/geo-insights`):
- **The monitoring Supabase**, through [`keeplist_read.py`](keeplist_read.py), run inside the `monitoring` container with the script on stdin (`docker exec -i <id> python3 -`). Nothing is copied into the container and its credentials never leave it. One read-only transaction over `monitoring.sensors` and `monitoring.frost_project_mappings`:
  - a sensor whose `metadata` has `frost_source` is a **platform** link (datastream id, Thing id and source from `metadata`);
  - a sensor with a datastream id (column or `metadata`) but no `frost_source` is a **legacy** link, on the server its `server_url` (or `metadata.server`) names; empty means this server;
  - every `frost_project_mappings` row is a **legacy** link by Thing name (`GEO_` put back in front, as FROST names it).
  - A link it cannot read (an id that is not a whole number, two ids that disagree, a URL without a host) is **sent anyway with nothing to resolve by**, so `apply_sync` records it as `mismatch:empty`, and it is counted as unreadable. Either one makes the run FAIL.
- **`SENSOR_COMMUNITY_FULL_RATE_LOCATIONS`** of the `connector` service (`docker compose exec -T connector printenv` of that one variable): one `env` row per station.

It refuses, with FAIL and **nothing sent**, when a source cannot be read, the full-rate list is empty or holds anything but numbers, or the links come from another Supabase project than `--expected-ref` (default `upjxsqjnrnamsexrlkqx`). The project ref is read from `DATABASE_URL` only (pooler user `postgres.<ref>` or host `db.<ref>.supabase.co`), because that is the database the links come from; a `DATABASE_URL` that names no ref is a FAIL. When `SUPABASE_URL` names a different project, that is a FAIL too.

Where it writes: over SSH to server 2, with the key and options `frost-backup` uses, into `frost-frost-db-1`'s psql (SQL on stdin; the rows travel base64-encoded and are decoded in SQL). It calls `geo_retention.apply_sync(ref, sha256, rows, our hosts, foreign hosts, 20, allow_fewer)`, which checks every link against this FROST server and appends the stations of good SC links. A dry run (the default) runs that call inside `BEGIN ... ROLLBACK` and prints the verdict. `--no-push` only reads the sources and prints counts. `--execute` commits (`psql --single-transaction`) and writes `/var/lib/frost-keeplist/sync.json`: `result` (OK or FAIL; SKIP in 02:45-06:30 UTC), `message`, `supabase_ref`, `counts`, `apply` (apply_sync's result), `payload_sha256`, `first_run` and `last_ok`. It is FAIL when `apply_sync` says `fail` (the message names its reason and each mismatch kind), when the counts `apply_sync` stored differ from those sent, or when ssh or psql fail. It logs only counts, verdict counts, host names and the project ref.

Rules that make a run FAIL on purpose:
- **Another server.** A link to a host in `FOREIGN_HOSTS` (`sta.wbd-rd.nl`, `sta-server.collaborall.net`; `--foreign-host` replaces the list) is `other_server`: it passes without the identity check (its claims describe that server), and it keeps the Sensor.Community station its id points to on **our** server, because the monitoring reads our FROST by datastream id whatever server a link names (owner, 12-23). That may keep a station nobody uses, never the reverse; the result counts these as `n_other_kept`. A host in neither list is `mismatch:unknown_server`, named in the result: a typo, or a server nobody told the script about. Host names are compared in lower case.
- **Fewer links.** No legacy or platform links at all, or more than 10 % fewer (owner, 12-23) than the newest OK run, fails as a likely short read. After a person has checked that the links really went, `--allow-fewer` accepts the run, and it becomes the new baseline: after an accepted run with no links, the next run with none is OK.
- **A Thing that hides SC datastreams.** A link by Thing name to a Thing that is not Sensor.Community by its name and properties, but holds Sensor.Community datastreams, is `mismatch:thing_has_sc`. The drop list is made per datastream, so calling that link non-SC would let those datastreams go.
- **`--now`** (a pretend time) is for dry runs only: it moves the cutover rule, so `--execute --now` is refused.
- **The platform cutover.** Production's platform (`api-prod`, compose profile `production` in the platform's `infra/hetzner/docker-compose.yml`) uses the same Supabase project as the legacy monitoring and staging (`upjxsqjnrnamsexrlkqx`; staging gets its own project at its step 8), and writes its links to the same `monitoring.sensors` rows this sync already reads as `platform` links. What changes at the cutover is only the container: the legacy monitoring is retired. So the reader is the same `keeplist_read.py`, run in `api-prod` instead (owner, 12-23). Its `DATABASE_URL` connects as the project's `postgres` role, which bypasses row-level security, so it sees every row the monitoring did. From the date `platform_cutover` in `/etc/frost-keeplist.conf` (default 2027-01-18 when the file is missing) every run fails with nothing sent, so retention stops, until `production_reader = api-prod` is set there. That FAIL is on purpose: it is the moment the owner switches the reader, checks one `--no-push` run (it prints the project ref, counts and `via api-prod`) and signs off the links read there. The ref check is the same for both containers. If the cutover moves, move the date:

```ini
# /etc/frost-keeplist.conf
platform_cutover = 2027-01-18
# set once production's api-prod runs, after a --no-push check (owner):
# production_reader = api-prod
```

**Install on server 1, later (gate G2, owner OK; needs `deploy/frost/retention/schema.sql` on server 2 first):**

```bash
# from a checkout of this repo on server 1
cd <checkout>/deploy/frost
install -d -m 755 /usr/local/lib/frost-keeplist /var/lib/frost-keeplist
install -m 755 frost-keeplist-sync /usr/local/lib/frost-keeplist/frost-keeplist-sync
install -m 644 keeplist_read.py /usr/local/lib/frost-keeplist/keeplist_read.py
ln -sf /usr/local/lib/frost-keeplist/frost-keeplist-sync /usr/local/sbin/frost-keeplist-sync
frost-keeplist-sync --no-push        # reads the sources only; prints counts and the project ref
frost-keeplist-sync                  # dry run against server 2: prints the verdict, stores nothing
frost-keeplist-sync --execute        # the first stored sync, owner watching
install -m 644 frost-keeplist-sync.cron /etc/cron.d/frost-keeplist-sync
```

The script finds `keeplist_read.py` next to itself (symlinks resolved); `--reader` overrides that. The `keeplist` check of [`server_health.py`](../server_health.py) on server 1 reports a FAIL, no run for 36 h, or no OK for 36 h, once `/etc/cron.d/frost-keeplist-sync` exists. A SKIP (a manual run in the backup hours) is fine while the last OK is recent.

## Retention: `frost-retention` (not installed yet, gates G2 and G4)

[`frost-retention`](frost-retention) shrinks a week of `OBSERVATIONS` once it ended 35 days ago. It removes the rows of Sensor.Community datastreams whose station is not on the signed-off keep list. Every other source and every kept station stays. The plan is [`docs/designs/frost-partition-upkeep.md`](../../docs/designs/frost-partition-upkeep.md), Part B; the local rehearsal and its results are in [`partition-test/`](partition-test/README.md).

It never deletes from a live slice. For one slice:

1. **`report`** (read-only, the default): keep and remove counts per source, the classifier check, the keep list and free disk. It writes `report-<slice>-<date>.json` in `/var/lib/frost-upkeep`. A copy needs a report from the last 7 days.
2. **`copy`**: puts a `retention_log` trigger on the slice and copies the kept rows into `obs_stage."<slice>_keep"`. Then it builds the same indexes, foreign keys, grants and a CHECK on the slice's bounds, and catches up on the rows that changed meanwhile. The parent is not locked.
3. **`swap`**: one transaction of about a second. It catches up once more, detaches the slice into `obs_retired."<slice>_retired_<date>"` and attaches the keeper under the old name with the same bounds. Then it refreshes the time ranges of the removed datastreams and checks that the per-source counts of kept rows are equal.
4. **`drop`**, which cannot be undone: one short transaction that removes the retired table's foreign keys and the table, after checking that no station of its drop list has joined the keep list since the swap (then it STOPs: run `undo`). A week 8 days after its swap, and `OBS_OLD` 7 days after it once the backup check (plan 6.3) is done, with `--backup-checked`. Until then **`undo`** puts the old slice back, with every change made since the swap. Because the cron runs on Tuesdays, a week's retired copy in practice stays 8 to 15 days (8 days, then the next Tuesday run). Dropping the retired `OBS_OLD` also drops `OBSERVATIONS_ID_seq`, the old identity sequence it still owns; FROST takes new ids from `OBSERVATIONS_ID_PSEQ`, so nothing uses it.

**`clean`** removes what an interrupted copy or an undo left in `obs_stage`. Without `--slice` it leaves a finished copy that waits for its swap; `clean --slice <slice>` removes that one too. **`auto`** is what the cron runs.

Changing commands need `--execute` and `--slice`. `--now` (a pretend date), even in a dry run, needs `--rehearsal`, and `--rehearsal` is refused on `frost-frost-db-1`: both are for the local rehearsal database only. Without them the run is a FAIL and changes nothing. A psql that gives no answer within its time limit is an unclear ending, never retried: the job reads the catalog and reports what it found. Like `frost-partitions`, it SKIPs between 02:45 and 06:30 UTC, while a `pg_dump` runs, within 10 minutes of a FROST start, and while Liquibase holds its lock. It loads `frost-partitions` from its own directory, so the two are installed side by side.

It ends with **STOP** (exit 1, nothing changed) when:
- the keep list has no OK sync from the last 36 h (checked again just before a `drop`);
- the keep list has fewer stations than a sync once recorded, misses a signed-off station, or has fewer than 20 full-rate datastreams;
- the list has not been signed off, or has stations added since the sign-off (until G8);
- the two SC classifiers disagree;
- the SC datastream count moved more than 10 % since the last report that passed this check (a report that stopped on it, or was run again the same day, is no baseline). After a person has checked the count, `report --accept-sc-count` accepts it and becomes the new baseline;
- free disk is under 1.5 × the keeper + 25 GB;
- there is no report of the slice from the last 7 days, or the report found a problem;
- another slice is halfway through, or `obs_stage` is not empty.

It ends with **FAIL** on anything unexpected: a step that did not finish, a keeper whose shape differs, or counts that do not add up. The next step then refuses until `clean` or `undo` has run.

Each `--execute` run, and the cron's `--record` dry run, writes `/var/lib/frost-upkeep/retention.json` for the `retention` check of [`server_health.py`](../server_health.py). That check reports:
- a FAIL or STOP;
- a copy still `copying` after 24 h, or `copied` after 72 h;
- a table in `obs_stage` that belongs to no copy under way;
- a retired table older than 15 days or an undone table older than 14 days;
- a swap whose per-source check failed (only SC may go down: run `undo` before the drop), or a swap more than 6 h old with no per-source check (run `refresh --slice <slice>`);
- each FAIL or STOP that no later run of the same week has cleared, one line per week and command (a success on another week does not clear it; a clean dry run of `auto` or `report` clears only a failed `report`, `auto` or `copy`, never a failed `swap`, `drop`, `undo`, `refresh` or `clean`);
- a `retention_log` trigger left over;
- after G8, no finished run for 8 days.

**Install on server 2, later.** Each step needs the owner's OK:

```bash
git -C /opt/frost/sensorthings-testbed-connector pull --ff-only
cd /opt/frost/sensorthings-testbed-connector/deploy/frost
# Before G2 (if G2 is after the cutover): production_reader = api-prod is set in /etc/frost-keeplist.conf on server 1 and one --no-push run there is checked.
# G2: the schema (it only creates geo_retention, obs_stage and obs_retired; all or nothing), then the server-1 sync.
# Removing a keep-list station by hand (owner only) is one transaction with SET LOCAL, never a session SET:
#   begin; set local geo_retention.allow_remove = on; delete from geo_retention.keep_stations where ...; commit;
docker exec -i frost-frost-db-1 psql -X -v ON_ERROR_STOP=1 --single-transaction -U sensorthings -d sensorthings < retention/schema.sql
# G4: the job, next to frost-partitions, and production dry runs
install -m 755 frost-retention /usr/local/sbin/frost-retention
frost-retention report --slice OBS_20261222
frost-retention report --slice OBS_OLD
install -m 644 frost-retention.cron /etc/cron.d/frost-retention
# G5 and later, owner watching: copy, swap and drop, each with --slice and --execute
# G8: put retention_execute = on in /etc/frost-upkeep.conf
```

Results: `journalctl -t frost-retention`, the status file, and `geo_retention.runs`.

## OBS_DS_PHENTIME

```sql
CREATE INDEX "OBS_DS_PHENTIME" ON public."OBSERVATIONS" USING btree ("DATASTREAM_ID", "PHENOMENON_TIME_START" DESC)
```

A Datastream's newest Observation in one index probe. FROST-Server 2.8 indexes
`"OBSERVATIONS"` on its primary key, `"DATASTREAM_ID"`, `"FEATURE_ID"` and
`("DATASTREAM_ID", "ID")` (`"OBS-DS_ID-ID"`) only; none of its Liquibase changesets creates
this one. Without it, "the newest Observation of Datastream X" reads and sorts all of X's
rows, and these readers run into the database's 60 s `statement_timeout`:

- the connector's restart seeding (`app/main.py`, `_SEED_NEWEST_OBSERVATION`): each page of
  500 Datastreams expands every Datastream's newest Observation;
- the platform's latest values (`geo-insights-platform`, `apps/api/app/observations.py`,
  `latest_many`) and (until its retirement) monitoring's (`monitoring_module/services/frost_reads.py`):
  `ORDER BY "PHENOMENON_TIME_START" DESC LIMIT 1` per Datastream.

> **Since 2026-12-15 this is a *partitioned* index.** `"OBSERVATIONS"` is RANGE-partitioned
> on `"PHENOMENON_TIME_START"`, so `OBS_DS_PHENTIME` on the parent is a partitioned index: 0
> bytes, a null scan count, and `pg_get_indexdef` returns the `ON ONLY` form. The data lives
> in the per-partition leaves. `CREATE INDEX CONCURRENTLY` and `DROP INDEX CONCURRENTLY` are
> both rejected on a partitioned index, and a plain `DROP INDEX` on the parent takes every
> leaf with it — including the ~5.9 GB one on `OBS_OLD`. Check and repair **per partition**;
> see §4.5 of [`rescale-runbook.md`](rescale-runbook.md) for the query and the repair.
> `obs_ds_phentime.sql` and `check_obs_ds_phentime.sql` below predate partitioning and are
> kept for a rebuild from empty, where the parent index is created before any data exists.

Production, 2026-12-16 (after partitioning): the parent index is valid at 0 bytes; its leaves
are valid, `OBS_OLD_DS_PHENTIME` at ~5.9 GB with 879 k scans and the five weekly leaves at
8 kB each, on an `"OBSERVATIONS"` of ~100 M rows (52 GB across the partitions). FROST created
the schema on 2026-11-11; this index was added by hand afterwards. The definition above is
copied from production's `pg_indexes` as it read before partitioning.

### When to run it

- **After FROST's database is created anew**: a new or emptied `frost_pgdata` volume
  (`docker compose down -v`, a move to another server). Run it once `frost-server` has
  started and created its tables (the file refuses to run before that), preferably before
  the connector posts again: on an empty table it takes a second.
- **After a restore.** A full `pg_dump`/`pg_restore` brings the index along; a data-only
  restore into a schema FROST created does not. Run the check.
- **After upgrading FROST-Server or PostgreSQL.** Run the check.
- **When latest values get slow**: the connector logs `Seeded ... incomplete` or `newest
  Observations not expanded` after a restart, or the platform answers latest-value reads
  with a timeout. Run the check.

The check takes a second and changes nothing. If it shows no row, or `valid = f`, run the
build. Running the build when the index is fine is a no-op.

Not `docker-entrypoint-initdb.d`: PostgreSQL's init scripts run once, on an empty data
directory, before `frost-server` has created `"OBSERVATIONS"`.

### How to run it

From a checkout of this repository, with the Hetzner key. `\${POSTGRES_USER}` and
`\${POSTGRES_DB}` are expanded inside the `frost-db` container, which has them; nothing
prints them.

```bash
# Check (read-only)
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker compose exec -T frost-db sh -c "psql -X -U \${POSTGRES_USER} -d \${POSTGRES_DB}"' \
  < deploy/frost/check_obs_ds_phentime.sql

# Build (writes)
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker compose exec -T frost-db sh -c "psql -X -v ON_ERROR_STOP=1 -U \${POSTGRES_USER} -d \${POSTGRES_DB}"' \
  < deploy/frost/obs_ds_phentime.sql
```

Or on the server, from its checkout of this repository (pulling it rebuilds nothing):

```bash
cd /opt/frost
git -C sensorthings-testbed-connector pull --ff-only
docker compose exec -T frost-db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < sensorthings-testbed-connector/deploy/frost/obs_ds_phentime.sql
```

Never add `-1`/`--single-transaction`: `CREATE INDEX CONCURRENTLY` refuses to run in a
transaction block.

What the build prints: `CREATE INDEX` and a last row `OBS_DS_PHENTIME | t | <size> | <the
definition above>`. When the index was already there, `NOTICE: relation "OBS_DS_PHENTIME"
already exists, skipping` comes first; after an interrupted build, `DROP INDEX` comes first.
It exits 0 only when the index is valid at the end, otherwise 3 with an `ERROR:` line:

| `ERROR:` | Meaning, what to do |
|----------|---------------------|
| `public."OBSERVATIONS" does not exist` | FROST has not created its tables yet. Start `frost-server`, wait until it answers, run it again. |
| `an index "OBS_DS_PHENTIME" exists with another definition` | On a partitioned `"OBSERVATIONS"` this is expected and not a fault — the `ON ONLY` form differs from the definition above; stop and use the per-partition check instead (see the note above). On an unpartitioned table it means someone made a different index under this name: find out why, and drop it by hand only if it is not needed. **Never `DROP INDEX` the parent while the table is partitioned** — it drops all six leaves. |
| `canceling statement due to statement timeout`, or the connection dropped | The build stopped halfway and left an invalid index (`valid = f`). Run it again: it drops the leftover and builds anew. |

### On a full table

`CONCURRENTLY` keeps FROST reading and writing during the build. The build reads the whole
table twice and sorts 22 M entries (`maintenance_work_mem` is 256 MB), so expect minutes, and
about 1 GB of disk for the index plus temporary sort files (the server had 50 GB free on
2026-11-20). Before it finishes, it waits for every transaction older than itself; FROST's
queries end within the 60 s timeout, a session left idle in a transaction does not.

The file sets `statement_timeout = 0` for its own session: under the database default (60 s)
the build is cancelled and leaves an invalid index, and a plain
`CREATE INDEX CONCURRENTLY IF NOT EXISTS` run afterwards skips that invalid index. On a full
table, run it on the server inside `tmux`, or run it again if the connection drops.

Watch a build from a second session (read-only):

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker compose exec -T frost-db sh -c "psql -X -U \${POSTGRES_USER} -d \${POSTGRES_DB}"' \
  < deploy/frost/progress.sql
```

`phase` says where it is (`building index: ...`, `index validation: ...`, `waiting for
...`); `waits_for` is the session it waits on, with what that session is doing.

### Removing it

`DROP INDEX CONCURRENTLY public."OBS_DS_PHENTIME";` frees about 1 GB. The readers above then
sort whole Datastreams again and time out; build it again with the file.

### Tested

FROST-Server 2.8 on `postgis/postgis:16-3.4-alpine` with 600 k Observations and the
database's `statement_timeout` at 60 s, as on production: the build from scratch, a second
run (no-op), the invalid index a timed-out build leaves (dropped and built again while an
older transaction held the table for 75 s), an index of this name with another definition
and a database without FROST's tables (both stop with exit 3 and leave things as they were),
and the file with CRLF line endings.
