#!/usr/bin/env python
"""Scan source for credentials that gitleaks misses, and block them before they land.

Why this exists: a database password sat in this public repository for four months
because the connection string was split over two adjacent string literals. The
`user:password@host` shape never appeared on one line, so gitleaks' regexes and a plain
`git log -S` pickaxe both missed it. This scanner matches every rule against the raw
text AND a "densified" copy in which adjacent string literals (`"a" "b"`, across
newlines, with or without `+`, and across a comment between the halves) are joined, and
in which `\\xNN` / `\\uNNNN` escapes are decoded so `"...:" "pw" "\\x40host"` still shows
its `user:password@host` shape. A hit that exists only in a derived copy is reported with
an approximate line (the line the match starts on) and tagged `[densified]`.

Modes (exactly one):

  --staged           the staged content of the index (pre-commit hook)
  --tree             every git-tracked file, as it is in the working tree (CI)
  --commit SHA       every blob a commit adds or changes (prove detection in history)
  --paths FILE...    explicit files

Findings never contain the secret: the matched credential is replaced by <REDACTED>.
Entropy is deliberately NOT used to suppress anything; the leaked password was a short
dictionary word, and an entropy floor is exactly why it was missed.

History note (why `--commit` on a published sha proves nothing here): `git filter-repo`
rewrote this repository on 2026-11-14 and replaced the leaked password with the literal
`***REMOVED***`, so every commit reachable from a branch today carries that placeholder,
which this scanner deliberately suppresses. End-to-end detection was proved against the
pre-rewrite blobs, which survived only as unreachable objects in one local clone: with
default settings the scanner reported a redacted `url-credentials` finding and exited 1,
and `--raw-only` on the same commit found nothing at all. Those objects vanish at the next
`git gc`, so no test depends on them; every test here is synthetic and self-contained.

`.secretscanignore` at the repo root holds triaged findings, one per line:
`<commit-or-"tree">:<path>:<rule-id>`. Entries that no longer match anything are
reported as warnings.

Exit status: 0 no unignored finding; 1 at least one; 2 usage or git error.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import bisect
import fnmatch
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

REDACTED = "<REDACTED>"
IGNORE_FILE = ".secretscanignore"
MAX_BYTES = 2_000_000  # larger files are lockfiles / data dumps, not hand-written config
EXCERPT_MAX = 160


# --------------------------------------------------------------------------- suppression

# Every suppression below is anchored to the WHOLE value. An unanchored rule is a silent
# miss: a substring `removed`, `{...}`, `%s`, `$VAR`, `config.` or a leading `test-` would
# drop real passwords that merely contain those characters, e.g. `unremovedZebra7`,
# `Zebra{7}Quartz`, `Zebra%sQuartz`, `Xk9#fQ2$vLm`, `Zebra7Quartz.config.x`, `test-Zebra7`.

# Values that are looked up at run time, not stored.
_DYNAMIC_WHOLE = re.compile(
    r"^\$\{?[A-Za-z_]\w*\}?$"  # $VAR, ${VAR}
    r"|^\$\(.+\)$"  # $(cmd), including $(cat /run/secrets/db)
    r"|^\$\{\{.*\}\}$"  # ${{ secrets.GITHUB_TOKEN }}: GitHub Actions expression
    r"|^\{\{.*\}\}$"  # {{ jinja }}
    r"|^\{[A-Za-z_]\w*\}$"  # {name}: the whole value is one format / f-string field
    r"|^%\(\w+\)s$"  # %(name)s
)

# A value that *begins* with one of these is an expression, not a stored literal.
_DYNAMIC_PREFIX = re.compile(r"^(?:os\.environ|os\.getenv|getenv\(|process\.env|settings\.|config\.)")

# Values that are visibly not a credential.
_PLACEHOLDER_WHOLE = re.compile(
    r"^\*+removed\*+$"  # ***REMOVED***, what git filter-repo leaves behind
    r"|^(?:removed|redacted)$"
    r"|^<.*>$"  # <password>
    r"|^x{3,}$|^\*{3,}$|^[.\-_]{3,}$"  # xxxx, ****, ....
    r"|^change[-_ ]?me$"
    r"|^(?:replace|set|fill)[-_ ]?me(?:[-_ ]?in)?$"
    r"|^your[-_ ]"  # your-api-key-here
    r"|^(?:example|dummy|fake|sample)$"
    # Both halves are fixed vocabulary on purpose. A bare `dummy[-_]` prefix rule would
    # silently drop a real password such as `dummy-Zebra7Quartz!x` -- the round-1 hole.
    r"|^(?:example|dummy|fake|sample|test)[-_](?:secret|password|passwd|pass|key|token|value|data|here)$"
    r"|^(?:todo|fixme|tbd|none|null|nil|unset|placeholder|notset|no[-_ ]?value)$",
    re.IGNORECASE,
)


def is_dynamic(value: str) -> bool:
    """Empty, or resolved at run time (env lookup, template field, format placeholder)."""
    v = value.strip()
    return not v or bool(_DYNAMIC_WHOLE.match(v)) or bool(_DYNAMIC_PREFIX.match(v))


def is_placeholder(value: str) -> bool:
    return bool(_PLACEHOLDER_WHOLE.match(value.strip()))


def _real(value: str) -> bool:
    return not is_dynamic(value) and not is_placeholder(value)


# --------------------------------------------------------------------------- densification

_STR_LIT = (
    r"""(?:[rRbBfFuU]{1,2})?"""
    r"""(?:\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
)
_LITERAL = re.compile(_STR_LIT)
_PREFIX = re.compile(r"[rRbBfFuU]{0,2}")
# Whitespace, line continuations and `+` are not the only things a language lets sit
# between two literals it still joins: a comment does too, and a comment between the
# halves of a split DSN would otherwise defeat densification entirely.
_COMMENT = r"\#[^\n]*\n|//[^\n]*\n|/\*[\s\S]*?\*/"
_JOINER = re.compile(rf"(?:\s|\\\n|\+|{_COMMENT})*")
# A second, looser joiner: `"".join(["scheme://u:", "pw", "@host"])` and
# `f(a, "scheme://u:", "pw", "@host")` split a credential exactly like adjacent literals do,
# only with a separator in between. The view this builds is noisier (it joins any two
# literals in a list), so `Rule.check` is called with strict=True on it.
_JOINER_COMMA = re.compile(rf"(?:\s|\\\n|\+|,|\]|\)|{_COMMENT})*")


