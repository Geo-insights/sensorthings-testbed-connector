# Rescaling server 2: a bigger disk for FROST

`49.12.222.122` (`geo-insights-frost`) runs the whole FROST stack from `/opt/frost`: the
PostgreSQL/PostGIS database, FROST-Server 2.8.2, the MCP server and Caddy. Its single 80 GB
disk was **82 % full on 2026-12-16** (14 GB free) and grew about **0.5 GB/day** then. At that rate
free space would have crossed the 6 GB `MIN_FREE_GB` alert floor around **2027-01-01** and the disk filled
completely around **2027-01-13** — both before `OBS_OLD` can be dropped (2027-01-26). Every
cheaper lever has been measured and spent: see
[`../../docs/designs/lasting-sensor-storage.md`](../../docs/designs/lasting-sensor-storage.md).
Rescaling the server to a type with a 160 GB disk is the one remaining fix.

This runbook is the whole job: what to decide, what to prove beforehand, the exact stop
sequence, the console steps, growing the partition, the two config changes worth making while
the stack is down, what to verify, and what the rest of the platform does meanwhile.

**Expected cost:** about **30 minutes** of FROST being unreachable, then a stale-data tail of
roughly **45 min to 1.5 hours** while the connector's circuit-breaker cooldown expires (up to
30 min) and its dead-letter queue drains (20–40 min, depending on the ingest rate on the day —
the replay loop speeds up to 60 s a pass while it is behind, §5). No observations are lost in that window as long as the connector keeps
running untouched.

> Every fact below was measured on the two servers on **2026-12-16** unless marked UNKNOWN or
> dated otherwise. Re-check the ones marked **CHECK AGAIN** on the day; the rest are structural.
> **Where the 2026-12-22 pre-check results (end of §2) differ from an older figure, the 12-22
> results win.** In short: ~13.7 GB free, 0.16–0.26 GB/day, floor ~2027-01-22 to 02-08.
>
> **Run every command here from Git Bash or WSL, never PowerShell.** They use heredocs, `$(…)`,
> single-quoted remote commands and `&&` chains. PowerShell 5.1 — what this laptop has — parses
> none of that, and its `curl` is an alias for `Invoke-WebRequest` with different flags.

---

## 0. The three decisions, before anything is scheduled

### D1 — Confirm the current server type and the target

`nproc` on server 2 prints **2**, and the host has 3.7 GiB RAM and an 80 GB disk — exactly the
shape of a **CPX22**. The instance metadata and DMI do not expose the plan name, and other
80 GB types exist, so **the console is the only authority**. Open the server
in the Hetzner Cloud Console → *Rescale* and read the current type off the dialog before
picking a target.

**Corrected 2026-12-23: the rescale page header read CPX22**, as the host facts suggested; the
CX22 reading below was a misread. Rescaled to CPX32 the same morning (§3.10).

**Read in the console 2026-12-21 (owner): the current type is CX22**, not CPX22. The host facts
behind it: 2 vCPU AMD EPYC-Genoa, 3.7 GiB RAM, 80 GB disk, fsn1-dc14. CX22 is not in the price
list below (that list was fetched 12-16 and is incomplete); what matters is that the console
calls it CX22, so §3.0 and §3.4 expect **CX22**. The target stays **CPX32** (4 vCPU / 8 GB /
160 GB), which the owner saw in stock in fsn1-dc14 on 12-21. Hetzner only restricts rescale by
architecture, and CX and CPX are both x86, so CX22 → CPX32 should be offered; §3.0 is where
that is confirmed in the dialog itself.

Verified from Hetzner's own pages (2026-12-16): CPX22 = 2 vCPU AMD / 4 GB / 80 GB,
€16.99/mo in HEL1 and €19.99/mo in NBG1. CPX32 = 4 vCPU / 8 GB / 160 GB, €30.49 / €35.99.
Other 80 GB types are CPX21, CX33 and CAX21; other 160 GB types are CPX31, CX43 and CAX31.
Rescale is restricted to the same architecture, so a CPX or CX server cannot become a CAX
(Arm) one.

**At fetch time every CPX and CX type showed "This product is currently unavailable" on the
pricing pages.** That is a per-location stock matter. **CHECK AGAIN:** open the rescale dialog
and confirm the target type is actually offered for this server's location (fsn1-dc14) before
you put a window in the calendar.

The RAM is not a side benefit. Server 2 has 3.7 GiB with **no swap**, about 945 MiB available,
serving a 53 GB database with `shared_buffers=1GB` and FROST at `-Xmx1536m`. An OOM kill while
Postgres and FROST warm up at the same time is plausible today. Doubling RAM removes that.

### D2 — Accept that the disk increase is permanent

Hetzner's docs are explicit: *"we do not offer disk downgrades"* and *"you can only rescale to
server plans with a disk size equal to or larger than the current disk."* The rescale dialog
offers a **"keep your current disk size"** option that preserves reversibility — picking it
would leave this server exactly as stuck as it is now, so it is not the choice here, but see
D3 for the one case where it is useful.

There is no filesystem-level rollback either. The data directory is a plain directory on the
single `/dev/sda1` (`/var/lib/docker/volumes/frost_frost_pgdata/_data`, 53 GB) — no LVM, no
separate volume. **The only rollback is the pg_dump chain** (§7).

### D3 — Prove the FROST restart first (DONE 2026-12-16)

This was the single most valuable thing on this page. It has been done; the result is at the
bottom of this section. The reasoning is kept because it is what the result confirms.

`frost-frost-server-1` has `RestartCount=0` and has been running since **2026-11-11 15:30Z**.
`OBSERVATIONS` was converted to a RANGE-partitioned table on **2026-12-15 20:46Z**. FROST has
therefore **never started against the partitioned table**, and it starts with
`persistence_autoUpdateDatabase=true` *and* `auth_autoUpdateDatabase=true`, so Liquibase runs
against that schema on every boot.

The measured evidence says it will be fine:

- `databasechangelog` holds **130 changesets, all `EXECUTED` or `MARK_RAN`, zero NULL
  md5sums**, newest executed 2026-11-11 15:30:14. (140 since the 2026-12-23 ROLES fix, §3.10.)
- `databasechangeloglock` is `id=1, locked=false` — no stale lock. (A stale lock hangs FROST
  startup forever, so this is the precondition that matters.)
- The image is pinned at `fraunhoferiosb/frost-server:2.8.2`, so the changelog files Liquibase
  validates against are byte-identical to the ones that produced those checksums.
- The changesets that would be dangerous against a partitioned table are already recorded:
  `2021-01-01-observations-1/-2/-4`, `2022-04-06-Index-OBS-DS_ID-ID`, and
  `2021-01-01-observations-3` as MARK_RAN.

Expected behaviour: Liquibase takes the lock, validates 130 checksums, runs no DDL, releases
the lock. If that reasoning is wrong, the failure mode is **FROST refusing to start while
holding the changelog lock** — not data corruption. PostgreSQL rejects the DDL shapes that
would be harmful on a partitioned parent (a primary key that does not include the partition
key, for one) outright.

**Done — and it came back clean.** `frost-server` was restarted alone on **2026-12-16 at
13:53Z**, against the partitioned table, with everything else left running. The biggest unknown
on this page is now a fact.

| Step | Measured |
|---|---|
| `docker compose restart frost-server` returns | 10 s |
| Tomcat `Server startup in` | 13.5 s |
| Healthcheck reports `healthy` | **21 s** after start |
| Liquibase changesets applied | **0**, in all eight changelog passes |
| `databasechangeloglock` afterwards | `locked=false` |
| `databasechangelog` afterwards | 130 rows, 0 NULL md5, newest still 2026-11-11 15:30:14 |
| Invalid indexes afterwards | 0 |
| Partitions afterwards | 6, each with a valid attached `OBS_DS_PHENTIME` leaf |
| `v1.1` / `v2.0` roots | 401 (the pass, anonymous read is off) |
| Connector | DLQ 0 bytes before and after, no `circuit_open`, 0 FROST errors in its log |

Liquibase printed `Run: 0 / Filtered out: 0` for every pass — core.xml, plugincoremodel and
pluginactuation (each twice, persistence and auth), then sta1 and opencitysense. It took the
lock, validated the checksums, wrote nothing, released the lock. Exactly as predicted above.

Two `SEVERE` lines appear in the log and are **not** failures: Tomcat's ThreadLocal-leak
warnings while *unloading* the old webapp, and `Unable to create directory for deployment:
[/usr/local/tomcat/conf/Catalina/localhost]`, which this image prints on every boot.

**What this does not prove.** `frost-db` stayed up throughout, so this is FROST against a *warm*
database with a warm page cache. The rescale window restarts PostgreSQL too, cold, on 53 GB with
3.7 GB of RAM and no swap. The database half of the §3.8 estimate is still unmeasured; the FROST
half is now known to be ~21 s once the database answers.

