"""``GET /oauth/consent``: the consent page of Supabase's OAuth 2.1 server (issue #50).

When an OAuth client (claude.ai, the MCP Inspector) asks for access, Supabase sends the
user to the project's Site URL + authorization path, which is this page, with
``?authorization_id=...``. The page signs the user in if needed and shows which app asks
and where it will send them back. It then approves or denies through supabase-js. Supabase
answers with the client's redirect URL (with a code or an error), and the page goes there.

The server only serves the page; everything else runs in the browser with the user's own
session, against Supabase. Hardened because the page has an Allow button and shows text
that an OAuth client chose:

- ``frame-ancestors 'none'`` and ``X-Frame-Options: DENY``: it cannot be framed, so nobody
  can trick a click on Allow (clickjacking).
- CSP: scripts are only the pinned supabase-js (with SRI) and this page's inline script,
  by hash; the page connects only to Supabase; no forms, no base URL, no plugins.
- The client's name, redirect URI and scopes are set with ``textContent``, never as HTML.
- ``authorization_id`` must match a strict pattern before it goes into an API path.
- ``Referrer-Policy: no-referrer`` and ``Cache-Control: no-store``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from functools import lru_cache
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response

from mcp_server.config import settings

# supabase-js 2.120.0 has auth.oauth.getAuthorizationDetails / approveAuthorization /
# denyAuthorization. Pinned, with the SRI hash of exactly this file: a changed file on the
# CDN does not run. To upgrade, change both (hash: openssl dgst -sha384 -binary | base64).
SUPABASE_JS_URL = "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2.120.0/dist/umd/supabase.min.js"
SUPABASE_JS_SRI = "sha384-WNkkpSDVun++lc5olg6hk3UJoG6WIndnfdfLtjOTYBJYWqroRMUETn46wGgXAmM5"

_STYLE = """
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
       background: #0a0f1c; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 520px; margin: 0 auto; padding: 2.5rem 1.5rem; }
