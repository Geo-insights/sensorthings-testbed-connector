# Plan: weekly partitions and Sensor.Community retention on FROST (server 2)

Written 2026-12-23, after the CPX32 rescale. Part A (the weekly-partition job, its health check and the backup change) was built and tested locally on 12-23. Part B (keep-list sync, retention job, their health checks) was built and rehearsed locally on 12-23. Nothing in this plan has run on a server yet. Every step that writes to the FROST database waits for an explicit OK from the owner (the gates in §9).

Sources:
- the 12-23 read-only catalog checks on server 2 and server 1;
- `docs/designs/lasting-sensor-storage.md` and its SQL files;
- `deploy/frost/rescale-runbook.md`, `frost-backup`, `frost-restore-test`, `deploy/server_health.py`;
- an adversarial review of the first draft. All of its blocker and major findings are fixed below.

## 0. Summary

| Part | What | When it must be done | Effort |
|---|---|---|---|
| **A** | A job that keeps weekly partitions ready ahead of today | First run before **Mon 2027-01-18**. Planned for Tue 01-12 | 2–3 days |
| **B** | A weekly job that removes Sensor.Community (SC) rows once a week is 35 days old. It keeps every other source and the stations used in projects | First run Tue 2027-02-02 (small week) | 5–6 days |
| **C** | The same job applied once to `OBS_OLD` (53 GB), which leaves about 4–5 GB | Tue 2027-02-09; the old copy is dropped ≥ 02-16 | included in B, plus 1 day |

- **Part A has a date, but it is not a data-loss date.**
  - The last weekly partition ends **2027-01-19 00:00Z**. After that, new rows go to the catch-all `OBS_FUTURE`. They do not fail.
  - But once `OBS_FUTURE` holds rows, it can only be closed with a slower manual procedure (§3.4). So the job must run before then.
  - Plan: build and test the job locally in the first two weeks of January. Its first production run is on **Tue 01-12** with the owner watching, which leaves 6 days of margin. Fallback: the 12-15 SQL shape run by hand, no later than Mon 01-18.
  - **No production work over the holidays.**
- **Parts B and C use one method: copy the rows to keep into a new table, then swap it in.**
  - The swap holds locks for about a second.
  - The old table is moved aside, not dropped, so it is the undo path.
  - It is dropped a week later, only after the owner's OK and a backup check.
  - Rejected: DELETE plus VACUUM FULL (minutes of lock, one trigger call per deleted row) and pg_repack (not installed, and still needs the DELETE).
- **The fastest-moving risk is not disk.** There is 85 GB free and growth is 0.235 GB/day, so that is about a year. The risks are:
  - deleting SC data from a station a project uses (§5);
  - one change to `frost-backup` that must ship before any retention run (§6).
- **Total effort is about 13–15 working days over about 7 weeks.** It needs 13 owner decisions (§11); 4 of them are needed before the job is built.

## 1. Words used

- **Partition:** one slice of the `OBSERVATIONS` table. Here a slice is one week of `PHENOMENON_TIME_START` (PTS), running Tuesday 00:00Z to Tuesday 00:00Z. Queries go to the parent table, and PostgreSQL sends them on to the slices.
- **Catch-all (`OBS_FUTURE`):** the last slice, "from date X to forever". It stops inserts from failing. Once it holds rows it cannot be split cheaply, because PostgreSQL 16 has no SPLIT PARTITION.
- **Attach / detach:** put a table into the parent as a slice, or take a slice out of it.
- **ACCESS EXCLUSIVE lock:** the strongest lock. While it is held, nobody can read or write that table. The jobs hold it for about a second at most. They wait at most 3 s to get it, and otherwise give up and retry later.
- **Keeper table:** a new table that holds only the rows of one slice that must stay.
- **Keep list:** the SC stations whose data is never removed, because a project uses them or the connector stores them at full rate.
- **Retry queue (DLQ):** the connector stores a batch FROST refused and sends it again later. On 12-23 it replayed 121 batches after the rescale with 0 lost. So a rare refused write during a swap is delayed, not lost. The goal is still 0.

## 2. What production looks like today (12-23)

- **PostgreSQL 16.4 (Alpine, PostGIS).** `OBSERVATIONS` is partitioned by RANGE on PTS. It has no DEFAULT partition and no primary key on the parent.

| Partition | Range | Size |
|---|---|---|
| `OBS_OLD` | MINVALUE → 2026-12-22 | 53 GB, about 113.5 M rows, 4 indexes, CHECK `obs_old_range` |
| `OBS_20261222` | 12-22 → 12-29 | 222 MB and growing about 3.2 M rows/week |
| `OBS_20261229`, `OBS_20270105`, `OBS_20270112` | one week each | empty |
| `OBS_FUTURE` | 2027-01-19 → MAXVALUE | empty |

- **What each weekly partition carries:**
  - from the parent, automatically: the time-index leaf of `OBS_DS_PHENTIME`, FKs `OBS_DS_FKEY` and `OBS_FEATURE_FKEY` (on update/delete cascade), and the triggers `datastreams_actualization_insert/update/delete`;
  - added by hand in `2_switch.sql:51`: a primary key on ID and a FEATURE_ID index;
  - no ACL: reads go through the parent's grant to `geo_insights_api_ro`.
- **IDs:** they come from the sequence `"OBSERVATIONS_ID_PSEQ"`. ID is unique only within each partition. `OBS_OLD` still has its old identity column on `"OBSERVATIONS_ID_seq"`.
- **Datastreams:** 21,136 in total. 6,996 are SC, named `GEO_SensorCommunity <location_id> … sensor - <property>`; 397 of those are noise. The location id in the name matches `THINGS.PROPERTIES->>'location_id'` for all 1,784 SC things, with 0 mismatches.
- **What is kept today.** A 170 k-row sample of `OBS_OLD` gives 7.9% non-SC, 0.24% full-rate SC, 14.5% SC noise and 77.4% other SC.
  - Once every row is older than 35 days, about **8.2% stays**: about 9.3 M rows, about 4.2–4.6 GB with indexes.
  - In the new weeks, non-SC is about 39% of rows, because SC is thinned to 1800 s and noise ingest has been off since 12-16. Lasting growth after retention is about **0.09 GB/day** plus whatever linked stations add.
- **Settings the jobs must override:**
  - the database default `statement_timeout` is 60 s;
  - `lock_timeout` is 0;
  - `max_wal_size` is 1 GB;
  - `max_locks_per_transaction` is 64.
- **Sessions:** FROST connects as `sensorthings` (superuser, owner of everything) through 8 JDBC sessions. The platform reads through the server-1 tunnel as `geo_insights_api_ro`.

## 3. Part A: weekly partitions ahead of time