It was also cheap enough to repeat: 21 s of downtime never reached the connector's
three-failed-cycles threshold, so none of the breaker/DLQ/replay arithmetic in §5 came into
play. To run it again:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose restart frost-server'
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker logs --tail 80 frost-frost-server-1; docker inspect -f "{{.State.Health.Status}}" frost-frost-server-1'
```

Want it, but Liquibase worries you anyway? The alternative is to set both auto-update flags to
`"false"` for one boot. That needs `docker compose up -d --force-recreate frost-server`, not
`restart` — and that recreate is itself a change, so it is a decision, not a default.

**Hard rule either way: do not bump the FROST image in this window.** A newer FROST's new
changesets would run `ALTER`/`CREATE` against a partitioned table whose parent has no primary
key, and that is untested.

---

## 1. Picking the window

**Never 03:00–06:00 UTC.** Server 1 runs, verbatim from its cron files:

| Time (UTC) | Job |
|---|---|
| 03:20 daily | `frost-backup meta` — ~2 MB, 1 s |
| 03:40 Sunday | `frost-backup full` — 2.9 GB, **421–461 s**, holds a REPEATABLE READ transaction on server 2 for 7–8 min |
| 04:10 Monday | `frost-restore-test` |
| 05:30 daily | `frost-offsite` (restic → Hetzner Storage Box) |

Also avoid:

- **02:15 UTC** — server 2's `frost-log-cleanup` (short, low risk).
- **00:00 / 08:00 / 16:00 UTC** — until the Monitor is removed from server 1 (retirement decided
  2026-12-26), server 1 restarts the monitoring container every 8 h. Don't debug two outages at once.
- **Sunday ~03:10 UTC** — `e2scrub_all.timer` on both hosts.
- **Around 06:12 UTC** — `apt-daily-upgrade.timer`. `unattended-upgrades` is enabled and many
  updates are pending, including `docker-ce 29.9.3 → 29.10.2` and `containerd.io 2.4.2 → 2.4.3`.
  If it fires near the window, dockerd restarts the containers under you.

**Avoiding that last one by the clock is not enough.** Both `apt-daily.timer` and
`apt-daily-upgrade.timer` are `Persistent=yes` with randomised delays (1 h and 12 h), so a
trigger missed while the host is powered off fires **minutes after boot** — in the middle of
verification, with `docker-ce` in the queue. §2.7 masks them for the window.

**A midday or early-evening UTC window clears the rest.** Do it on a weekday so someone is
awake, and early enough in the month that the disk still has headroom: the floor is
**2027-01-01** at the 12-16 rate (~01-22 to 02-08 at the 12-22 rate, §2.8), when free space
crosses `MIN_FREE_GB` and `server-health` starts alerting on its own.

**One date gate:** the hardened `frost-backup` was installed by hand on 2026-12-16 10:31Z and
its **first scheduled run is 2026-12-17 03:20Z**. Let that run and confirm
`ok meta ~2M in 1s` in the journal before you power anything off — do not go into this behind
an unproven backup script.

```bash
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 'journalctl -t frost-backup -t frost-backup-cron --since "-30h" --no-pager | tail -20'
```

### The booked window

Chosen on 2026-12-16 and in the calendar:

| When (UTC) | What | Runbook |
|---|---|---|
| **Mon 2026-12-21, 10:00** | Compose + boot changes, two days of soak — **done 18:02–18:04Z**, ~1.6 days of soak | §2.6, §2.7 |
| **Tue 2026-12-22, 15:00** | Pre-checks, plus the partition boundary that passed at 00:00Z — **done 15:01–15:08Z, all pass** (results at the end of §2) | §2.1–2.5, §2.8 |
| **Wed 2026-12-23, 09:00–11:00** | **The window** | §3, §4 |

Why this date and not another:

- **Not before 2026-12-18.** The date gate above clears only on 12-17 03:20Z; 12-23 gives the
  hardened backup six consecutive scheduled runs and a restore test before anything is
  stopped.
- **Not before 12-21 either, on a second gate.** `frost-restore-test` runs `04:10 Monday`, and
  the volume-leak fix in it was also installed by hand (2026-12-16). Its **first scheduled run
  is 2026-12-21 04:10Z**. The prep slot that morning is deliberately placed *after* it, so by
  the time anything is powered off both repairs have proven themselves on their own schedule
  rather than only in a run done by hand. Moving the window earlier than 12-21 gives that up.
- **Not 12-18 or any Friday.** A failure would be debugged into a weekend.
- **Not 12-20.** The WBSO deadline, and a Sunday.
- **Not 12-22.** `OBS_OLD`'s upper bound *is* 2026-12-22 — that is the day new rows start
  landing in `OBS_20261222` instead. Don't change the write path's shape and the host on the
  same day.
- **Not 12-25/26, and not 12-28/29.** Christmas, and 12-28 already carries the FROST
  data-repair archive deletion.
- **Comfortably before the floor.** (12-22: 13.7 GB free and 0.16–0.26 GB/day, so a month or
  more of margin; the 12-16 estimate follows.) At the measured 0.50 GB/day the disk is at roughly 10.5 GB
  free on 12-23 — about nine days of margin before `MIN_FREE_GB`, and three weeks before the
  disk fills.
- **09:00–11:00 UTC** is clear of every cron row above, inside Hetzner's support hours for
  §3.9, and leaves the whole afternoon for the connector's 1–1.5 h catch-up tail.

The host's clock is UTC — `systemctl list-timers` prints `NextElapseUSecRealtime` in local
time and printed `UTC`, and the backup journal timestamps agree — so every time in this
runbook is both UTC and wall-clock on the server. In the owner's calendar the window reads
10:00–12:00 CET.

If the window has to move: Mon 2026-12-21 is the only earlier weekday that still clears the
date gate, at the cost of the two-day soak on §2.6. After Christmas, Wed 2026-12-30 works but
leaves only two days of margin before the alert floor.

---

## 2. Pre-checks, the day before

Run all of these. Every one is read-only.

**2.1 — Backups are current, and you know what restoring costs.**

```bash
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 'ls -l /var/backups/frost; df -h /'
```

On 2026-12-16: `frost-full-20261215T200727Z.dump` 2,915,804,261 B plus four ~1.9 MB meta
dumps; server 1 had 23 GB free of 38 GB. Retention is `KEEP_FULL=2` / `KEEP_META=14` with
`MIN_FREE_GB=4`, so it prunes itself. **Do not delete anything in `/var/backups/frost` — that
full dump is the only local copy.**

**Update 2026-12-22: in practice only one full is ever on disk overnight.** `stale_dumps()` in
`frost-backup` lists *both* the full and the meta line on every run, whatever the mode. So the
daily 03:20Z meta run also trims the fulls to `KEEP_FULL-1` = 1. "2 kept" is true only from a
Sunday full until the next morning's meta run. That is how the 12-15 full disappeared: the
12-21 03:20Z meta run deleted it, and nothing was removed by hand. Fixing it (prune only the
mode being written) is a separate change to `deploy/frost/frost-backup`, not part of this window.
For the window it means: after 3.1 there are two fulls (12-20 and 12-23) until 12-24 03:20Z.

> **Open item, and it is the owner's call: a full `pg_restore` of this dump has never been
> timed.** The weekly restore test only restores the ~2 MB meta dump. The real recovery-time
> objective is therefore UNKNOWN. Decide whether to measure it (on server 1, which has 23 GB
> free — it needs more than that for a full restore, so this needs planning) or to accept an
> unmeasured RTO before going ahead.
>
> **Decided 2026-12-21: the owner accepts the unmeasured RTO.**

**2.2 — Nothing heavy is running in the database.** `pg_stat_progress_vacuum`,
`pg_stat_progress_analyze` and `pg_stat_progress_create_index` were all empty on 2026-12-16,
and no index was invalid or building.

**DONE, no longer due (2026-12-22):** the autoanalyze below ran on 2026-12-20 15:03:48Z, and
since the 00:00Z partition boundary `OBS_OLD` takes no new rows, so it will not come due again
(results table, row 3). The "abandon if running" rule now applies only to work on `OBS_OLD`.
Small autovacuums on `DATASTREAMS` and `OBS_20261222` are routine; let them be. Kept for history:

~~**CHECK AGAIN, and this one has a deadline:**~~ `OBS_OLD` has `n_mod_since_analyze = 8,137,523`
against an autoanalyze threshold of about **10.0 M**, with `last_autoanalyze` NULL. **An
autoanalyze of the 38 GB `OBS_OLD` is due within roughly 2–3 days of 2026-12-16.** It adds
heavy read I/O. If it is running when you want to stop, **wait it out — do not kill it.** If
it is still running 20 minutes into your window, abandon the attempt and reschedule: nothing
has been stopped yet, so that costs nothing.

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -At -f -' <<'SQL'
SELECT 'vacuum', count(*) FROM pg_stat_progress_vacuum
UNION ALL SELECT 'analyze', count(*) FROM pg_stat_progress_analyze
UNION ALL SELECT 'create_index', count(*) FROM pg_stat_progress_create_index
UNION ALL SELECT 'invalid_idx', count(*) FROM pg_index WHERE NOT indisvalid;
SQL
```

That `docker exec` path uses local-socket auth inside the container and needs no password.
The password lives only in `/opt/frost/.env`; never print it.

**2.3 — No external client is sitting on the database.** `pg_stat_activity` showed 9 sessions,
8 of them idle JDBC pool connections from `frost-frost-server-1` (172.18.0.3) with
`xact_start = NULL`, plus the read-only psql doing the checking. Zero prepared transactions,
zero replication slots, `max(age(backend_xmin)) = 0`.

**2.4 — Decide about the alerts, and tell people.** `server-health frost` pings Healthchecks.io
from server 2 every 15 min; the check has a 1 h period and 30 min grace, so a 30-minute window
should *not* trigger the missing-ping alert on its own. What **will** likely fire after the
reboot is **"FROST: no new observation since the previous check"**, because the connector's
breaker can stay open for up to 30 min and replay is 15-min paced. It clears by itself.

**Two more alerts will fire, and both are expected.** The ingest rate is falling: `n_tup_ins`
on `OBS_OLD` gave ~10 observations/s over nine minutes on the morning of 2026-12-16, and
**5.2/s** over 34 minutes that afternoon, after Sensor.Community noise ingest was switched off
the same day. Plan for the higher figure and be unsurprised by half of it: a 30-minute window
queues **9,000–18,000 DLQ lines ≈ 3–7 MB**, a full breaker cooldown ~18,000–36,000 lines
≈ 6–14 MB. The connector's 2,000-line `FAILED_REPLAY_BACKLOG_ALERT` fires either way, by
5–18×. `server-health`'s 10 MB DLQ warning only fires at the upper end — **its silence is not
evidence that the DLQ is empty**; read the byte count in §5 instead. Both clear when the queue
drains (§5), and the 50 MB DLQ cap is not at risk.

