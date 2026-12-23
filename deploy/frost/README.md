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
| [`partition-test/`](partition-test/README.md) | A local copy of this stack to test `frost-partitions` under load, with the results. |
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

It refuses, with FAIL and **nothing sent**, when a source cannot be read, the full-rate list is empty or holds anything but numbers, or the links come from another Supabase project than `--expected-ref` (default `upjxsqjnrnamsexrlkqx`). The project ref is read from `DATABASE_URL` (pooler user `postgres.<ref>` or host `db.<ref>.supabase.co`), else from `SUPABASE_URL`; when the two name different projects, that is a FAIL too.

Where it writes: over SSH to server 2, with the key and options `frost-backup` uses, into `frost-frost-db-1`'s psql (SQL on stdin; the rows travel base64-encoded and are decoded in SQL). It calls `geo_retention.apply_sync(ref, sha256, rows, our hosts, 20)`, which checks every link against this FROST server and appends the stations of good SC links. A dry run (the default) runs that call inside `BEGIN ... ROLLBACK` and prints the verdict. `--no-push` only reads the sources and prints counts. `--execute` commits (`psql --single-transaction`) and writes `/var/lib/frost-keeplist/sync.json`: `result` (OK or FAIL; SKIP in 02:45-06:30 UTC), `message`, `supabase_ref`, `counts`, `apply` (apply_sync's result), `payload_sha256`, `first_run` and `last_ok`. It is FAIL when `apply_sync` says `fail` (the message names its reason and each mismatch kind), when the counts `apply_sync` stored differ from those sent, or when ssh or psql fail. It logs only counts, verdict counts, host names and the project ref.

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

The script finds `keeplist_read.py` next to itself (symlinks resolved); `--reader` overrides that. The `server_health.py` check of the status file (FAIL, or older than 36 h; plan 6.4) is not built yet.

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
  `latest_many`) and monitoring's (`monitoring_module/services/frost_reads.py`):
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