### 3.1 Options

1. **One short locked transaction (recommended).** It drops the empty `OBS_FUTURE`, creates the new weeks with `PARTITION OF` plus their PK and FEATURE_ID index, and creates a new `OBS_FUTURE` that starts later.
   - This is the shape `2_switch.sql` ran on production on 12-15.
   - Everything happens on empty tables, so the time under lock should be well under 1 s for 6 weeks. **Measured locally (12-23): 0.56–0.87 s for 6 weeks, under load, with 0 failed requests** ([`partition-test/README.md`](../../deploy/frost/partition-test/README.md)). Option 2 is not needed.
2. **Prebuild the weeks first, then attach them in the locked transaction.** Less work happens under the lock, but it needs extra checks that the prebuilt indexes and FKs are adopted rather than duplicated (§4.6). Use it only if option 1 holds the lock longer than about 1 s in the local test.
3. **Rejected: detach and re-attach `OBS_FUTURE` with a new lower bound.** Each detach and each attach adds or removes FK triggers on `DATASTREAMS` and `FEATURES` (see 3.2). That is twice the lock work of option 1, for nothing.
4. **Rejected: `DETACH … CONCURRENTLY`.** It cannot run inside a transaction block, it still touches the FK triggers, and an interruption leaves a half-detached state.
5. **Rejected: a DEFAULT partition.** Every new partition would have to scan it.
6. **Rejected: creating a year of weeks at once.** Every query by `DATASTREAM_ID` alone plans and locks every partition: 0.56 s became 0.87–1.0 s with 6 partitions. Weeks are added only a few at a time.

### 3.2 Locks: what the transaction must take, and in which order

- **Measured modes (test 5, PostgreSQL 16, `deploy/frost/partition-test/locks.sql`):**
  - `CREATE TABLE … PARTITION OF` takes SHARE ROW EXCLUSIVE on `DATASTREAMS` and `FEATURES` (for the inherited FKs) and ACCESS EXCLUSIVE on `OBSERVATIONS`. SHARE ROW EXCLUSIVE lets reads of those two tables go on; it blocks their writes.
  - `DROP TABLE` of the empty `OBS_FUTURE` takes ACCESS EXCLUSIVE on `OBSERVATIONS` and **no lock** on the tables its FKs point to. The earlier assumption (ACCESS EXCLUSIVE on both) was wrong for this case.
  - Detaching a slice and dropping a retired table (Part B) are measured in the Part B tests, before G5.
  - **`LOCK TABLE ONLY "OBSERVATIONS"`.** Without ONLY, LOCK TABLE also locks every slice in turn, which none of the DDL needs. It then waits, holding the parent (so every FROST write stalls), for whatever holds a slice. An autovacuum on OBS_OLD is one such holder, and an anti-wraparound one cannot be cancelled. Found in the pre-merge review of PR #91 and measured 12-23: with SHARE UPDATE EXCLUSIVE (autovacuum's lock) held on OBS_OLD, the lock without ONLY failed after 3.27 s with 55P03 "held by: nobody", and the lock with ONLY committed the top-up in 0.8 s. OBS_FUTURE, the one slice the DDL drops, is then locked by name in the same loop, so a wait for it shares the 5 s budget, is retried and names its holder. Its other possible holders (autovacuum on an empty table, the health check's read of it) take no lock on the parent, so this adds no deadlock.
  - Taking a lower lock first and a higher one mid-transaction is a classic deadlock. **So every lock is taken at the top of the transaction, before any DDL**, in the modes above.
- **Order: `DATASTREAMS` and `FEATURES` first, then `OBSERVATIONS`.**
  - This is the order `2_switch.sql:26-31` settled on after the opposite order deadlocked locally.
  - Neither order is safe against every write. An insert locks `OBSERVATIONS` and then `DATASTREAMS` (through its trigger), while creating or PATCHing a datastream locks `DATASTREAMS` first. The job therefore makes itself the loser of any deadlock (next point).
- **Settings:**
  - `SET deadlock_timeout = '50ms'` in the job's session. The session whose wait exceeds its deadlock_timeout runs the deadlock check and aborts itself, so the job loses and FROST's write goes through. Not always: PostgreSQL checks once per wait, so a writer that joins the cycle more than 50 ms after the job started waiting finds it at its own check (1 s) and is the one aborted. FROST then answers 500 and the connector sends the batch again. A NOWAIT loop on `OBSERVATIONS` would avoid that, but while it polls it holds `DATASTREAMS`, which a writer already holding `OBSERVATIONS` needs. The two would then wait out the 5 s budget on every try under load. So the job keeps the plain wait.
  - `lock_timeout = '3s'`. It applies to each wait, so the driver also enforces a **total budget of 5 s per try**.
  - `statement_timeout = '2s'` once the locks are held.
  - `client_connection_check_interval = '1s'`, so a dropped SSH session aborts at once instead of holding locks.
- **Retry:** on SQLSTATE 55P03 (lock timeout) or 40P01 (deadlock), the transaction rolls back and nothing has changed. Wait 60 s and try again, at most 10 times. Each failed try logs `pg_blocking_pids()`. After 10 failures the status is FAIL, which raises an alert.
- **What users notice:** while the locks are held, FROST writes and `GET /Datastreams` wait. If the wait stays under 3 s, the connector does not even see an error.

### 3.3 SQL sketch (one `psql -X -v ON_ERROR_STOP=1 --single-transaction -f file`, never interactive)

```sql
set deadlock_timeout = '50ms';
set client_connection_check_interval = '1s';
set local lock_timeout = '3s';
lock table public."DATASTREAMS", public."FEATURES" in share row exclusive mode;  -- measured in test 5
lock table only public."OBSERVATIONS" in access exclusive mode;  -- ONLY: not every slice in turn
lock table public."OBS_FUTURE" in access exclusive mode;          -- the one slice the DDL drops
set local statement_timeout = '2s';
do $$ begin
  if exists (select 1 from public."OBS_FUTURE" limit 1) then
    raise exception 'OBS_FUTURE not empty: stop, see 3.4';
  end if; end $$;
drop table public."OBS_FUTURE";
create table public."OBS_20270119" partition of public."OBSERVATIONS"
  for values from ('2027-01-19 00:00+00') to ('2027-01-26 00:00+00');
alter table public."OBS_20270119" add primary key ("ID");
create index on public."OBS_20270119" ("FEATURE_ID");
-- ... the same for each new week ...
create table public."OBS_FUTURE" partition of public."OBSERVATIONS"
  for values from ('2027-03-02 00:00+00') to (maxvalue);
alter table public."OBS_FUTURE" add primary key ("ID");
create index on public."OBS_FUTURE" ("FEATURE_ID");
-- asserts before commit: every new slice has a valid pkey, a valid leaf of OBS_DS_PHENTIME,
-- exactly 2 FKs with conparentid <> 0, 3 cloned triggers, relacl NULL; no DEFAULT partition
```

