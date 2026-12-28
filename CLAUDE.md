# SensorThings Testbed Connector

## What this project is
FastAPI service that consumes sensor data from 10 sources and pushes to one or more OGC SensorThings FROST servers. Handles entity registration, observation posting, and multi-target fan-out.

## Relationship to main project
Standalone service that feeds real-time sensor data into FROST servers consumed by the geo-insights-platform, the MCP server and external testbed API users (the legacy monitoring_module / Monitor: retirement decided 2026-12-26, see deploy/README.md). Shares no database with the other services — all state is in local JSON entity caches and Kafka offsets.

## Team
Same as main Geo Insights project:
- Mathis (CEO): full-stack development, product decisions, all coding day-to-day
- Iust Kuipers (CTO): technical lead, architecture owner

## Architecture
- `app/main.py` — FastAPI app with Kafka consumer + polling source loops in background tasks
- `app/config.py` — Settings from env vars, FROST target parsing, datastream map loading
- `app/routes/` — health and connector control endpoints
- `app/services/sensorthings_client.py` — SensorThings entity registration and observation posting
- `app/services/rest_polling_source.py` — Intermediate base class for REST polling sources (error handling, zero-discovery alerting)
- `app/services/polling_source.py` — Abstract base class (PollingSource ABC)
- `app/sta/models.py` — Pydantic models for OGC SensorThings entities (Sensor, Thing, Datastream, Observation, etc.)
- `app/sta/canonical.py` — Canonical datastream enum (36 members) + unit/CF metadata + resolve()
- `app/frost/` — Per-target FROST stack: HTTP client, entity cache, entity manager, circuit breaker, OData field names (`odata_fields.py`), nextLink URL rewriting (`url_rewriter.py`)
- `app/sources/` — Source-specific parsers, normalizers, and entity builders
- `data/` — Persistent entity caches (`registered_entities.json`, `entities_{target}.json`)
- `scripts/` — Utility scripts (catchup, discovery, demo reset)
- `deploy/` — Hetzner deployment of the connector; `deploy/frost/` — what FROST's database needs that FROST-Server does not create (index `OBS_DS_PHENTIME`), and when to put it back

### Data sources (10)
| Source | Type | Module | Poll interval |
|--------|------|--------|---------------|
| TGV Kafka | Avro stream | `app/pipeline/kafka_tgv.py` | Continuous |
| Bridge | MQTT | `app/sources/bridge_source.py` | Continuous |
| Ohnics | REST poll | `app/services/ohnics_source.py` | 300s |
| Levellog | REST poll (OAuth2) | `app/services/levellog_source.py` | 900s |
| Luchtmeetnet | REST poll | `app/services/luchtmeetnet_source.py` | 3600s |
| Sensor.Community | REST poll | `app/services/sensor_community_source.py` | 300s |
| Samen Meten | STA federation | `app/services/samen_meten_source.py` | 600s |
| KNMI weather | REST poll | `app/services/knmi_weather_source.py` | 600s |
| Meet je Stad | REST poll | `app/services/meet_je_stad_source.py` | 900s |
| BRO groundwater | REST poll (multi-step) | `app/services/bro_groundwater_source.py` | 3600s |

All REST polling sources extend `RestPollingSource` and are disabled by default (`*_ENABLED=false`). Each source has a parser in `app/sources/` and a service in `app/services/`.

## Stack
- Python 3.12 (Dockerfile: `python:3.12-slim`)
- FastAPI >=0.115,<1.0
- confluent-kafka[avro] (Kafka consumer with Avro schema registry)
- Pydantic 2.x (SensorThings entity models)
- requests (FROST HTTP client)
- paho-mqtt (MQTT bridge source)
- Deployed on Render (Docker runtime, persistent disk at /app/data)