@dataclass(frozen=True)
class Dense:
    """Text with adjacent string literals joined, plus a map back to original offsets."""

    text: str
    starts: tuple[int, ...]  # offset in `text` where each segment begins
    origins: tuple[int, ...]  # matching offset in the original text

    def origin(self, offset: int) -> int:
        i = bisect.bisect_right(self.starts, offset) - 1
        return self.origins[max(i, 0)] + (offset - self.starts[max(i, 0)])


def densify(text: str, joiner: re.Pattern[str] = _JOINER) -> Dense | None:
    """Join adjacent string literals ("a" "b", "a" + "b", across newlines). None if no join.

    Handles Python-ish and JS-ish quoting. Escapes are left as written and a quote inside
    a comment can pair with a later quote on the same line, so this is a matching aid, not a
    parser; it only ever adds a second view of the text next to the raw one.

    `joiner` is what may sit between two literals that are still treated as one value; pass
    `_JOINER_COMMA` for the looser view that also crosses `,`, `]` and `)`.
    """
    cuts: list[tuple[int, int]] = []  # (start, end) ranges removed: closing quote .. opening quote
    prev_end = -1
    for m in _LITERAL.finditer(text):
        if prev_end >= 0 and joiner.fullmatch(text, prev_end, m.start()):
            prefix_len = _PREFIX.match(text, m.start()).end() - m.start()  # type: ignore[union-attr]
            quote_len = 3 if text.startswith(('"""', "'''"), m.start() + prefix_len) else 1
            cuts.append((prev_end - quote_len_of_close(text, prev_end), m.start() + prefix_len + quote_len))
        prev_end = m.end()
    if not cuts:
        return None
    pieces: list[str] = []
    starts: list[int] = []
    origins: list[int] = []
    pos = 0
    out_len = 0
    for a, b in cuts:
        if a < pos:  # overlapping cut (degenerate input): skip
            continue
        starts.append(out_len)
        origins.append(pos)
        pieces.append(text[pos:a])
        out_len += a - pos
        pos = b
    starts.append(out_len)
    origins.append(pos)
    pieces.append(text[pos:])
    return Dense("".join(pieces), tuple(starts), tuple(origins))


