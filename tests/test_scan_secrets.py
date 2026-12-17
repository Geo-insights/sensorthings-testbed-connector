"""scripts/scan_secrets.py: rules, densification, suppression, ignore file, exit codes.

Every credential here is synthetic and assembled from fragments at run time, so this file
does not trip the scanner it tests. Nothing shells out to git except the one test that
checks a failing git call maps to exit status 2.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from scripts import scan_secrets as ss

PW = "hunter2x"  # synthetic; low entropy on purpose, as the leaked one was


def j(*parts: str) -> str:
    """Join fragments (kept apart in the source so no single line holds a whole credential)."""
    return "".join(parts)


def ids(text: str, path: str = "x.py", **kw: bool) -> list[str]:
    return [f.rule for f in ss.scan_text(path, text, **kw)]


# --------------------------------------------------------------------------- densification


def test_split_literal_dsn_is_found_only_when_densified():
    scheme = "postgresql"
    text = f'DB_URL = (\n    "{scheme}://svc.abc:"\n    "{PW}@db.example.net:5432/app"\n)\n'
    assert ids(text, use_densify=False) == []
    found = ss.scan_text("s.py", text)
    assert [f.rule for f in found] == ["url-credentials"]
    assert found[0].densified is True
    assert found[0].line == 2  # starts in the first literal
    assert PW not in found[0].format()
    assert "<REDACTED>" in found[0].format()
    assert "approximate" in found[0].format()


@pytest.mark.parametrize(
    "template",
    [
        '"{a}" "{b}"',  # adjacent
        '"{a}" + "{b}"',  # plus
        '"{a}" +\n    "{b}"',  # plus across a newline
        "'{a}'\n'{b}'",  # single quotes
        "`{a}` + `{b}`",  # JS template literals
        'f"{a}" f"{b}"',  # f-string prefixes
    ],
)
def test_densify_joins_literal_forms(template: str):
    text = "x = " + template.format(a="mqtt://svc:", b=f"{PW}@broker.example.net")
    assert ids(text, "x.js") == ["url-credentials"]


def test_densify_does_not_join_across_commas_or_code():
    text = f'args = ["mqtt://svc:", "{PW}@broker.example.net"]\n'
    assert ss.densify(text) is None
    assert ids(text) == []


def test_densify_line_mapping_is_exact_outside_joins():
    text = j('a = "x" "y"\n\n\nAPI_', 'KEY = "', PW, '"\n')
    f = ss.scan_text("m.py", text)
    assert [(x.rule, x.line) for x in f] == [("secret-assignment", 4)]


def test_triple_quoted_docstring_is_left_alone():
    text = '"""doc"""\n"""more"""\nx = 1\n'
    assert ss.densify(text) is not None  # joined, but harmless
    assert ids(text) == []


# --------------------------------------------------------------------------- rules

BASIC = base64.b64encode(f"svc:{PW}".encode()).decode()

RULE_SAMPLES: dict[str, tuple[str, str]] = {
    "url-credentials": ("x.py", j("u = 'mysql://svc:", PW, "@db.internal/app'")),
    "curl-user": ("x.sh", j("curl -u svc:", PW, " https://x.internal/api")),
    "pgpassword": ("x.sh", j("PGPASS", "WORD=", PW, " psql -h db")),
    "mysql-pwd": ("x.sh", j("MYSQL_", "PWD=", PW, " mysql -h db")),
    "sshpass": ("x.sh", j("sshpass -p ", PW, " ssh svc@host")),
    "docker-login": ("x.sh", j("docker login -u svc -p ", PW, " registry.internal")),
    "basic-auth-header": ("x.py", j('h = {"Authoriz', 'ation": "Basic ', BASIC, '"}')),
    "pem-private-key": ("k.txt", j("-----BEGIN ", "RSA PRIVATE", " KEY-----")),
    "aws-access-key": ("x.py", j("k = '", "AKI", "A", "ABCDEFGHIJKLMNOP", "'")),
    "slack-token": ("x.py", j("t = '", "xox", "b-1234567890-abcdefghij", "'")),
    "github-token": ("x.py", j("t = '", "gh", "p_", "a" * 36, "'")),
    "stripe-live-key": ("x.py", j("k = '", "sk_", "live_", "a" * 20, "'")),
    "anthropic-key": ("x.py", j("k = '", "sk-", "ant-", "a" * 24, "'")),
    "openai-key": ("x.py", j("k = '", "sk-", "b" * 40, "'")),
    "jwt": ("x.py", j("t = '", "ey", "Jhbgcioi", ".", "abcdefghij", ".", "klmnopqrst", "'")),
    "render-key": ("x.py", j("k = '", "rn", "d_", "a" * 24, "'")),
    "secret-assignment": ("x.py", j("API_", "KEY = '", PW, "'")),
    "secret-assignment-bare": ("c.env", j("DB_PASS", "WORD=", PW)),
}


def test_every_rule_has_a_sample():
    assert set(RULE_SAMPLES) == set(ss.RULE_IDS)


@pytest.mark.parametrize("rule", sorted(RULE_SAMPLES))
def test_each_rule_fires_once_and_redacts(rule: str):
    path, text = RULE_SAMPLES[rule]
    found = ss.scan_text(path, text)
    assert [f.rule for f in found] == [rule]
    assert PW not in found[0].excerpt
    assert BASIC not in found[0].excerpt


def test_bare_assignment_only_in_config_like_files():
    text = RULE_SAMPLES["secret-assignment-bare"][1]
    assert ids(text, "notes.md") == []
    assert ids(text, "app.py") == []


def test_docker_env_flag_is_caught():
    assert ids(j("docker run -e POSTGRES_", "PASSWORD=", PW, " img"), "run.sh") == ["secret-assignment-bare"]


def test_basic_header_without_colon_is_not_a_credential():
    token = base64.b64encode(b"justatokenvalue").decode()
    assert ids(j("Authoriz", "ation: Basic ", token), "x.txt") == []


def test_fragment_building_code_is_not_a_literal_value():
    # `sshpass -p ", pw, "` pairs the wrong quotes; the gap between two literals is not a value.
    assert ids(j('cmd = j("sshpass -p ", pw, " ssh h")')) == []
    assert ids(j('cmd = j("PASS', 'WORD=", pw, " x")')) == []


def test_low_entropy_word_is_still_flagged():
    # No entropy floor: this is exactly what a floor would have hidden.
    assert ids(j("PASS", "WORD = 'letmein1'")) == ["secret-assignment"]


# --------------------------------------------------------------------------- suppression


@pytest.mark.parametrize(
    "value",
    [
        "",  # empty
        "${DB_PASS}",  # shell / compose
        "%(db_pass)s",  # format placeholder
        "{db_pass}",  # template field
        "<password>",
        "xxxxxxxx",
        "********",
        "changeme",
        "your-api-key-here",
        j("***REMOV", "ED***"),
        "REDACTED",
        "an-example-value",
        "dummy-token",
        "fake-token",
        "test-abc123",
    ],
)
def test_placeholder_and_dynamic_values_are_suppressed(value: str):
    assert ids(j("PASS", "WORD = '", value, "'")) == []
    assert ids(j("sshpass -p ", value or "''", " ssh h"), "x.sh") == []


def test_suppression_does_not_swallow_lookalike_words():
    assert ids(j("PASS", "WORD = 'fakery1x'")) == ["secret-assignment"]


def test_credential_url_placeholder_password_is_suppressed():
    assert ids(j("u = 'postgres://svc:", "<password>", "@db.internal/x'")) == []
    assert ids(j("u = 'postgres://svc:", "${PGPASS}", "@db.internal/x'")) == []


def test_no_suppress_reports_placeholders_for_diagnosis():
    text = j("u = 'postgres://svc:", "***REMOV", "ED***", "@db.internal/x'")
    assert ids(text) == []
    assert ids(text, suppress=False) == ["url-credentials"]


# --------------------------------------------------------------------------- ignore file


def write(tmp: Path, name: str, text: str) -> Path:
    p = tmp / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def run_main(tmp: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.chdir(tmp)
    return ss.main(list(args))


def test_exit_codes_clean_and_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    write(tmp_path, "clean.py", "x = 1\n")
    write(tmp_path, "dirty.py", RULE_SAMPLES["secret-assignment"][1] + "\n")
    assert run_main(tmp_path, monkeypatch, "--paths", "clean.py") == 0
    assert run_main(tmp_path, monkeypatch, "--paths", "dirty.py") == 1
    out = capsys.readouterr().out
    assert "dirty.py:1: secret-assignment:" in out
    assert PW not in out


def test_quiet_prints_findings_but_no_summary_or_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    write(tmp_path, "dirty.py", RULE_SAMPLES["secret-assignment"][1] + "\n")
    write(tmp_path, ".secretscanignore", "tree:gone.py:jwt\n")
    assert run_main(tmp_path, monkeypatch, "--quiet", "--paths", "dirty.py") == 1
    cap = capsys.readouterr()
    assert "dirty.py" in cap.out
    assert cap.err == ""


def test_ignore_entry_suppresses_and_stale_entries_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    write(tmp_path, "dirty.py", RULE_SAMPLES["secret-assignment"][1] + "\n")
    write(
        tmp_path,
        ".secretscanignore",
        "# why: synthetic fixture\n"
        "tree:dirty.py:secret-assignment\n"
        "tree:gone.py:secret-assignment\n"  # file no longer exists
        "tree:dirty.py:not-a-rule\n"  # unknown rule
        "nonsense\n"  # malformed
        "tree:dirty.py:jwt\n",  # exists, but nothing matches it
    )
    assert run_main(tmp_path, monkeypatch, "--paths", "dirty.py") == 0
    err = capsys.readouterr().err
    assert "stale entry, 'gone.py' no longer exists" in err
    assert "unknown rule id 'not-a-rule'" in err
    assert "malformed entry" in err
    assert "0 finding(s)" in err


def test_ignore_entry_must_match_rule_and_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    write(tmp_path, "dirty.py", RULE_SAMPLES["secret-assignment"][1] + "\n")
    write(tmp_path, ".secretscanignore", "tree:dirty.py:jwt\ntree:other.py:secret-assignment\n")
    assert run_main(tmp_path, monkeypatch, "--paths", "dirty.py") == 1


def test_load_ignore_rejects_bad_scope(tmp_path: Path):
    p = write(tmp_path, "ig", "main:x.py:jwt\nabc1234:x.py:jwt\n")
    entries, warnings = ss.load_ignore(p)
    assert [e.scope for e in entries] == ["abc1234"]
    assert any("scope must be" in w for w in warnings)


def test_commit_scoped_entry_only_applies_to_that_commit():
    entry = ss.IgnoreEntry("abc1234", "x.py", "jwt", 1)
    f = ss.Finding("x.py", 1, "jwt", "<REDACTED>")
    assert ss._entry_matches(entry, f, "abc1234ffff")
    assert not ss._entry_matches(entry, f, "deadbeef000")
    assert not ss._entry_matches(entry, f, "tree")
    assert not ss._entry_matches(ss.IgnoreEntry("tree", "x.py", "jwt", 1), f, "abc1234ffff")


def test_raw_only_flag_misses_split_literals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    scheme = "postgresql"
    write(tmp_path, "s.py", f'U = ("{scheme}://svc:"\n     "{PW}@db.example.net/x")\n')
    assert run_main(tmp_path, monkeypatch, "--raw-only", "--paths", "s.py") == 0
    assert run_main(tmp_path, monkeypatch, "--paths", "s.py") == 1


def test_git_failure_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    # tmp_path is not a repository, so resolving the commit fails.
    assert run_main(tmp_path, monkeypatch, "--commit", "deadbeef") == 2
    assert "scan_secrets:" in capsys.readouterr().err


def test_binary_and_large_files_are_skipped():
    assert ss._decode(b"abc\0def") is None
    assert ss._decode(b"a" * (ss.MAX_BYTES + 1)) is None
    assert ss._decode(b"ok") == "ok"
