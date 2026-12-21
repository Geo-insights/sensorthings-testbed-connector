"""scripts/scan_secrets.py: rules, densification, suppression, ignore file, exit codes.

Every credential here is synthetic and assembled from fragments at run time, so this file
does not trip the scanner it tests, and nothing here depends on a real commit: the blobs
that held the real leak are unreachable objects that disappear at the next `git gc`.
The only subprocesses are the test that checks a failing git call maps to exit status 2,
and the pre-commit hook tests, which run the hook under `sh` against stub executables.

`test_this_file_does_not_trip_the_scanner` holds that first claim to account: the scanner
now rejoins literals across a comma, so two adjacent fragments in a `j(...)` call read as
one string again. `GAP` goes between them.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import scan_secrets as ss

PW = "hunter2x"  # synthetic; low entropy on purpose, as the leaked one was
GAP = ""  # a non-literal between two fragments: keeps the densified views from rejoining them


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


def test_densify_does_not_join_across_code():
    # A variable between the halves is not a split literal: the value is not in the file.
    text = f'args = ["mqtt://svc:", pw_from_env, "@broker.example.net"]  # {PW[:0]}\n'
    assert ss.densify(text) is None
    assert ss.densify(text, ss._JOINER_COMMA) is None
    assert ids(text) == []


# ------------------------------------------------- gap 9: densification across a comma


def test_comma_separated_literals_are_joined_in_their_own_view():
    """`"".join([...])` splits a DSN exactly as adjacency does, with a comma in the seam."""
    text = f'u = "".join(["postgresql://frost:", "{PW}", "@db.example.org/app"])\n'
    assert ss.densify(text) is None  # the default joiner does not cross a comma
    assert ids(text, use_densify=False) == []
    found = ss.scan_text("s.py", text)
    assert [f.rule for f in found] == ["url-credentials"]
    assert found[0].densified is True
    assert PW not in found[0].format()


@pytest.mark.parametrize(
    "template",
    [
        'u = "".join(["{a}", "{b}"])',  # comma
        'u = f(\n    "{a}",\n    "{b}",\n)',  # comma across a newline
        'u = f(g("{a}"), "{b}")',  # closing paren then comma
    ],
)
def test_comma_view_crosses_comma_bracket_and_paren(template: str):
    text = template.format(a="postgresql://svc:", b=f"{PW}@db.example.org/app") + "\n"
    assert ids(text, "s.py") == ["url-credentials"]


def rule_by_id(rid: str) -> ss.Rule:
    return next(r for r in ss.RULES if r.id == rid)


def test_strict_seam_guard_applies_only_to_the_comma_joined_view():
    # In the comma-joined view the code between two literals is gone, so a value that begins
    # at a separator really is a seam. In raw text it is a password that starts with ')', and
    # rejecting those is what dropped 1 random password in 18.
    m = rule_by_id("secret-assignment").patterns[0].match(j("API_", GAP, "KEY = ')Zq7Mandrake42'"))
    assert m is not None
    assert ss._assign_ok(m, False) is True
    assert ss._assign_ok(m, True) is False


def test_densify_line_mapping_is_exact_outside_joins():
    text = j('a = "x" "y"\n\n\nAPI_', GAP, 'KEY = "', PW, '"\n')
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
    # The flag itself is split, not just the value: gitleaks' curl-auth-user rule reads this
    # file's source in CI and reassembles the curl user flag with its inline credential, even
    # though j() only builds the string at run time. GAP is required, not decorative -- with
    # two adjacent literals instead, our own densification rejoins them and the file trips its
    # own scanner (test_this_file_does_not_trip_the_scanner). Describe the pattern in prose
    # here rather than spelling it out: a literal example in a comment is a finding too.
    "curl-user": ("x.sh", j("curl -", GAP, "u svc:", PW, " https://x.internal/api")),
    "pgpassword": ("x.sh", j("PGPASS", GAP, "WORD=", PW, " psql -h db")),
    "mysql-pwd": ("x.sh", j("MYSQL_", GAP, "PWD=", PW, " mysql -h db")),
    "sshpass": ("x.sh", j("sshpass -p ", PW, " ssh svc@host")),
    "docker-login": ("x.sh", j("docker login -u svc -p ", PW, " registry.internal")),
    "basic-auth-header": ("x.py", j('h = {"Authoriz', GAP, 'ation": "Basic ', BASIC, '"}')),
    "pem-private-key": ("k.txt", j("-----BEGIN ", GAP, "RSA PRIVATE", GAP, " KEY-----")),
    "aws-access-key": ("x.py", j("k = '", GAP, "AKI", GAP, "A", GAP, "ABCDEFGHIJKLMNOP", GAP, "'")),
    "slack-token": ("x.py", j("t = '", GAP, "xox", GAP, "b-1234567890-abcdefghij", GAP, "'")),
    "github-token": ("x.py", j("t = '", GAP, "gh", GAP, "p_", "a" * 36, GAP, "'")),
    "stripe-live-key": ("x.py", j("k = '", GAP, "sk_", GAP, "live_", "a" * 20, GAP, "'")),
    "anthropic-key": ("x.py", j("k = '", GAP, "sk-", GAP, "ant-", "a" * 24, GAP, "'")),
    "openai-key": ("x.py", j("k = '", GAP, "sk-", "b" * 40, GAP, "'")),
    "jwt": ("x.py", j("t = '", GAP, "ey", GAP, "Jhbgcioi", GAP, ".abcdefghij", GAP, ".klmnopqrst", GAP, "'")),
    "render-key": ("x.py", j("k = '", GAP, "rn", GAP, "d_", "a" * 24, GAP, "'")),
    "getenv-fallback": ("x.py", j('pw = os.environ.get("DB_PASS', GAP, 'WORD", "', PW, '")')),
    "secret-assignment": ("x.py", j("API_", GAP, "KEY = '", PW, "'")),
    "secret-assignment-bare": ("c.env", j("DB_PASS", GAP, "WORD=", PW)),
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
    assert ids(j("docker run -e POSTGRES_", GAP, "PASSWORD=", PW, " img"), "run.sh") == ["secret-assignment-bare"]


def test_basic_header_without_colon_is_not_a_credential():
    token = base64.b64encode(b"justatokenvalue").decode()
    assert ids(j("Authoriz", GAP, "ation: Basic ", token), "x.txt") == []


def test_fragment_building_code_is_not_a_literal_value():
    # `sshpass -p ", pw, "` pairs the wrong quotes; the gap between two literals is not a value.
    assert ids(j('cmd = j("sshpass -p ", pw, " ssh h")')) == []
    assert ids(j('cmd = j("PASS', GAP, 'WORD=", pw, " x")')) == []


def test_low_entropy_word_is_still_flagged():
    # No entropy floor: this is exactly what a floor would have hidden.
    assert ids(j("PASS", GAP, "WORD = 'letmein1'")) == ["secret-assignment"]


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
        j("***REMOV", GAP, "ED***"),
        "REDACTED",
        "example",
        "dummy",
        "fake",
        "sample",
        # editor placeholders a developer leaves in a config template
        "TODO",
        "FIXME",
        "TBD",
        "placeholder",
        "notset",
        "unset",
        "none",
        "REPLACE_ME",
        "set-me",
        "fill-me-in",
        # <fixed word>-<fixed word>, both halves from a closed vocabulary
        "dummy-secret",
        "example-key",
        "test-value",
        "os.environ[\'DB_PW\']",
        "config.db_password",
    ],
)
def test_placeholder_and_dynamic_values_are_suppressed(value: str):
    assert ids(j("PASS", GAP, "WORD = '", value, "'")) == []
    assert ids(j("sshpass -p ", value or "''", " ssh h"), "x.sh") == []


def test_suppression_does_not_swallow_lookalike_words():
    assert ids(j("PASS", GAP, "WORD = 'fakery1x'")) == ["secret-assignment"]


@pytest.mark.parametrize(
    "value",
    [
        # The placeholder vocabulary is whole-value anchored and its two-word form takes both
        # halves from a closed list. A bare `dummy[-_]` / `test[-_]` prefix rule would drop
        # every one of these -- the round-1 hole, kept shut by this test.
        "dummy-Zebra7Quartz!x",
        "test-Zebra7Quartz",
        "example-Zq7Mandrake42",
        "noneOfYourBusiness42!",
        "placeholderZq7Mandrake",
        "todoListPassword99",
        "unsettledZebra7Quartz",
    ],
)
def test_a_real_password_that_begins_with_a_placeholder_word_is_still_found(value: str):
    assert ids(j("PASS", GAP, "WORD = '", value, "'")) == ["secret-assignment"]


def test_credential_url_placeholder_password_is_suppressed():
    assert ids(j("u = 'postgres://svc:", GAP, "<password>", GAP, "@db.internal/x'")) == []
    assert ids(j("u = 'postgres://svc:", GAP, "${PGPASS}", GAP, "@db.internal/x'")) == []


def test_no_suppress_reports_placeholders_for_diagnosis():
    text = j("u = 'postgres://svc:", GAP, "***REMOV", GAP, "ED***", GAP, "@db.internal/x'")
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


# ------------------------------------------------- suppression is anchored to whole values

# One real-looking password per suppression class. Every one of these was silently dropped
# while the suppression rules matched as substrings: roughly a fifth of random passwords
# contain a `$`, a brace, a `%s`, the word `removed`, or start with `test-`.
ANCHORING_CASES: dict[str, str] = {
    "dollar-var": "Xk9#fQ2$vLm",
    "dollar-var-twice": "Pa$$w0rd!x",
    "brace-field": "Zebra{7}Quartz",
    "jinja-brace": "Zebra{{7}}Quartz",
    "percent-format": "Zebra%sQuartz",
    "percent-named": "Zebra%(7)sQuartz",
    "config-lookup": "Zebra7Quartz.config.x",
    "settings-lookup": "Zebra7.settings.Quartz",
    "environ-lookup": "Zebra7os.environ8",
    "removed": "unremovedZebra7",
    "removed-capitalised": "Removed2024!",
    "redacted": "redactedZebra7",
    "test-prefix": "test-Zebra7Quartz",
    "example-word": "exampleZebra7",
    "dummy-word": "dummyZebra7",
    "changeme": "changemeNow7",
    "your-prefix": "yourZebra7Quartz",
    "trailing-here": "Zebra7Quartz-here",
    "x-run": "xxxZebra7Quartz",
    "star-run": "***Zebra7Quartz",
    "angle": "<Zebra7Quartz",
}


@pytest.mark.parametrize("case", sorted(ANCHORING_CASES))
def test_suppression_only_fires_on_the_whole_value(case: str):
    value = ANCHORING_CASES[case]
    found = ss.scan_text("x.py", j("API_", GAP, "KEY = '", value, "'"))
    assert [f.rule for f in found] == ["secret-assignment"], f"{case}: {value!r} silently dropped"
    assert value not in found[0].excerpt


@pytest.mark.parametrize("pw", ["test-Zebra7", "redactedZebra", "Zebra{7}Quartz"])
def test_dsn_password_lookalikes_are_not_suppressed(pw: str):
    text = j("u = 'postgresql://svc:", pw, "@db.internal/app'")
    found = ss.scan_text("x.py", text)
    assert [f.rule for f in found] == ["url-credentials"]
    assert pw not in found[0].excerpt


def test_anchored_dynamic_and_placeholder_helpers():
    assert ss.is_dynamic("${DB_PASS}") and ss.is_dynamic("$DB_PASS") and ss.is_dynamic("   ")
    assert ss.is_dynamic("os.environ['DB_PW']") and ss.is_dynamic("config.db_password")
    assert not ss.is_dynamic("Zebra7Quartz.config.x") and not ss.is_dynamic("Pa$$w0rd!x")
    assert ss.is_placeholder(j("***REMOV", GAP, "ED***")) and ss.is_placeholder("changeme")
    assert not ss.is_placeholder("unremovedZebra7") and not ss.is_placeholder("test-Zebra7")


# ------------------------------------------------- comments between split literals


def test_comment_between_split_literals_still_densifies():
    text = (
        'a = ("postgresql://frost:"  # user\n'
        f'     "{PW}"  # pw\n'
        '     "@db.example.org")\n'
    )
    found = ss.scan_text("s.py", text)
    assert [f.rule for f in found] == ["url-credentials"]
    assert PW not in found[0].format()


@pytest.mark.parametrize(
    "template",
    [
        '"{a}" // pw\n    "{b}"',  # JS line comment
        '"{a}" /* pw */ "{b}"',  # JS block comment
        '"{a}" /* pw\n       spans lines */ "{b}"',
        '"{a}" + // pw\n    "{b}"',  # comment next to a `+`
    ],
)
def test_js_comments_between_literals_are_skipped(template: str):
    text = "const u = " + template.format(a="mqtt://svc:", b=f"{PW}@broker.example.net") + ";"
    assert ids(text, "x.js") == ["url-credentials"]


# ------------------------------------------------- getenv fallbacks and escapes


def test_hardcoded_getenv_fallback_is_flagged():
    assert ids(j('pw = os.environ.get("DB_PASS', GAP, 'WORD", "', PW, '")')) == ["getenv-fallback"]
    assert ids(j("x = os.getenv('TO", GAP, "KEN', '", PW, "')")) == ["getenv-fallback"]
    assert ids(j('x = getenv("API_', GAP, 'KEY", "', PW, '")')) == ["getenv-fallback"]


def test_getenv_without_a_literal_fallback_is_quiet():
    assert ids(j('pw = os.environ.get("DB_PASS', GAP, 'WORD")')) == []
    assert ids(j('pw = os.environ.get("DB_PASS', GAP, 'WORD", "changeme")')) == []
    assert ids(j('pw = os.environ.get("DB_PASS', GAP, 'WORD", default)')) == []
    assert ids(j('level = os.getenv("LOG_', GAP, 'LEVEL", "INFO")')) == []


def test_hex_escape_hides_the_at_sign_until_it_is_decoded():
    text = j('u = ("postgresql://frost:" "', PW, '" "', chr(92), 'x40db.example.org")')
    found = ss.scan_text("s.py", text)
    assert [f.rule for f in found] == ["url-credentials"]
    assert PW not in found[0].format()


def test_unicode_escape_is_decoded_too():
    text = j('u = ("mqtt://svc:" "', PW, '" "', chr(92), 'u0040broker.example.net")')
    assert ids(text, "s.py") == ["url-credentials"]


def test_decode_escapes_returns_none_without_escapes():
    assert ss.decode_escapes("plain text", lambda o: o) is None


# ------------------------------------------------- deployment files


@pytest.mark.parametrize(
    "path",
    [
        ".env.production",
        ".env.local",
        ".env.example",
        "deploy/.env.staging",
        "secrets.txt",
        "deploy/Dockerfile",
        "deploy/Dockerfile.prod",
        "deploy/frost/frost-restore-test",  # extensionless script
        "config/app.conf",
        "docker-compose.test.yaml",
    ],
)
def test_bare_assignment_covers_deployment_files(path: str):
    assert ids(j("DB_PASS", GAP, "WORD=", PW), path) == ["secret-assignment-bare"]


def test_bare_assignment_accepts_compose_items_export_and_dockerfile_env():
    compose = j("    environment:\n      - DB_PASS", GAP, "WORD=", PW, "\n")
    assert ids(compose, "compose.yaml") == ["secret-assignment-bare"]
    assert ids(j("ENV DB_PASS", GAP, "WORD=", PW, "\n"), "Dockerfile") == ["secret-assignment-bare"]
    assert ids(j("export DB_PASS", GAP, "WORD=", PW, "\n"), "env.sh") == ["secret-assignment-bare"]


def test_is_envish_rejects_source_and_prose():
    assert not ss.is_envish("app/main.py")
    assert not ss.is_envish("README.md")
    assert not ss.is_envish("notes.rst")
    assert ss.is_envish(".env")
    assert ss.is_envish("deploy/server_health")


# ------------------------------------------------- pre-commit hook

HOOK = Path(__file__).resolve().parents[1] / ".githooks" / "pre-commit"


def _run_hook(tmp_path: Path, scan_exit: int | None) -> subprocess.CompletedProcess[str]:
    """Run the hook under sh with a stub `git` and a stub interpreter that exits `scan_exit`.

    scan_exit=None installs no interpreter at all, to exercise the skip path.
    """
    if os.name != "posix":
        pytest.skip("POSIX sh hook; the done-gate runs it in the Linux container")
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no POSIX sh")
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    binp = tmp_path / "bin"
    binp.mkdir()
    git = binp / "git"
    git.write_text(f"#!/bin/sh\necho '{root.as_posix()}'\n")
    git.chmod(0o755)
    if scan_exit is not None:
        for name in ("python3", "python"):
            stub = binp / name
            stub.write_text(f"#!/bin/sh\nexit {scan_exit}\n")
            stub.chmod(0o755)
    cat = shutil.which("cat") or "/bin/cat"
    path = os.pathsep.join([str(binp), str(Path(cat).parent)])
    if scan_exit is None and any(shutil.which(c, path=path) for c in ("python3", "python", "py")):
        pytest.skip("an interpreter is reachable on the minimal PATH")
    return subprocess.run(
        [sh, str(HOOK)], cwd=root, env={"PATH": path, "HOME": str(tmp_path)}, capture_output=True, text=True
    )


def test_pre_commit_hook_allows_a_clean_scan(tmp_path: Path):
    r = _run_hook(tmp_path, 0)
    assert r.returncode == 0
    assert r.stderr == ""


def test_pre_commit_hook_blocks_on_a_finding(tmp_path: Path):
    r = _run_hook(tmp_path, 1)
    assert r.returncode == 1
    assert "possible credential" in r.stderr
    assert "--no-verify" in r.stderr


@pytest.mark.parametrize("status", [2, 49, 126, 127])
def test_pre_commit_hook_fails_closed_on_an_unexpected_exit(tmp_path: Path, status: int):
    # The case that prompted this: the Microsoft Store python stub exits 9009. A POSIX
    # shell can only report the low byte, so the stub here exits 49 (9009 & 0xFF) and the
    # hook sees exactly what it would see there. Failing open is how an unscanned
    # credential lands, so the commit must be blocked and the bypass spelled out.
    r = _run_hook(tmp_path, status)
    assert r.returncode == 1
    assert "did not run" in r.stderr
    assert str(status) in r.stderr
    assert "--no-verify" in r.stderr


def test_pre_commit_hook_allows_the_commit_when_no_interpreter_exists(tmp_path: Path):
    r = _run_hook(tmp_path, None)
    assert r.returncode == 0
    assert "no python interpreter" in r.stderr


# ------------------------------------------------- gaps found by the round-2 audit
#
# One test per gap. Each of these fails on the scanner as it stood before this commit:
# either it missed a real credential, or it reported something that is not one.


def test_a_password_that_starts_with_a_closing_bracket_is_still_found():
    """Gap 1. The seam guard used to drop every value whose first character was `,;)]}`.

    That is ~1 random password in 18, and nothing about a leading bracket makes a value fake.
    """
    for pw in (")Zq7Mandrake42", "]tR4vaultKey", "}9kLmProdPass", ",Xq2servicePw", ";b7NdAdminPw"):
        assert ids(j("API_", GAP, "KEY = '", pw, "'")) == ["secret-assignment"], pw


def test_the_mispairing_the_seam_guard_exists_for_is_still_quiet():
    """Gap 1, other direction: `f("KEY=", pw, " x")` pairs the wrong two quotes."""
    assert ids(j('cmd = f("PASS', GAP, 'WORD=", pw, " x")')) == []
    assert ids(j('cmd = f("API_', GAP, 'KEY=", key, " --flag")')) == []


def test_a_secret_word_may_carry_a_word_tail():
    """Gap 2. `_KEY` ended at the secret word, so the most common names all scanned clean."""
    for key in (
        "SECRET_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "DJANGO_SECRET_KEY",
        "PASSWORD_PROD",
        "TOKEN_VALUE",
        "DB_PASS",
        "DB_PWD",
    ):
        assert ids(j(key[:3], GAP, key[3:], " = '", PW, "'")) == ["secret-assignment"], key


def test_a_benign_tail_still_reads_as_a_name_not_a_value():
    """Gap 2, other direction: the tail may not turn `*_URL` or `*_HEADER` into a secret."""
    for key in ("TOKEN_URL", "SECRET_NAME", "API_KEY_HEADER", "PASSWORD_FIELD", "TOKEN_TTL"):
        assert ids(j(key[:3], GAP, key[3:], " = 'something-plain'")) == [], key


def test_assignment_reaches_through_brackets_and_line_breaks():
    """Gap 3. Only `\\s*` was allowed between `=` and the quote, so black's split form hid it."""
    assert ids(j("DB_PASS", GAP, 'WORD = ("', PW, '")')) == ["secret-assignment"]
    assert ids(j("DB_PASS", GAP, "WORD = (\n    '", PW, "'\n)")) == ["secret-assignment"]
    assert ids(j("DB_PASS", GAP, "WORD = ", chr(92), "\n    '", PW, "'")) == ["secret-assignment"]
    assert ids(j("CREDS = [\n    'svc',\n    '", PW, "',\n]")) == []  # not an assignment to a key