def quote_len_of_close(text: str, end: int) -> int:
    """Length of the closing quote of the literal that ends at `end` (3 for triple quotes)."""
    return 3 if text[end - 3 : end] in ('"""', "'''") and end >= 6 else 1


def _identity(offset: int) -> int:
    return offset


_ESCAPE = re.compile(r"\\x[0-9A-Fa-f]{2}|\\u[0-9A-Fa-f]{4}")


def decode_escapes(view: str, back: Callable[[int], int]) -> Dense | None:
    """Replace `\\xNN` / `\\uNNNN` with the character they denote. None if there is none.

    `\\x40` is `@`, so an escaped DSN hides its `user:password@host` shape from every
    line regex. `back` maps an offset in `view` to one in the original text.
    """
    pieces: list[str] = []
    starts: list[int] = []
    origins: list[int] = []
    pos = 0
    out_len = 0
    for m in _ESCAPE.finditer(view):
        ch = chr(int(m.group(0)[2:], 16))
        if not ch.isprintable():
            continue
        starts.append(out_len)
        origins.append(back(pos))
        pieces.append(view[pos : m.start()])
        out_len += m.start() - pos
        starts.append(out_len)
        origins.append(back(m.start()))
        pieces.append(ch)
        out_len += len(ch)
        pos = m.end()
    if not pieces:
        return None
    starts.append(out_len)
    origins.append(back(pos))
    pieces.append(view[pos:])
    return Dense("".join(pieces), tuple(starts), tuple(origins))


# --------------------------------------------------------------------------- rules


def _always(m: re.Match[str], strict: bool) -> bool:
    return True


@dataclass(frozen=True)
class Rule:
    id: str
    patterns: tuple[re.Pattern[str], ...]  # alternatives; all share the redact group names
    redact: tuple[str, ...]  # group names whose span is replaced; () = nothing, "" = whole match
    # True when the match is a real finding. `strict` is set on the comma-joined view, which
    # is the only one where a value that begins at a separator is routinely an artefact.
    check: Callable[[re.Match[str], bool], bool] = _always
    # Only for rules that match bare KEY=value lines: restrict to config-like files.
    files: Callable[[str], bool] | None = None


# `,` is excluded so code that builds the command from fragments (`"sshpass -p ", pw`) is not mistaken
# for a literal value.
_VALUE = r"""['"]?(?P<v>[^\s'"`<>,;]+)"""
_SCHEMES = r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|amqps?|rediss?|https?|ftps?|mqtts?|smtps?)(?:\+[a-z0-9]+)?"