## Key constraints
- **Multi-target FROST fan-out** — each target server gets its own TargetStack (HTTP client + cache + entity manager)
- **FROST v1.1 + v2.0** — v2.0 payload shaping lives in the `*V2` subclasses in `app/sta/models.py` (there is no v2 adapter; `app/frost/v2_adapter.py` was deleted by 9c9f51b), with annotation names dispatched from `app/frost/odata_fields.py`; v1.1 servers require integer `@iot.id`
- **Dual datastream source (D9)** — `SENSORTHINGS_DATASTREAM_IDS_JSON` env var and `data/registered_entities.json` can both provide mappings; precedence is env var first, then cache
- **Entity caches are persistent** — stored on Render's persistent disk; losing them means re-registering all entities
- **Kafka consumer is single-threaded** — runs in a background thread, decoupled from FROST push via queue
- **Circuit breaker on FROST targets** — unreachable targets are temporarily bypassed, not retried indefinitely
- **Unit + name normalization at the source boundary** — `app/sta/canonical.py` is the single source of truth for observed-property names, UCUM unit symbols, and CF definition URLs. Every source mapper (`app/sources/*`, `app/pipeline/kafka_tgv.py`) resolves raw names through `canonical.resolve()` and reads unit + display name from `.meta`. Upstream units (e.g. Avro payload `unit` field) are logged when they disagree with canonical but never propagated; canonical always wins. Aligns with the backend-side enforcement position in [Geonovum discussion #24](https://github.com/Geonovum/testbed-sensordata-2026/discussions/24).

## Entry points
```bash
# Development
uvicorn app.main:app --host 0.0.0.0 --port 8010 --reload

# Production (Dockerfile CMD)
uvicorn app.main:app --host 0.0.0.0 --port 8010
```

## Verified commands
```bash
# Install what the gate needs: requirements.txt, mcp_server/requirements.txt
# (tests/test_mcp_*), pytest-asyncio and mypy
python -m pip install -r requirements-dev.txt

# Unit tests (1172 tests, ~35s, excludes integration by default)
python -m pytest tests/ -q

# Integration tests (needs Docker: docker compose -f docker-compose.test.yaml up -d)
python -m pytest tests/ -q -m integration

# Lint
python -m ruff check app/ tests/ scripts/ mcp_server/

# Lint auto-fix
python -m ruff check app/ tests/ scripts/ mcp_server/ --fix

# Type-check (mypy over the connector and the MCP server)
python -m mypy app/ mcp_server/

# MCP contract tests only (official MCP client against a real in-process server with fake
# FROST/Supabase; part of the unit run above). Against staging instead:
#   MCP_CONTRACT_URL=https://mcp-staging.geo-insights.nl/mcp MCP_CONTRACT_TOKEN=... python -m pytest tests/mcp_contract
# After an intended change to tools/list, refresh the snapshot and commit it with the change:
#   MCP_UPDATE_SNAPSHOTS=1 python -m pytest tests/mcp_contract
python -m pytest tests/mcp_contract -q
```

CI (`.github/workflows/ci.yml`) runs the same gate plus gitleaks and pip-audit.

### Done-gate (verification gate for any task)
A task is done when **all three** pass with zero errors, in an environment with `requirements-dev.txt` installed:
```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q && python -m ruff check app/ tests/ scripts/ mcp_server/ && python -m mypy app/ mcp_server/
```

## Parallel work
Multiple Claude Code sessions and `isolation: "worktree"` subagents can work on this repo simultaneously. Coordination rules:

1. **Claim before touching.** Before editing any file, add an entry to `TASK_LEDGER.md` with your task name, branch, and the files you will touch.
2. **No overlapping files.** Never edit a file already claimed by another open task. If you need to, coordinate with that task's owner first.
3. **Use worktree isolation for subagents.** Code-writing subagents must use `isolation: "worktree"` so they get their own branch and working copy.
4. **Main session stays on main.** Only the main interactive session works on `main`; all parallel work happens on feature branches.
5. **Run the done-gate before merging.** Every branch must pass `pytest + ruff check` before merging back to main.

## Validation harness (14-day Geonovum SLO test)

`app/services/validation/` instruments the ingest → push path so uptime, per-path latency (batch push ms + age-at-push s), error-rate broken out by taxonomy class, circuit-breaker activity, and DLQ activity can be reported at the end of a multi-day run. Off by default — flip `VALIDATION_HARNESS_ENABLED=true` in Render env vars to enable. When disabled, all hooks are cheap no-ops (zero cost on the ingest hot path).

- **Storage layout** — `data/validation/{events,incidents,snapshots}.jsonl` on the persistent disk. Events + incidents rotate at size caps (defaults 20 MB / 5 MB) with `.1..5` backups. Snapshots is one line per interval (default 5 min); at 5-min for 14 days that's ~4032 lines / ~20 MB.
- **HTTP surface** — `/validation/status` (enabled flag + file sizes), `/validation/summary` (in-memory rollup), `/validation/incidents?limit=N` (recent incidents).
- **Report** — `python scripts/generate_validation_report.py` (optional `--start`/`--end` ISO for windowing) reads the JSONL files and emits `reports/geonovum_14d_validation.md` + `data/validation/metrics.json`.
- **Smoke test** — add a synthetic bad target to `SENSORTHINGS_BASE_URLS` (URL that will never resolve, e.g. `https://smoke-fail.invalid`), let the harness run ~2 h, verify the report shows an uptime dip + circuit_open incident + DLQ growth for that host, then remove the synthetic entry before starting the real 14-day clock. Design memo: `reports/geonovum_14d_validation_deploy_memo.md`.

## Working autonomously
For unattended runs, use a concrete exit condition so the session doesn't run forever.

**Recommended invocation:**
```bash
claude --dangerously-skip-permissions \
  -p "TASK DESCRIPTION. Exit when done-gate passes (pytest + ruff clean)." \
  --max-turns 30
```

**Keep the machine awake (Windows):** a long unattended run dies when the laptop
sleeps mid-task, so wrap it instead of calling `claude` directly:
```powershell
.\scripts\run_autonomous.ps1 -MaxTurns 30 `
  -Prompt "TASK DESCRIPTION. Exit when done-gate passes (pytest + ruff + mypy clean)."
```
`scripts/run_autonomous.ps1` holds a `SetThreadExecutionState` request for as long as
the child session runs and releases it on exit (no admin rights, no leftover state —
the request dies with the process). It blocks only the *idle* sleep timeout: closing
the lid or pressing power still sleeps a Modern Standby laptop, and
battery-critical actions still apply, so plug in for multi-hour runs.
Pass `-KeepDisplayOn` to also hold the screen awake, and `-ExtraArgs` for any other
`claude` flags.

**Rules for autonomous sessions:**
- Always set `--max-turns` (30 is a good default; raise to 50 for larger tasks).
- The task prompt must include the done-gate command and an explicit exit instruction.
- Claim your task in `TASK_LEDGER.md` at the start; mark it done at the end.
- Do not push to remote unless the task prompt explicitly says to.
- On Windows, launch through `scripts/run_autonomous.ps1` so the run survives idle sleep.

## Skills
See ../gi-skills/skills/connector-review/SKILL.md
See ../gi-skills/skills/ogc-check/SKILL.md
See ../gi-skills/skills/security-check/SKILL.md

## Workflow skills
See ../gi-skills/skills/office-hours/SKILL.md
See ../gi-skills/skills/spec/SKILL.md
See ../gi-skills/skills/impact/SKILL.md
See ../gi-skills/skills/plan/SKILL.md
See ../gi-skills/skills/review/SKILL.md
See ../gi-skills/skills/preflight/SKILL.md
See ../gi-skills/skills/ship/SKILL.md
See ../gi-skills/skills/retro/SKILL.md
See ../gi-skills/skills/learn/SKILL.md

## Global workflow skills (gstack)
The following slash commands are available globally via gstack (`~/.claude/skills/gstack/`):
- `/spec` — turn vague intent into a precise, executable spec
- `/plan` — plan implementation strategy before coding
- `/review` — pre-landing PR review
- `/ship` — detect base branch, run tests, review diff, create PR
- `/retro` — weekly engineering retrospective
- `/office-hours` — YC-style office hours
- `/qa` — systematically QA test a web app and fix bugs found
- `/investigate` — systematic debugging with root cause investigation
- `/health` — code quality dashboard
- `/diagram` — generate diagrams from English or Mermaid source
- `/learn` — manage project learnings

## Skill routing

When the user's request matches an available skill, invoke it via the Skill tool. When in doubt, invoke the skill.

Key routing rules:
- Product ideas/brainstorming → invoke /office-hours
- Strategy/scope → invoke /plan-ceo-review
- Architecture → invoke /plan-eng-review
- Design system/plan review → invoke /design-consultation or /plan-design-review
- Full review pipeline → invoke /autoplan
- Bugs/errors → invoke /investigate
- QA/testing site behavior → invoke /qa or /qa-only
- Code review/diff check → invoke /review
- Visual polish → invoke /design-review
- Ship/deploy/PR → invoke /ship or /land-and-deploy
- Save progress → invoke /context-save
- Resume context → invoke /context-restore
- Author a backlog-ready spec/issue → invoke /spec