def test_a_secret_word_glued_into_a_longer_word_is_not_a_key():
    """Gap 4. `tiktoken==0.8.0` in a requirements file was reported as a leaked token."""
    assert ids("tiktoken==0.8.0\n", "requirements.txt") == []
    assert ids("jsonwebtoken==9.0.2\n", "requirements.txt") == []
    assert ids('  "jsonwebtoken": "^9.0.2",\n', "package.json") == []
    assert ids(j('const nextTok', GAP, 'en = "abc123def456";\n'), "x.js") == []
    assert ids(j("gtok", GAP, "en = 'abc123def456'\n"), "x.py") == []
    # ...but the same word on its own, or after a separator, still is one.
    assert ids(j("TO", GAP, "KEN = '", PW, "'")) == ["secret-assignment"]
    assert ids(j("GITHUB_TO", GAP, "KEN = '", PW, "'")) == ["secret-assignment"]


def test_a_value_that_is_a_command_or_an_expression_is_not_a_credential():
    """Gap 4, second half: `$(...)` and `${{ ... }}` name a secret, they do not hold one."""
    assert ids(j("DB_PASS", GAP, "WORD=$(cat /run/secrets/db)\n"), "deploy/.env") == []
    assert ids(j("      - DB_PASS", GAP, "WORD=${DB_PASSWORD}\n"), "compose.yaml") == []
    assert ids(j("      - API_", GAP, "KEY=${{ secrets.GITHUB_TOKEN }}\n"), "compose.yaml") == []


