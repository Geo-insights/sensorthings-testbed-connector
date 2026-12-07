"""The OAuth consent page (issue #50): served with strict headers, nothing reflected.

Supabase's OAuth 2.1 server sends users to Site URL + /oauth/consent?authorization_id=...;
the page signs them in and approves or denies in the browser. These tests check what the
server controls: the route, the headers, that the CSP hashes match the inline code, that
the supabase-js script is pinned with SRI, and that request input never reaches the HTML.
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


def test_the_server_serves_the_page_at_the_supabase_authorization_path() -> None:
    from mcp_server import server

    assert any(getattr(r, "path", None) == "/oauth/consent" for r in server.app.routes)


def test_page_is_served_with_frame_and_cache_protection(client: TestClient) -> None:
    resp = client.get("/oauth/consent?authorization_id=abcdef123456")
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
    assert csp["connect-src"] == URL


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
    html = client.get("/oauth/consent", params={"authorization_id": evil, "next": evil}).text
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
