# Local test stack for `frost-partitions`

A copy of server 2's FROST stack on your own machine: the same images (`postgis/postgis:16-3.4-alpine`, FROST 2.8.2), the database's 60 s `statement_timeout`, and the `OBSERVATIONS` layout production had on 2026-12-22. That layout is OBS_OLD, four weekly slices, and an empty `OBS_FUTURE` from 2027-01-19. Nothing here touches a server.

The plan is [`docs/designs/frost-partition-upkeep.md`](../../../docs/designs/frost-partition-upkeep.md), and the test numbers below come from its §8.

| File | What it does |
|------|--------------|
| `docker-compose.yml` | The database and FROST, on `127.0.0.1:18091` only. The user and password are both `sensorthings`, local only. |
| `seed.py` | Creates the entities through FROST's REST API, so FROST's own ids and triggers apply: 1 sensor, 1 observed property, 30 things, 300 datastreams. |
| `layout.sql` | Builds the production layout: 2 M rows in OBS_OLD, 300 k rows a week, and the switch from `2_switch.sql`. |
| `locks.sql` | The relation locks each Part A statement takes on its own (test 5). It rolls back and changes nothing. |
| `load.py` | Write and read load with a timing for each request (test 4). |
| `summarize.py` | Per-kind p50 and maximum times, plus the requests that overlapped the DDL. |
| `reset.sql` | Undoes a top-up: drops every slice from 2027-01-19 on and puts `OBS_FUTURE` back at 2027-01-19. |
| `retention_seed.sql` | Part B: reshapes the seeded entities into production's names: four full-rate Sensor.Community stations with 20 datastreams, 22 other SC stations, and KNMI and Ohnics Things. |
| `retention_sync_test.sql` | Part B: tests `apply_sync`, `sign_off` and the keep-list guard in one transaction that is rolled back. |
| `retention_rehearsal_sync.sql` | Part B: a committed keep list of 6 stations and its sign-off, standing in for `frost-keeplist-sync`. |
| `retention_verify.sql` | Part B: checks a swapped slice independently of `frost-retention`'s own checks. |

## Running it

Run these from the repository root. Docker must be running.

```bash
docker compose -f deploy/frost/partition-test/docker-compose.yml up -d --wait
python deploy/frost/partition-test/seed.py
docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings < deploy/frost/partition-test/layout.sql
docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings < deploy/frost/partition-test/locks.sql
```

**The job.** Use `--now` to pick the calendar date. The 10-minute FROST uptime check always uses the real clock. On Windows there is no `fcntl` module, so put a stub on `PYTHONPATH` whose `flock` does nothing.

```bash
# dry run (the default): prints the plan, changes nothing
python deploy/frost/frost-partitions --now 2027-01-12T09:30Z \
  --container frost-parttest-db --frost-container frost-parttest-server \
  --status-file "$S/status.json" --lock-file "$S/lock"
# the top-up, under load
python deploy/frost/partition-test/load.py 90 "$S/run.jsonl" &
sleep 30; python deploy/frost/frost-partitions --execute --now 2027-01-12T09:30Z ...same flags...
wait; python deploy/frost/partition-test/summarize.py "$S/run.jsonl" DDL_START DDL_END   # epoch seconds
# back to the 12-22 layout for the next run
docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings < deploy/frost/partition-test/reset.sql
```

**Retention (Part B).** After `layout.sql`, load the schema and a keep list. Every step is a dry run until you add `--execute`. Use `--now` to make a slice old enough: a week can go 35 days after it ends. `--now` always needs `--rehearsal` (dry runs too), and `--rehearsal` is refused on production's container `frost-frost-db-1`; without them the job ends with FAIL, so a pretend date can never change production. The keep-list age check always uses the real clock, so the sync must be from the last 36 hours.

```bash
P="docker exec -i frost-parttest-db psql -X -U sensorthings -d sensorthings"
$P < deploy/frost/partition-test/retention_seed.sql
$P < deploy/frost/retention/schema.sql
$P -v ON_ERROR_STOP=1 < deploy/frost/partition-test/retention_sync_test.sql   # 34 checks print ok; rolled back
$P < deploy/frost/partition-test/retention_rehearsal_sync.sql                  # ok, 6
R="python deploy/frost/frost-retention --container frost-parttest-db --frost-container frost-parttest-server \
   --status-file $S/retention.json --state-dir $S --lock-file $S/lock --conf $S/upkeep.conf --data-path $S --rehearsal"
$R report --slice OBS_20261222 --now 2027-02-03T10:00Z
$R copy   --slice OBS_20261222 --now 2027-02-03T10:00Z --execute    # load.py may run meanwhile
$R swap   --slice OBS_20261222 --now 2027-02-03T10:00Z --execute
$P -v slice=OBS_20261222 -v retired=OBS_20261222_retired_20270203 < deploy/frost/partition-test/retention_verify.sql
$R undo   --slice OBS_20261222 --now 2027-02-03T11:00Z --execute    # or: drop --now 2027-02-12T10:00Z --execute
$R clean  --slice OBS_20261222 --now 2027-02-03T11:00Z --execute
```

