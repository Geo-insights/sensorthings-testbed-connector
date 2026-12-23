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
