# Offsite backup: what we have, what it misses, what it would cost

Date: 2026-12-15. Status: proposal, nothing ordered. For Mathis and Iust.
Extends [`lasting-sensor-storage.md`](lasting-sensor-storage.md) item 7 ("nightly backup off the
machine with a monthly automatic restore test"), which is now half done.

## Where we stand today

`frost-backup` runs on server 1 and pulls the FROST database from server 2 over SSH, so nothing is
written on the disk being protected. `frost-restore-test` restores the newest `meta` dump into a
throwaway PostgreSQL every Monday and counts what came back. A dump that stops arriving reaches
Healthchecks.io through `server_health.py`, which e-mails.

| What | Where | Size | Kept |
|------|-------|------|------|
| `meta` dump (schema + entity graph) | server 1, `/var/backups/frost` | 1.8 MB | 14 nightly |
| `full` dump (+ 114 M observations) | server 1, `/var/backups/frost` | 2.8 GB | 2 weekly |
| **Total** | | **~5.6 GB** | |

That is a real improvement on "no backup at all", which is where this stood yesterday. It is worth
being precise about what it does and does not survive.

| Failure | Covered? |
|---------|----------|
| FROST's disk fills, Postgres corrupts a table, a bad migration | **Yes** |
| Someone drops the wrong table, or phase 2's table swap goes wrong | **Yes** |
| Server 2 is lost entirely | **Yes** |
| Server 1 is lost entirely | **No** — the backups die with it |
| Hetzner account lost: billing failure, suspension, credential compromise | **No** |
| Falkenstein datacenter event | **No** — both servers are there |

## Two gaps, not one

**1. Everything is in one account, mostly in one building.** Both servers are Hetzner, both in
Falkenstein. A backup on server 1 is a copy on a different disk, not a copy somewhere else.

**2. The connector's own state is not backed up at all.** This is the one I did not expect to find.
`/var/lib/docker/volumes/geo-insights_connector_data/_data` on server 1 holds:

| File | Size | What it is |
|------|------|------------|
| `registered_entities.json` | 1.9 MB | the connector's map of source → FROST `@iot.id` |
| `entities_frost-local.json`, `entities_frost-v2-demo.json` | 0.5 MB | per-target caches |
| `sc_sensor_owners.json`, `knmi_sensor_ids_journal.jsonl` | 0.5 MB | source-side identity journals |
| `sensor_images/`, `validation/` | ~127 MB | uploaded photos, validation-harness JSONL |

`CLAUDE.md` says it plainly: *losing them means re-registering all entities.* So server 1 currently
holds both the only copy of the connector's identity map and the only copy of the FROST backups.
Losing that one host costs more than losing server 2 does. Whatever we decide about offsite, this
volume should be in the backup set — it is 130 MB, and the part that actually matters is under 3 MB.

## What "offsite" could mean

Three tiers, each buying a different failure.

### Tier 1 — Hetzner Storage Box in Finland, ~€3.20/month

A BX11 is 1 TB at EUR 3.20/month excluding VAT, with the storage location selectable as Germany or
Finland. Choosing Finland puts the copy in another country and another datacenter. It speaks SFTP,
rsync-over-SSH, BorgBackup, Restic and rclone natively, allows 100 sub-accounts scoped to a
subdirectory, includes 10 snapshots, has no minimum term and offers a GDPR DPA.

Buys: datacenter and country independence. Does **not** buy: account independence — it is billed to
the same Hetzner account that could be suspended or compromised.

### Tier 2 — a second provider, roughly free at this size

Backblaze B2, Scaleway or similar, via rclone or restic. At ~12 GB (four weekly fulls, thirty
nightly metas, the connector volume) the storage cost is cents per month; B2's first 10 GB is free.

Buys: everything in tier 1 **plus** account independence, which is the failure tier 1 leaves open.
Costs: a second vendor relationship, a second set of credentials to manage, and egress charges on a
real restore.

### Tier 3 — a copy nobody can reach from the internet

An encrypted copy pulled to hardware we hold. Buys protection against a compromise that reaches our
credentials and deletes the backups too, which neither tier above covers. Costs: it only exists if
someone remembers, so in practice it is a quarterly ritual, not a backup.

## The part that is not optional: encryption

**The dumps contain the `USERS` table and FROST stores those passwords in plain text.** On server 1
they are `600` in a `700` directory. The moment a copy leaves our hosts, that regime is gone and we
are handing a credential file to a third party.

So an offsite copy should be encrypted client-side before it leaves, not merely transferred over an
encrypted channel. Restic and BorgBackup both do this and both are supported directly by Storage
Box; `age` into plain SFTP is a simpler alternative with one key to lose.

One detail worth testing rather than assuming: `pg_dump -Z6` output is already compressed, which
largely defeats restic's deduplication between successive full dumps. Dumping with `-Z0` and letting
restic compress and dedup may store many more weekly fulls in the same space, because consecutive
dumps of a mostly append-only database share most of their content. Worth measuring on one week's
pair before choosing a retention depth.

## Recommendation

**Tier 2, via restic, holding both the FROST dumps and the connector volume.** The reasoning:

- The incremental cost over tier 1 is near zero at 12 GB, and it closes the account-loss gap, which
  is the most plausible of the remaining failures — far likelier than a Falkenstein event.
- Restic encrypts client-side, which the plaintext passwords make mandatory rather than nice.
- It should be pulled by a host that is **not** server 1, or pushed with append-only credentials, so
  that compromising server 1 cannot delete the offsite copy. Restic supports append-only repos; this
  is the single most valuable detail in the whole design and is easy to get wrong.

If the second vendor is unwelcome, tier 1 in Finland is a genuine improvement and takes an afternoon.

## What it would take

1. Decide tier 1 or tier 2, and who holds the credentials.
2. Create the target and an append-only credential; store the restic password where a server
   compromise cannot read it.
3. Extend `frost-backup`, or add a sibling, to push `meta` nightly and `full` weekly, plus the
   connector volume.
4. Extend `frost-restore-test` to restore **from the offsite copy** on some cadence. An offsite copy
   that has never been restored is the same guess the local one was until yesterday.
5. Add the offsite copy's age to `backup_problems()` in `server_health.py`, so a silently failing
   push is as audible as a silently failing dump.

Half a day for tier 1, a day for tier 2 with the append-only repo and the restore path.

## Open questions

- Tier 1 or tier 2, and if tier 2, which provider.
- Does the `sensor_images/` content (~127 MB, citizen-uploaded photos) belong offsite, and does it
  carry personal data obligations that the FROST dumps do not? Samen Meten station coordinates sit
  at people's homes.
- How much history do we actually want offsite? Two weekly fulls locally is a disaster-recovery set,
  not an archive. If the answer is "a year", the `-Z0` plus restic question above decides the cost.
