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

## Calling the connector's write routes

Caddy refuses every request to `connector.geo-insights.nl` that is not a read, because the
connector has no login. Call a write route on the server itself:

```bash
docker exec geo-insights-connector-1 python -c \
  "import requests; print(requests.post('http://127.0.0.1:8010/connector/<route>').text)"
```

# webhook test 2026-10-07T19:47:54Z
# webhook test 2