# --- the key half of `KEY = value` ----------------------------------------------------
# Three independent decisions, because getting any one of them wrong is a silent miss or a
# CI-breaking false positive:
#
#   head  a secret word must start a new word. `tiktoken`, `jsonwebtoken`, `gtoken` and
#         `nextToken` are packages, not credentials; requiring a separator (or the start of
#         the identifier) in front is what keeps `tiktoken==0.8.0` out of a requirements
#         file. The cost is camelCase (`authToken`), which is indistinguishable from
#         `nextToken` without a dictionary.
#   tail  a secret word may carry a word tail, so SECRET_KEY, AWS_SECRET_ACCESS_KEY,
#         DJANGO_SECRET_KEY, PASSWORD_PROD and TOKEN_VALUE are keys and not, as they were,
#         invisible. A tail segment naming a location or a knob (TOKEN_URL,
#         SECRET_KEY_FILE, PASSWORD_LENGTH) disqualifies the whole key instead.
#   exact PASS and PWD are secret words only as the final segment of a longer name (DB_PASS,
#         DB_PWD). Bare `pass:` is prose ("a first pass: ..."), and BYPASS, COMPASS and
#         PASSPORT are not credentials either.
_SEP = r"[_.\-]"
_SEG = r"[A-Za-z0-9]+"
_S = r"[_.\-]?"  # optional separator inside a multi-word secret name
_SECRET_WORDS = (
    rf"(?:PASSWORD|PASSWD|SECRET|AUTH{_S}TOKEN|TOKEN|API{_S}KEY|CREDENTIALS?|"
    rf"SERVICE{_S}ROLE{_S}KEY|PRIVATE{_S}KEY|ACCESS{_S}KEY|SIGNING{_S}KEY|ENCRYPTION{_S}KEY)"
)
_SECRET_WORDS_EXACT = r"(?:PASS|PWD)"
_BENIGN_TAIL = (
    r"(?:URLS?|URIS?|PATHS?|FILES?|FILENAMES?|DIRS?|NAMES?|IDS?|TYPES?|KINDS?|ENVS?|"
    r"HEADERS?|ENDPOINTS?|SCOPES?|ISSUERS?|AUDIENCES?|ALG|ALGORITHMS?|TTL|EXPIRY|EXPIRES|"
    r"EXPIRATION|LENGTHS?|LEN|COUNTS?|ENABLED|DISABLED|REQUIRED|PREFIXES?|PREFIX|SUFFIX|"
    r"FIELDS?|PARAMS?|PATTERNS?|REGEX|FORMATS?|PLACEHOLDERS?|LABELS?|COLUMNS?|TABLES?|"
    r"VERSIONS?|MODES?|METHODS?|VARS?|KEYS|HASH|SALT|ROUNDS?)"
)
_TAIL = rf"(?:{_SEP}(?!{_BENIGN_TAIL}(?![A-Za-z0-9])){_SEG})*"
_KEY_BODY = (
    rf"(?:{_SEG}{_SEP})*(?:{_SECRET_WORDS}{_TAIL}|(?<={_SEP}){_SECRET_WORDS_EXACT})(?![A-Za-z0-9_])"
)
# `_` is allowed in front so npmrc's `:_authToken=` and a plain `_PASSWORD` still match;
# a letter, digit, `.` or `-` is not, so a secret word glued to a longer word is skipped.
_KEY = rf"(?<![A-Za-z0-9.\-]){_KEY_BODY}"
# Files that legitimately hold bare `KEY=value` deployment config. Matched on the
# *basename*, not on a suffix whitelist: the ones that leak most often have no plain
# suffix (.env.production, .env.local, .env.example) or an unremarkable one
# (secrets.txt, Dockerfile.prod). An extensionless file (shell script, systemd unit)
# counts too.
_ENVISH_GLOBS = (
    ".env*",
    "*.env",
    "*.env.*",
    "dockerfile*",
    "*.txt",
    "*.sh",
    "*.bash",
    "*.yaml",
    "*.yml",
    "*.conf",
    "*.ini",
    "*.toml",
    "*.cfg",
    "*.properties",
    "*.service",
    # Credential files that carry bare KEY=value but are not deployment config.
    ".npmrc",
    "*.npmrc",
    ".netrc",
    "_netrc",
    ".pgpass",
    ".pypirc",
    ".dockercfg",
)


def is_envish(path: str) -> bool:
    """True for a file whose basename says it carries deployment config."""
    name = Path(path).name
    if "." not in name:  # extensionless script or unit file
        return True
    return any(fnmatch.fnmatchcase(name.lower(), g) for g in _ENVISH_GLOBS)


def _basic_ok(m: re.Match[str], strict: bool = False) -> bool:
    raw = m.group("b64")
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return False
    return ":" in decoded  # a bare token without user:password is not this rule


def _v_real(m: re.Match[str], strict: bool = False) -> bool:
    return _real(m.group("v"))


# The one documented way a value can be an artefact rather than a value: the regex paired the
# closing quote of one literal with the opening quote of the next, so what it captured is the
# code between them (`f("KEY=", pw, " x")` captures `, pw, `). That shape begins at a
# separator AND ends at one. Rejecting every value that merely *begins* at a separator dropped
# 1 random password in 17 -- `)Zq7Mandrake42` is a password, not an artefact.
_MISPAIRED = re.compile(r"^[,;)\]}][^\n]*[\s,(\[+]$")


def _assign_ok(m: re.Match[str], strict: bool = False) -> bool:
    v = m.group("v")
    if len(v) < 4 or not _real(v):
        return False
    if strict:
        # The comma-joined view removes the code between two literals, so a value that starts
        # at a separator there really is a seam. Nothing is lost: the raw view sees it too.
        return v[0] not in ",;)]}"
    return not _MISPAIRED.match(v)


