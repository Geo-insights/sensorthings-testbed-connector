"""The OAuth consent page (#50, #54): served with strict headers, nothing reflected.

/authorize of this server's own OAuth server sends users to /oauth/consent?request=...;
the page signs them in with supabase-js and posts Allow or Deny to this server. These
tests check what the server controls: the route, the headers, that the CSP hashes match
the inline code, that the supabase-js script is pinned with SRI, and that request input
never reaches the HTML. The decision endpoint is tested in test_mcp_oauth_server.py.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import re

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from mcp_server import consent_page as cp

URL = "https://example.supabase.co"
ANON = "anon-test-key"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(cp, "settings", dataclasses.replace(
        cp.settings, supabase_project_url=URL, supabase_anon_key=ANON,
        supabase_service_role_key="service-role-must-not-leak"))
    return TestClient(Starlette(routes=[Route("/oauth/consent", cp.consent_page)]))


def _sha256(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


def _csp(resp) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {d.split(" ", 1)[0]: d.split(" ", 1)[1] if " " in d else ""
            for d in (p.strip() for p in resp.headers["content-security-policy"].split(";"))}


def test_the_server_serves_the_page_where_authorize_sends_users() -> None:
    from mcp_server import server

    assert any(getattr(r, "path", None) == "/oauth/consent" for r in server.app.routes)


def test_page_is_served_with_frame_and_cache_protection(client: TestClient) -> None:
    resp = client.get("/oauth/consent?request=abcdef123456")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    csp = _csp(resp)
    assert csp["default-src"] == "'none'"
    assert csp["frame-ancestors"] == "'none'"
    assert csp["base-uri"] == "'none'"
    assert csp["form-action"] == "'none'"
    assert csp["connect-src"] == f"'self' {URL}"


def test_csp_allows_exactly_the_inline_script_and_style_by_hash(client: TestClient) -> None:
    resp = client.get("/oauth/consent")
    html, csp = resp.text, _csp(resp)
    inline = re.findall(r"<script>(.*?)</script>", html, re.S)
    styles = re.findall(r"<style>(.*?)</style>", html, re.S)
    assert len(inline) == 1 and len(styles) == 1
    assert csp["script-src"].split() == [_sha256(inline[0]), cp.SUPABASE_JS_URL]
    assert csp["style-src"] == _sha256(styles[0])
    assert "'unsafe-inline'" not in resp.headers["content-security-policy"]
    assert "style=" not in html and "onclick=" not in html  # inline attributes would be blocked


def test_supabase_js_is_pinned_with_subresource_integrity(client: TestClient) -> None:
    html = client.get("/oauth/consent").text
    assert re.search(r"supabase-js@\d+\.\d+\.\d+/", cp.SUPABASE_JS_URL)
    assert (f'<script src="{cp.SUPABASE_JS_URL}" integrity="{cp.SUPABASE_JS_SRI}" '
            'crossorigin="anonymous"></script>') in html
    assert cp.SUPABASE_JS_SRI.startswith("sha384-")


def test_request_input_is_not_reflected(client: TestClient) -> None:
    evil = "<img src=x onerror=alert(1)>"
    html = client.get("/oauth/consent", params={"request": evil, "next": evil}).text
    assert evil not in html and "onerror" not in html


def test_client_text_is_only_ever_set_as_text() -> None:
    html, _ = cp.render(URL, ANON)
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script, sink
    assert "textContent" in script


def test_page_carries_the_anon_key_and_never_the_service_role_key(client: TestClient) -> None:
    html = client.get("/oauth/consent").text
    assert f'createClient("{URL}", "{ANON}")' in html
    assert "service-role-must-not-leak" not in html


def test_config_values_cannot_close_the_script_element() -> None:
    html, _ = cp.render(URL, "key</script><script>alert(1)//")
    assert html.count("</script>") == 2  # supabase-js and the inline script, nothing injected


def test_without_an_anon_key_the_page_says_sign_in_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cp, "settings", dataclasses.replace(cp.settings, supabase_anon_key=""))
    resp = TestClient(Starlette(routes=[Route("/oauth/consent", cp.consent_page)])).get("/oauth/consent")
    assert resp.status_code == 503
    assert "not configured" in resp.text


def test_consent_view_shows_client_name_and_redirect_host_before_allow() -> None:
    """Required before dynamic client registration goes on: with self-registered clients,
    the name and where the code goes are all a user has to judge the request by."""
    html, _ = cp.render(URL, ANON)
    view = html[html.index('id="view-consent"'):]
    view = view[:view.index('id="approve-btn"')]
    assert 'class="value client-name"' in view
    assert 'id="redirect-host"' in view and 'id="redirect-uri"' in view
    assert "not verified" in view  # anyone can register an app under any name
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    filled = script[script.index("for (const el of document.querySelectorAll('.client-name'))"):
                    script.index("show('consent')")]
    assert "el.textContent = details.client_name" in filled
    assert "getElementById('redirect-host').textContent = details.redirect_host" in filled
    assert "getElementById('redirect-uri').textContent = details.redirect_uri" in filled


def test_the_decision_goes_to_this_server_with_the_session_token() -> None:
    """Not to Supabase's OAuth server (switched off after #54), and never in the URL."""
    html, _ = cp.render(URL, ANON)
    script = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    assert "fetch('/oauth/consent/decision'" in script and "method: 'POST'" in script
    assert "'Authorization': 'Bearer ' + session.access_token" in script
    assert "fetch('/oauth/consent/request?id=' + encodeURIComponent(requestId)" in script
    assert "auth.oauth" not in script and "authorization_id" not in script


def test_the_sign_in_view_says_where_to_create_an_account() -> None:
    html, _ = cp.render(URL, ANON)
    view = html[html.index('id="view-signin"'):html.index('id="view-consent"')]
    assert 'href="/auth"' in view and 'rel="noopener"' in view


def test_email_links_on_the_bare_host_reach_the_auth_page() -> None:
    """Supabase's Site URL is this host: confirm and reset links land on / with a fragment."""
    from mcp_server import pages, server

    resp = TestClient(server.app).get("/", follow_redirects=False)
    assert resp.status_code == 307 and resp.headers["location"] == "/auth"
    html = TestClient(Starlette(routes=[Route("/auth", pages.auth_page)])).get("/auth").text
    assert "emailRedirectTo: window.location.origin + '/auth'" in html
    assert "hashParams.get('error')" in html and "otp_expired" in html

