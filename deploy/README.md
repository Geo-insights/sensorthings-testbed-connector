# Hetzner VPS Deployment

Runs the sensorthings-testbed-connector on a single Hetzner CX22 VPS behind Caddy (auto-TLS).

> `docker-compose.yml`, `Caddyfile`, `deploy.sh`, `webhook.py` and `setup-server.sh` in this folder are a stale copy of the server-1 setup; the live ones are in the geo-insights-platform repo, `infra/hetzner`. `server_health.py` and `frost/` are the live sources of the tools installed by hand on the servers (see Warnings and the frost README): editing them changes nothing on a host until you install them again.
>
> The legacy Monitor (monitor.geo-insights.nl, monitoring_module): retirement decided 2026-12-26; it is gone from this copy, and leaves server 1 with the platform `infra/hetzner` change. Rollout order is in "Retiring the Monitor" below.

## Retiring the Monitor (rollout order)

Retirement was decided 2026-12-26. Order matters:

1. Merge this change. Nothing changes on server 1 yet: the files above are not what it runs.
2. Install `server_health.py` from `main` on server 1, before the container goes away. The installed copy still lists `geo-insights-monitoring-1`, so removing the container first makes Healthchecks.io email a /fail every 15 minutes. Do not install it from an unmerged branch.
   ```bash
   install -m 755 server_health.py /usr/local/sbin/server-health
   server-health connector --dry-run
   ```
   Installing main's version also switches on the offsite-backup check and the FROST-only disk floor.
3. Land and deploy the platform `infra/hetzner` change that drops the `monitoring` service and the `monitor.geo-insights.nl` Caddy block, then reload Caddy and remove the container.
4. Keep `/opt/geo-insights/monitoring.env` and `/opt/geo-insights/.env` on server 1 until the platform deploy scripts stop reading them (`deploy-staging.sh` refuses with MONITORING_URL_MISSING without SUPABASE_URL in `monitoring.env`; `deploy-production.sh` exits 5 when BACKGROUND_WORKERS=on and it is missing, and runs `docker compose ps -q monitoring`). Remove `monitoring.env` only after that platform change is deployed.
5. Host-side leftovers: the root crontab line `0 */8 * * * ... docker compose restart monitoring`; the GitHub webhook on the monitoring_module repo (posts to :9000). Archive the monitoring_module repo, do not delete it: its `migrations/011` and `012` are the only source of the two production pg_cron jobs.
6. After step 3 is live, the owner removes the DNS A record for monitor.geo-insights.nl, and by hand removes `https://monitor.geo-insights.nl/**` and `https://monitor.geo-insights.nl/app/**` from the Supabase Auth redirect allowlist.
7. Later, at a recreate: the dead names `MONITORING_PUSH_URL` and `MONITORING_PUSH_KEY` can leave server-1 `connector.env` (the code no longer reads them).

## Quick Start

```bash
# On a fresh Ubuntu 24.04 server (as root):
bash setup-server.sh

# Then as geo user:
cd /opt/geo-insights
nano connector.env    # paste env vars from Render
docker compose up -d
```

## Files

| File | Purpose |
|------|---------|
| `docker-compose.yml` | Caddy + connector |
| `Caddyfile` | Reverse proxy with auto Let's Encrypt |
| `deploy.sh` | Pull + build + restart (webhook or manual) |
| `webhook.py` | GitHub push webhook listener (port 9000) |
| `setup-server.sh` | Initial server provisioning |
| `connector.env` | Connector env vars (not committed) |
| `frost/` | FROST's database (other server): the index `OBS_DS_PHENTIME`, see below |

## Manual Deploy

```bash
ssh geo@<IP> "cd /opt/geo-insights && ./deploy.sh"
```

## Monitoring

```bash
# Health checks
curl https://connector.geo-insights.nl/health

# Source freshness
curl https://connector.geo-insights.nl/connector/freshness

# Logs
ssh geo@<IP> "cd /opt/geo-insights && docker compose logs -f connector --tail 50"

# Resource usage
ssh geo@<IP> "docker stats --no-stream"
```

## FROST server

FROST (`frost.geo-insights.nl`) and the MCP server run on a second VPS, 49.12.222.122, from
`/opt/frost`, whose compose file is not in this directory. FROST-Server does not create the
index `OBS_DS_PHENTIME` that the connector's restart seeding and the platform's latest values
rely on: after FROST's database is rebuilt, restored or upgraded, check it and build it with
[`frost/`](frost/README.md).