When you are done, run `docker compose -f deploy/frost/partition-test/docker-compose.yml stop`. Do not use `down -v` unless you want to seed and lay out the stack again.

## Results (2026-12-23, on a laptop)

**Locks (test 5, PostgreSQL 16).**
- `CREATE TABLE … PARTITION OF` takes SHARE ROW EXCLUSIVE on `DATASTREAMS` and `FEATURES`, because of the inherited FKs. That lock lets reads of those tables go on. On `OBSERVATIONS` it takes ACCESS EXCLUSIVE.
- `DROP TABLE` of the empty `OBS_FUTURE` takes ACCESS EXCLUSIVE on `OBSERVATIONS` and nothing on the tables its FKs point to.
- So the job locks `DATASTREAMS` and `FEATURES` in SHARE ROW EXCLUSIVE first, then `OBSERVATIONS` in ACCESS EXCLUSIVE. Option 1 of plan §3.1 (drop and recreate `OBS_FUTURE`) stays.
- `OBSERVATIONS` is locked with `ONLY`, the parent alone. A second session held SHARE UPDATE EXCLUSIVE, which is autovacuum's lock, on `OBS_OLD`. With `ONLY` the top-up committed in 0.8 s. Without it, the lock also went for every slice in turn, waited on `OBS_OLD` while holding the parent, and failed after 3.27 s with `55P03 … held by: nobody`. Both runs were done after the pre-merge review of PR #91, by piping the job's SQL into psql.
- `OBS_FUTURE` is locked by name as the fourth step of the same loop. A second session held ACCESS SHARE on it for 10 s: try 1 failed after 3.03 s with `55P03 … held by: pid 1421 obs_future_holder`, and try 2 committed in 0.50 s. The same day, under `load.py`, the final job committed in 0.49 s: 832 requests, none failed, the slowest one overlapping the DDL 204 ms.

**Top-up under load (test 4 + 5).** Each run was a dry run followed by `--execute --now 2027-01-12T09:30Z`, adding the 6 weeks 01-19 … 02-23 and moving `OBS_FUTURE` to 03-02. Meanwhile `load.py` sent:
- about 10 `CreateObservations` requests a second (20 rows each);
- late rows into 12-22;
- datastream PATCHes and deep inserts;
- `GET /Datastreams`.

| Run | Transaction | Requests | Failed | Slowest request overlapping the DDL |
|-----|-------------|----------|--------|-------------------------------------|
| 4 | 0.87 s | 850 | 0 | 817 ms |
| 5 | 0.56 s | 848 | 0 | 199 ms |

After the top-up:
- new rows landed in `OBS_20270112` and the late ones in `OBS_20261222`;
- a FROST POST dated 2027-01-20 landed in `OBS_20270119`;
- all 12 slices have the same shape: 1 primary key, 1 `OBS_DS_PHENTIME` leaf, 2 FKs, 3 triggers, no ACL, and owner `sensorthings`;
- the next run reports NOOP with "48.6 days ready".

Runs 1–3 used wrong dates (a year early, into OBS_OLD) and are not counted. Run 3 gave the same picture: 0.61 s and 0 failed.

**Lock trouble (plan §3.2).**
- **Lock held by another session (55P03).** A session held SHARE on `DATASTREAMS` for 8 s. Try 1 gave up after 3.1 s and named the holder (`pid … holder-test`). Try 2, 60 s later, committed in 0.68 s.
- **Deadlock (40P01).** A writer held `OBSERVATIONS` and then wanted `DATASTREAMS` while the job waited on `OBSERVATIONS`. The job lost the deadlock after 0.39 s, as intended, and the writer committed. Try 2 committed in 0.66 s.

**Rows in `OBS_FUTURE` (test 6).** A FROST POST dated 2027-02-01 put a row into `OBS_FUTURE`. The job then ended with FAIL (exit 1) in both dry run and execute, and changed nothing.

