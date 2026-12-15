# Hetzner VPS Deployment

Runs the sensorthings-testbed-connector and monitoring-module on a single Hetzner CX22 VPS behind Caddy (auto-TLS).

## Quick Start

```bash
# On a fresh Ubuntu 24.04 server (as root):
bash setup-server.sh

# Then as geo user:
cd /opt/geo-insights
nano connector.env    # paste env vars from Render
nano monitoring.env   # paste env vars from Render
docker compose up -d
```

## Files

| File | Purpose |
|------|---------|
| `docker-compose.yml` | Caddy + connector + monitoring |
| `Caddyfile` | Reverse proxy with auto Let's Encrypt |
| `deploy.sh` | Pull + build + restart (webhook or manual) |
| `webhook.py` | GitHub push webhook listener (port 9000) |
| `setup-server.sh` | Initial server provisioning |
| `connector.env` | Connector env vars (not committed) |
| `monitoring.env` | Monitoring env vars (not committed) |
| `frost/` | FROST's database (other server): the index `OBS_DS_PHENTIME`, see below |

## Manual Deploy

```bash
ssh geo@<IP> "cd /opt/geo-insights && ./deploy.sh"
```

## Monitoring

```bash
# Health checks
curl https://connector.geo-insights.nl/health
curl https://monitor.geo-insights.nl/health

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
| `meta` | nightly 03:20 | 1.8 MB | 14 | schema and every table except OBSERVATIONS |
| `full` | Sunday 03:40 | 2.7 GB, 7 min | 2 | the above plus 100 M observations |

`meta` is the one that matters most: it holds the entity graph whose `@iot.id` values the
connector caches and the platform sensor links refer to. Rebuilding that by hand would mean
re-registering every datastream and re-linking every sensor.

**The dumps contain the `USERS` table and FROST stores those passwords in plain text.** Every
file is 600 in a 700 directory; keep it that way wherever a copy goes.

The script refuses to run unless 6 GB stays free on server 1 after the dump, prunes before
writing so the peak stays low, checks the `PGDMP` header, and warns when a dump falls below
half the previous one. Results: `journalctl -t frost-backup`.

Not covered yet: server 1 is a second VPS at the same provider, not true offsite storage, and
there is **no automatic restore test** -- restoring the full dump needs about 52 GB, which
neither host has.

## Calling the connector's write routes

Caddy refuses every request to `connector.geo-insights.nl` that is not a read, because the
connector has no login. Call a write route on the server itself:

```bash
docker exec geo-insights-connector-1 python -c \
  "import requests; print(requests.post('http://127.0.0.1:8010/connector/<route>').text)"
```

# webhook test 2026-10-07T19:47:54Z
# webhook test 2