def _url_ok(m: re.Match[str], strict: bool = False) -> bool:
    return _real(m.group("pw")) and not m.group("user").startswith(("{", "$", "<"))


def _pair_ok(m: re.Match[str], strict: bool = False) -> bool:
    return _real(m.group("p"))


# A quoted string value, used by every rule that reads `... = "value"`.
_QUOTED = r"(?P<q>['\"])(?P<v>(?:(?!(?P=q))[^\n])*)(?P=q)"
# What a language lets sit between `=` and the opening quote: whitespace, a line
# continuation, and the brackets black inserts when it splits a long literal --
#     DB_PASSWORD = (
#         "Zq7!Mandr"
#         "ake#42"
#     )
# which is the exact shape of the leak this scanner exists for.
_OPEN = r"[\s(\[\\]*"

RULES: tuple[Rule, ...] = (
    Rule(
        "url-credentials",
        (
            re.compile(
                rf"(?i)\b{_SCHEMES}://(?P<user>[^\s:/@'\"`<>]{{1,80}}):(?P<pw>[^\s/@'\"`<>]{{1,200}})@(?P<host>[A-Za-z0-9._\[\]-]+)"
            ),
        ),
        ("user", "pw"),
        _url_ok,
    ),
    Rule(
        "curl-user",
        (
            re.compile(
                r"\b(?:curl|wget)\b[^\n|;&]*?\s(?:-u|--user)[ =]\s*['\"]?(?P<u>[^\s:'\"$]+):(?P<p>[^\s'\"]+)"
            ),
        ),
        ("u", "p"),
        _pair_ok,
    ),
    Rule("pgpassword", (re.compile(rf"\bPGPASSWORD=\s*{_VALUE}"),), ("v",), _v_real),
    Rule("mysql-pwd", (re.compile(rf"\bMYSQL_PWD=\s*{_VALUE}"),), ("v",), _v_real),
    Rule("sshpass", (re.compile(rf"\bsshpass\s+-p\s*{_VALUE}"),), ("v",), _v_real),
    Rule(
        "docker-login",
        (re.compile(rf"\bdocker\s+login\b[^\n]*?\s(?:-p|--password)[ =]\s*{_VALUE}"),),
        ("v",),
        _v_real,
    ),
    Rule(
        "basic-auth-header",
        (re.compile(r"(?i)Authorization['\"\]]*\s*(?:==|[:=,])\s*['\"]?Basic\s+(?P<b64>[A-Za-z0-9+/]{8,}={0,2})"),),
        ("b64",),
        _basic_ok,
    ),
    Rule("pem-private-key", (re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),), ()),
    Rule("aws-access-key", (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),), ("",)),
    Rule("slack-token", (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),), ("",)),
    Rule("github-token", (re.compile(r"\b(?:gh[pos]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),), ("",)),
    Rule("stripe-live-key", (re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}"),), ("",)),
    Rule("anthropic-key", (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),), ("",)),
    Rule("openai-key", (re.compile(r"\bsk-(?!ant-)[A-Za-z0-9_-]{32,}"),), ("",)),
    Rule("jwt", (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),), ("",)),
    Rule("render-key", (re.compile(r"\brnd_[A-Za-z0-9]{20,}"),), ("",)),
    Rule(
        # A lookup with a hard-coded default: the call reads as safe, the fallback is not.
        # `_KEY` keeps the whole variable name in view, so a `..._TOKEN_URL` default is not
        # mistaken for a credential.
        "getenv-fallback",
        (
            # os.environ.get / os.environ.setdefault / os.getenv / getenv / cfg.get / d.pop
            re.compile(
                rf"(?i)(?:[A-Za-z_][\w.]*\.)?(?:get|getenv|get_?env|setdefault|pop)\("
                rf"\s*['\"]{_KEY_BODY}['\"]\s*,\s*{_QUOTED}"
            ),
            # argparse: add_argument("--db-password", ..., default="x")
            re.compile(
                rf"(?i)add_argument\(\s*['\"]-{{1,2}}{_KEY_BODY}['\"][^)]*?\bdefault\s*=\s*{_QUOTED}"
            ),
            # pydantic: DB_PASSWORD: str = Field("x") / Field(default="x")
            re.compile(
                rf"(?i){_KEY}\s*(?::\s*[\w\[\], .|]+)?\s*=\s*Field\(\s*(?:default\s*=\s*)?{_QUOTED}"
            ),
        ),
        ("v",),
        _assign_ok,
    ),
    Rule(
        "secret-assignment",
        (
            # KEY = "v", KEY: type = "v", KEY := "v", key => "v". Only here are the opening
            # brackets allowed: in a mapping (`"api-key": ("x.py", ...)`) a `(` starts a
            # tuple of unrelated values, not a parenthesised literal.
            re.compile(rf"(?i){_KEY}['\"]?\s*(?:(?::\s*[\w\[\], .|]+)?\s*:?=|=>)\s*{_OPEN}{_QUOTED}"),
            # "key": "v" in JSON, YAML and dict literals.
            re.compile(rf"(?i){_KEY}['\"]?\s*:\s*{_QUOTED}"),
        ),
        ("v",),
        _assign_ok,
    ),
    Rule(
        "secret-assignment-bare",
        (
            re.compile(
                # KEY=value at the start of a line (env file, yaml), as a compose list item
                # (`- KEY=value`, quoted or not), after `export`, as a Dockerfile
                # `ENV KEY=value`, as a docker `-e KEY=value` flag, or as an npmrc
                # `//registry.example.org/:_authToken=value`.
                rf"(?im)(?:^[ \t]*(?:-[ \t]+|export[ \t]+|ENV[ \t]+)?|[ \t](?:-e|--env)[ \t]+|^[^\s=]*/:)"
                rf"(?P<q2>['\"])?_?{_KEY}[ \t]*[=:][ \t]*"
                # `$(cmd)` and `${{ expr }}` hold spaces, so they are read as one value and
                # then suppressed as dynamic; anything else runs to the first space or `#`.
                rf"(?P<v>\$\([^)\n]*\)|\$\{{\{{[^}}\n]*\}}\}}|[^\s#\"'][^\s#]*?)"
                rf"(?(q2)(?P=q2)|)(?=[\s#]|$)"
            ),
        ),
        ("v",),
        _assign_ok,
        is_envish,
    ),
)
RULE_IDS = frozenset(r.id for r in RULES)


# --------------------------------------------------------------------------- scanning


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    excerpt: str
    densified: bool = False

    def format(self) -> str:
        tag = " [densified; line approximate]" if self.densified else ""
        return f"{self.path}:{self.line}: {self.rule}: {self.excerpt}{tag}"


def _excerpt(text: str, m: re.Match[str], rule: Rule) -> str:
    """The matched text with every credential span replaced; never anything outside the match."""
    spans: list[tuple[int, int]] = []
    for g in rule.redact:
        if g == "":
            spans.append((m.start(), m.end()))
        elif m.start(g) >= 0:
            spans.append((m.start(g), m.end(g)))
    spans.sort()
    out: list[str] = []
    pos = m.start()
    for a, b in spans:
        if a < pos:
            continue
        out.append(text[pos:a])
        out.append(REDACTED)
        pos = b
    out.append(text[pos : m.end()])
    s = " ".join("".join(out).split())
    return s if len(s) <= EXCERPT_MAX else s[:EXCERPT_MAX] + "..."


def scan_text(path: str, text: str, *, use_densify: bool = True, suppress: bool = True) -> list[Finding]:
    """All findings in one file's text.

    Up to four views are matched: the raw text, the densified text, and each of those with
    `\\xNN` / `\\uNNNN` escapes decoded. A finding is reported once per (rule, line).

    suppress=False (diagnostic) also reports placeholder and env-lookup values, to show what a
    scrubbed or templated line would look like to the rules.
    """
    line_starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
    views: list[tuple[str, Dense | None, bool]] = [(text, None, False)]  # (text, offset map, strict)
    dense = densify(text) if use_densify else None
    if dense is not None:
        views.append((dense.text, dense, False))
    comma = densify(text, _JOINER_COMMA) if use_densify else None
    if comma is not None and (dense is None or comma.text != dense.text):
        views.append((comma.text, comma, True))
    for base_text, base_view, strict in list(views):  # and the same views with \xNN / \uNNNN decoded
        back: Callable[[int], int] = base_view.origin if base_view is not None else _identity
        decoded = decode_escapes(base_text, back)
        if decoded is not None:
            views.append((decoded.text, decoded, strict))
    findings: list[Finding] = []
    seen: set[tuple[str, int]] = set()
    for view_text, dview, strict in views:
        for rule in RULES:
            if rule.files is not None and not rule.files(path):
                continue
            for pattern in rule.patterns:
                for m in pattern.finditer(view_text):
                    if (suppress or rule.id == "basic-auth-header") and not rule.check(m, strict):
                        continue
                    offset = dview.origin(m.start()) if dview else m.start()
                    line = bisect.bisect_right(line_starts, offset)
                    if (rule.id, line) in seen:
                        continue
                    seen.add((rule.id, line))
                    findings.append(Finding(path, line, rule.id, _excerpt(view_text, m, rule), dview is not None))
    # PGPASSWORD=... is also a KEY=value line: keep the specific rule, drop the generic duplicate.
    specific = {f.line for f in findings if f.rule != "secret-assignment-bare"}
    findings = [f for f in findings if f.rule != "secret-assignment-bare" or f.line not in specific]
    return sorted(findings, key=lambda f: (f.path, f.line, f.rule))


# --------------------------------------------------------------------------- ignore file


@dataclass(frozen=True)
class IgnoreEntry:
    scope: str
    path: str
    rule: str
    lineno: int


def load_ignore(path: Path) -> tuple[list[IgnoreEntry], list[str]]:
    """Parse the ignore file. Returns (entries, warnings for malformed or unknown-rule lines)."""
    entries: list[IgnoreEntry] = []
    warnings: list[str] = []
    if not path.is_file():
        return entries, warnings
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) != 3 or not all(parts):
            warnings.append(f"{path.name}:{n}: malformed entry (want <commit-or-tree>:<path>:<rule-id>)")
            continue
        scope, p, rule = (x.strip() for x in parts)
        if rule not in RULE_IDS:
            warnings.append(f"{path.name}:{n}: unknown rule id '{rule}'")
            continue
        if scope != "tree" and not re.fullmatch(r"[0-9a-f]{7,40}", scope):
            warnings.append(f"{path.name}:{n}: scope must be 'tree' or a commit sha")
            continue
        entries.append(IgnoreEntry(scope, p, rule, n))
    return entries, warnings


