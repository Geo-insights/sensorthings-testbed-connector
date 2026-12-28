# G1 checklist: install `frost-partitions`, first top-up (Tue 2027-01-12, 09:30 UTC)

Plan: [`docs/designs/frost-partition-upkeep.md`](../../docs/designs/frost-partition-upkeep.md) §9 gate G1, approved by the owner on 2026-12-23 for this date, **with the owner watching**. Code: main at `ac2e5ba` (PR #91) or later.

G1 installs three things:

1. the `frost-partitions` job and its cron, on server 2;
2. the `partitions` health check (a new `server_health.py`), on server 2;
3. the `frost-backup` change (plan §6.2), on server 1.

The top-up is the only step that writes to the FROST database. It adds six empty weekly slices: `OBS_20270119` to `OBS_20270223`. `OBS_FUTURE` then starts on 2027-03-02.

From a laptop, in Git Bash (not PowerShell: its `curl` is a different program):

```bash
S2='ssh -i ~/.ssh/id_hetzner -o BatchMode=yes -o ServerAliveInterval=15 root@49.12.222.122'   # FROST
S1='ssh -i ~/.ssh/id_hetzner -o BatchMode=yes -o ServerAliveInterval=15 root@168.119.181.157' # connector, backups
```

**Stop rule:** if any step gives something other than what is listed under "expect", stop and read it with the owner. Do not work around it. No step before 4 changes the database (step 2 only pulls the checkout and copies the job into place), so stopping there costs nothing.

## 1. Pre-checks (read-only, from 09:15)

Each step gives its command, then what to expect.

**1a.** `$S2 'date -u'`
Expect Tue 12 Jan 2027, between 06:30 and 16:00 UTC. The job itself refuses 02:45–06:30.

**1b.** `$S2 'df -H /'`
(`-H` counts in GB, as the numbers here do; `-h` would show about 79G for the same space.) Expect about 85 GB free (90.9 GB on 12-23, minus about 0.235 GB a day). Stop below 20 GB, the alert floor.

**1c.** Check both containers:
```bash
$S2 'docker inspect -f "{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.State.StartedAt}}" frost-frost-server-1 frost-frost-db-1'
```
Expect both `running`, the server `healthy`, and both started more than 10 minutes ago. Otherwise the job SKIPs.

**1d.** `curl -sS -o /dev/null -w '%{http_code}\n' https://frost.geo-insights.nl/FROST-Server/v1.1/`
Expect `200`.

**1e.** Last night's backup:
```bash
$S1 'journalctl -t frost-backup --since "2027-01-12 03:00" --no-pager | tail -3'
```
Expect an `ok meta …` line from about 03:20. If it is FAIL or missing, stop: the DDL should follow a good meta dump.

**1f.** Recent health alerts:
```bash
$S2 'journalctl -t server-health --since -2h --no-pager | tail -5'
```
Expect no new problems.

**1g.** Nothing installed yet:
```bash
$S2 'ls -ld /usr/local/sbin/frost-partitions /etc/cron.d/frost-partitions /var/lib/frost-upkeep; grep -c partition_problems /usr/local/sbin/server-health'
```
Expect three "No such file" lines, then `0`. Anything else means someone installed early: read `journalctl -t frost-partitions` and the status file before going on.

**1h.** The checkout:
```bash
$S2 'git -C /opt/frost/sensorthings-testbed-connector status --short; git -C /opt/frost/sensorthings-testbed-connector log -1 --format="%h %ci %s"'
```
Expect no status lines: the checkout is clean, so `pull --ff-only` works.

**1i.** The catalog, read-only (query below). Expect the four weekly slices of today, `OBS_OLD`, and `OBS_FUTURE` from 2027-01-19.

The catalog query (1i, 5a). It reads only `pg_class`; it never touches the rows of `OBSERVATIONS`:

```bash
$S2 'docker exec -i frost-frost-db-1 sh -c '\''exec psql -X -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"'\''' <<'SQL'
select c.relname || '  ' || pg_get_expr(c.relpartbound, c.oid)
from pg_inherits i join pg_class c on c.oid = i.inhrelid
where i.inhparent = 'public."OBSERVATIONS"'::regclass
order by c.relname;
SQL
```

Expected before the top-up (1i):

```
OBS_20261222  FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00')
OBS_20261229  FOR VALUES FROM ('2026-12-29 00:00:00+00') TO ('2027-01-05 00:00:00+00')
OBS_20270105  FOR VALUES FROM ('2027-01-05 00:00:00+00') TO ('2027-01-12 00:00:00+00')
OBS_20270112  FOR VALUES FROM ('2027-01-12 00:00:00+00') TO ('2027-01-19 00:00:00+00')
OBS_FUTURE    FOR VALUES FROM ('2027-01-19 00:00:00+00') TO (MAXVALUE)
OBS_OLD       FOR VALUES FROM (MINVALUE) TO ('2026-12-22 00:00:00+00')
```

The bound text can differ in form, for example the time-zone suffix. What matters is the names and dates.

## 2. Pull and install the job (server 2)

```bash
$S2 'git -C /opt/frost/sensorthings-testbed-connector pull --ff-only && git -C /opt/frost/sensorthings-testbed-connector log -1 --format="%h %ci %s"'
$S2 'git -C /opt/frost/sensorthings-testbed-connector diff --stat ac2e5ba HEAD -- deploy/frost/frost-partitions deploy/frost/frost-partitions.cron deploy/server_health.py'
```

- **Expect:** HEAD is `ac2e5ba` or later; write the hash down.
- **If the `diff --stat` lists anything, read that change before installing.** PR #92 (retention) changes `server_health.py`. Its retention check stays silent until the `geo_retention` schema or a retention status file exists (gate G2), so installing it is fine.

```bash
$S2 'cd /opt/frost/sensorthings-testbed-connector/deploy/frost && install -m 755 frost-partitions /usr/local/sbin/frost-partitions && install -d -m 755 /var/lib/frost-upkeep && ls -l /usr/local/sbin/frost-partitions && ls -A /var/lib/frost-upkeep'
```

**Expect:** the script listed, and the directory empty.

## 3. Dry run (changes nothing)

```bash
$S2 'frost-partitions; echo "exit $?"; ls -A /var/lib/frost-upkeep'
```

Expect exactly one result line, exit 0, and still no status file:

```
frost-partitions: DRYRUN: add OBS_20270119, OBS_20270126, OBS_20270202, OBS_20270209, OBS_20270216, OBS_20270223; OBS_FUTURE from 2027-03-02 (6.6 days ready now, 48.6 after)
exit 0
```

- **The two day counts** depend on the minute (6.6 and 48.6 from 08:24 to 10:48 UTC; they drop by 0.1 every 2.4 hours: 6.5 until 13:12, 6.4 until 15:36, then 6.3). The six names and 2027-03-02 must match exactly.
- **`; would wait: …` at the end** names what makes `--execute` SKIP now:
  - a `pg_dump`;
  - the Liquibase lock;
  - a FROST start under 10 minutes ago.

  Wait until it is gone and run the dry run again.
- **`FAIL: …`, exit 1:** see §9. Nothing has changed.

## 4. The top-up (owner says "go")

Note the UTC time first (call it T). In a second window, follow the job's journal:

```bash
$S2 'journalctl -t frost-partitions -f -n 0'
```

Then start it as its own systemd unit, so it does not depend on the SSH session:

```bash
$S2 'systemd-run --wait --collect -u g1-topup -p SyslogIdentifier=frost-partitions /usr/local/sbin/frost-partitions --execute; echo "exit $?"'
```

Do not start it as `frost-partitions --execute | logger` over ssh. If the session drops, the pipe breaks, and the job dies at its next output line. That can happen right after the commit, and then no status file is written. Under `systemd-run` the output goes to the journal, the same as a cron run.

The first window shows (after the journal prefix):

```
frost-partitions: executing: add OBS_20270119, … OBS_20270223; OBS_FUTURE from 2027-03-02 (6.6 days ready now, 48.6 after)
frost-partitions: try 1: committed in 0.80s
frost-partitions: OK: add OBS_20270119, …
```

The second window shows `Running as unit: g1-topup.service`, a `Finished with result: success` line, and `exit 0`. Without the first window, read it afterwards: `$S2 'journalctl -t frost-partitions --since "-15min" --no-pager'`.

- **How long the lock is held:** under a second. Locally it took 0.56–0.87 s for six weeks under load. While it is held, FROST writes and `GET /Datastreams` wait; the connector sees no error below 3 s.
- **`try 1: failed … SQLSTATE 55P03` (or `40P01`):** a lock was not granted, or the job lost a deadlock. Nothing changed. The job waits 60 s and tries again, up to 10 times (about 10 minutes). **Let it run; do not press Ctrl-C.**
- **If the SSH session drops:** the job runs on under systemd. Reconnect and wait until it is done:

  ```bash
  $S2 'pgrep -ax frost-partitions || echo none'
  ```

  Wait for `none`; while it is still retrying it holds the lock, and a dry run would only SKIP. Then read the journal, and run 5a and 5b. The catalog says what happened. Then run the dry run again (step 3):
  - **`NOOP`:** the top-up committed.
  - **The same six weeks offered:** nothing changed, and you can run step 4 again.
  - **`NOOP` but 5b finds no status file:** run step 4 once more. It NOOPs and writes the file. Do this before step 7, or the new check reports "has never run" every 15 minutes.

## 5. Check the result (read-only)

**5a.** The catalog query of §1.
Expect the same lines as 1i, plus `OBS_20270119` to `OBS_20270223` (one week each). `OBS_FUTURE` is now `FROM ('2027-03-02 …') TO (MAXVALUE)`. Twelve lines.

**5b.** `$S2 'cat /var/lib/frost-upkeep/partitions.json'`
Expect:
- `"result": "OK"` and `"execute": true`;
- `"added"` holding the six names;
- `"ready_until": "2027-03-02T00:00:00+00:00"`;
- `"days_ready"` about 48.6;
- `"tries": 1` (more if locks were retried);
- `first_run` and `last_progress` set.

**5c.** `curl -sS -o /dev/null -w '%{http_code}\n' https://frost.geo-insights.nl/FROST-Server/v1.1/`
Expect `200`.

**5d.** FROST's errors since T (put T minus one minute in `--since`):
```bash
$S2 'docker logs --since 2027-01-12T09:29:00Z frost-frost-server-1 2>&1 | grep -cE "PSQLException|no partition|transaction is aborted"'
```
Expect `0`. A few lines are possible if a FROST write lost a deadlock to the job. FROST then answered 500 and the connector sent the batch again; check 5f.

**5e.** The database's errors since T:
```bash
$S2 'docker logs --since 2027-01-12T09:29:00Z frost-frost-db-1 2>&1 | grep -E "ERROR|FATAL"'
```
Expect nothing, or only the job's own lock timeouts or deadlocks from step 4's retries.

**5f.** `$S1 'server-health connector --dry-run'`
Expect no new problems (retry queue, sources).

The shape of each new slice was asserted inside the transaction before it committed:

- a primary key;
- the `OBS_DS_PHENTIME` leaf index;
- a `FEATURE_ID` index;
- 2 foreign keys;
- 3 triggers;
- no grants of its own;
- the owner;
- no DEFAULT slice.

So an OK means all of that holds.

## 6. Install the cron (server 2)

```bash
$S2 'install -m 644 /opt/frost/sensorthings-testbed-connector/deploy/frost/frost-partitions.cron /etc/cron.d/frost-partitions && cat /etc/cron.d/frost-partitions'
```

**Expect:** a `PATH=` line and `30 9 * * * root /usr/local/sbin/frost-partitions --execute 2>&1 | logger -t frost-partitions`.

**From now on it runs daily at 09:30 UTC:**
- On most days: NOOP.
- **Tue 01-19 09:30:** it adds `OBS_20270302` to `OBS_20270330` (five weeks) on its own, with no one watching; `OBS_FUTURE` then starts 2027-04-06. That is the agreed design (D8). The owner may choose to watch that run too.

## 7. Install the `partitions` health check (server 2)

Only now, after the first `--execute`. Installed earlier, it would say "has never run" every 15 minutes.

First compare, then run the new copy from the checkout, and install only if it says `ok`:

```bash
$S2 'diff /usr/local/sbin/server-health /opt/frost/sensorthings-testbed-connector/deploy/server_health.py'
$S2 'python3 /opt/frost/sensorthings-testbed-connector/deploy/server_health.py frost --dry-run; echo "exit $?"'
```

- **The `diff`:** expect PR #91's partition hunks. If PR #87 (the 20 GB floor, the offsite check) is not installed yet, its hunks show too; the copy saved on 12-23 still had the 6 GB floor. Anything else: stop and read it.
- **The dry run:** expect exactly `ok` and `exit 0`. The script prints one line: `ok`, or every problem joined by `; `. A `--dry-run` does not ping Healthchecks.io. It runs one `max("ID")` on `OBSERVATIONS`, an index read the installed copy already runs every 15 minutes.

Then install it, keeping the old copy:

```bash
$S2 'cp -p /usr/local/sbin/server-health /usr/local/sbin/server-health.pre-g1 && install -m 755 /opt/frost/sensorthings-testbed-connector/deploy/server_health.py /usr/local/sbin/server-health && echo installed'
```

- The existing `/etc/cron.d/server-health` line and `/etc/server-health.url` stay as they are. Do not print the URL file.
- **Server 1 needs no new `server-health` for G1.** The `partitions` check runs only in the `frost` role.

## 8. Install the `frost-backup` change (server 1)

The change adds `--exclude-schema=obs_stage` to both modes, and `--exclude-schema=obs_retired` to `meta` (plan §6.2). Neither schema exists before G2, and pg_dump accepts an exclude pattern that matches nothing. So the dumps stay the same until Part B runs.

```bash
$S1 'git -C /opt/geo-insights/sensorthings-testbed-connector log -1 --format="%h %ci %s"'
$S1 'pgrep -ax frost-backup || echo none'
$S1 'diff /usr/local/sbin/frost-backup /opt/geo-insights/sensorthings-testbed-connector/deploy/frost/frost-backup'
```

- **The server-1 checkout** should be `ac2e5ba` or later. The webhook pulls it on every merge to main. If it is older, stop and ask; do not pull by hand.
- **`pgrep` should print `none`**, meaning no backup is running. (`pgrep -x` matches the program name only; `pgrep -f` would also match the ssh command line itself.)
- **The `diff`** should show exactly `118a119,125` followed by seven `>` lines: a five-line comment ("A pattern that matches no schema …"), `excl="$excl --exclude-schema=obs_stage"` and `[ "$mode" = meta ] && excl="$excl --exclude-schema=obs_retired"`. If it shows anything else, the installed copy has drifted: stop and read it.

```bash
$S1 'bash -n /opt/geo-insights/sensorthings-testbed-connector/deploy/frost/frost-backup && install -m 755 /opt/geo-insights/sensorthings-testbed-connector/deploy/frost/frost-backup /usr/local/sbin/frost-backup && echo installed'
```

**Do not run `frost-backup` by hand to test it.** A run prunes old dumps in `/var/backups/frost`. The nightly 03:20 run is the test (§10).

## 9. If a step ends differently

| Message | What it means | What to do |
|---|---|---|
| `FAIL: unexpected partition layout: …` | The catalog is not what the job expects: a gap, two MAXVALUE slices, a DEFAULT slice, a name off the 7-day grid. Nothing changed. | Stop. Compare with 1i. No cron. |
| `FAIL: OBS_FUTURE holds rows: nothing changed; see plan 3.4 (manual)` | Before 01-19, rows dated in the future: a sensor clock bug. | List them, read-only: `select "ID", "DATASTREAM_ID", "PHENOMENON_TIME_START" from only public."OBS_FUTURE" limit 20;`. The owner decides whether to move or delete them. Then rerun from step 3. |
| `FAIL: top-up not committed after 1 tries, nothing changed: …`, for example `shape check failed`, `OBS_FUTURE no longer has the bounds …` or `OBS_FUTURE holds rows: stop, see plan 3.4` | The SQL raised an error that is not a lock problem, so the job did not retry. The transaction was rolled back. | Stop. No cron, no step 7. Read the message with the owner. |
| `FAIL: top-up not committed after 10 tries, nothing changed: …` | Locks were not granted in 10 tries 60 s apart. The message names the holder. | Find out what held the lock (FROST load, a long query, autovacuum). Rerun step 4 later the same day, never during 02:45–06:30. |
| `FAIL: … ended unclearly …` or `the check afterwards failed` | psql or docker ended without a clear answer. | 5a decides. If the six weeks are there, it committed; the next run (or a dry run) reports NOOP. If not, nothing changed; rerun step 4. |
| `SKIP: …` | pg_dump running, Liquibase lock, FROST started under 10 minutes ago, or another upkeep job holds `/var/lock/frost-upkeep.lock`. | Wait and rerun step 4. |
| `FAIL: cannot read the catalog` / `pre-checks could not run` | docker or psql failed before anything was done. | Check 1c, then rerun. |

There is nothing to undo after an OK. The new slices are empty and FROST does not notice them until their week begins. **Do not drop them.**

## 10. Afterwards

**Wed 01-13, after 09:30: the first cron run.**
```bash
$S2 'journalctl -t frost-partitions --since "2027-01-13" --no-pager'
```
Expect `NOOP: 47.6 days ready (top-up below 42)`.

**Wed 01-13: the first meta dump after the `frost-backup` change.**
```bash
$S1 'journalctl -t frost-backup --since "2027-01-13 03:00" --no-pager | tail -3'
```
Expect `ok meta …`, about the size of the previous nights, a little larger with six more empty tables. No WARN, no FAIL.

**Wed 01-13: the meta dump holds the new slices.** This reads the archive's table of contents only, in a container with no network:
```bash
$S1 'f=$(ls -1t /var/backups/frost/frost-meta-*.dump | head -1); docker run --rm --name g1-toc-check --network none -v "$f":/dump:ro postgis/postgis:16-3.4-alpine pg_restore --list /dump | grep -oE "OBS_2027[0-9]{4}" | sort -u'
```
Expect eight names: `OBS_20270105`, `OBS_20270112`, and the six new ones.

**Sun 01-17, after 03:55: the first full dump after the change.**
```bash
$S1 'journalctl -t frost-backup --since "2027-01-17 03:30" --no-pager | tail -3'
```
Expect `ok full …`, about the size of the previous Sunday.

**Mon 01-18, after 04:30: the restore test.**
```bash
$S1 'journalctl -t frost-restore-test --since "2027-01-18" --no-pager | tail -5'
```
Expect `ok restored frost-meta-… (…h old): …` with non-zero counts.

**Tue 01-19, after 09:30: the first top-up without anyone watching.**
```bash
$S2 'journalctl -t frost-partitions --since "2027-01-19" --no-pager'
```
Expect `OK: add OBS_20270302, OBS_20270309, OBS_20270316, OBS_20270323, OBS_20270330; OBS_FUTURE from 2027-04-06 …`.

## 11. If G1 slips

- **Nothing warns, before 01-19 or after.** The `server-health` on server 2 is the old one until step 7, so it has no partition check. After 01-19 new readings go quietly into `OBS_FUTURE`. The calendar is the only reminder.
- **Do steps 1–8 on any working day up to and including Mon 01-18**, 06:30–16:00 UTC, owner watching (plan §9 fallback). A run on 01-18 still adds the same six weeks (0.6 days ready before it). The job runs exactly the plan §3.3 SQL, plus its checks.
- **Run that SQL by hand only if the job itself is broken.** Use one `psql -X -v ON_ERROR_STOP=1 --single-transaction -f file`, never interactively.
- **Hard limit: Tue 2027-01-19 00:00 UTC.** From then on, new readings land in `OBS_FUTURE`. The job FAILs with "OBS_FUTURE holds rows", and only the manual close of plan §3.4 helps, which is days of work. No reading is lost: the rows are stored, in the wrong place.

## 12. Do not

- **Run `count(*)`, `max()` or any scan on `OBSERVATIONS` or its slices.** Use catalog reads only. Two exceptions: the 20-row `limit` read of `OBS_FUTURE` in §9, and the index-backed `max("ID")` inside `server_health.py` (step 7).
- **Run `frost-backup` by hand** (it prunes `/var/backups/frost`), or delete anything there.
- **Restart, rebuild or `docker compose` anything on server 2.** A FROST restart also makes the job SKIP for 10 minutes.
- **Merge or deploy anything else in the same hour.** A merge to main rebuilds and restarts server 1 through the webhook.
- **Install `frost-retention` or `frost-keeplist-sync`.** Those come at gate G2 and later.
- **Print `/opt/frost/.env`, `/etc/server-health.url`, or any env value.**
- **Work between 02:45 and 06:30 UTC.**