.logo { font-size: 1.25rem; font-weight: 800; color: #60a5fa; margin-bottom: 2rem; }
h1 { font-size: 1.5rem; font-weight: 700; margin-bottom: 1rem; line-height: 1.3; }
p { color: #94a3b8; line-height: 1.6; margin-bottom: 1rem; }
.card { background: #1e293b; border: 1px solid #334155; border-radius: 12px;
        padding: 1.25rem; margin-bottom: 1.25rem; }
.label { font-size: 0.8rem; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.04em; }
.value { color: #e2e8f0; font-weight: 600; margin: 0.25rem 0 0.75rem; word-break: break-all; }
.small { font-size: 0.8rem; color: #94a3b8; word-break: break-all; margin-bottom: 0.75rem; }
ul { margin: 0.25rem 0 0.5rem 1.25rem; color: #e2e8f0; }
.row { display: flex; gap: 0.75rem; }
.btn { flex: 1; padding: 0.75rem 1rem; border: none; border-radius: 8px; font-size: 1rem;
       font-weight: 600; cursor: pointer; background: #3b82f6; color: white; }
.btn:hover { background: #2563eb; }
.btn:disabled { background: #475569; cursor: not-allowed; }
.btn-secondary { background: #334155; }
.btn-secondary:hover { background: #475569; }
.link { background: none; border: none; color: #60a5fa; cursor: pointer; font-size: 0.875rem; padding: 0; }
.field { margin-bottom: 1rem; }
.field label { display: block; margin-bottom: 0.25rem; color: #94a3b8; font-size: 0.875rem; }
.field input { width: 100%; padding: 0.625rem; background: #0f172a; border: 1px solid #334155;
               border-radius: 8px; color: #e2e8f0; font-size: 1rem; }
.msg { padding: 0.75rem; border-radius: 8px; margin-bottom: 1rem; background: #3b1219; color: #fca5a5; }
.warn { font-size: 0.875rem; color: #fbbf24; }
.hidden { display: none; }
"""

# Placeholders __SUPABASE_URL__ and __ANON_KEY__ become JSON string literals.
_SCRIPT = """
const sb = window.supabase.createClient(__SUPABASE_URL__, __ANON_KEY__);
const ID_PATTERN = /^[A-Za-z0-9_-]{8,256}$/;
const authorizationId = new URLSearchParams(window.location.search).get('authorization_id');
const views = ['loading', 'error', 'signin', 'consent', 'done'];
let busy = false;

function show(view) {
  for (const v of views) document.getElementById('view-' + v).classList.toggle('hidden', v !== view);
}
function fail(text) {
  document.getElementById('error-text').textContent = text;
  show('error');
}
function hostOf(url) {
  try { return new URL(url).host || url; } catch (e) { return url; }
}
function go(url) {
  let scheme = '';
  try { scheme = new URL(url).protocol; } catch (e) { fail('The app sent an invalid return address.'); return; }
  if (['javascript:', 'data:', 'vbscript:', 'file:', 'blob:'].includes(scheme)) {
    fail('The app sent an unsafe return address.');
    return;
  }
  document.getElementById('done-host').textContent = hostOf(url);
  show('done');
  window.location.assign(url);
}

async function load() {
  if (!authorizationId || !ID_PATTERN.test(authorizationId)) {
    fail('This link is missing a valid authorization request. Start again from the app that sent you here.');
    return;
  }
  const { data: sessionData } = await sb.auth.getSession();
  const session = sessionData.session;
  if (!session) { show('signin'); return; }

  const { data, error } = await sb.auth.oauth.getAuthorizationDetails(authorizationId);
  if (error || !data) {
    fail((error && error.message) || 'This authorization request is invalid or has expired.');
    return;
  }
  if (!('authorization_id' in data) && data.redirect_url) {
    go(data.redirect_url);  // consented before: Supabase returns where to go
    return;
  }

  const clientName = (data.client && data.client.name) || 'An unnamed app';
  for (const el of document.querySelectorAll('.client-name')) el.textContent = clientName;
  document.getElementById('redirect-host').textContent = hostOf(data.redirect_uri || '');
  document.getElementById('redirect-uri').textContent = data.redirect_uri || '';
  document.getElementById('account-email').textContent = session.user.email || session.user.id;

  const scopes = (data.scope || '').split(' ').filter(Boolean);
  const list = document.getElementById('scope-list');
  list.replaceChildren(...scopes.map((s) => { const li = document.createElement('li'); li.textContent = s; return li; }));
  document.getElementById('scope-block').classList.toggle('hidden', scopes.length === 0);
  show('consent');
}

async function decide(approve) {
  if (busy) return;
  busy = true;
  for (const b of document.querySelectorAll('#view-consent button')) b.disabled = true;
  const { data, error } = approve
    ? await sb.auth.oauth.approveAuthorization(authorizationId)
    : await sb.auth.oauth.denyAuthorization(authorizationId);
  if (error || !data || !data.redirect_url) {
    fail((error && error.message) || 'Supabase did not return where to go next.');
    return;
  }
  go(data.redirect_url);
}

async function signIn() {
  const email = document.getElementById('email').value.trim();
  const password = document.getElementById('password').value;
  const msg = document.getElementById('signin-msg');
  msg.classList.add('hidden');
  if (!email || !password) { msg.textContent = 'Enter your email and password.'; msg.classList.remove('hidden'); return; }
  const btn = document.getElementById('signin-btn');
  btn.disabled = true;
  const { error } = await sb.auth.signInWithPassword({ email, password });
  btn.disabled = false;
  if (error) { msg.textContent = error.message; msg.classList.remove('hidden'); return; }
  show('loading');
  await load();
}

async function signOut() {
  await sb.auth.signOut();
  show('signin');
}

document.getElementById('signin-btn').addEventListener('click', signIn);
document.getElementById('password').addEventListener('keydown', (e) => { if (e.key === 'Enter') signIn(); });
document.getElementById('approve-btn').addEventListener('click', () => decide(true));
document.getElementById('deny-btn').addEventListener('click', () => decide(false));
document.getElementById('signout-btn').addEventListener('click', signOut);
load().catch((e) => fail('Something went wrong: ' + (e && e.message ? e.message : e)));
"""

_BODY = """
<div class="container">
  <div class="logo">Geo-Insights</div>

  <div id="view-loading"><p>Loading&hellip;</p></div>

  <div id="view-error" class="hidden">
    <h1>Cannot continue</h1>
    <div class="msg" id="error-text"></div>
  </div>

  <div id="view-signin" class="hidden">
    <h1>Sign in to continue</h1>
    <p>An app wants to connect to your Geo-Insights account. Sign in first.</p>
    <div class="msg hidden" id="signin-msg"></div>
    <div class="field"><label for="email">Email</label><input type="email" id="email" autocomplete="email"></div>
    <div class="field"><label for="password">Password</label>
      <input type="password" id="password" autocomplete="current-password"></div>
    <div class="row"><button class="btn" id="signin-btn" type="button">Sign in</button></div>
    <p class="small">No account yet? <a href="/auth" target="_blank" rel="noopener">Create one</a>,
      confirm your email, then come back to this page.</p>
  </div>

  <div id="view-consent" class="hidden">
    <h1><span class="client-name"></span> wants to connect to your Geo-Insights account</h1>
    <div class="card">
      <div class="label">App</div>
      <div class="value client-name"></div>
      <div class="label">After you choose, you go back to</div>
      <div class="value" id="redirect-host"></div>
      <div class="small" id="redirect-uri"></div>
      <div id="scope-block">
        <div class="label">Requested</div>
        <ul id="scope-list"></ul>
      </div>
    </div>
    <p>If you allow this, the app gets a token that acts as your Geo-Insights account: it can use
      the Geo-Insights tools with your plan, as you.</p>
    <p class="warn">Only allow apps you trust and that you just asked to connect.</p>
    <div class="card">
      <div class="label">Signed in as</div>
      <div class="value" id="account-email"></div>
      <button class="link" id="signout-btn" type="button">Not you? Sign out</button>
    </div>
    <div class="row">
      <button class="btn btn-secondary" id="deny-btn" type="button">Deny</button>
      <button class="btn" id="approve-btn" type="button">Allow</button>
    </div>
  </div>

  <div id="view-done" class="hidden">
    <h1>Done</h1>
    <p>Returning you to <strong id="done-host"></strong>&hellip;</p>
  </div>
</div>
"""


def _js_string(value: str) -> str:
    """A JavaScript string literal for *value* that cannot close the <script> element."""
    return json.dumps(value).replace("</", "<\\/")


def _csp_hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"


@lru_cache(maxsize=4)
def render(supabase_url: str, anon_key: str) -> tuple[str, str]:
    """The page's HTML and its Content-Security-Policy, for one Supabase project and key."""
    script = _SCRIPT.replace("__SUPABASE_URL__", _js_string(supabase_url)).replace(
        "__ANON_KEY__", _js_string(anon_key)
    )
    parts = urlsplit(supabase_url)
    supabase_origin = f"{parts.scheme}://{parts.netloc}"
    csp = "; ".join([
        "default-src 'none'",
        f"script-src {_csp_hash(script)} {SUPABASE_JS_URL}",
        f"style-src {_csp_hash(_STYLE)}",
        f"connect-src {supabase_origin}",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ])
    html = (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"UTF-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">\n"
        "<meta name=\"referrer\" content=\"no-referrer\">\n"
        "<title>Geo-Insights: connect an app</title>\n"
        f"<style>{_STYLE}</style>\n</head>\n<body>{_BODY}"
        f"<script src=\"{SUPABASE_JS_URL}\" integrity=\"{SUPABASE_JS_SRI}\" crossorigin=\"anonymous\"></script>\n"
        f"<script>{script}</script>\n</body>\n</html>\n"
    )
    return html, csp


async def consent_page(request: Request) -> Response:
    """Serve the consent page; 503 when this server has no Supabase key to sign in with."""
    if not settings.supabase_project_url or not settings.supabase_anon_key:
        return PlainTextResponse("Sign-in is not configured on this server.", status_code=503,
                                 headers={"Cache-Control": "no-store"})
    html, csp = render(settings.supabase_project_url, settings.supabase_anon_key)
    return HTMLResponse(html, headers={
        "Content-Security-Policy": csp,
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
