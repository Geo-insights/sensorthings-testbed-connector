"""deploy/frost/frost-backup: which dumps a run keeps. Runs the real script against stub ssh/docker/logger/df
in a temp directory, so no network, no docker and nothing written outside tmp_path (which must allow exec)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "frost" / "frost-backup"
PAYLOAD = b"PGDMP" + b"\0" * 4091  # same size as the seeded dumps, so the shrink guard stays quiet

# Skip only off CI: a CI image that lost one of these tools must fail here, not silently stop guarding.
pytestmark = pytest.mark.skipif(
    os.name == "nt"
    or (not os.environ.get("CI") and not all(shutil.which(t) for t in ("bash", "flock", "timeout", "numfmt"))),
    reason="needs bash + util-linux/coreutils (runs in CI and the Linux gate container)",
)


def _stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _setup(tmp_path: Path, n_full: int, n_meta: int) -> tuple[Path, Path, dict[str, str]]:
    dest = tmp_path / "backups"
    dest.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    payload = tmp_path / "payload.dump"
    payload.write_bytes(PAYLOAD)
    # Stands in for the remote pg_dump, and keeps the remote command line for the tests to read.
    _stub(bindir, "ssh", f'printf "%s" "${{@: -1}}" > "{tmp_path / "ssh-command"}"; cat "{payload}"')
    _stub(bindir, "docker", "exit 0")  # stands in for pg_restore --list
    _stub(bindir, "logger", "exit 0")
    _stub(bindir, "df", "echo Avail; echo 999999999999999")  # free-space guard passes on any disk

    src = SCRIPT.read_text()
    for key, value in (("DEST", str(dest)), ("LOCK", str(tmp_path / "lock"))):
        src, n = re.subn(rf"^{key}=.*$", lambda _m, k=key, v=value: f"{k}={shlex.quote(v)}", src, flags=re.M)
        assert n == 1, f"expected exactly one {key}= line in frost-backup, found {n}"
    # Never let a run reach the real backup directory or lock, whatever a later edit to the script does.
    assert "/var/" not in src, "frost-backup names a /var path the test did not redirect"
    script = tmp_path / "frost-backup"
    script.write_text(src)

    # Seed dumps with distinct, strictly increasing mtimes in the past; ls -t orders by them.
    base = time.time() - 100 * 86400
    seeded = [("full", i) for i in range(n_full)] + [("meta", i) for i in range(n_meta)]
    for mode, i in seeded:
        f = dest / f"frost-{mode}-2026110{i // 10}T{i % 10:02d}0000Z.dump"
        f.write_bytes(PAYLOAD)
        t = base + (i if mode == "meta" else i * 7) * 86400
        os.utime(f, (t, t))

    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path)}
    return script, dest, env


def _run(script: Path, mode: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(script), mode], env=env, capture_output=True, text=True, timeout=60)


def _names(dest: Path, mode: str) -> list[str]:
    return sorted(p.name for p in dest.glob(f"frost-{mode}-*.dump"))


def test_meta_run_leaves_the_full_dumps_alone(tmp_path: Path):
    """protects=the weekly full history (KEEP_FULL=2) survives the nightly meta run; fails_when=a meta run
    prunes full dumps too, which until 2026-12-23 cut them to one every night."""
    script, dest, env = _setup(tmp_path, n_full=2, n_meta=14)
    fulls_before = _names(dest, "full")
    metas_before = _names(dest, "meta")

    r = _run(script, "meta", env)

    assert r.returncode == 0, r.stdout + r.stderr
    assert _names(dest, "full") == fulls_before
    metas = _names(dest, "meta")
    assert len(metas) == 14
    assert metas_before[0] not in metas  # the oldest meta made room for the new one
    assert len(set(metas) - set(metas_before)) == 1


def test_full_run_keeps_two_fulls_and_leaves_meta_alone(tmp_path: Path):
    """protects=a full run rotates to exactly KEEP_FULL and never touches meta; fails_when=it prunes the
    other mode or keeps the wrong count of its own."""
    script, dest, env = _setup(tmp_path, n_full=2, n_meta=14)
    fulls_before = _names(dest, "full")
    metas_before = _names(dest, "meta")

    r = _run(script, "full", env)

    assert r.returncode == 0, r.stdout + r.stderr
    assert _names(dest, "meta") == metas_before
    fulls = _names(dest, "full")
    assert len(fulls) == 2
    assert fulls_before[0] not in fulls and fulls_before[1] in fulls


def test_a_week_of_nights_keeps_two_fulls(tmp_path: Path):
    """protects=the steady state of the real cron (meta nightly, full on Sunday) holds 2 fulls and 14 metas;
    fails_when=the rotation drifts below either count over several runs."""
    script, dest, env = _setup(tmp_path, n_full=2, n_meta=14)
    seeded = {m: _names(dest, m) for m in ("full", "meta")}

    for i, mode in enumerate(("meta", "meta", "full", "meta")):
        if i:
            time.sleep(1.1)  # dump names carry a seconds timestamp; keep them distinct
        r = _run(script, mode, env)
        assert r.returncode == 0, r.stdout + r.stderr

    fulls, metas = _names(dest, "full"), _names(dest, "meta")
    assert len(fulls) == 2 and len(metas) == 14
    assert fulls[0] == seeded["full"][1]  # newest seeded full kept, oldest gone
    assert len(set(fulls) - set(seeded["full"])) == 1  # plus the one this week wrote
    assert len(set(metas) - set(seeded["meta"])) == 3  # all three metas this week wrote survive
    assert set(seeded["meta"][:3]).isdisjoint(metas)  # the three oldest made room


def _remote_argv(tmp_path: Path) -> list[str]:
    """The pg_dump command line as the remote shell will split it."""
    return shlex.split((tmp_path / "ssh-command").read_text())


@pytest.mark.parametrize("mode", ["meta", "full"])
def test_dumps_leave_out_the_retention_work_schemas(tmp_path: Path, mode: str):
    """protects=a half-built keeper (obs_stage) never lands in a dump, and a retired slice (obs_retired) never
    lands in the meta dump (up to 53 GB on server 1's disk); the full keeps obs_retired, the way back until the
    drop (plan 6.2); fails_when=an exclusion is dropped, lands in the wrong mode or is mangled by the remote
    shell's quoting."""
    script, _dest, env = _setup(tmp_path, n_full=2, n_meta=14)

    r = _run(script, mode, env)

    assert r.returncode == 0, r.stdout + r.stderr
    argv = _remote_argv(tmp_path)
    assert argv[argv.index("nice"):argv.index("pg_dump") + 1] == ["nice", "-n", "19", "ionice", "-c3", "pg_dump"]
    assert "--exclude-schema=obs_stage" in argv
    assert ("--exclude-schema=obs_retired" in argv) is (mode == "meta")
    expected_table = ['--exclude-table-data-and-children=public."OBSERVATIONS"'] if mode == "meta" else []
    assert [a for a in argv if a.startswith("--exclude-table")] == expected_table