- **Names:** `OBS_YYYYMMDD` (the UTC lower bound), in 7-day steps from the 2026-12-22 anchor. The job refuses to run if the current last bound is not a whole number of weeks after the anchor.
- **Horizon:** at least 42 days ready at all times. When the job tops up, it adds weeks until at least 70 days are ready, so the lock happens about once a month. A run adds **at most 6 weeks** (`MAX_WEEKS_PER_RUN`, option 6).
  - The first run (01-12 09:30) has only 6.6 days ready. It adds weeks 01-19 to 02-23 (6 weeks, capped) and moves `OBS_FUTURE` to 03-02, so 48.6 days are ready.
  - The next run that adds weeks is 01-19 (41.6 days ready). It adds 5 weeks, to 04-06. From then on each top-up adds 5 weeks, every 5 weeks.
  - Installing the job before 01-12 means it adds weeks on its first run, because fewer than 42 days are ready from 12-23 on.

### 3.4 If `OBS_FUTURE` already holds rows (manual, never automatic)

- **Before 01-19**, any row there has a timestamp in the future, which is a sensor clock bug. The job stops with FAIL. List those rows (`select … from only "OBS_FUTURE"`) and let the owner decide whether to move or delete them. Then run the job.
- **After 01-19**, real data is in there, about 3.2 M rows a week. Close `OBS_FUTURE` as one multi-week slice:
  1. Find `max(PTS)` of `OBS_FUTURE`. Pick X = the first Tuesday at least 14 days after both that and today. If a few rows carry far-future times (clock bugs), move those first, or X ends up far away.
  2. Prebuild the weeks from X onwards, and a new empty future table.
  3. Right before the swap, `add constraint … check (PTS >= U and PTS < X) not valid`, then `validate constraint` (a scan of a few GB that does not block inserts).
     - From that moment, a row dated X or later would make its whole batch fail (500). So steps 3 and 4 run back to back, while FROST's 4xx/5xx counts are watched.
  4. In one transaction with the locks of 3.2: detach `OBS_FUTURE`, rename it `OBS_<U>_<X>`, attach it for `[U, X)` (no scan, because the CHECK proves the range), then attach the new weeks and the new future table.
  5. Retention later treats that slice like `OBS_OLD`.

### 3.5 The job

- **File:** `deploy/frost/frost-partitions`, in Python like `server_health.py`. The pure helpers (bounds, names, SQL text) have unit tests.
- **Where and when:** on server 2, from `/etc/cron.d/frost-partitions`, daily at **09:30 UTC**.
  - It shares one `flock` file with the retention job.
  - It is idempotent: it does nothing while 42 days or more are ready, so it adds weeks every 5 weeks (after the first two runs, see 3.3).
- **Pre-checks**, any failing one ends the run with FAIL or SKIP:
  - the time is outside 02:45–06:30 UTC;
  - no `pg_dump` is active;
  - the FROST container is healthy and has been up for more than 10 min;
  - `databasechangeloglock.locked` is false;
  - the catalog has exactly one MAXVALUE slice and no DEFAULT slice;
  - the names follow the pattern.
- **Running SQL:** `docker exec frost-frost-db-1 psql -X -v ON_ERROR_STOP=1 -f - < file.sql`, from a file on the host, never a heredoc.
- **Status:** written by `--execute` runs only to `/var/lib/frost-upkeep/partitions.json` (result, ready-until date, time, `last_progress` = the last OK or NOOP, `first_run` = the first status written, `unresolved_fail` = a FAIL that only SKIPs have followed). A dry run only prints, so it cannot clear a FAIL.

## 4. Parts B and C: retention by copy and swap

### 4.1 Options

| Option | Verdict |
|---|---|
| **1. Copy the keeper rows to a new table, swap it in, keep the old table aside for a week** | **Recommended.** About a second of locks. No row triggers fire. Easy undo until the drop. The same code serves `OBS_OLD`, every week, and later the closing of a filled `OBS_FUTURE`. |
| 2. DELETE, then VACUUM FULL | Rejected. Each deleted row fires `datastreams_actualization_delete`, which runs min/max subqueries (`RESULT_TIME` has no index). That is tens of GB of WAL for `OBS_OLD`, and VACUUM FULL locks the slice for minutes. |
| 3. pg_repack | Rejected. It is not in the PostGIS image, and it still needs the DELETE first. |
| 4. DELETE plus plain VACUUM | Rejected. Old slices get almost no new rows, so the freed space is never reused. |
| 5. Drop `OBS_OLD` whole | Rejected. It would delete all non-SC history, which breaks the 12-13 decision. |

### 4.2 What gets removed (default is keep)

A datastream's rows are removed from a slice only when **all** of these hold:
- **both** SC classifiers agree: `"NAME" like 'GEO\_SensorCommunity%'` **and** `"PROPERTIES"->>'site_key' like 'sensor\_community\_%'`.
  - If they disagree for any datastream, the run STOPs.
  - The SQL uses `E'…'` escapes or a `like … escape '!'` clause, so it does not depend on driver quoting.
- its location is not on the keep list (§5);
- the slice's upper bound is at least 35 days in the past. **SC data therefore lives 35 to 42 days**, because retention works a whole week at a time.

Every other row is copied, including datastreams with odd or empty names. The number of SC datastreams is compared with the last run, within a tolerance, instead of a fixed 6,996.

### 4.3 Phase 0: dry run (read-only, the default mode)

```sql
begin read only; set local statement_timeout = 0;
-- drop_ds built as in 4.2 into a temp table first
select split_part(d."NAME", ' ', 1) as source,
       date_bin('7 days', o."PHENOMENON_TIME_START", '2026-12-22 00:00+00') as week,
       count(*) filter (where x."ID" is null)     as keep_rows,
       count(*) filter (where x."ID" is not null) as drop_rows
from only public."OBS_OLD" o
join public."DATASTREAMS" d on d."ID" = o."DATASTREAM_ID"
left join drop_ds x on x."ID" = o."DATASTREAM_ID"
group by 1, 2 order by 2, 1;
rollback;
```

- **Output:** `/var/lib/frost-upkeep/report-<slice>-<date>.json`, holding:
  - keep and remove counts per source and week;
  - the two-classifier comparison;
  - the resolved keep list;
  - free disk.
  It is copied to server 1 and shown to the owner.
- **SC count check:** the number of SC datastreams may move at most 10 % from the last report that passed this check. A report that stopped on it, or one run again the same day, is no baseline (review R2, 12-23: otherwise a second run would pass). After a person has checked the count, `report --accept-sc-count` accepts it, and that report becomes the new baseline.
- **Cost:** for `OBS_OLD` this is one full scan of about 42 GB. It also measures the real scan time.