def _entry_matches(e: IgnoreEntry, f: Finding, scope: str) -> bool:
    if e.path != f.path or e.rule != f.rule:
        return False
    return e.scope == scope if scope == "tree" else (e.scope != "tree" and scope.startswith(e.scope))


# --------------------------------------------------------------------------- git sources

Blob = tuple[str, str]  # (repo-relative posix path, text)


class GitError(RuntimeError):
    pass


def _git(args: Sequence[str], root: Path | None = None) -> bytes:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
    except FileNotFoundError as e:
        raise GitError("git is not installed") from e
    if r.returncode != 0:
        raise GitError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def repo_root() -> Path:
    try:
        return Path(_git(["rev-parse", "--show-toplevel"]).decode().strip())
    except GitError:
        return Path.cwd()


def _decode(data: bytes) -> str | None:
    if len(data) > MAX_BYTES or b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def staged_blobs(root: Path) -> Iterable[Blob]:
    names = _git(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"], root).split(b"\0")
    for name in filter(None, names):
        text = _decode(_git(["show", f":{name.decode()}"], root))
        if text is not None:
            yield name.decode(), text


def tree_blobs(root: Path) -> Iterable[Blob]:
    for name in filter(None, _git(["ls-files", "-z"], root).split(b"\0")):
        p = root / name.decode()
        if p.is_file():
            text = _decode(p.read_bytes())
            if text is not None:
                yield name.decode(), text


def commit_blobs(root: Path, sha: str) -> Iterable[Blob]:
    raw = _git(["diff-tree", "-r", "--root", "--no-renames", "--diff-filter=ACM", "-z", sha], root)
    fields = [f for f in raw.split(b"\0") if f]
    if fields and not fields[0].startswith(b":"):
        fields = fields[1:]  # leading commit id line when diff-tree echoes it
    for meta, name in zip(fields[::2], fields[1::2], strict=False):
        blob = meta.split()[3].decode()
        text = _decode(_git(["cat-file", "blob", blob], root))
        if text is not None:
            yield name.decode(), text


def _file_blob(root: Path, p: Path) -> Blob | None:
    try:
        rel = p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = p.as_posix()
    text = _decode(p.read_bytes())
    return None if text is None else (rel, text)


def path_blobs(root: Path, paths: Sequence[str]) -> Iterable[Blob]:
    """Explicit files, and every file under an explicit directory.

    A directory used to yield nothing at all, so `--paths app tests` printed `0 finding(s)`
    and exited 0 while scanning not one byte. A path that is neither file nor directory is a
    typo, and a typo that exits 0 is worse than useless, so it is a usage error (exit 2).
    """
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for sub in sorted(p.rglob("*")):
                if ".git" in sub.parts or not sub.is_file():
                    continue
                blob = _file_blob(root, sub)
                if blob is not None:
                    yield blob
        elif p.is_file():
            blob = _file_blob(root, p)
            if blob is not None:
                yield blob
        else:
            raise GitError(f"no such file or directory: {raw}")


# --------------------------------------------------------------------------- driver


def run(
    blobs: Iterable[Blob],
    scope: str,
    ignore_file: Path,
    root: Path,
    *,
    use_densify: bool = True,
    suppress: bool = True,
    quiet: bool = False,
    full: bool = False,
    out: Callable[[str], object] = print,
) -> int:
    entries, warnings = load_ignore(ignore_file)
    used: set[int] = set()
    unignored: list[Finding] = []
    for path, text in blobs:
        for f in scan_text(path, text, use_densify=use_densify, suppress=suppress):
            hit = [e for e in entries if _entry_matches(e, f, scope)]
            if hit:
                used.update(e.lineno for e in hit)
            else:
                unignored.append(f)
    for e in entries:
        relevant = e.scope == "tree" if scope == "tree" else e.scope != "tree" and scope.startswith(e.scope)
        if e.scope == "tree" and not (root / e.path).exists():
            warnings.append(f"{ignore_file.name}:{e.lineno}: stale entry, '{e.path}' no longer exists")
        elif full and relevant and e.lineno not in used:
            warnings.append(f"{ignore_file.name}:{e.lineno}: stale entry, {e.path} no longer has a {e.rule} finding")
    for f in unignored:
        out(f.format())
    if not quiet:
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        print(f"scan_secrets: {len(unignored)} finding(s)", file=sys.stderr)
    return 1 if unignored else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="scan the staged content of the index")
    mode.add_argument("--tree", action="store_true", help="scan all git-tracked files in the working tree")
    mode.add_argument("--commit", metavar="SHA", help="scan every blob a commit adds or changes")
    mode.add_argument("--paths", nargs="+", metavar="FILE", help="scan explicit files")
    ap.add_argument("--quiet", action="store_true", help="findings only: no warnings, no summary")
    ap.add_argument("--ignore-file", type=Path, help=f"default: <repo root>/{IGNORE_FILE}")
    ap.add_argument("--raw-only", action="store_true", help="diagnostic: skip the densified view")
    ap.add_argument("--no-suppress", action="store_true", help="diagnostic: also report placeholder values")
    args = ap.parse_args(argv)
    root = repo_root()
    ignore_file = args.ignore_file or root / IGNORE_FILE
    try:
        if args.staged:
            blobs, scope = staged_blobs(root), "tree"
        elif args.tree:
            blobs, scope = tree_blobs(root), "tree"
        elif args.commit:
            scope = _git(["rev-parse", "--verify", f"{args.commit}^{{commit}}"], root).decode().strip()
            blobs = commit_blobs(root, scope)
        else:
            blobs, scope = path_blobs(root, args.paths), "tree"
        return run(
            blobs,
            scope,
            ignore_file,
            root,
            use_densify=not args.raw_only,
            suppress=not args.no_suppress,
            quiet=args.quiet,
            full=args.tree or bool(args.commit),
        )
    except GitError as e:
        print(f"scan_secrets: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