def test_paths_walks_a_directory_and_fails_on_a_missing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Gap 5. `--paths <dir>` scanned nothing at all and exited 0, which reads as clean."""
    write(tmp_path, "sub/nested/c.env", j("DB_PASS", GAP, "WORD=", PW) + "\n")
    write(tmp_path, "sub/clean.py", "x = 1\n")
    assert run_main(tmp_path, monkeypatch, "--paths", "sub") == 1
    assert "sub/nested/c.env:1: secret-assignment-bare:" in capsys.readouterr().out
    assert run_main(tmp_path, monkeypatch, "--paths", ".") == 1
    capsys.readouterr()
    assert run_main(tmp_path, monkeypatch, "--paths", "no/such/thing") == 2
    assert "no such file or directory" in capsys.readouterr().err


def test_quoted_compose_list_items_are_caught():
    """Gap 6. docker-compose lets you quote an `environment:` item; the rule stopped at `- `."""
    assert ids(j('      - "DB_PASS', GAP, "WORD=", PW, '"\n'), "compose.yaml") == ["secret-assignment-bare"]
    assert ids(j("      - 'DB_PASS", GAP, "WORD=", PW, "'\n"), "compose.yaml") == ["secret-assignment-bare"]


def test_hardcoded_defaults_in_lookup_helpers_are_flagged():
    """Gap 7. `os.environ.get` was covered; setdefault, argparse and pydantic were not."""
    assert ids(j('os.environ.setdefault("DB_PASS', GAP, 'WORD", "', PW, '")')) == ["getenv-fallback"]
    assert ids(j('pw = cfg.get("api_', GAP, 'key", "', PW, '")')) == ["getenv-fallback"]
    assert ids(j('p.add_argument("--db-pas', GAP, 'sword", default="', PW, '")')) == ["getenv-fallback"]
    assert ids(j('api_', GAP, 'key: str = Field("', PW, '")')) == ["getenv-fallback"]
    assert ids(j('api_', GAP, 'key: str = Field(default="', PW, '")')) == ["getenv-fallback"]


def test_credential_dotfiles_count_as_config():
    """Gap 8. `.npmrc` and friends carry bare `KEY=value` but are not deployment config."""
    npmrc = j("//registry.example.org/:_auth", GAP, "Token=", PW, "\n")
    assert ids(npmrc, ".npmrc") == ["secret-assignment-bare"]
    assert ids(npmrc, "deploy/.npmrc") == ["secret-assignment-bare"]
    for p in (".netrc", "_netrc", ".pgpass", ".pypirc", ".dockercfg"):
        assert ss.is_envish(p), p


def test_this_file_does_not_trip_the_scanner():
    """The docstring's claim, held to account: every credential here is assembled at run time."""
    text = Path(__file__).read_text(encoding="utf-8")
    assert ss.scan_text("tests/test_scan_secrets.py", text) == []