FROST's web server never deletes its request logs (about 0.4 GB a day; with the growing
database they filled the disk on 2026-12-12, so this alone does not keep it free). [`frost/frost-log-cleanup`](frost/frost-log-cleanup) deletes those older than
7 days, daily. To install it again after a rebuild, as root on that server:

```bash
install -m 755 frost-log-cleanup /usr/local/sbin/frost-log-cleanup
printf '%s\n' 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
  '15 2 * * * root /usr/local/sbin/frost-log-cleanup' > /etc/cron.d/frost-log-cleanup
```

## Warnings

[`server_health.py`](server_health.py) runs on both hosts every 15 minutes and pings that server's Healthchecks.io check (period 1 hour,
grace 30 minutes), which emails when a problem is reported or the pings stop. It looks at free disk space and the containers; on the FROST server also
whether new observations arrive, on the connector server also at the retry queue and the sources. The ping URL stays out of the repository:

```bash
install -m 755 server_health.py /usr/local/sbin/server-health
install -m 600 /dev/null /etc/server-health.url   # then put the ping URL in it, one line
server-health frost --dry-run                     # or: connector
echo '*/15 * * * * root /usr/local/sbin/server-health frost 2>&1 | logger -t server-health' > /etc/cron.d/server-health
```

Results: `journalctl -t server-health`. After moving to a bigger disk, raise `MIN_FREE_GB`.