### 4.4 Phase 1: copy (no lock on the parent)

1. **Change log first.**
   - Create `geo_retention.changed (id bigint primary key)` and a row trigger on the source slice: AFTER INSERT OR UPDATE OR DELETE, logging old and new ID with `on conflict do nothing`.
   - Commit. That takes a short SHARE ROW EXCLUSIVE lock on that slice only.
   - This gives an exact list of rows that changed during the copy, which replaces the guesswork with high-water marks and statistics counters.
   - The function and the table live in `geo_retention`, which is in the backups, so a dump taken while the trigger exists still restores cleanly.
2. **Copy.**
   ```sql
   set statement_timeout = 0; set lock_timeout = '3s';
   set work_mem = '256MB'; set maintenance_work_mem = '1GB';
   create table obs_stage."OBS_OLD_keep" (like public."OBSERVATIONS" including defaults);
   insert into obs_stage."OBS_OLD_keep" (<explicit column list from the catalog>)
     select <same columns> from only public."OBS_OLD" o
     where not exists (select 1 from obs_stage.drop_ds x where x."ID" = o."DATASTREAM_ID");
   ```
3. **Constraints and indexes.**
   - Build exactly the shape the slice has today:
     - for `OBS_OLD`: pkey, FEATURE_ID index, the time index, `(DATASTREAM_ID, ID)`, and CHECK `obs_old_range`;
     - for a week: pkey, FEATURE_ID index, time index, and CHECK `<P>_bound`.
   - Add both FKs `not valid` and then `validate` them, while nothing on the parent is locked.
4. **`VACUUM (FREEZE, ANALYZE)` the keeper.** This means no anti-wraparound vacuum of it later.
   - A side gain: today `OBS_OLD` (53 GB) is due a forced whole-table vacuum around May 2027. After the swap that goes away.
5. **Checks before the swap:**
   - the keeper count equals an independent recount of keep rows in the source;
   - an anti-join finds 0 missing keep rows;
   - **the shape check:** `pg_get_indexdef` and `pg_get_constraintdef` (normalised) of the keeper match the parent's index and FKs exactly.
     - If they differ, ATTACH does not fail. It builds a second index or validates a second FK over 9 M rows while holding the lock, which takes minutes.
     - So any difference means the run stops here.

**Estimates for `OBS_OLD`:** copy 10–45 min plus indexes 5–15 min on CPX32. WAL is about 5 GB in passing, which means more frequent checkpoints, but that is acceptable. The local rehearsal measures all of it.

### 4.5 Phase 2: swap (one transaction, about a second)

```sql
set deadlock_timeout = '50ms'; set client_connection_check_interval = '1s';
set local lock_timeout = '3s';
lock table public."DATASTREAMS", public."FEATURES" in access exclusive mode;   -- modes from the pg_locks test
lock table public."OBSERVATIONS", public."OBS_OLD" in access exclusive mode;
set local statement_timeout = '5s';
-- 1. exact catch-up from the change log (abort and retry later if it holds > 100k ids)
delete from obs_stage."OBS_OLD_keep" k using geo_retention.changed c where k."ID" = c.id;
insert into obs_stage."OBS_OLD_keep" (<cols>) select <cols> from only public."OBS_OLD" o
  join geo_retention.changed c on c.id = o."ID"
  where not exists (select 1 from obs_stage.drop_ds x where x."ID" = o."DATASTREAM_ID");
drop trigger retention_log on public."OBS_OLD";
truncate geo_retention.changed;
-- 2. swap
alter table public."OBSERVATIONS" detach partition public."OBS_OLD";
alter table public."OBS_OLD" set schema obs_retired;
alter table obs_retired."OBS_OLD" rename to "OBS_OLD_retired_20270209";
-- rename its indexes and constraints with the same date suffix, so a later retirement does not clash
alter table obs_stage."OBS_OLD_keep" set schema public;
alter table public."OBS_OLD_keep" rename to "OBS_OLD";
alter table public."OBSERVATIONS" attach partition public."OBS_OLD"
  for values from (minvalue) to ('2026-12-22 00:00+00');   -- CHECK means no scan
-- 3. keep logging changes on the new slice until phase 4, for an exact undo
create trigger retention_log after insert or update or delete on public."OBS_OLD"
  for each row execute function geo_retention.log_change();
-- asserts: leaf of OBS_DS_PHENTIME attached (pg_inherits) and no duplicate index; exactly 2 FKs
-- with conparentid <> 0; 3 cloned triggers; pkey valid
```

- **After commit:** run `ANALYZE "OBSERVATIONS"`. The parent is never auto-analyzed.
- **For a weekly slice** the steps are the same, with bounds `[lo, hi)` and the retired name `<P>_retired_<date>`.
- **The new `OBS_OLD` has no old identity column.** That removes the trap where a direct insert into `OBS_OLD` would draw IDs from the old sequence.

### 4.6 Phase 3: after the swap

- **Datastream time ranges.** A dropped or swapped slice fires no triggers, so the start dates of the SC datastreams in `DATASTREAMS` go stale. Refresh them:
  - one grouped pass, `select "DATASTREAM_ID", min(PTS), max(coalesce(PTE, PTS)), min("RESULT_TIME"), max("RESULT_TIME") from "OBSERVATIONS" where "DATASTREAM_ID" in (drop_ds) group by 1`, into a temp table;
  - then `UPDATE "DATASTREAMS"` from it in batches of 500, each with its own `statement_timeout`. A datastream with no rows left gets NULL.
  - **Before writing this,** check the exact column names (start and end, phenomenon and result) and whether `DATASTREAMS` has triggers of its own.
- **Per-source check.** For every non-SC source, row counts in the old and new slice must match exactly. Only SC may go down. Any difference triggers the undo.
- **Report:** sizes before and after; status OK.

### 4.7 Phase 4: drop the old slice (the only step that cannot be undone)

- **Gates (owner OK):**
  - weeks: at least 8 days after the swap;
  - `OBS_OLD`: at least 7 days, plus the backup check in §6.3.
- **Order:**
  1. One short transaction (each lock with its own `lock_timeout` and retries, `DATASTREAMS` before `FEATURES` as in the swap and undo): check that the run is still swapped, that the retired table has no FK to a table this drop did not lock, and that no station of the drop list has joined the keep list since the swap (if one has, STOP: run `undo`); then `drop table`, which takes its FKs with it. *Changed after the review of 12-23 (R1):* the FKs used to be dropped one at a time before the table, so an interrupted drop left a table that `undo` refused and `drop` could not finish.
  2. Drop the change-log trigger on the new slice, and empty `geo_retention.changed`.