Mail goes to the ops mailbox. Either pause the server-2 check in the Healthchecks.io dashboard
for the duration (needs the owner's account), or pre-announce the email so it is not mistaken
for a second incident. **Do not disable the cron on server 2 as a suppression method — cron
comes back with the host and you will forget to put it back.**

> **Decided 2026-12-21:** the owner handles the alert pause or announcement (§2.4) and the
> consumer notice (§2.5). Before 09:00Z, write here whether the Healthchecks.io check was
> paused and by whom, so §8 knows what to undo: ________

**2.5 — Know what else goes dark.** Everything on `49.12.222.122` stops together:

| Consumer | Symptom during the window |
|---|---|
| Connector (server 1) | Pushes fail → breaker opens → observations to the DLQ, replayed after. No loss. §5 |
| Platform API + web (and monitoring until it is removed) | Read FROST's Postgres through `frost-db-tunnel.service` on server 1 (`ssh -N -L 0.0.0.0:15432`, `Restart=always`, 10 s). Monitor live view, latest values and charts error or are empty. The tunnel reconnects itself 10–40 s after the DB is back; whether the connection **pools** recover without a restart is UNKNOWN. |
| `mcp.geo-insights.nl` | Down for the whole window — agents and the claude.ai connector get connection errors. Its breaker closes after one good request. OAuth state is in the `mcp_data` volume and survives. |
| External API users (Geonovum testbed, basic-auth holders; anonymous read is off) | Hard errors. Who and how many: UNKNOWN. |
| Server 1's backup / restore-test / offsite jobs | FAIL lines in the journal for any night server 2 is off. Correct behaviour, not a new fault. |

The platform's alert engine **skips its run when FROST cannot be asked**, so the outage itself
opens no offline alerts or customer webhooks. The tail is the risk: the offline rule is
`max(interval × 3, 30 min)` of silence, and replay lag of up to ~2 h can make sensors look
30–60+ min stale *after* FROST is back, when the engine is running again. Whether the alert
loop runs in production (`BACKGROUND_WORKERS`) was UNKNOWN. **Checked 2026-12-22 ~15:30Z:**
`BACKGROUND_WORKERS=off` on `geo-insights-api-52` (platform staging, the only platform
deployment), so the alert engine does not run at all and the tail risk does not apply.

The legacy Monitor (`geo-insights-monitoring-1`): retirement decided 2026-12-26 (it leaves server 1 with the platform `infra/hetzner` change; see `deploy/README.md`); its alert loop was already off (`ALERTS_ENABLED=false`, `MAINTENANCE_ENABLED=false`, checked 2026-12-22).

**2.6 — Make the two compose changes now, days early, not in the window.** They were first
written as a step inside the window. That is wrong for the one that matters:
`stop_grace_period` is fixed at container **creation**, so applying it during the window means
it takes effect only *after* the stop it was meant to protect. Log-driver options are the same
— `docker compose restart` does not re-read them. Both need a recreate.

A recreate costs what D3 measured: `frost-server` healthy again **21 s** after start, well
inside the connector's three-failed-cycles threshold. Do it on an ordinary afternoon, so a
compose typo is a two-minute problem instead of a second failure during a power-off window.

Edit `/opt/frost/docker-compose.yml` on the server — it is **not** a git checkout; the compose
file, `Caddyfile`, `.env` and `mcp.env` are hand-kept there. Take a dated copy first, the way
`/opt/frost/docker-compose.yml.bak-20261208-oauth` already shows.

**(a) Cap the json logs.** `/etc/docker/daemon.json` does not exist and no service has a
`logging:` stanza, so the daemon default applies: `json-file` with **no `max-size` and no
`max-file`**. Today's json logs are small — 6.2 MB (frost-db), 2.8 MB (caddy), 0.7 MB (mcp),
7 kB (frost-server, truncated by hand on 2026-12-16) — and together grow well under 0.5 MB/day.
This is a seatbelt against a future log storm, not a fix for anything currently growing.
Define the anchor **above** `services:` and reference it from all four services; an alias that
appears before its anchor is a parse error, and an anchor nobody references changes nothing:

```yaml
x-logging: &default-logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"

services:
  frost-db:
    logging: *default-logging
    # … and the same one line in frost-server, mcp and caddy
```

> **This does not touch the log that is actually big.** Tomcat's own access log lives *inside*
> `frost-frost-server-1` at `/usr/local/tomcat/logs` — 713 MB, growing ~240 MB/day — and the
> json driver never sees it. That one is `frost-log-cleanup`'s job.

**(b) Give Postgres a real stop budget**, so the next unplanned stop is not a 10-second race:

```yaml
  frost-db:
    stop_grace_period: 10m
```

Optional while you are in there: `shm_size: 1gb` on `frost-db`. The container runs on Docker's
default 64 MB `/dev/shm` and already logged
`could not resize shared memory segment … No space left on device` on 2026-12-16 00:28Z.

Then validate, apply, and **prove it took** — `docker compose config -q` alone is not a check,
because an unreferenced anchor passes it with exit 0.

**This recreate restarts `frost-db` too, under the *old* stop budget.** Compose stops the
existing container with the timeout it was created with — Docker's 10 s default — so a plain
`up -d` can SIGKILL Postgres mid-shutdown and leave crash recovery for the next start. Run a
`CHECKPOINT` first so the shutdown checkpoint is short, and pass `--timeout 600` so the stop
that happens *now* gets the budget the new container will have. `--no-build` makes the `mcp`
service fail rather than rebuild if its image were ever missing (§3.8).

Parse the resolved config **on the server**: `config --format json` contains the interpolated
`FROST_DB_PASSWORD`, so don't pipe it back to the laptop.

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose config -q && echo COMPOSE_OK'
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker compose config --format json | python3 -c "import json,sys; s=json.load(sys.stdin)[\"services\"]; [print(k, v.get(\"logging\"), v.get(\"stop_grace_period\")) for k,v in sorted(s.items())]"'
# Want: no "Building" or "Pulling" lines, all four "Recreate"
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose up -d --no-build --timeout 600 --dry-run'
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker exec frost-frost-db-1 psql -X -U sensorthings -d sensorthings -c CHECKPOINT \
   && docker compose up -d --no-build --timeout 600'
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker inspect -f "{{.Name}} {{.HostConfig.LogConfig.Config}} {{.Config.StopTimeout}}" $(docker ps -q)'
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker logs frost-frost-db-1 2>&1 | grep -E "shut down at|interrupted|ready to accept"'
```

Want all four containers reporting `map[max-file:3 max-size:10m]`, `frost-db` reporting a
600-second stop timeout, and Postgres saying `database system was shut down at` (clean) — not
`was interrupted` (crash recovery). `python3` is on the server; `jq` is not.

A recreate deletes each container's json log. Copy them first if you want them
(`docker inspect -f '{{.LogPath}}' <name>`).

**Done 2026-12-21, 18:02–18:03Z.** Backup `/opt/frost/docker-compose.yml.bak-20261221-logging`;
old json logs kept in `/root/compose-recreate-20261221/`. `shm_size` was **not** added.

| Step | Measured |
|---|---|
| `docker compose up -d --no-build --timeout 600`, end to end | **40 s** |
| Postgres shutdown after `CHECKPOINT` | 1 s, clean (`was shut down at`, no recovery) |
| `frost-db` healthy after start | ~5 s — warm OS page cache, host not rebooted |
| `frost-server` healthy | 22 s (Tomcat 12.6 s), Liquibase `Run: 0`, lock released |
| Image IDs before → after | unchanged on all four; nothing built or pulled |
| `docker inspect` | all four `map[max-file:3 max-size:10m]`; `frost-db` `StopTimeout=600` |
| Connector | DLQ 0 bytes, no `circuit_open`, 0 FROST errors; 84 POSTs since, all `201` |

The `frost-db` figure is a *warm* restart. The cold start on 53 GB after the rescale is still
unmeasured (D3).

**2.7 — Prepare the boot, the day before.** Two one-line changes decide whether the first boot
after the rescale is survivable.

*Mask the apt timers*, so a `Persistent=yes` catch-up does not restart dockerd while you are
verifying (§1):

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'systemctl mask --now apt-daily.timer apt-daily-upgrade.timer \
   && systemctl reset-failed apt-daily.timer apt-daily-upgrade.timer; \
   systemctl is-enabled apt-daily.timer apt-daily-upgrade.timer; systemctl list-timers "apt-daily*" --all --no-pager'
```

**Mask, not disable.** A disabled timer can still be started by anything that asks for it; a
masked one cannot be started at all. Two side effects, both expected: masking a *running* timer
with `--now` leaves it `failed` ("Unit to trigger vanished"), which `reset-failed` clears; and
`systemctl is-system-running` was already `degraded` before this, from an unrelated
`cloud-init-hotplugd.service` failure. `server-health` does not read failed units. Want both
timers `masked` and `inactive`.

*Make the GRUB menu reachable.* §3.6 offers the old `-30` kernel as your fallback if `-48`
misbehaves — but `/etc/default/grub` has `GRUB_DEFAULT=0`, `GRUB_TIMEOUT=0` and
`GRUB_TIMEOUT_STYLE=hidden`, so no menu is ever drawn and that fallback does not exist. Set
`GRUB_TIMEOUT=10` and `GRUB_TIMEOUT_STYLE=menu`, run `update-grub`. `/etc/default/grub.d/` is
empty on this host, so nothing there overrides the two lines.

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'set -e
cp -p /etc/default/grub /etc/default/grub.bak-$(date -u +%Y%m%d)-menu
sed -i -e "s/^GRUB_TIMEOUT_STYLE=hidden$/GRUB_TIMEOUT_STYLE=menu/" -e "s/^GRUB_TIMEOUT=0$/GRUB_TIMEOUT=10/" /etc/default/grub
update-grub
grep -nE "set timeout|timeout_style|with Linux 7" /boot/grub/grub.cfg'
```

Want `timeout_style=menu` and `timeout=10` in the non-recordfail branch of `grub.cfg`, and both
the `-48` and `-30` entries under *Advanced options*.

Both are reverted in §8. Neither restarts a container.

**Done 2026-12-21, 18:04Z.** Backup `/etc/default/grub.bak-20261221-menu`; `grub.cfg` checked
as above; both timers `masked` / `inactive` after `reset-failed`. The last `apt-daily-upgrade`
run was 2026-12-21 06:53Z and installed nothing that restarted Docker (all containers were up
3–8 days at 18:00Z).

**2.8 — The 2026-12-22 partition boundary passed cleanly.** At 00:00Z on 12-22 new rows stopped
going into `OBS_OLD` and started going into `OBS_20261222` (the bounds come from `2_switch.sql`
in `docs/designs/lasting-sensor-storage/`). This is the reason the window is not on 12-22: if
the boundary broke something, find out on its own day, not mixed up with a reboot. Everything
below reads the catalog, the statistics views and the logs. **No `count(*)` or `max()` on any
partition**; the one-minute insert sample comes from `pg_stat_user_tables`.

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -X -U sensorthings -d sensorthings -P pager=off -f -' <<'SQL'
SET statement_timeout = '90s';
-- a. Bounds: OBS_OLD ends where OBS_20261222 starts, no gap
SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) AS bounds
FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'public."OBSERVATIONS"'::regclass ORDER BY 1;
-- b. Where new rows land, over 60 s (psql variables, no temp table)
SELECT clock_timestamp() AS t0,
       max(n_tup_ins) FILTER (WHERE relname = 'OBS_OLD')      AS old0,
       max(n_tup_ins) FILTER (WHERE relname = 'OBS_20261222') AS new0
FROM pg_stat_user_tables \gset
SELECT pg_sleep(60);
SELECT round(extract(epoch FROM clock_timestamp() - :'t0'::timestamptz)) AS secs,
       max(n_tup_ins) FILTER (WHERE relname = 'OBS_OLD')      - :old0 AS old_60s,
       max(n_tup_ins) FILTER (WHERE relname = 'OBS_20261222') - :new0 AS new_60s
FROM pg_stat_user_tables;
SELECT relname, n_live_tup, last_autoanalyze, pg_size_pretty(pg_total_relation_size(relid)) AS total
FROM pg_stat_user_tables WHERE relname = 'OBS_20261222';
-- c. Its indexes are valid, and the time index hangs under the parent OBS_DS_PHENTIME
SELECT ic.relname AS index_name, i.indisvalid, i.indisready,
       (SELECT p.relname FROM pg_inherits h2 JOIN pg_class p ON p.oid = h2.inhparent
        WHERE h2.inhrelid = ic.oid) AS attached_to
FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid
WHERE i.indrelid = 'public."OBS_20261222"'::regclass ORDER BY 1;
-- d. The DATASTREAMS triggers on the new partition are clones from the parent
SELECT tgname, tgparentid <> 0 AS is_clone FROM pg_trigger
WHERE NOT tgisinternal AND tgrelid = 'public."OBS_20261222"'::regclass ORDER BY 1;
-- e. Those triggers still move DATASTREAMS forward
SELECT count(*) FILTER (WHERE "PHENOMENON_TIME_END" > now() - interval '1 hour') AS ds_fresh_1h,
       count(*) FILTER (WHERE "PHENOMENON_TIME_END" >= '2026-12-22')            AS ds_since_boundary
FROM "DATASTREAMS";
-- f. "Latest value" reads walk the partitions newest-first by index, no Seq Scan on any
--    OBSERVATIONS partition (the InitPlan's Seq Scan on DATASTREAMS, ~21k rows, is expected)
EXPLAIN SELECT "ID" FROM "OBSERVATIONS"
WHERE "DATASTREAM_ID" = (SELECT "ID" FROM "DATASTREAMS"
                         ORDER BY "PHENOMENON_TIME_END" DESC NULLS LAST LIMIT 1)
ORDER BY "PHENOMENON_TIME_START" DESC LIMIT 1;
SQL

ssh -i ~/.ssh/id_hetzner root@49.12.222.122 '
  echo "no-partition errors: $(docker logs --since 2026-12-21T23:55:00Z frost-frost-db-1 2>&1 | grep -c "no partition of relation")"
  docker logs --since 2026-12-21T23:55:00Z frost-frost-db-1 2>&1 | grep -E "ERROR|FATAL|PANIC" \
    | sed -E "s/^[0-9-]+ [0-9:.]+ UTC \[[0-9]+\] //" | cut -c1-140 | sort | uniq -c | sort -rn | head
  echo "frost-server SQL errors: $(docker logs --since 2026-12-21T23:55:00Z frost-frost-server-1 2>&1 | grep -cE "PSQLException|no partition|transaction is aborted")"
  df -B1 / | tail -1'
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 'bash -s' <<'EOF'
L=$(docker logs --since 2026-12-22T00:00:00Z geo-insights-connector-1 2>&1)
echo "push failures: $(printf '%s\n' "$L" | grep -cE 'CreateObservations (HTTP [0-9]+|response errors)|Batch request to .* returned|Circuit open(ed)? for|observations accepted')"
echo "DLQ bytes: $(docker exec geo-insights-connector-1 sh -c 'wc -c < /app/data/failed_observations.jsonl')"
EOF
```

The connector check matches the push path's own log messages
(`app/services/sensorthings_client.py`, `app/frost/http_client.py`), not the word "frost": a
whole batch that FROST refuses logs `CreateObservations HTTP …`, per-entry refusals inside a 201
log `CreateObservations response errors …`, and `… observations accepted` is only logged when a
batch was partly accepted. Per-entry refusals are **not** written to the DLQ, so a DLQ of 0 alone
does not prove a clean push.

Want:

- **a.** Six partitions. `OBS_OLD` ends and `OBS_20261222` starts at exactly
  `2026-12-22 00:00:00+00`. The session time zone is UTC, so `+00` is what you should see.
- **b.** `secs` about 60 (if it is much shorter, a timeout cut the sample short). `new_60s`
  above zero and `old_60s` at or near zero. The average is ~5.2 rows a second, but a 60 s
  sample can be many times that when it catches a poll burst (5,531 on 12-22 15:0xZ). A few
  rows into `OBS_OLD` are fine: a late reading or a DLQ replay with a time before the boundary
  belongs there. **`new_60s = 0` while `old_60s` grows is a stop:** the bounds are wrong.
- **c.** Three indexes, all valid and ready: `_pkey`, `_FEATURE_ID_idx`, and
  `_DATASTREAM_ID_PHENOMENON_TIME_START_idx` with `attached_to = OBS_DS_PHENTIME`. A missing or
  invalid one is repaired with `CREATE INDEX CONCURRENTLY` **on the partition**. That is a write
  and needs the owner.
- **d.** Three triggers, all `is_clone = t`.
- **e.** Thousands of datastreams fresh in the last hour.
- **f.** An `Append` of `Index Scan`s, `OBS_FUTURE` first and `OBS_OLD` last, using
  `OBS_OLD_DS_PHENTIME`. **A `Seq Scan` on `OBS_OLD` is a stop.** A scan of that table is what
  filled the disk on 2026-12-12.
- **Logs.** `no-partition errors: 0`. That message means FROST rejected a whole
  CreateObservations batch. The ERROR summary shows only one line, and it is expected:
  `canceling statement due to statement timeout` at ~09:09Z, from this check's own first run.
  Anything else there is a finding. `frost-server SQL errors: 0`, `push failures: 0` and
  `DLQ bytes: 0`.

**First run, 2026-12-22 09:08–09:12Z, all clean:**

| Check | Result |
|---|---|
| a | Six partitions, boundary at `2026-12-22 00:00:00+00` on both sides |
| b | 170,510 rows in `OBS_20261222` after 9 h (~5.2/s), 59 MB with indexes, autoanalyzed 08:33Z. Sample: 84 rows into the new partition, 0 into `OBS_OLD`. The sample ran ~20 s, not 60: that first run had a 20 s statement timeout, fixed above |
| c | `_pkey` 3.8 MB, `_FEATURE_ID_idx` 1.5 MB, time index 6.8 MB and attached; all valid |
| d | Three clones (and `OBS_OLD`'s three are clones too) |
| e | 6,217 datastreams fresh in the last hour, 10,271 written since the boundary |
| f | Ordered `Append` of index scans, `OBS_OLD_DS_PHENTIME` last, no `Seq Scan` on any `OBSERVATIONS` partition (a Seq Scan on `DATASTREAMS` inside the InitPlan is the query's own and expected) |
| Logs | 0 no-partition errors. The only database ERROR since 00:00Z was that first run's own statement timeout at ~09:09Z. frost-server SQL errors 0. Connector push failures 0 (no partial batches), DLQ 0 bytes |

**What this does to the disk figures.** At ~5 rows a second the new partition grows by about
**0.16 GB a day** with indexes. That is one partition, not the whole database: WAL, other
tables, logs and autovacuum add to it. The design doc's whole-database estimate, scaled to
today's insert rate, is 0.20–0.25 GB a day. The intro's 0.50 GB a day was measured while SC
noise was still on and the Docker logs had no cap.

Free space here always means the `Avail` column of `df -B1 /`, in decimal bytes, which is what
`server_health.py`'s 6 GB floor (6e9 B) measures. The 12-16 baseline in
[`lasting-sensor-storage.md`](../../docs/designs/lasting-sensor-storage.md) was
9,817,964,544 B. On 12-22 at 09:12Z it was **13,733,744,640 B**: free space *rose* by ~3.9 GB in
six days because of one-off cleanups (among them the 0.83 GB uncapped FROST log the 12-21
recreate dropped). Those six days give no rate. The rate comes from this 09:12Z reading and
the §3.0 reading tomorrow: 24 hours, straddling exactly one 02:15Z log cleanup, which deletes
Tomcat logs from ~12-16 (before SC noise went off). So report the 24 h figure *and* the size
that cleanup deleted, separately (§3.0 item 0 records both). The 15:00 reading is a sanity
check only: six hours is noise, and it includes intraday log growth the cleanup removes.

Headroom to the floor is 13.73e9 − 6e9 = **7.73e9 B**. It reaches the floor exactly on
2027-01-26 (the earliest `OBS_OLD` can go) at **~0.22 GB a day**:

| Rate | Floor reached |
|---|---|
| 0.16 GB/day | ~2027-02-08 |
| 0.20 GB/day | ~2027-01-30 |
| 0.25 GB/day | ~2027-01-22 |

So the disk alone may or may not force this window: it depends on which side of 0.22 the
measured rate falls. And getting rid of `OBS_OLD` on 01-26 is not a free drop: what is kept of
it has to be copied out first (copy-and-swap), and that needs free space *before* anything is
released. The other reason in
[`lasting-sensor-storage.md`](../../docs/designs/lasting-sensor-storage.md) stands either way:
3.9 GB of RAM and no swap, serving a 53 GB database. **Whether to keep 12-23 is the owner's call;
this paragraph does not move it.**

Noise you will see and can ignore: `/connector/freshness` returns 503 because `kafka`,
`levellog` and `meet_je_stad` are stale (the TGV producer has been silent since 11-27, the
Levellog credentials are dead, and Meet je Stad discovers zero sensors). There are also
hundreds of `AsyncAPIClient GET /Datastreams(N)/Observations ... failed` retries an hour. Those
are reads from RIVM's Samen Meten server, not our FROST, and 12-21 afternoon had more of them
(555 at 15:00Z) than today.

### Pre-check results, 2026-12-22 15:01–15:08Z

All read-only. Go/no-go items are 1–7; 8–10 are the baseline to compare against after the
window.

| # | Check | Result | Verdict |
|---|---|---|---|
| 1 | Hosts | Server 2 up since 2026-11-11 13:12 on kernel `7.0.0-30-generic`, so no reboot since §2.7. Server 1 up 75 days. `uptime` said "3 users" with `who` empty: `loginctl` shows the `frost-db-tunnel` SSH session from server 1 (since 06:36Z), a 12-16 session whose leader has exited, and the pre-check itself. The reboot clears all three | pass |
| 2 | §2.1 backups | Journal since 12-20, all six tags: `ok full 2.8G in 708s` (12-20), `ok meta 1.9M` on 12-20/21/22, `ok restored` 12-21 04:10Z (DATASTREAMS=21096), `ok pushed` 05:30Z on 12-20/21/22. No FAIL, WARN or SKIP. One full on disk (`frost-full-20261220T034001Z.dump`) plus 10 metas, although the 12-20 line said "2 kept": the 12-21 03:20Z meta run pruned the 12-15 full (the `stale_dumps` bug, §2.1). Nothing was deleted by hand. Server 1 `Avail` 21,044,183,040 B, so tomorrow's full (needs 4 + 3 GiB) has room | pass |
| 3 | §2.2 idle | No vacuum, analyze or index build running, no invalid index. **The autoanalyze deadline above is gone:** it ran on 12-20 15:03:48Z, and `OBS_OLD` stopped taking rows at 00:00Z, so it won't come due again. It sits at `n_mod_since_analyze` 630,297 against a threshold of 11.35 M, and `n_ins_since_vacuum` 10.65 M against 22.70 M (both from `pg_class.reltuples` 113,511,312, read at 15:16Z). Autovacuum on the 98 MB new partition runs every few hours; that is routine and cheap. Anti-wraparound autovacuum: database `age(datfrozenxid)` 118.8 M of the 200 M `autovacuum_freeze_max_age`, 321 xids a minute (one 60 s sample, which agrees with the ~5.2 rows/s average; ~0.46 M a day), so ~176 days away. Multixacts: `mxid_age` 30.3 M (database and `OBS_OLD`) of 400 M | pass |
| 4 | §2.3 clients | 8 idle JDBC sessions from `frost-frost-server-1` (172.18.0.3) and this psql. No session from the tunnel at that instant (on-demand connection not verified). 0 prepared transactions, 0 replication slots, 0 idle in transaction, 0 transactions over 5 min | pass |
| 5 | §2.6 soak | All four containers `max-file:3 max-size:10m`, `frost-db` StopTimeout 600, RestartCount 0, started 18:02:53–18:03:20Z on 12-21, healthy. Compose file last written 18:02:18Z. `docker compose up -d --no-build --dry-run` would recreate nothing | pass |
| 6 | §2.7 soak | `apt-daily` and `apt-daily-upgrade` masked and inactive. No apt run is possible. In the window only harmless jobs run: `sysstat-collect` every 10 min, `server-health` every 15 min, and after boot the boot-relative timers (`systemd-tmpfiles-clean` at +15 min). `man-db` is at 03:59Z, `update-notifier-download` at 13:28Z. Docker is the `docker-ce` deb, not a snap. GRUB `TIMEOUT=10`, `STYLE=menu`, `grub.cfg` has `set timeout=10` twice. `journalctl -k --since 2026-12-21`: 0 OOM or killed-process lines | pass |
| 7 | §2.8 again, run verbatim from this runbook | a–f as in the first run: bounds exact, `secs` 60, `old_60s` 0, `new_60s` **5,531**, indexes valid and attached, three trigger clones, 6,223 datastreams fresh, ordered index `Append` with no Seq Scan on any partition. Logs: no-partition 0, frost-server SQL errors 0, push failures 0, DLQ 0 B. The ERROR summary had two lines, both from these checks, confirmed by timestamp: `09:09:37Z canceling statement due to statement timeout` (`SELECT pg_sleep(60)`), and `15:01:44Z column reference "relname" is ambiguous` (the step-3 stats query, before its fix). The plan wanted only the first, so this pass is a waived deviation | pass |
| 8 | Disk, sanity only | `Avail` 13,669,429,248 B at 15:04Z, down 64.3 MB from 09:12Z in 5.9 h (~0.26 GB a day, of which the new partition was 39 MiB: 59 → 98 MiB). Six hours is too short to trust; the rate that counts is 09:12Z → §3.0 | note |
| 9 | Connector baseline | DLQ 0 B. Freshness 503 for the known three (`kafka`, `levellog`, `meet_je_stad`). Source ages: `ohnics` 292 s, `luchtmeetnet` 1,291 s, `sensor_community` 56 s, `samen_meten` 125 s, `knmi` 221 s, `bro_groundwater` 12,571 s (hourly poll, sparse upstream). The last 5 incidents (13:58–15:01Z) were all `kafka.stall` and `meet_je_stad.discovery_empty`. Env, exact keys only: `FROST_CB_COOLDOWN_SECONDS=1800`, `FAILED_REPLAY_ENABLED=true`, the other breaker and replay keys unset (code defaults). Connector RestartCount 0, started 2026-12-21T11:27:45Z. Checkout on server 1 at `15478a7` (#86). Webhook active, tunnel active | baseline |
| 10 | Public surface | v1.1 401, v2.0 401, `mcp.geo-insights.nl/health` 200 | baseline |

Four things learned on the way, none of them a stop:

- **`new_60s` of 5,531 is a burst, not a rate.** The partition averages ~5.2 rows a second
  (283,861 rows in 15.1 h), and a 60 s sample that lands on a source's poll cycle sees many times
  that. In §5 use the `n_tup_ins` delta over 30 min or more, never a 60 s sample.
- **Monitoring restarts itself every 8 hours.** Root's crontab on server 1 has
  `0 */8 * * * … docker compose restart monitoring`, so it restarts at 08:00Z, before the window,
  and at 16:00Z. Its 08:00Z StartedAt is that cron, not a deploy. It does not touch the connector.
- **The connector's running image can't be compared to `:latest`.** The running container's
  image record (`a83b61fc…`) no longer resolves on the host, so it can't be diffed against
  `:latest` (`cc0afe69…`, config `743754cb`, created 12-21 11:27:35Z, nine seconds before the
  container was; the container's `com.docker.compose.image` label is a third digest, `d687ddb5…`).
  Where `cc0afe69` came from is unknown. It is very likely the same build, but a recreate would
  be the first run of `:latest`. Another reason for the merge freeze in §3.
- **Server 1 accepts SSH passwords.** `sshd -T` shows `passwordauthentication yes` and
  `permitrootlogin prohibit-password`. The `unix_chkpwd ... (root)` failures at 08:00Z are
  internet brute-force attempts on root (refused, since root takes keys only), not the
  monitoring cron. Not a window issue; turning password auth off is the owner's call, after
  the window.

Platform staging is now `geo-insights-api-52` / `-web-52` (redeployed 12-22 10:03Z by other
work). That doesn't affect this window.

---

## 3. The window

Timings below are measured or bounded, not guesses. Keep a second SSH session open the whole
time, and keep the Hetzner Console tab open. It shows the boot messages and the GRUB menu; it
is not a login (next paragraph).

**The console is watch-only.** `passwd -S root` on server 2 prints `root L`: root's password is
locked, and there are no other login users (checked 2026-12-22). So the console's VNC screen
shows boot messages but nobody can log in there. If SSH does not come back after the rescale,
the way in is the **Rescue System** (console → *Rescue*, then reboot into it, which gives a
one-off root password and SSH), not the console login. Setting a root password beforehand is a
write and the owner's call. **Owner's decision, record before 09:00Z:** ________. If a password
is set, §8 must lock it again (`passwd -l root`).

**Merge freeze on connector `main` from the start of 3.0 until §4.7 passes and the DLQ is 0.**
The GitHub webhook on server 1 runs `deploy.sh` on every push to `main`. A docs-only merge
built from cache and left the connector running on 12-21 20:00Z, but a code merge recreates it,
and a recreate mid-window throws away the breaker state and any DLQ lines not yet flushed. Write
down before 3.0: the connector's `StartedAt` and `RestartCount`, and
`git -C /opt/geo-insights/sensorthings-testbed-connector rev-parse HEAD` on server 1
(`/opt/geo-insights` itself is not a git checkout). After §4.7 they must be unchanged.

The pre-check edits to this runbook are a docs-only change: `.dockerignore` excludes `*.md`
and the Dockerfile copies only `app/`, `scripts/`, `config/` and `entity_configs/`, so merging
them does not recreate the connector. Still: merge that PR **before 08:30Z or after the DLQ is
0**, and if it merges before, take the HEAD reading again just before 3.0.

**Everything up to and including 3.3 is reversible.** Through 3.2 you can bring the stack back
with `docker compose start frost-db frost-server mcp caddy`; after 3.3 you can power the server
on from the console and do the same. From **3.4** — the moment you confirm the rescale — there
is no way back except a restore (§7.3). Abort cleanly rather than improvise.

### 3.0 Confirm the target is actually buyable (~2 min, stack still up)

Do this **before anything stops.** D1 established that the console is the only authority on the
current type, and that every CPX and CX type read *"currently unavailable"* on the public
pricing pages at the time of writing — that is per-location stock, and fsn1-dc14 is not
guaranteed.

**0. First, the disk reading the rate depends on.** Once §3.4 grows the disk (and the ext4
reserve with it), this reading cannot be taken again:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'bash -s' <<'EOF'
date -u; df -B1 / | tail -1
journalctl -t frost-log-cleanup --since 2026-12-23 --no-pager
docker exec frost-frost-server-1 du -sb /usr/local/tomcat/logs
docker exec -i frost-frost-db-1 psql -X -U sensorthings -d sensorthings -At -c \
  "SELECT n_tup_ins, round(n_tup_ins / extract(epoch FROM now() - '2026-12-22 00:00Z'::timestamptz), 2) AS rows_per_s
   FROM pg_stat_user_tables WHERE relname = 'OBS_20261222'"
EOF
```

GB/day = (13,733,744,640 − `Avail`) / hours since 2026-12-22 09:12Z × 24. Give the owner that
figure, the "deleted" size from the 02:15Z cleanup line separately, and `rows_per_s`. This is a
record, not a gate: the window goes ahead whatever it says.

Then open the server in the Hetzner Cloud Console → *Rescale* and check, with everything
still running:

1. the current type is what D1 expects: **CX22** (read 12-21);
2. the 160 GB target (CPX32, or CPX31 / CX43) is **selectable**, not greyed out;
3. the dialog offers *increasing* the disk, not only "keep your current disk size".

If any of the three fails, **stop here and reschedule.** Nothing has been touched and nothing
needs undoing. The alternative — discovering it in §3.4 with the host already powered off — is
an outage for nothing.

### 3.1 Fresh backup first (~12 min)

Take it **on server 1**, pulling. Never dump onto server 2: it has ~13.7 GB free and a local
dump is how the 2026-12-12 outage started.

Run it detached, not in a foreground SSH session: the last full (12-20) took **708 s, about
12 minutes**, and a connection that drops mid-dump leaves you guessing whether it finished.
With a 09:00Z start, 3.2 begins around **09:15Z**.

```bash
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 \
  'systemd-run --unit=frost-backup-window --collect /usr/local/sbin/frost-backup full'
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 'journalctl -t frost-backup --since "-20m" --no-pager | tail -5'
```

**Do not proceed until this run's last journal line starts with `ok full`.** Expect
`ok full 2.8G in ~700s, NG free before, 2 kept`. The dump holds an open REPEATABLE READ
transaction on server 2 for its whole run — **let it finish completely before step 3.2.**
Optionally push it offsite too (`/usr/local/sbin/frost-offsite`; ~73 s for 5.4 GiB on 12-16,
the repo was 8.2 GiB on 12-22).

**If it fails, stop and fix it.** `frost-backup` prunes old fulls down to `KEEP_FULL-1`
*before* it writes the new one. On 2026-12-22 there is only **one** full on server 1,
`frost-full-20261220T034001Z.dump` (2,973,256,008 B); the 12-15 one is already gone. So the
prune removes nothing, and a failed run leaves you with the 12-20 full and the restic copy:
one deep, two days old, which is not the depth to start an irreversible change on.

### 3.2 Stop the stack, cleanly (~2 min)

This is the step that can hurt. **Until 2026-12-21 18:02Z** there was no `stop_grace_period`
in `/opt/frost/docker-compose.yml` and `.Config.StopTimeout` was nil, so a plain
`docker compose stop` gave Postgres **10 seconds** before SIGKILL. §2.6 fixed that: `frost-db`
now has `stop_grace_period: 10m` and StopTimeout 600 (checked 12-22). The commands below still
pass `-t 600` explicitly, so they do not depend on it. The container's
`StopSignal` is **SIGINT**, which is Postgres's *fast* shutdown — the right signal, the wrong
budget. The shutdown checkpoint flushes whatever is dirty, unthrottled; the six
`checkpoint complete` lines before this was written ranged **2,970–14,304 buffers (~23–112 MB)**.
Ten seconds is probably enough most of the time, and definitely not guaranteed.

**Make that checkpoint nearly free first.** One manual checkpoint immediately before the stop
leaves the shutdown one almost nothing to do:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -c "CHECKPOINT;"'
```

If §2.6 was done, `frost-db` already carries `stop_grace_period: 10m` and the `-t` flags below
are belt-and-braces. If it was skipped, they are the whole protection.

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && \
  docker compose stop -t 60 caddy mcp frost-server && \
  docker compose stop -t 600 frost-db'
```

Writers and readers first, then the database with a generous grace. Then **verify, do not
assume**:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker logs --tail 20 frost-frost-db-1; docker inspect -f "{{.State.Status}} {{.State.ExitCode}}" frost-frost-db-1'
```

**You must see `database system is shut down` and `exited 0`.** If you do not: start it again
(`docker compose start frost-db`), let recovery finish, `CHECKPOINT;`, and stop it again with a
longer `-t`. **If the second attempt is still not clean, do not halt the host.** Bring the
stack up, verify it is healthy, and reschedule. PostgreSQL does recover from a SIGKILL — it did
on 2026-12-12 — but a rescale window is not where you find that out, and nothing up to this
point is irreversible.

Two things never to do here:

- **Not** `docker exec … pg_ctl -m fast stop`. PID 1 exiting trips `restart: unless-stopped`
  and the container comes straight back.
- **Not** `docker compose down`. It removes the containers and puts `-v` one keystroke away
  from the 53 GB volume.

### 3.3 Halt the host (~1 min)

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'shutdown -h now'
```

Use the OS. **Do not use the console's "Power off"** — that is an immediate hard cut. Even an
OS poweroff is only a fallback here: `docker.service` has no `--shutdown-timeout`, so dockerd's
default **15 s shared across all four containers** would apply, which is why 3.2 stops them
by hand first.

The SSH session dies mid-command; that is the expected output, not an error. **Watch the
console until the server reads `off` before you open the rescale dialog** — a rescale started
against a host that is still shutting down is a hard cut by another name.

### 3.4 Rescale in the console (~5–10 min)

**Open the VNC console first, before you confirm the rescale,** so the 10 s GRUB menu and the
boot messages are on screen when the host powers on (§3.6, §3.9).

Server → **Rescale**. Confirm the current type matches what D1 found (**CPX22**, corrected
12-23), pick **CPX32**, and
choose the option that **increases the disk** — not "keep your current disk size". In the 12-23
console that option is a checkbox, **"CPU and RAM only", ticked by default**: untick it, and the
SSD column for CPX32 changes from 80 GB to 160 GB. Ticked, every row shows 80 GB.

The console does the power cycle. Wait for the server to show as running.

> **Trap, straight from Hetzner's docs:** *"You have to manually resize the partition via
> `Rescue System` after the `Rescale` has been completed."* In practice this image grows it
> itself — see 3.5 — but plan for both.

Still UNKNOWN from the docs and worth reading off the dialog as you go: whether rescale
requires the server to be powered off (it is, either way), and the exact wording of the steps.
The IP does **not** change: a rescale keeps the server and its IPs
(49.12.222.122 / `2a01:4f8:c016:9485::1`), so DNS for `frost.geo-insights.nl` and
`mcp.geo-insights.nl` needs no edit. Confirm under *Networking* if you want certainty.

### 3.5 Grow the partition — verify, don't assume (~1 min)

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'lsblk; df -h /'
```

**Expected:** `sda1` about 150 GiB, `df -h /` about 150G. It should already have happened:
`/etc/cloud/cloud.cfg.d/90-hetznercloud.cfg` overrides the module list with
`- [ growpart, always ]` and `- [ resizefs, always ]`, so both run on **every** boot, not only
the first; `growpart` and `resize2fs 1.47.2` are installed; cloud-init is enabled with
`DataSourceHetzner` and status `done`; `sda1` is the **last** partition with only the 33-sector
GPT backup header after it; and the 2026-11-11 boot logged
`config-growpart: SUCCESS`, `Resizing / (ext4) using resize2fs /dev/sda1`,
`Resized root filesystem (type=ext4, val=True)`.

The caveat: 2026-11-11 **is** the latest boot — the host has been up 42 days on 12-23 — and that run
had nothing to grow. (The evidence is in `/var/log/cloud-init.log.1`, rotated since.) So it
proves the mechanics fire on every boot, not that they have ever grown a real partition here.
Verify, don't assume.

**If `/` is still about 75G, do it by hand.** Both work online on a mounted ext4 root:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'growpart /dev/sda 1 && resize2fs /dev/sda1 && df -h /'
```

Note the space: `growpart /dev/sda 1`, device and partition number separately. **Do not touch
`sda14` (BIOS boot) or `sda15` (EFI).** `/etc/fstab` mounts by UUID, so nothing is tied to a
device name. If that fails too, the Rescue System is the documented fallback.

**Do not start the stack until `df -h /` shows the bigger filesystem.** With
`restart: unless-stopped` on all four services, a still-tight disk reproduces exactly the
restart storm already on record: `RestartCount=1406` with
`FATAL: could not write lock file "postmaster.pid": No space left on device`, once a minute
from 2026-12-12 23:58 to 2026-12-13 00:36.

### 3.6 The boot itself

Two things change under you on this first boot, and both are expected:

- **A kernel that has never run on this host.** `/var/run/reboot-required` has been set since
  2026-12-10; the host has run `7.0.0-30-generic` for 42 days; `linux-image-7.0.0-48-generic`
  is installed and `GRUB_DEFAULT=0` will pick it (since §2.7 the menu shows for 10 s first). New `libc6` and
  `dbus` come with it. Ubuntu 26.04 is young, so treat `-48` as untested here. The `-30` kernel
  stays in GRUB's *Advanced options* — but **only if §2.7 made the menu visible**. With the
  stock `GRUB_TIMEOUT=0` / `GRUB_TIMEOUT_STYLE=hidden` no menu is ever drawn and that fallback
  does not exist.
- **The containers do not come back by themselves.** `restart: unless-stopped` means an
  **explicitly stopped** container stays stopped across a dockerd restart. After step 3.2 all
  four are flagged user-stopped. **You must bring them up (3.8), or FROST stays down with no
  error anywhere.** This is the silent-outage trap in this runbook.

### 3.7 Confirm the compose changes are still in place (~1 min)

The two changes — capped json logs and `stop_grace_period: 10m` on `frost-db` — should already
be live from **§2.6**, applied days ago and proven with a recreate. All that is left here is to
confirm the file is what you expect before bringing anything up:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose config -q && echo COMPOSE_OK'
```

**Do not edit compose now.** If §2.6 was skipped, skip it here too and make the change on an
ordinary afternoon afterwards: a typo in a freshly rebooted, half-verified stack is a second
failure stacked on the first, and the `stop_grace_period` it would add protects a stop that has
already happened.

### 3.8 Start the stack (~2–4 min to HTTPS)

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose up -d --no-build'
```

`--no-build` is deliberate: if an image is missing, the `mcp` service fails loudly instead of
rebuilding mid-window (§2.6). A `server-health` run between boot and this step mails
"container not running". That is expected (§2.4).

**Never `--build`.** The `mcp` service is built locally from
`/opt/frost/sensorthings-testbed-connector`; a rebuild needs network and disk and has no place
in this window. Plain `up -d` reuses the existing local image and recreates only what the
config hash changed.

**`up -d` blocks here, and it can leave the stack half-up.** `mcp` waits on `frost-server`
being *healthy* and `caddy` waits on both, so compose holds the foreground until those gates
pass. If a gate times out, compose aborts with `dependency failed to start` and **never creates
`mcp` or `caddy`**, leaving `frost-db` and `frost-server` running — at which point every
per-container check in §4.3–4.5 passes while HTTPS stays dark. Ctrl-C leaves the same half-up
state with no error message at all. Let it run, and gate on the count:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'cd /opt/frost && docker compose ps -a'
```

**Four containers, all `running`.** Anything `created`, `exited` or missing means a gate
failed; fix the blocker and re-run `docker compose up -d --no-build` rather than starting services by
hand.

Watch the database come back first:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'docker logs --tail 30 frost-frost-db-1'
```

If the shutdown in 3.2 was clean there is no recovery to do. If there is, it is fast — measured
on this exact box on 2026-12-13: `redo starts at DB/A5991BC0` → `redo done … elapsed: 1.21 s`
for ~318 MB of WAL, `ready to accept connections` 2.4 s after process start, bounded by
`max_wal_size=1GB`. **If the database seems to hang for minutes, the cause is something else —
the disk not grown, the volume not mounted. A second power cycle makes it worse.**

**Then be patient about HTTPS — but less patient than this page first claimed.** Caddy depends
on *both* `frost-server` healthy **and** `mcp` healthy; `mcp` depends on `frost-server` healthy.
A healthcheck's `retries` bounds how long a *failing* container takes to be declared unhealthy;
it adds nothing to how long a *healthy* one takes to pass. `frost-server` has
`start_period 60s, interval 10s`, so its first real check is at 60 s and it passes on that one
— the D3 restart measured **21 s to healthy**, and Tomcat's own log says
`Server startup in [7766] ms`. `mcp` then has `start_period 30s, interval 60s`.

**Expect `frost.geo-insights.nl` to answer roughly 1.5–2 minutes after `up -d` on a good
boot**, with PostgreSQL opening 53 GB on a cold cache as the long pole, not FROST deploying its
webapp. The four-minute rule still holds in the other direction: **if `frost-server` is not
healthy four minutes in, stop waiting and go to §7.**

### 3.9 The escalation clock

Fixed triggers, so nobody spends twenty minutes hoping:

| Symptom | Wait | Then |
|---|---|---|
| Server not `running` in the console after the rescale | 15 min | Open a Hetzner support ticket. **Do not power-cycle again.** |
| Server `running`, but SSH does not answer | 5 min | Read the VNC screen. Before 3.8 the stack is stopped and Postgres shut down cleanly in 3.2, so a console **Ctrl+Alt+Del** or **Reset** to pick *Advanced options* → `7.0.0-30-generic` is safe: the one exception to "do not power-cycle". If `-30` fails too: Rescue System (console → *Rescue*), then a Hetzner ticket |
| `docker compose up -d` has not returned | 10 min | Don't Ctrl-C. Use the second session: `docker compose ps -a`, then §7 |
| `frost-server` not `healthy` | 4 min | §7.2 |
| `/` still ~75G after boot | 0 min | §7.1, stack stays stopped |
| Database not accepting connections | 5 min | §7.2 — check `dmesg -T \| tail -40` for an OOM kill first |

**"Done" means §4.1–4.6 pass. "Finished" means §4.7 passes *and* the connector's DLQ is back at
0** (§5), which is an hour or so later. Say which one you mean when you tell people.

### 3.10 What happened on 2026-12-23

**Done and finished. CPX22 → CPX32 (4 vCPU, 7.7 GiB RAM, 160 GB), FROST unreachable for under
4 minutes**, far inside the ~30 min planned.

| Step | Time (UTC) / measured |
|---|---|
| §3.0 item 0 | 09:22Z: `Avail` 13,497,303,040 B → **0.235 GB/day** over 24.2 h from 12-22 09:12Z; the 02:15Z cleanup deleted 0 files; Tomcat logs 76,240,268 B; `OBS_20261222` 629,334 rows, **5.24 rows/s**. At that rate the 6 GB floor would have come ~2027-01-24, before `OBS_OLD` can go |
| §3.0 console | Page read **CPX22**, CPX32 selectable, 160 GB once "CPU and RAM only" was unticked |
| Merge-freeze baseline | Connector started 2026-12-21T11:27:45Z, RestartCount 0, HEAD `15478a7`, DLQ 0 |
| §3.1 backup | 09:22:58–09:35:01Z, `ok full 2.9G in 722s, 19G free before, 2 kept` (3,008,500,238 B); offsite `ok pushed` 09:35:59Z in 32 s, repo 10.96 GiB |
| §3.2 stop | `CHECKPOINT` 09:36:08Z (0.09 s), stack stopped 09:36:19Z, shutdown checkpoint 11 buffers, `database system is shut down`, `frost-db` exit 0 (`frost-server` 143 = SIGTERM, normal) |
| §3.3 halt | `shutdown -h now` 09:36:27Z; SSH gone by 09:37Z |
| §3.4 rescale | Owner, console; server back on and SSH answering at 09:39:28Z |
| §3.5 disk | **Grown by cloud-init on its own**: `sda1` 152.3G, `df` 160,921,083,904 B with **90,914,328,576 B free**. No `growpart` by hand |
| §3.6 boot | Kernel **`7.0.0-48-generic`** booted fine; no GRUB intervention; `reboot-required` cleared |
| §3.8 start | `up -d --no-build` 09:39:38 → 09:39:58Z (20 s): db healthy, frost-server healthy (Tomcat 6.3 s), mcp healthy, caddy up. Postgres: `was shut down at 09:36:19`, no recovery |
| §4.1–4.6 | Four containers, log caps in force, Liquibase lock `f`, 130 changesets 0 NULL md5, six partitions, 0 invalid indexes, six valid time-index leaves (`OBS_OLD_DS_PHENTIME` 6,077 MB), 0 OOM, `stats_reset` NULL |
| §4.7 | v1.1 401, v2.0 401, MCP 200; `frost-db-tunnel` reconnected 09:39:01Z |
| §5 connector | Untouched (same StartedAt, RestartCount 0, HEAD `15478a7`). Only **121 DLQ lines (82 kB)**, no `circuit_open`; replay at 09:42:57Z: 121 replayed, 0 dropped, 0 remaining; 0 push errors since 09:36Z |

FROST unreachable: ~09:36:10 → 09:39:58Z. Finished (DLQ 0): 09:42:57Z.

**A Liquibase failure on every boot, not new and not harmful.** On start FROST logs
`Migration failed for changeset pluginprojects/sta1/liquibase/foreignKeys.xml::2024-07-29-fk_USER_ROLES_ROLE_NAME::generated`
(`violates foreign key constraint "fk_USER_ROLES_ROLE_NAME"`). `ROLES` is empty while
`USER_ROLES` has 10 rows (admin 1, read 3, create 2, update 2, delete 2), so that foreign key can
never be added. The same failure is in the 12-21 18:03Z boot and in the pre-recreate log kept in
`/root/compose-recreate-20261221/` (the 12-16 restart), so D3's "Run: 0 in every pass" missed
it. Liquibase rolls the changeset back, releases the lock and FROST starts; basic auth reads
`USER_ROLES` and works (401 anonymous). A fix would insert the five role names into `ROLES` so
the changeset applies on the next boot; that is a write, the owner's call, and not urgent.

**Fixed 2026-12-23 (owner OK).** Cause: an upstream ordering bug. `pluginprojects/sta1/liquibase/tables.xml`
includes `foreignKeys.xml` before `data.xml`, and `data.xml`'s first changeset (`ROLES-data-1`,
`insert into "ROLES" ... select distinct "ROLE_NAME" ... from "USER_ROLES"`) exists for exactly
this case but never got to run. Because Liquibase stops a changelog at its first failure, five
more FKs (`USER_PROJECT_ROLE` x3, `ACTUATOR_PROJECTS` x2) and `ROLES-data-3/-4` were stuck behind it.
- 11:28Z: a dry run of all ten pending changesets in one rolled-back transaction applied cleanly
  (`ACTUATOR_PROJECTS` 0 rows, so no orphans); then only `ROLES-data-1` was committed, verbatim
  (`ROLES` = admin, create, delete, read, update; `USER_ROLES` unchanged at 10).
- 11:41:14Z `docker restart frost-frost-server-1`, healthy after 17 s. Liquibase ran the ten:
  `databasechangelog` **130 -> 140** (fk #11-#16 and data-3/-4 `EXECUTED`, data-1/-2 `MARK_RAN`),
  lock `f`, no migration failure. Connector: 502s during the restart, every push succeeded on
  retry, 0 DLQ lines, no circuit open.
- The FKs are `ON DELETE CASCADE`. **Never `DELETE` from `ROLES`**: it would delete the matching
  `USER_ROLES` rows and break basic auth for the connector.
- Not a problem: every boot also logs Tomcat `SEVERE ... Unable to create directory for
  deployment` and, on stop, `checkThreadLocalMapForLeaks` SEVERE lines. Both are in every boot of
  this image.

**The `docker-ce` warning in §1 was wrong for this host.** `50unattended-upgrades` allows only
Ubuntu origins (`${distro_id}:${distro_codename}` and `-security`, plus ESM); the Docker packages
come from `download.docker.com`, so unattended-upgrades never installs them. Docker upgrades
here are manual.

---

## 4. Verification

Work down the list. Do not tell anyone it is done until §4.7.

**4.1 — The disk actually grew.**
```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'df -h /; lsblk'
```
Expect roughly 150G total with ~89 GB free (~13.7 GB before + ~75 GB new, after the larger ext4
reserve). At 0.16–0.5 GB/day that is months of room, well past the 2027-01-26 `OBS_OLD` drop.

**4.2 — All four containers are up and healthy.** Use `compose ps -a`, not `docker ps`: a
container the dependency gate never created does not appear in `docker ps` at all, and its
absence reads as "nothing wrong" (§3.8).
```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'cd /opt/frost && docker compose ps -a; docker inspect -f "{{.Name}} {{.HostConfig.LogConfig}}" $(docker ps -q)'
```
**Count four lines** — `frost-caddy-1`, `frost-frost-server-1`, `frost-frost-db-1`,
`frost-mcp-1` — all `running`, with `frost-db`, `frost-server` and `mcp` `(healthy)`. Caddy has
no healthcheck of its own, so §4.7 is what proves it. The second command confirms the §2.6 log
cap is in force: `{json-file map[max-file:3 max-size:10m]}`.

**4.3 — FROST started cleanly and Liquibase ran no DDL.**
```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 'docker logs --tail 120 frost-frost-server-1'
```
Look for a normal Tomcat startup and **no** `liquibase` ERROR. Then confirm the lock is not
stuck — this is the specific failure mode D3 warns about:
```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -At -f -' <<'SQL'
SELECT id, locked, lockedby, lockgranted FROM databasechangeloglock;
SELECT count(*) AS changesets FROM databasechangelog;
SQL
```
Want `locked = f` and `changesets = 140` (130 before the 2026-12-23 ROLES fix, §3.10). **If `locked = t` and FROST is not starting, stop and
read §7.2 — clearing that lock is a write and needs the owner.**

**4.4 — The schema survived.** Catalog only. **Never `count(*)` on `OBSERVATIONS` or any
partition** — a scan is what filled the disk on 2026-12-12.
```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -f -' <<'SQL'
SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) AS bounds
FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'public."OBSERVATIONS"'::regclass ORDER BY 1;
SELECT count(*) FILTER (WHERE NOT indisvalid) AS invalid_indexes FROM pg_index;
SQL
```
Expect the six partitions — `OBS_OLD` (MINVALUE → 2026-12-22), the four weekly ones, and
`OBS_FUTURE` (2027-01-19 → MAXVALUE) — and `invalid_indexes = 0`. The range is gap-free with
open-ended partitions at both ends, so no insert can fail with
*"no partition of relation found"*.

**4.5 — The hand-made index is still there.** FROST's Liquibase never creates `OBS_DS_PHENTIME`,
and the connector's restart seeding, the platform's latest values and monitoring's reads all
depend on it.

> **Do not run `obs_ds_phentime.sql` or `check_obs_ds_phentime.sql` here.** Both predate the
> 2026-12-15 partitioning. The parent `OBS_DS_PHENTIME` is now a *partitioned* index — 0 bytes,
> null scan count, and `pg_get_indexdef` returns the `ON ONLY` form — so the checker's
> definition comparison raises on a perfectly healthy index, and its repair path
> (`CREATE INDEX CONCURRENTLY`, or a `DROP INDEX` on the parent) is either rejected outright on
> a partitioned table or takes all six leaves with it. The data lives in the leaves.

Check the leaves instead, catalog only:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -f -' <<'SQL'
SELECT c.relname AS partition, ic.relname AS index_name, i.indisvalid, i.indisready,
       pg_size_pretty(pg_relation_size(ic.oid)) AS size
FROM pg_inherits h
JOIN pg_class c  ON c.oid = h.inhrelid
JOIN pg_index i  ON i.indrelid = c.oid
JOIN pg_class ic ON ic.oid = i.indexrelid
WHERE h.inhparent = 'public."OBSERVATIONS"'::regclass
  AND pg_get_indexdef(i.indexrelid) LIKE '%"DATASTREAM_ID"%PHENOMENON_TIME_START%'
ORDER BY 1;
SQL
```

Want **six rows, every one `indisvalid = t` and `indisready = t`**: `OBS_OLD` carrying
`OBS_OLD_DS_PHENTIME` at ~5.9 GB, and the five weekly partitions each with an
`OBS_*_DATASTREAM_ID_PHENOMENON_TIME_START_idx` that stays at 8 kB until it starts receiving
rows. A missing or invalid leaf is repaired with a `CREATE INDEX CONCURRENTLY` **on that
partition**, never on the parent.

**4.6 — Nothing new is eating the disk.** Re-run `df -h /`. During and just after the window,
do not run a `pg_dump` onto server 2, a `VACUUM FULL`, a `REINDEX`, a `docker compose build`,
an image pull or a large `apt` operation. `MIN_FREE_GB` in `server-health` is 6 GB — worth
raising now that the disk is bigger, but that is a separate change, not this window.

**4.7 — The public surface answers.**
```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://frost.geo-insights.nl/FROST-Server/v1.1/
curl -sS -o /dev/null -w '%{http_code}\n' https://mcp.geo-insights.nl/health
```
A `401` from FROST is a pass — `auth_allowAnonymousRead=false`, so an unauthenticated request
*should* be refused. **A `200` is a failure, not a friendlier pass:** it means anonymous read
came back on, and that is a security regression to fix before anyone hears the window is over.
A TLS error usually means Caddy has not finished — its certificates live in the `caddy_data`
volume and survive a recreate, so it should not need to re-issue — but check §4.2 first:
connection-refused on 443 means Caddy was never created at all (§3.8).

Then check the platform and monitoring read paths: the tunnel
(`systemctl status frost-db-tunnel` on server 1) reconnects itself in 10–40 s, but whether the
connection **pools** recover without a restart is UNKNOWN. Load the Monitor live view and see.

---

## 5. What the connector did, and why you leave it alone

Nothing is lost in a 30-minute outage **as long as the connector keeps running and its entity
cache is intact**. Do not restart it, do not redeploy, do not run `deploy.sh` anywhere near
this window.

Live config on server 1 (`/opt/geo-insights/connector.env`): `FROST_CB_COOLDOWN_SECONDS=1800`,
failure threshold at the code default **3**, `FAILED_REPLAY_ENABLED=true`, replay interval 900 s
at 500 lines a pass, DLQ cap 50 MB, DLQ expiry 48 h.

What happens:

1. Pushes start failing. The breaker counts one failure per push **cycle** where nothing was
   sent, so failures accumulate across sources (Ohnics and SC every 5 min, Samen Meten and KNMI
   every 10 min). It should open **within the first 5–10 minutes**.
2. While open, every task goes to the DLQ at `/app/data/failed_observations.jsonl` inside
   `geo-insights-connector-1` (volume `connector_data`) with error `circuit_open`, and no HTTP
   is attempted. High-water marks still advance, so nothing is re-fetched — **the DLQ is the
   only buffer.** It was 0 bytes on 2026-12-16. Ingest measured ~**10 observations/s** that
   morning and **5.2/s** that afternoon, once Sensor.Community noise ingest was switched off
   — both from `n_tup_ins` on `OBS_OLD`, the second over 34 min, so treat the pair as a range
   rather than a trend and re-measure on the day (command below). The DLQ writes one line per
   observation, so expect **9,000–18,000 lines / 3–7 MB per 30 min**, and 18,000–36,000 lines
   / 6–14 MB if the full cooldown runs. Comfortably under the 50 MB cap; well over the
   2,000-line `FAILED_REPLAY_BACKLOG_ALERT`, and only **at or near** the 10 MB `server-health`
   warning rather than clearly past it (§2.4).
3. The cooldown is **not** shortened when the host returns. The breaker goes half-open only
   after a full 1800 s, so direct pushes resume **up to 30 min after FROST is healthy**. One
   failed cycle in half-open re-opens it for another full 1800 s.
4. Replay drains 500 lines a pass — which at 9,000–18,000 lines is **18–36 passes, not five**.
   But it is not 900 s a pass while it is behind: when a pass leaves ≥500 lines waiting, the
   loop drops to **60 s** until it catches up (`drain_fast`, `app/main.py`). So the real tail
   is about **20–40 min of draining**, plus up to 15 min before the first pass. **Expect full
   catch-up somewhere between 45 min and 1.5 h after FROST is back**, with Monitor
   latest-values late until then.

Watch it drain, read-only:

```bash
ssh -i ~/.ssh/id_hetzner root@168.119.181.157 \
  'docker exec geo-insights-connector-1 sh -c "wc -c < /app/data/failed_observations.jsonl"; \
   docker exec geo-insights-connector-1 sh -c "tail -3 /app/data/validation/incidents.jsonl"'
```

Re-measure the ingest rate with a long baseline, never a short sample: poll bursts make a
60 s sample many times the real rate (2026-12-22: 5,531 rows in 60 s against a 5.2/s average).
Before the window, §3.0 item 0 gives `n_tup_ins` of `OBS_20261222` ÷ seconds since
2026-12-22 00:00Z, a ~33 h average. After it, take two readings of the query below at least
30 minutes apart, once the DLQ is 0 (the replay drain inflates anything earlier). The counters
survive a clean shutdown (the 12-21 recreate kept them) and reset only after crash recovery,
so check that `pg_stat_database.stats_reset` did not move:

```bash
ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
  'docker exec -i frost-frost-db-1 psql -U sensorthings -d sensorthings -At -f -' <<'SQL'
SELECT now() AT TIME ZONE 'UTC', sum(n_tup_ins)
FROM pg_stat_user_tables WHERE relname LIKE 'OBS%';
SELECT stats_reset FROM pg_stat_database WHERE datname = 'sensorthings';
SQL
```

You want the DLQ at 0 bytes and a `circuit_close` incident. Pre-existing noise to ignore:
`alert.kafka.stall` every 15–30 min (the TGV producer has been silent upstream since
2026-11-27) and `alert.meet_je_stad.discovery_empty` warnings.

**The one real loss path**, low-likelihood but worth knowing: a brand-new sensor whose
datastream cannot be resolved from the local entity cache while FROST is down is not sent, not
dead-lettered, and its mark does not advance — for a latest-only source that reading is gone.
Existing sensors resolve from `registered_entities.json` (1.9 MB, in the `connector_data`
volume) and are fine. **Never recreate the connector container without that volume**: losing
the entity cache means re-registering everything.

---

## 6. Gap refill — only if the DLQ did not cover it

For a 30-minute window this should be unnecessary. Do it only if the connector was down or
restarted, or the DLQ hit its cap or its 48 h expiry.

**Which sources can be refilled at all:**

| Source | Refillable? |
|---|---|
| Samen Meten | **Yes**, `scripts/catchup_samen_meten.py`. RIVM serves history. |
| KNMI | **Yes**, `scripts/catchup_knmi_luchtmeetnet.py knmi`. The live source reads only the latest 10-min slot, so it does **not** self-heal a gap. |
| Luchtmeetnet | **Yes**, same script. The source itself looks back 3 h and catches up to 24 h. |
| Levellog, BRO | Self-heal, as long as the connector is not restarted. |
| **Ohnics** | **No.** A latest-snapshot API, no history, no script. Only the DLQ can cover it. |
| **Sensor.Community** | **No** script in this repo. With 1800 s storage thinning a 30-min gap costs about one point per datastream. |
| **Meet je Stad** | No script; the source reads only `now-15min`. A gap over 15 min is lost unless the DLQ held it. |
| Kafka TGV | Producer silent upstream since 2026-11-27. No catch-up script: `catchup_kafka_frost.py` was removed on 2026-12-17 (it targeted the retired `sta.wbd-rd.nl` host and the monitoring DB, needed `psycopg2`, which the image does not ship, and carried a database connection string). |

**Procedure.** Wait until the DLQ is at 0 (§5) first, so you are not racing the replay. Then
run each script's **dry run** (the default) with `--start` = window start − 10 min and `--end`
= window end + 1 h, and only pass `--apply --record <file>` if it reports missing hours. All
three compare against what FROST already holds, so they are idempotent, and `--record` gives
you `--revert`.

Run them in a throwaway container of the connector image **without** the `connector_data`
volume — that volume holds the running connector's entity cache and DLQ.

> **Never `docker run --env-file connector.env`.** The quoted JSON in `SENSORTHINGS_BASE_URLS`
> leaks the FROST password into the logs, and the scripts refuse to start on a quoted
> `SENSORTHINGS_*` value. Generate the env with `docker compose config --format json` as the
> docstring of `scripts/catchup_samen_meten.py` (lines 29–40) spells out, `install -m 600` it,
> and remove it afterwards.

Precedent: the 2026-12-12 outage was refilled on 2026-12-13 with KNMI 61,181 + Luchtmeetnet
8,126 + Samen Meten 83,687 readings (commit `9463c3d`, PR #71). Samen Meten is the slow one —
it walks about 3,500 datastreams at concurrency 4; use `--only-datastreams` to cut it.

---

## 7. When it goes wrong

### 7.1 The disk did not grow
`/` still about 75G after boot → run `growpart /dev/sda 1 && resize2fs /dev/sda1` (§3.5). Still
not → boot the **Rescue System** from the console and resize from there, as Hetzner's docs
describe. **Keep the containers stopped until it is fixed.** A tight disk plus
`restart: unless-stopped` is the 1406-restart loop.

### 7.2 FROST will not start
First read `docker logs frost-frost-server-1`. Then check `databasechangeloglock` (§4.3).

- **`locked = t` with FROST crash-looping** — Liquibase died holding the lock. Clearing it is a
  write to the database (`UPDATE databasechangeloglock SET locked = false WHERE id = 1`) and
  **needs the owner's explicit go-ahead**. Afterwards, consider starting it once with both
  auto-update flags at `"false"` (`docker compose up -d --force-recreate frost-server`).
- **Liquibase tried DDL** — that means something about the pinned image changed. Do not fight
  it in the window; stop `frost-server`, leave Postgres up (the database is fine and the data
  is there), and escalate.
- **OOM** — check `dmesg -T | tail -40` for an OOM kill. With the extra RAM this should be gone;
  if it is not, start `frost-db` alone, let it settle, then `frost-server`, then the rest.

### 7.3 Last resort: restore
There is no filesystem rollback and the disk increase cannot be undone. The only path back is
the full that 3.1 produced on 12-23, else `frost-full-20261220T034001Z.dump`, on server 1 at
`/var/backups/frost`, plus the restic copy on the Hetzner Storage Box (repo password only in
`/etc/frost-offsite.conf`, mode 600 — never print it). That costs the data since the dump and
an **unmeasured** amount of time (§2.1). Note that a full restore brings the partition layout
and `OBS_DS_PHENTIME`'s leaves along, but a data-only restore into a FROST-created schema
brings neither — run the leaf check in §4.5 and expect an unpartitioned `OBSERVATIONS`
underneath it.

**A restore into a non-empty target fails in a way that looks worse than it is.** On
2026-12-15 a restore test failed with
`pg_restore: error: could not execute query: ERROR: schema "tiger" already exists` — PostGIS
creates `tiger`, `tiger_data` and `topology`, and restoring a dump taken from a PostGIS
database on top of them collides. The retry 38 s later succeeded and both runs on 2026-12-16
were clean, so that error is **not** a corrupt dump. Under pressure, do not read it as one.
Restore into a genuinely empty data directory, or use `--clean --if-exists`, and verify by row
counts (`DATASTREAMS`, `THINGS`, `SENSORS`) the way `frost-restore-test` does rather than by
`pg_restore` exiting quietly.

`rollback.sql` for the partition switch: use the repo copy,
[`docs/designs/lasting-sensor-storage/rollback.sql`](../../docs/designs/lasting-sensor-storage/rollback.sql).
The container copy is gone since the 12-21 recreate, and the host's `/tmp/rollback.sql` is on
tmpfs, so the reboot in 3.4 deletes it.

---

## 8. Afterwards

- **Put §2.7 back.** The timers are *masked*, so unmask first — `enable` on a masked unit
  fails:

  ```bash
  ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
    'systemctl unmask apt-daily.timer apt-daily-upgrade.timer \
     && systemctl enable --now apt-daily.timer apt-daily-upgrade.timer \
     && systemctl list-timers "apt-daily*" --all --no-pager'
  ssh -i ~/.ssh/id_hetzner root@49.12.222.122 \
    'cp /etc/default/grub.bak-20261221-menu /etc/default/grub && update-grub \
     && grep -nE "^GRUB_TIMEOUT" /etc/default/grub'
  ```

  Want both timers with a `NEXT` time again, and `GRUB_TIMEOUT=0` /
  `GRUB_TIMEOUT_STYLE=hidden`. Restore the GRUB backup only if nothing else changed
  `/etc/default/grub` since 12-21 — `diff` it first. Both reverts are easy to forget, and
  neither announces itself afterwards. Expect `apt-daily-upgrade` to catch up soon after,
  with `docker-ce` in its queue: do the revert at a moment when a dockerd restart is fine.
  **Done 2026-12-23.** GRUB: `diff` against the backup showed only the two §2.7 lines; restored
  ~09:45Z, `update-grub`, `GRUB_TIMEOUT_STYLE=hidden` / `GRUB_TIMEOUT=0`, no `timeout=10` left
  in `grub.cfg`. Timers: `CHECKPOINT`, then unmasked and enabled at 09:43Z; next
  `apt-daily-upgrade` 10:08:40Z, `apt-daily` 19:36:46Z. 61 packages upgradable, but the Docker
  ones are not in unattended-upgrades' origins (§3.10), so no dockerd restart is expected.
  Confirmed by the 10:08:46Z run: "No packages found that can be upgraded unattended", 2.4 s,
  Docker still 29.9.3, all four containers kept their 09:39Z start time, v1.1 401.
- §2.6 stays: the log caps and `stop_grace_period` are permanent, not window-only.
- Raise `MIN_FREE_GB` in `server-health` for server 2 — 6 GB was sized for a 75 GB disk.
- Re-enable the Healthchecks.io check if you paused it, and the platform alert loop if you did.
- Record the new type, the date and the measured timings in
  [`../../docs/designs/lasting-sensor-storage.md`](../../docs/designs/lasting-sensor-storage.md).
- `OBS_OLD` is still droppable from **2027-01-26** (35 days after it stops receiving writes at
  the 2026-12-22 boundary). The rescale buys the room to get there calmly; it does not replace
  that step.
- Separately, and **not** part of this window: PostgreSQL's port 5432 is published on
  `0.0.0.0` (and `[::]`) by docker-proxy, `ufw` is inactive, and whether a Hetzner Cloud
  Firewall is attached is UNKNOWN from the host. It is protected only by the database password.
  A reboot is a natural moment to bind it to `127.0.0.1` — but that would break
  `frost-db-tunnel.service`'s consumers on server 1, so it needs its own plan.