On the FROST server it also runs the `partitions` check:
- the weekly `OBSERVATIONS` slices must reach at least 21 days ahead;
- no slice may lack its primary key or time index, and there is no DEFAULT slice;
- `OBS_FUTURE` holds no rows;
- the database logged no `no partition of relation` in the last 16 minutes;
- the last [`frost-partitions`](frost/README.md#weekly-partitions-frost-partitions) `--execute` run did not FAIL, nor only SKIP since a FAIL, and is less than 50 hours old;
- the job finished a run (OK or NOOP) in the last 74 hours, or, before its first one, within 74 hours of its first `--execute` run; so a job that skips day after day is reported within three days.

Install this version after the first `frost-partitions --execute` run. Installed earlier, it says nothing about the job while `/var/lib/frost-upkeep` does not exist, and "has never run" every 15 minutes once it does. It also reports today's slices, which end on 2027-01-19, from 2026-12-29 on.

On the FROST server it also runs the `retention` check (Sensor.Community retention, plan Part B). It says nothing while neither `/var/lib/frost-upkeep/retention.json` nor the schema `geo_retention` exists. It reads the status file and one catalog query (no scan of `OBSERVATIONS`), and reports:
- the last `frost-retention` run ended FAIL or STOP;
- each FAIL or STOP that no later run of the same week has cleared, one line per week and command (a success on another week does not clear it);
- a swap whose per-source check failed (only SC may go down: run `undo` before the drop), or a swap more than 6 hours old with no per-source check (run `refresh --slice <slice>`);
- a table in `obs_retired` whose `_retired_<YYYYMMDD>` date is more than 15 days ago (a forgotten drop holding disk; the Tuesday cron drops a week by day 15 at 09:45);
- a copy still `copying` 24 hours after it began or still `copied` (waiting for its swap) after 72 hours, a table in `obs_stage` that belongs to no copy under way, or an `_undone_<YYYYMMDD>` table there older than 14 days;
- a `retention_log` trigger on a slice swapped more than 14 days ago, or on a slice with no copy or swap under way.

After gate G8 (`retention_execute=on` in `/etc/frost-upkeep.conf`) it also reports a missing status file, and no finished run (OK or NOOP) for more than 8 days.

On the connector server, where `/etc/cron.d/frost-keeplist-sync` exists, the `keeplist` check reports a keep-list sync whose `/var/lib/frost-keeplist/sync.json` is missing, unreadable, not OK, or more than 36 hours old.

## Backups

The FROST database is dumped **from the connector host, never on the FROST host**: that disk is
the one being protected (87% full on 2026-12-15, see
[`docs/designs/lasting-sensor-storage.md`](../docs/designs/lasting-sensor-storage.md)). The dump
is streamed over SSH and written only on server 1, so server 2 needs no free space for it.

[`frost/frost-backup`](frost/frost-backup) runs on **server 1** (168.119.181.157):

```bash
install -m 755 frost-backup /usr/local/sbin/frost-backup
printf '%s\n' '# FROST database backup, pulled from 49.12.222.122' \
  'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
  '20 3 * * * root /usr/local/sbin/frost-backup meta 2>&1 | logger -t frost-backup-cron' \
  '40 3 * * 0 root /usr/local/sbin/frost-backup full 2>&1 | logger -t frost-backup-cron' > /etc/cron.d/frost-backup
```

| Mode | When | Size | Keeps | Contents |
|------|------|------|-------|----------|
| `meta` | nightly 03:20 | 1.9 MB | 14 | schema and every table except OBSERVATIONS and its partitions |
| `full` | Sunday 03:40 | 2.7 GB, 7 min | 2 | the above plus 100 M observations |

`meta` is the one that matters most: it holds the entity graph whose `@iot.id` values the
connector caches and the platform sensor links refer to. Rebuilding that by hand would mean
re-registering every datastream and re-linking every sensor.

**The dumps contain the `USERS` table and FROST stores those passwords in plain text.** Every
file is 600 in a 700 directory; keep it that way wherever a copy goes.

The script refuses to run unless 4 GB stays free on server 1 (the figure server_health.py already declares for this host) after the dump, prunes before
writing so the peak stays low, checks the `PGDMP` header, and warns when a dump falls below
half the previous one. Results: `journalctl -t frost-backup`.

The space check counts the dumps that are about to be pruned as free, and the prune itself only
happens once that check has passed -- so a tight night never spends a good backup on a run that
then refuses, and never refuses a run that rotation alone would have made room for. A `meta`
dump over 256 MB is rejected outright: at that size the OBSERVATIONS exclusion has stopped
matching what holds the rows, which is what partitioning the table did to it on 2026-12-16.
Each run prunes only its own mode. Until 2026-12-23 every run pruned both, so each nightly
`meta` run cut the full dumps to one and the "Keeps 2" above was really 1.

### Is the backup any good?

A backup nobody has restored is a guess, so [`frost/frost-restore-test`](frost/frost-restore-test)
restores the newest `meta` dump into a throwaway PostgreSQL every Monday and counts what came back.
It also runs on **server 1**:

```bash
install -m 755 frost-restore-test /usr/local/sbin/frost-restore-test
docker pull postgis/postgis:16-3.4-alpine   # once; the test container itself has no network
printf '%s\n' '# Restore test for frost-backup meta dumps' \
  'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
  '10 4 * * 1 root /usr/local/sbin/frost-restore-test 2>&1 | logger -t frost-restore-test-cron' \
  > /etc/cron.d/frost-restore-test
```

It fails -- not warns -- when the newest dump is over 48 h old, when any of DATASTREAMS, THINGS,
SENSORS, OBS_PROPERTIES or LOCATIONS comes back empty, or when OBSERVATIONS has rows (which would
mean `meta` stopped excluding it and every nightly dump is now 2.7 GB). Weekly, not monthly:
`meta` dumps rotate every 14 days, so a monthly test would only ever examine dumps that are
deleted before the next run and no dump on disk would ever have been verified. Last verified run:
20,881 datastreams, 7,617 things, 7,631 sensors, 7,616 locations.

Two details that matter if you change it. The container runs `--network none`, which is what keeps
it away from the production FROST Postgres that this host tunnels to on `172.18.0.1:15432`. And it
restores into a database made from `template0`, because the PostGIS image installs postgis,
topology and the tiger geocoder into its own default database while the dump creates those itself
(`schema "tiger" already exists`).

### Does anyone hear about it?

`frost-backup` and `frost-restore-test` only write to the journal, and their cron lines pipe into
`logger`, so cron has nothing to mail. A silently broken backup is worse than none, because it is
trusted. `backup_problems()` in [`server_health.py`](server_health.py) closes that gap: it reports
a `meta` dump older than 30 h or a `full` dump older than 9 days, which reaches the same
Healthchecks.io check that e-mails about everything else on this host. Reinstall `server-health`
after changing it.

Not covered: server 1 is a second VPS at the same provider, so this survives a disk or host
failure on server 2, not account loss or a datacenter event -- true offsite storage is a separate
decision with a cost. The 2.7 GB `full` dump is still never restore-tested: that needs about
52 GB, which neither host has. Only its archive table of contents is checked, by `frost-backup`
itself, before a dump is accepted.

## Calling the connector's write routes

Caddy refuses every request to `connector.geo-insights.nl` that is not a read, because the
connector has no login. Call a write route on the server itself:

```bash
docker exec geo-insights-connector-1 python -c \
  "import requests; print(requests.post('http://127.0.0.1:8010/connector/<route>').text)"
```

# webhook test 2026-10-07T19:47:54Z
# webhook test 2