- Dropping the retired `OBS_OLD` frees about 52 GB.

### 4.8 Undo

- **Before phase 4**, in one transaction with the locks of 3.2:
  1. Replay the change log into the retired table: delete the logged IDs there, and copy them over from the new slice.
  2. Detach the new slice and move it to `obs_stage`.
  3. Move the retired table back to `public` under its old name.
  4. Attach it again. Its CHECK is still there, so there is no scan.
  5. Run phase 3 again.
- **After phase 4:** restore the SC rows from the last full dump into a scratch database, then `insert … on conflict do nothing`. This is slow but possible. It is rehearsed once locally (§8, test 10).

### 4.9 Late SC rows

- SC rows that arrive after a week was retained (from a retry-queue replay or a backfill) land in a slice that has already been retained, and nobody removes them.
- Proposal: a small sweep deletes SC rows older than 35 days from retained slices, at most 50 k rows per run (the delete trigger is affordable at that size). Above that, it only reports.
- Start it after G8 (decision D11).

## 5. The keep list: where it comes from, and where it runs

**Why this needs care:** this is the one place where a mistake deletes data someone uses.
- Datastream IDs differ per FROST server (sta.wbd-rd.nl was the primary until e343ea2).
- Our IDs are dense (13..21193), so an ID from another server or from staging almost always exists here too, but points at a different datastream.
- On top of that, the platform has its production cutover around the week of 2027-01-18, so where project links live changes two weeks before the first retention run.

**Sources (decision D3):**
- the legacy monitoring Supabase (`monitoring.sensors.metadata->>'frost_datastream_id'`);
- the production platform's sensor links after cutover. **Staging links count until staging step 8** (owner, 12-23): staging and the legacy monitoring share one Supabase project until then, and the sync cannot tell them apart. Production's platform (`api-prod`) uses the same Supabase project and writes its links to the same `monitoring.sensors` rows, so the same reader runs there after the legacy monitoring is retired (owner, 12-23: `production_reader = api-prod`). **From the cutover date the sync FAILs** (and retention STOPs) until the owner sets that name, after one checked `--no-push` run via `api-prod`; the FAIL is the deliberate switch point. The date is `platform_cutover` in `/etc/frost-keeplist.conf` on server 1 (default 2027-01-18); the owner moves it if the cutover moves (owner, 12-23);
- A link to another FROST server is checked by host: `frost.geo-insights.nl` is ours; `sta.wbd-rd.nl` and `sta-server.collaborall.net` are known others (`other_server`: no identity check, but the SC station its id points to on our server is kept, because the monitoring reads our FROST by id whatever server a link names; owner 12-23); any other host is `mismatch:unknown_server` and fails the run.
- `SENSOR_COMMUNITY_FULL_RATE_LOCATIONS` in `connector.env`: 75367, 32961, 40024 and 88723, which is 20 datastreams.

**Identity check:** a link counts only if it resolves to the right station.
- Store more than the bare datastream ID: the location id, Thing name or streamKey, whatever `metadata` holds. That is to be checked read-only before G3.
- A link is accepted only if the datastream ID resolves **here** to an SC datastream whose location id (`split_part("NAME",' ',2)` and `THINGS.PROPERTIES->>'location_id'`) equals the station the source names.
- **One mismatch STOPs retention.** No percentage threshold.

**How it gets into FROST:**
- Schema `geo_retention` in the FROST database, with tables `linked_raw`, `keep_stations`, `changed` and `sync_state`. It is tiny and sits in the backups. Liquibase does not touch it.
- A sync on server 1, daily at 09:00 UTC:
  - It reads the sources from inside a container that already holds their credentials, via `docker exec` with a short script. No secret leaves the container, and only counts and host names are logged.
  - It pushes the result to server 2 over SSH, the path the backups already use.
- **Per station (D1):** all datastreams of a linked location are kept, so temperature and humidity are kept next to PM.
- **Append-only (D2):** once a station is on the list it stays, even after it is unlinked. Removing one is a manual owner step.

**Owner sign-off:** before the first real run, and again after cutover, the owner signs off the resolved list itself (stations, the project behind each, the source), not just counts. The list is stored next to each dry-run report.

