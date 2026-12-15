# Lasting sensor storage

Date: 2026-12-13. Status: phases 0 and 2 are live on production. The phase 2 SQL was repaired
and retested on 2026-12-15 (see Traps found) and run on production the same day: `1_prepare.sql`
validated the CHECK across 36 GB online in 1 m 52 s, `2_switch.sql` committed in under a second,
and `"OBSERVATIONS"` is now a partitioned table covering MINVALUE to MAXVALUE
(`OBS_OLD` up to 2026-12-22, four weekly parts, then `OBS_FUTURE`). `geo_insights_api_ro` still
reads through the parent; the connector kept writing throughout. Caveat measured on 2026-12-15:
dropping `OBS_OLD` frees nothing until ~2027-01-26, because it holds every row written up to the
boundary, so partitioning alone does NOT move the ~2026-12-25/26 disk-full date. Replaces nothing; extends
`frost-as-database-architecture.md`. Cause: FROST's disk filled on 2026-12-12 (24 h outage).

## The rule
Every source has a storage policy before it is switched on: minimum interval, retention,
who is exempt, share of the retry buffer. The connector computes rows and GB per day from it
and refuses a source that does not fit the disk budget.

## Measured
| Fact | Value | How |
|---|---|---|
| Rows today | 100 M, 49 GB, +3.5 M/day, 95.5% Sensor.Community (SC) | production |
| Active datastreams | 10,535 (SC 6,130, Samen Meten 3,533, KNMI 443, Luchtmeetnet 341, Ohnics 88) | production |
| Row size | 356 bytes, 245 of them PARAMETERS labels | production sample |
| Bytes per row with indexes: today / no labels / no labels + weekly parts | 568 / 250 / 210 | local, 5.2 M rows |
| FROST 2.8.2 on a partitioned OBSERVATIONS | starts; POST, batch, GET by id, PATCH, DELETE, $expand, $count, time filters all work | local |
| Newest value of 500 datastreams via the API | 0.56 s plain, 0.87 to 1.0 s partitioned | local |
| Switching the live table without copying it | about 1 s, 1 of 1,925 writes failed with 500 | local, 5.2 M rows |
| Dropping the old part | 0.3 s, all disk space back | local |
| Rollback after new rows arrived | every row kept | local |
| Batch inserts | 360 rows/s on one connection, 1,200 on four | local |
| Replay as built (one probe + one post per row) | about 35 rows/s local, 6/s production | both |
| Retry buffer prototype (SQLite, batches, 3 forced restarts, 12 timeouts) | 40,000 rows in 54 s, none lost, none double | local |

Local test: laptop Docker, 2 GB database. Speeds on the server will differ.

## Design
1. **SC: first reading per 5-minute slot**, except project-linked stations and noise.
2. **Rows without repeated labels.** Nothing reads `unit`, `location`, `device_eui`,
   `stream_key` from FROST. The connector itself uses the last two to route a retry, so they stay in
   its own retry file and are only left out of what it sends to FROST.
   Readers of the rest: connector restart seeding (`app/main.py` `_label_key`, `_same_thing`:
   `sensor_id`, `observed_property`, `thing_name`) and platform `frost_catalog.py:470` /
   `observations.py:217` (`sensor_name` of SC). Move those to the Datastream first, then drop them.
3. **OBSERVATIONS split by week.** The present table becomes the first part, not copied.
   New parts need only: primary key (ID), FEATURE_ID, OBS_DS_PHENTIME on the parent.
4. **Retention per source.** When a week passes 35 days: copy what must stay (every source except
   SC, plus project-linked SC stations) to a small table, swap it in, drop the big one.
   Stop if the list of linked stations cannot be read or is empty. (The swap is made of steps
   that were tested; the whole job was not.)
5. **Retry buffer on disk (SQLite)** instead of the 50 MB file; marks advance on delivery only;
   a share per source so SC cannot push out the others.
6. **Warnings** to hello@geo-insights.nl by an outside service (missed ping + uptime check).
   Capacity rule: fewer than 60 days left means act, fewer than 21 the same day.
7. **Nightly backup** off the machine with a monthly automatic restore test.

Left out on purpose: TimescaleDB (second technology, not needed at this size), Kafka,
microservices, our own Parquet archive of SC (SC publishes one), storing hourly values for all
stations. Build the hourly table when a source must keep years at high frequency, or when the
60-day rule asks for it: 119 bytes per row (measured), in FROST's Postgres, not in Supabase.

## Capacity (210 bytes a row)
- SC at 5 minutes, 35 days: 1.8 M rows/day, about 13 GB, constant.
- All other sources kept in full: 157,500 rows/day, about 12 GB a year.
- One extra channel at 5 minutes: 2.1 MB for 35 days, 22 MB for a full year.
- Room on a 160 GB server (about 110 GB usable, 26 GB used after a year): about 40,000 extra
  channels at 35 days, or about 3,800 with a full year of raw data.

## Traps found
- Keep a catch-all part at both ends. Without one a reading outside all parts gets 409, and one
  such row makes a whole CreateObservations batch fail with 500.
- `2_switch.sql` can deadlock with an insert (PostgreSQL ends the insert after 1 s). Lock
  DATASTREAMS and FEATURES before OBSERVATIONS. **Fixed 2026-12-15**: `lock table "DATASTREAMS",
  "FEATURES" in share row exclusive mode` is the first statement after `begin`.
- The switch must `GRANT SELECT` on the new parent to `geo_insights_api_ro`; the new table is
  fresh, so the old table's grants do not carry over. **Fixed 2026-12-15**: granted inside the
  transaction, skipped where the role does not exist, and asserted after the commit.
- Run `1_prepare.sql` first; with its CHECK the attach skips the scan of the 49 GB table. Pick a
  boundary in the future. **Fixed 2026-12-15**: it was hardcoded to 2026-12-14 and had expired
  before anyone ran it, so `validate` would have read 36 GB and then failed on the rows since.
  Both files now take one `\set boundary` and refuse to run once it has passed (exit 3). The
  weekly bounds and the catch-all start are derived from it, so they cannot drift apart. On production the validation reads 36 GB (online, allow an hour).
- After dropping a part, refresh PHENOMENON_TIME_START in DATASTREAMS; drops fire no triggers.
- Restart the connector only when FROST answers and the retry queue is empty.
- A future FROST upgrade may change OBSERVATIONS through Liquibase: test on a copy first.

## Order
| Phase | What | Needs |
|---|---|---|
| 0, before 12-15 | block writes on the connector, log cleanup, 5-minute SC, drop the four unused labels | owner OK |
| 1, 12-16 to 12-18 | bigger server (160 GB, 8 GB RAM), warnings, backup, updates | owner orders |
| 2, week after | weekly parts, remaining labels to the Datastream, retention job | 35 days for SC: OK (2026-12-13) |
| 3, January | source policy with budget check, retry buffer, truthful health | none |
