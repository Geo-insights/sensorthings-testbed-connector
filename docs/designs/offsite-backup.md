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

## Setting up the Storage Box, step by step

Verified against docs.hetzner.com and the restic docs on 2026-12-15. Console labels move around;
where they differ, follow the on-screen flow. The two details that are not guesswork and that break
the setup if missed are **port 23** and the two Console toggles.

### 1. Order the box (Hetzner Console, ~5 min)

BX11, 1 TB, EUR 3.20/month excl. VAT, no minimum term. There is a one-time setup fee; the amount
shows at checkout.

Pick **HEL1 (Finland)** as the location, not FSN1. Both FROST and the connector are in FSN1
(fsn1-dc14), so Germany would put the copy in the same country and arguably the same campus as the
thing it protects. Nothing in Hetzner's documentation says the location can be changed after
purchase — treat it as permanent.

### 2. Turn on the two toggles (Console → the box → settings)

- **SSH support** — off by default. Without it, port 23 refuses you.
- **External Reachability** — off by default. Without it, only machines inside Hetzner's network
  reach the box, and server 1 is not one of them for this purpose.

Both are free.

### 3. Create a sub-account

Scoped to its own subdirectory, **read-write**. Read-only sounds safer and is wrong here: `restic
forget --prune` deletes inside the repository, so a read-only target fails every night.

The sub-account gets its own username and its own hostname, both of the form `uNNNNNN-subN`. Use
those everywhere below — not the main account. The point is that a compromise of server 1 reaches
one directory on the box, not the box.

### 4. Set up SSH on server 1 (168.119.181.157), as root

restic shells out to `ssh` with no terminal attached. It can answer neither a password prompt nor a
host-key prompt, so both have to be dealt with in advance, as root, because cron runs this as root.

```bash
apt-get install -y restic
ssh-keygen -t ed25519 -N '' -f /root/.ssh/id_storagebox

# install-ssh-key APPENDS. Do not scp onto .ssh/authorized_keys -- that replaces what is there.
cat /root/.ssh/id_storagebox.pub \
  | ssh -p23 uNNNNNN-subN@uNNNNNN-subN.your-storagebox.de install-ssh-key

ssh-keyscan -p23 uNNNNNN-subN.your-storagebox.de >> /root/.ssh/known_hosts
ssh -p23 uNNNNNN-subN@uNNNNNN-subN.your-storagebox.de ls   # must succeed, no prompt
```

Then the host alias, which is what makes restic use port 23:

```bash
cat >> /root/.ssh/config <<'EOF'
Host storagebox
    Hostname uNNNNNN-subN.your-storagebox.de
    User uNNNNNN-subN
    Port 23
    IdentityFile /root/.ssh/id_storagebox
    IdentitiesOnly yes
    ServerAliveInterval 60
    ServerAliveCountMax 240
EOF
chmod 600 /root/.ssh/config
```

**Why port 23 and not 22.** A Storage Box answers on both. Port 22 is a restricted SFTP service that
wants keys in RFC4716 format; port 23 is the full SSH/SFTP/rsync/Borg service and wants the ordinary
one-line OpenSSH key. restic's bare `sftp:user@host:path` repository string carries no port and so
goes to 22, where the key we just installed is the wrong format. The alias is the fix — the
`ServerAliveInterval` lines are there because `prune` and `check` can idle long enough to be dropped.

### 5. Install the script and the config

```bash
install -m 755 deploy/frost/frost-offsite /usr/local/sbin/frost-offsite
install -m 600 /dev/null /etc/frost-offsite.conf
```

`/etc/frost-offsite.conf` — the host is the alias from step 4, and `./frost` is relative to the
sub-account's own home, which is the only thing it can reach:

```
export RESTIC_REPOSITORY=sftp:storagebox:./frost
export RESTIC_PASSWORD='<long random string>'
```

Generate the password with `openssl rand -base64 48` and **put a copy somewhere that a compromise of
server 1 cannot read** — a password manager, not a file on the host. It is the only way to decrypt
the repository. A copy that lives only on the machine it protects is not a copy.

### 6. Initialise, run once by hand, then schedule

```bash
set -a; . /etc/frost-offsite.conf; set +a
restic init
/usr/local/sbin/frost-offsite          # first run uploads ~5.5 GB of dumps, expect a while
journalctl -t frost-offsite -n 20
```

Run it a **second** time and check that the two snapshots list the same paths:

```bash
restic snapshots
```

If the paths differ between runs, retention silently stops working — that is what the fixed
`/var/lib/frost-offsite-stage` staging path exists to prevent. Then schedule it:

```bash
printf '%s\n' '# Offsite push of the FROST dumps and connector state' \
  'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
  '30 5 * * * root /usr/local/sbin/frost-offsite 2>&1 | logger -t frost-offsite-cron' \
  > /etc/cron.d/frost-offsite
```

05:30 sits after `frost-backup` (03:20 nightly, 03:40 Sunday full) and after
`frost-restore-test` (04:10 Mondays), so it never races them for I/O.

### 7. Turn on Console snapshots

Separate from restic, and worth having: the BX11 includes 10 automatic plus 10 manual snapshot
slots. Set the automatic schedule to daily. They are managed from the Console under the main
account, so a compromise of server 1 — which holds only the sub-account key — cannot roll them back.
That is the one defence against an attacker who runs `restic forget --prune` with our own
credentials. Ten daily slots means about ten days of rollback: deletion noticed later is still lost.

### 8. Confirm the alarm works

`deploy/server_health.py` warns when `/etc/frost-offsite.conf` exists but
`/var/lib/frost-offsite.last` is missing or older than 30 h. It stays silent while offsite is
unconfigured, so the alarm arms itself the moment step 5 is done. Check a warning mail arrives at
hello@geo-insights.nl if the stamp is stale.

### Still unverified

- Whether the location can be changed after purchase (assume not).
- The exact setup fee and the exact Console labels in steps 2 and 3.
- Hetzner's published host-key fingerprints — `ssh-keyscan` trusts whatever answers. Compare against
  docs.hetzner.com before the first real upload if that matters to you.
- Append-only is **not** available for restic on a Storage Box by any documented means. The Console
  snapshots in step 7 are the substitute, and they are weaker.

## Open questions

- Tier 1 or tier 2, and if tier 2, which provider.
- Does the `sensor_images/` content (~127 MB, citizen-uploaded photos) belong offsite, and does it
  carry personal data obligations that the FROST dumps do not? Samen Meten station coordinates sit
  at people's homes.
- How much history do we actually want offsite? Two weekly fulls locally is a disaster-recovery set,
  not an archive. If the answer is "a year", the `-Z0` plus restic question above decides the cost.