**STOP rules.** Retention does nothing and reports FAIL when any of these holds (Part A is not affected):
- a source could not be read;
- the sync is more than 36 h old;
- the keep list shrank since the last run;
- any link fails the identity check;
- any of the 20 full-rate datastreams is missing;
- the resolved list differs from the last signed-off list. Additions need a new sign-off until G8; after G8 additions are fine.
- **An empty project-link list** is a STOP unless the owner has signed off exactly that state (D4). Today production may genuinely have 0 project links.
- the sync sent no legacy or platform links at all, or more than 10 % fewer than the newest OK run (a likely short read). `--allow-fewer` accepts it after a person checked that the links really went; that run becomes the new baseline (10 %: owner confirmed 12-23);
- the platform cutover date has come and `production_reader` is not set (the switch to `api-prod` waits for the owner's check).

**Where the jobs run:** on server 2, as `sensorthings`.
- That role is the owner and a superuser, and the DDL needs it.
- Not through the server-1 tunnel: that would need a write login over the network, and a dropped connection could leave locks held.
- **Guard rails, because the role is a superuser:**
  - slice names are allow-listed (`^OBS_\d{8}$|^OBS_OLD$|^OBS_FUTURE$|^OBS_\d{8}_\d{8}$`);
  - the parent is only ever attached to or detached from;
  - `--execute` and an explicit `--slice` are required until G8.
- **Settings to confirm first:**
  - FROST's `persistence_idGenerationMode`. If clients may send their own `@iot.id`, IDs could repeat across slices. *Checked 12-23:* `ServerAndClientGenerated`, but the connector sends no ids and the job only matches ids within one slice (§12).
  - The cache size of `OBSERVATIONS_ID_PSEQ`.

## 6. Schedule, backups, health checks

### 6.1 Times (UTC)

| Time | What | Server |
|---|---|---|
| 00:00 / 08:00 / 16:00 | monitoring restart (reads FROST at startup) | s1 |
| 02:15 | log cleanup | s2 |
| 03:20 daily, 03:40 Sun | meta dump, full dump (about 12 min) | s1 → s2 |
| 04:10 Mon | restore test | s1 |
| 05:30 | offsite copy (restic) | s1 |
| **09:00** | keep-list sync | s1 |
| **09:30 daily** | partition job (usually does nothing) | s2 |
| **09:45 Tue** | retention: a dry run until execute is switched on | s2 |
| every 15 min | server-health (short reads) | both |

- **Business hours, on purpose.** The owner can watch, and nothing collides with backups or the 08:00 monitoring restart.
- **The jobs refuse to start between 02:45 and 06:30, or while a `pg_dump` runs.**
  - If a DETACH or DROP queues behind a dump, FROST's inserts block. `lock_timeout` caps that at 3 s, and the job retries later.
  - The other way round, if a slice is dropped after `pg_dump` has listed it, that night's dump fails. The time guard prevents this.
- **Long scans hold a snapshot.** While the `OBS_OLD` dry run (42 GB) or the copy runs, dead rows in `DATASTREAMS` (updated about 5 times a second by the trigger) cannot be vacuumed. Record its bloat after the rehearsal.

### 6.2 Required change to `frost-backup` (before anything exists in `obs_stage` or `obs_retired`)

- **The problem:**
  - Today only the meta dump excludes data, and only for `OBSERVATIONS` and its children (`frost-backup:112`).
  - A keeper being built, or a retired slice, is not a child. So the meta dump would include its rows: up to 53 GB on a server-1 disk with 17 GB free. The run would then fail as `.bad` above 256 MB.
- **The change:**
  - **meta:** add `--exclude-schema=obs_stage --exclude-schema=obs_retired`.
  - **full:** add `--exclude-schema=obs_stage` only.
    - Keeping `obs_retired` in the full dump means the Sunday full taken while a retired slice waits holds a **second copy** of the removed rows.
    - It costs about the same size as today's full.
- **Quoting:** the options go inside the remote `ssh` string, so quoting matters. Test both modes with both schemas present.
- **Expected after the change:** the first full after the `OBS_OLD` drop is much smaller, and `frost-backup` logs WARN for it. That is expected.
- **The prune bug is fixed** (PR #89, main 5a2a93e, installed on server 1 at 12-23 11:00Z). Each run now prunes only its own mode, so both Sunday fulls survive.
- **Tests:** `tests/test_frost_backup.py` runs the real script against stub ssh, docker, logger and df. Any new external command needs a stub there, and any new `/var/` path must be redirected; the test checks that nothing is left behind.

### 6.3 Backup check before the `OBS_OLD` drop (gate G7)

- `restic ls` shows the snapshot that contains the Sunday full taken before the swap (02-07), and a `restic dump` checksum of it matches.
- Without a 50 GB restore: `pg_restore -a -t OBS_OLD -f - <dump> | wc -l` streams the data. The line count must be close to 113.5 M.
- The Sunday full of 02-14 holds the retired table too (6.2), as a second copy.

### 6.4 Monitoring (`deploy/server_health.py`, frost role, with unit-tested pure helpers)

- **`partitions`** (catalog only; ships with the Part A job, because it would fire today at 21 days). A problem when:
  - the finite slices end less than 21 days from now;
  - the MAXVALUE slice holds any row;
  - a slice lacks a valid pkey or time-index leaf;
  - a DEFAULT slice exists;
  - FROST logged `no partition of relation` in the last 16 min.
- **`retention`** (reads `/var/lib/frost-upkeep/retention.json` and the catalog). A problem when:
  - the last run is FAIL or STOP;
  - a FAIL or STOP that no later run of the same week has cleared, one per week and command (review H1, 12-23: a failure on one week no longer hides another's; a clean dry run of `auto` or `report` clears only a failed `report`, `auto` or `copy`);
  - after G8, there has been no successful run for more than 8 days;
  - `obs_retired` holds a table older than 15 days (a forgotten drop holding disk; the Tuesday cron drops a week by day 15 at 09:45);
  - a copy is still `copying` after 24 h, or `copied` (waiting for its swap) after 72 h;
  - `obs_stage` holds a table of no copy under way, or an `_undone_` table older than 14 days;
  - a swap's per-source check failed (only SC may go down), or a swap more than 6 h old has no per-source check;
  - a `retention_log` trigger is older than 14 days, or sits on a slice with no copy or swap under way.
- **Server 1:** the sync writes a status. FAIL, or older than 36 h, is a problem.
- All of these use the existing alert path, including its rule that a problem must still be there 2 minutes later.

## 7. Safety rules (all parts)

- **Dry run is the default.** Execute is switched on per slice until G8, then in `/etc/frost-upkeep.conf`.
- **Disk check:** free disk must be at least 1.5 × the estimated keeper size + 25 GB before a copy. For `OBS_OLD` that is about 32 GB, against 85 GB free.
- **Pre-run checklist for supervised runs:**
  - last Sunday's full dump is OK and is in restic;
  - FROST answers;
  - the connector's retry queue is empty;
  - the keep list is fresh and signed off;
  - `obs_stage` is empty.
- **If a run is interrupted:**
  - in phase 1, only `obs_stage` and the change-log trigger exist. The next run removes both and starts over;
  - phase 2 is all or nothing; so are the drop (one transaction since R1) and the undo. A lost connection after COMMIT is an unclear ending: the job reads the state again and reports what it finds (R3);
  - an interrupted `drop` leaves no marker of its own: the next run sees the retired table gone or still there in the catalog and reports that (R7).
- **Removing a keep-list station by hand** (owner only): one transaction with `SET LOCAL geo_retention.allow_remove = on`, never a session `SET`, so the override ends with the transaction.
- **Known limits, accepted (review of 12-23):**
  - calibration links (`monitoring.calibration_*`) are not read: production has 0 mappings and calibration stays off until the Monitor cutover; add them to the reader before switching it on;
  - a link made after the 09:00 sync is not on the list for that day's 09:45 run on a Tuesday; the 8-day undo window covers it (undo, sync, copy again);
  - a link to a known other server keeps the station its id points to on ours, which may be one nobody uses (owner chose the safe side, 12-23);
  - the fewer-links limit is 10 % below the newest OK run (owner confirmed 12-23);
  - the keep-list sync takes no lock of its own: two syncs started at once both append, which is harmless because the list is append-only (review 12-23);
- **Do not count on a clean Liquibase log.** Until 12-23 `fk_USER_ROLES_ROLE_NAME` failed on every FROST boot. `ROLES` was filled on 12-23 and FROST restarted at 11:41Z: Liquibase then added the missing FKs and roles, and booted clean. A later FROST version may still run changesets on boot.
  - **Never `DELETE FROM "ROLES"`**: it cascades into `USER_ROLES` and breaks FROST's authentication.
  - The jobs do not run within 10 min of a FROST restart.
  - The FROST image is not changed as part of this work.
  - No connector restart is needed, because slices are invisible to it.

## 8. Test plan

**Local Docker setup:** the same `postgis` 16.4 Alpine tag, FROST 2.8.2, and the same DB settings as production.

**Done for Part A on 12-23:** tests 4, 5, 6 and 11. They ran on a stack seeded through FROST's API (2 M rows in `OBS_OLD`, 300 datastreams), not on a restored meta dump, so tests 1–3 stay open for Part B. The tooling and the numbers are in [`deploy/frost/partition-test/`](../../deploy/frost/partition-test/README.md).
- The first `--execute` caught a quoting bug in the `OBS_FUTURE` bounds check (SQLSTATE 42601). The transaction rolled back and nothing changed. It is fixed, with a unit test.

1. Restore the newest meta dump. That gives production's structure, with no rows.
2. **Realistic data.**
   - Use real datastream names from the dump: SC, non-SC, noise, the full-rate stations, and a fake project list.
   - Load weeks of about 3 M rows spread over about 21 k datastreams (FROST's paging plan depends on this mix), and 20 M rows in `OBS_OLD` for timing (multiply by 5.7).
   - Bulk loading uses `session_replication_role=replica` (test only), followed by a time-range refresh.
3. Start FROST on it. Expect `Run: 0`. Production has booted without the `USER_ROLES` failure since `ROLES` was filled on 12-23.
4. **Load during every DDL test:**
   - writes: about 10 rows/s of multi-row `CreateObservations` batches (2× production), plus late rows 3 weeks back and future rows, plus POST/PATCH of datastreams and deep inserts (paths that lock `DATASTREAMS` first);
   - reads: `geo_insights_api_ro` queries of up to 30 s, FROST `GET /Datastreams`, and the server-health `max(ID)`.
5. **Part A, with `pg_locks` captured for every statement** and saved as a reference.
   - Compare options 1 and 2, and compare the two lock orders.
   - **Pass:** 0 failed writes, and the **whole** transaction stalls writes for less than 3 s.
   - The shape fingerprint of new weeks (indexes, constraints, triggers, ACL, bounds) matches today's weeks.
6. Part A with rows in `OBS_FUTURE`: the job stops with FAIL. Then rehearse §3.4, including a far-future row.
7. Retention dry run: the counts match the synthetic numbers, the two classifiers agree, and a planted mismatch STOPs the run.
8. **Retention on one week and on `OBS_OLD`, under load:**
   - 0 keeper rows missing;
   - rows inserted, updated or deleted during the copy are right;
   - non-SC counts per source are unchanged;
   - FROST `$count`, `/Datastreams(x)/Observations` default paging (timed with and without `(DATASTREAM_ID, ID)` on weeks, which decides D7), time filters and `$expand` work;
   - platform-style SQL shows `EXPLAIN` with index scans only;
   - the time ranges in `DATASTREAMS` are right.
9. **Keep-list identity:** a link carrying another server's ID is refused, and so is a link to a server nobody listed; a link that names a known other server keeps the station its id points to here. (Staging links count until staging step 8, see §5.) Done locally 12-23 in `retention_sync_test.sql`.
10. **Undo before phase 4:** every row is back, including rows written after the swap. Then undo after phase 4: restore SC rows from a full dump into a scratch DB and copy them back.
11. **Backups:** run the patched `frost-backup` in meta and full mode while `obs_stage` and `obs_retired` hold data. Meta stays about 2 MB, and `frost-restore-test` passes. A `pg_dump` started during a swap makes the job wait and retry, and writes never block for more than 3 s.
12. Kill the job mid-copy, then run it again: the leftovers are cleaned and the second run succeeds. Restart FROST after a swap: Liquibase changes nothing.
13. **Partition count:** time the platform's newest-value read and FROST paging at 30 and at 60 slices (decision D12).

## 9. Rollout, gates, timeline

| # | Date | Step | Owner OK |
|---|---|---|---|
| G0 | 12-23 | Plan approved; D1–D13 agreed (done 2026-12-23) | done |
| 1 | 12-23 (done early) | Part A: `frost-partitions` job, the `partitions` health check, the `frost-backup` change; local tests 4, 5, 6 and 11 (results in `deploy/frost/partition-test/README.md`). Tests 1–3 on a restored meta dump stay open for G4 | review |
| G1 | **Tue 01-12, 09:30** | Deploy the three. First top-up runs with the owner watching (weeks 01-19 → 02-23, future from 03-02). Then check the 01-13 meta and the 01-17 full | **yes** |
| — | by Mon 01-18 | **Fallback if G1 slips:** run the §3.3 SQL by hand, owner watching | **yes** |
| 2 | 01-11 → 01-20 | Read-only: what `metadata` holds, which Supabase projects the containers use, `idGenerationMode`, `DATASTREAMS` column names. Build the `geo_retention` sync and the retention job | review |
| 2a | before G2 | **The production platform-link reader** (owner, 12-23, review H2). *Built 12-23:* production uses the same Supabase project and tables, so the reader is the same `keeplist_read.py` run in `api-prod` (`PRODUCTION_READERS` in `frost-keeplist-sync`; owner chose `api-prod` 12-23). What remains, after production's `api-prod` runs: one `--no-push` run on server 1 with `production_reader = api-prod` (ref and counts, owner's OK), then the owner sets that line in `/etc/frost-keeplist.conf`. The sync FAILs from the cutover (01-18) until then | review |
| G2 | ~01-20, after 2a | Create `geo_retention` on production (`psql --single-transaction`); sync on (it writes only that schema) | **yes** |
| 3 | 01-18 → 01-27 | Full local rehearsal (tests 2–13) | — |
| G3 | ~01-26 | **After the platform cutover:** re-check the link sources; the owner signs off the resolved station list | **yes** |
| G4 | Tue 01-26 | Production dry runs (`OBS_20261222` and `OBS_OLD`), reports reviewed | **yes** |
| G5 | Tue 02-02 | **First real run:** `OBS_20261222` (about 1.1 GB, keeps 30–65%) | **yes, watching** |
| G6 | Tue 02-09 | **`OBS_OLD` swap** (copy 30–60 min, swap about 1 s) | **yes, watching** |
| G7 | ≥ Tue 02-16 | §6.3 backup check, then drop the retired `OBS_OLD` (frees about 52 GB) and the retired week | **yes, cannot be undone** |
| G8 | ~02-23 | After 3 supervised weeks: retention runs on its own, and retired weeks are dropped automatically after 8 days | **yes** |

**Effort:**

| Work | Days |
|---|---|
| Part A job, health check, backup change, local tests | 2–3 |
| Read-only checks, keep-list schema, sync, identity check | 1.5–2 |
| Retention job (dry run, change log, copy, swap, time ranges, undo, status) and unit tests | 4–5 |
| Local rehearsal under load, with `pg_locks` evidence | 2–3 |
| Backup check before the drop | 0.5 |
| Supervised production runs | 1.5 |
| **Total** | **about 13–15** |

## 10. What users will notice

- SC history older than 35–42 days disappears for stations that no project uses. Every other source keeps all of its history.
- **Before G5, check:**
  - the MCP tool descriptions and the contract snapshot, for any promise of long SC history;
  - the platform's default chart ranges for SC sensors;
  - a note to the testbed partners (the owner handles announcements).
- Datastream start dates in FROST move forward for those SC datastreams.

## 11. Decisions

**Agreed by the owner on 2026-12-23: every recommendation below, D1–D13.** Where a decision says "decide from test N" (D7, D12), the owner agreed to that method; the outcome follows the test result.

**Needed at G0, before building:**
- **D1. Keep linked SC per datastream or per station?** Recommend **per station**: all datastreams of the location. It is cheap, and it keeps context such as temperature next to PM.
- **D2. Is the keep list append-only?** Recommend **yes**. A wrong unlink must never delete data.
- **D3. Sources of project links:** legacy monitoring Supabase, plus the production platform after cutover, plus the env full-rate list; never staging. *Changed by the owner on 12-23:* staging links count until staging step 8, and the sync FAILs from the cutover date until `production_reader = api-prod` is set (§5; reader = `api-prod`, owner 12-23). The owner signs off the resolved list at G3 and after any later change of source. Recommend **yes**.
- **D4. Is "0 project links, only the 4 full-rate stations" a valid state for retention?** Recommend: **only with the owner's sign-off of exactly that list.** Otherwise an empty list STOPs.

**Needed by G4:**
- **D5. An extra archive of removed SC rows beyond backups?** Recommend **no**. Sunday fulls stay 8 weeks in restic, monthly snapshots stay 12 months, and the full dump keeps the retired slice (6.2).
- **D6. How long to keep retired slices:** weeks 8 days; `OBS_OLD` 7 days plus the backup check. Recommend as written.
- **D7. Add `(DATASTREAM_ID, ID)` to weekly slices** for FROST's default ID paging? Decide from test 8. The default is no, as in today's weeks; `OBS_OLD`'s keeper keeps it.
- **D8. Horizon:** keep 42 days ready, top up to 70, alert below 21. Recommend as written.
- **D9. Order:** the small week first (02-02), `OBS_OLD` second (02-09). Recommend **yes**; disk is not urgent.
- **D10. Noise:** the 397 noise datastreams (14% of `OBS_OLD`) fall under the 35-day rule unless their station is kept. Location 88723 keeps its noise. Recommend **yes**, in line with 12-13. The design text calling noise "exempt" is stale.

**Later:**
- **D11. Sweep late SC rows** from retained slices (4.9)? Recommend **yes, after G8**, capped at 50 k rows a run.
- **D12. Merge kept weeks** into monthly slices with the same copy-and-swap, so the number of slices stops growing (about 52 a year now)? Decide from test 13. The deadline is mid-2027.
- **D13. Outside this plan:** DB memory settings still sized for CPX22 (`shared_buffers` 1 GB; changing it needs a restart), and `temp_file_limit` (-1 today).

## 12. Still unknown (each settled before the gate it blocks)

| Unknown | How it gets settled | Blocks |
|---|---|---|
| ~~Exact lock modes of DROP and CREATE … PARTITION OF~~ settled 12-23 (§3.2); DETACH and ATTACH stay open | `pg_locks` in test 5; the Part B tests | ~~G1~~ G5 |
| ~~Lock order and `deadlock_timeout` give 0 failed writes~~ settled 12-23: 0 failed in two runs; a forced deadlock and a held lock each cost one 60 s retry | test 5 | ~~G1~~ |
| ~~What `monitoring.sensors.metadata` holds; which Supabase projects the containers use~~ settled 12-23: 75 platform links (`frost_datastream_id`, `frost_thing_id`, `frost_source`, `frost_grade` in `metadata`; `server_url` and the id column empty), 17 of them SC (4 Things, 2 projects); `frost_project_mappings` empty; monitoring and api both on `upjxsqjnrnamsexrlkqx` | read-only check (host names only) | ~~G2~~ |
| ~~`persistence_idGenerationMode`, PSEQ cache size~~ settled 12-23: `ServerAndClientGenerated`, cache 1. Harmless here: the connector never sends an `@iot.id` for observations, and the catch-up and undo match rows by `"ID"` within one slice, where the slice's own primary key keeps it unique | read-only check | ~~G2~~ |
| ~~`DATASTREAMS` column names, and any triggers of its own~~ settled 12-23: one extra column `RESTRICTED` on production, no triggers of its own on `DATASTREAMS`, `FEATURES` or `THINGS`; week slices have no ACL of their own (the keeper copies the source's) | catalog read | ~~G2~~ |
| Does the monitoring container's `DATABASE_URL` name the project ref (pooler user `postgres.<ref>` or host `db.<ref>.supabase.co`)? The sync reads the ref from it only and FAILs without one. The 12-23 check saw the pooler with ref `upjxsqjnrnamsexrlkqx`; confirm with the real reader, and again for `api-prod` once production runs | `--no-push` run on server 1 (prints the ref only), the second with `production_reader = api-prod` | G2; cutover |
| Can the role in that `DATABASE_URL` see every row of `monitoring.sensors` and `monitoring.frost_project_mappings` (BYPASSRLS, or RLS off / a policy that lets it)? Otherwise the read is short and looks clean. `api-prod` connects as `postgres`, which has `rolbypassrls` (platform incident note 2026-12-17); confirm for both containers | read-only catalog check: `rolbypassrls`, `relrowsecurity`, policies; names only | G2 |
| Server 1's clock zone is UTC (cron runs the 09:00 sync in the system zone) | `timedatectl` on server 1 | G2 |
| Does anything UPDATE or DELETE observations (connector, platform, monitoring, scripts)? | grep; the change log covers it either way | G5 |
| Copy and index time for `OBS_OLD` on CPX32 | G4 dry run and rehearsal | G6 |
| Real keep share of weekly slices (the sample ranged 29–65%) | G4 dry run | G5 |
| Whether the full dump restores (never tested) | §6.3 | G7 |

## 13. Docs to fix in the same PRs

- `lasting-sensor-storage.md`:
  - the disk-full date and "the rescale is the only fix" (the rescale was done 12-23);
  - noise "exempt" and "the only inflow lever" (noise has been off since 12-16);
  - the capacity numbers (5 min and 210 B per row; now 1800 s and about 560 B);
  - "droppable 01-26" (keepers must be copied out first);
  - a pointer to this plan.
- The runbook intro (it still says 2027-01-13).
- ~~`deploy/frost/README.md:18`: log retention (the script keeps 7 days).~~ Done in the Part A PR.
- Mark `obs_ds_phentime.sql` and `check_obs_ds_phentime.sql` as retired.