**The bug test 4 caught.** The first `--execute` failed with SQLSTATE 42601: the `OBS_FUTURE` bounds check had unescaped quotes in a SQL literal. The transaction rolled back and nothing changed. The fix is `_lit()`, and the unit tests now check the doubled quotes.

**Health check.** Against this database, `server_health.partition_problems` reports nothing today. With the clock set to 12-29 12:00 it reports "weekly slices end in 20 days (limit 21)". PostgreSQL 16 logs the text the check looks for ("no partition of relation") when a row fits no slice.

**Backups (test 11).** The exact remote command `frost-backup` builds was run here, with rows in both `obs_stage` and `obs_retired`:
- **meta:** 70 KB, with neither schema and no observation rows;
- **full:** 80 MB, with `obs_retired` and without `obs_stage`.

## Retention results (2026-12-23, on a laptop)

The keep list was 6 stations (`retention_rehearsal_sync.sql`). Every step below ran with `--execute` while `load.py` wrote into the week being swapped, apart from where noted.

| Step | Slice | Result |
|------|-------|--------|
| report | OBS_20261222 | keep 83,886 rows, remove 230,805 (73 %) from 220 SC datastreams at 20 stations |
| copy | OBS_20261222 | OK in 9 s; 100 changed rows caught up |
| swap | OBS_20261222 | 660 rows caught up beforehand; transaction 0.42 s; time-range refresh 2.8 s; per-source counts equal |
| undo | OBS_20261222 | transaction 0.69 s; every row back, with the old names, FKs and triggers; change log empty |
| drop | OBS_20261222 | NOOP on day 1 ("drop waits 8 days"); on day 9 the FKs, the table and the change log were dropped |
| report, copy | OBS_OLD | keep 544,129, remove 1,497,609; copy OK in 11 s |
| swap, undo | OBS_OLD | swap 0.31 s with the grant (`geo_insights_api_ro=r`) and `obs_old_range` CHECK carried over and no row missing; undo restored 2,041,738 rows and the identity column |
| copy cut short | OBS_20261229 | `auto` and `copy` FAIL until `clean`; `clean` left nothing behind |
| swap, verify, undo | OBS_20261229 | without load; `retention_verify.sql` all 0; undo and clean OK |
| second round, after the review fixes | OBS_20261229 | without load: report, copy (82,965 of 311,111 rows kept), swap (per-source counts equal), `retention_verify.sql` all 0 |
| drop with a newly kept station | OBS_20261229 | station 10025 of the drop list added to `keep_stations`: drop STOP "run undo", nothing changed. Removing it without `geo_retention.allow_remove = on` was refused; with it, the next drop was OK |

`retention_verify.sql` after the swap under load: no kept row missing, no time range wrong, no kept datastream without rows. The new slice held 384 rows of removed datastreams. All of them arrived after the swap, and every one was logged for the next run.

**Load.** Two runs of `load.py`, 6,271 requests in all, none failed. The writes' median stayed at 63 ms. Requests of 5 to 7 s came only in the first seconds of load 1, while FROST warmed up and before any copy. One pause of about 1.5 s, at the second-round swap and drop, held every kind of request for that moment.

**Locks (PostgreSQL 16).** These are added to what Part A measured:
- adding an FK as `NOT VALID` takes SHARE ROW EXCLUSIVE on the table it points to;
- `VALIDATE` takes ROW SHARE and SHARE UPDATE EXCLUSIVE;
- `CREATE TRIGGER` takes SHARE ROW EXCLUSIVE;
- `DROP TRIGGER` takes ACCESS EXCLUSIVE;
- dropping an FK of a detached table takes ACCESS EXCLUSIVE on `DATASTREAMS`. The job takes that lock first, in its lock loop.

**`retention_sync_test.sql`.** It runs `apply_sync` against the seeded database and rolls everything back. It checks:
- the verdicts: good SC links, links of other sources, a link to another server, and each of the nine mismatch kinds (a Thing, location or source that disagrees, a datastream or Thing that does not exist, an empty link, a station id that is not a number or not in FROST). A failed sync still keeps its good stations, and the sign-off then refuses;
- a host in neither the list of our servers nor the foreign one is `mismatch:unknown_server` and fails the run (the host is lower-cased first);
- a run with no legacy or platform links fails, and so does one more than 10 % below the newest OK run, unless `allow_fewer`; an accepted smaller run becomes the new baseline;
- fewer full-rate datastreams than the minimum fail, with the reason in the result;
- `keep_stations` is append-only: delete, rename and truncate are refused unless `geo_retention.allow_remove = on`.
