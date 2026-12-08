"""Tests for Stripe payment integration and Supabase scope management.

protects: webhook signature verification, checkout session creation,
          scope grant/revoke, error handling
fails_when: invalid signatures accepted, scopes not updated, checkout fails
no_claim: actual Stripe API calls, real Supabase writes
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# -- payments.py (Supabase scope management) --------------------------------


@pytest.mark.asyncio
async def test_grant_premium_updates_scopes():
    """grant_premium adds mcp:tools:premium to user app_metadata."""
    from mcp_server.payments import grant_premium

    mock_client = AsyncMock()

    # Mock GET (current user) → user has only free scope
    get_response = MagicMock()
    get_response.json.return_value = {
        "id": "user-123",
        "app_metadata": {"mcp_scopes": ["mcp:tools:free"]},
    }
    get_response.raise_for_status = MagicMock()

    # Mock PUT (update user) → success
    put_response = MagicMock()
    put_response.raise_for_status = MagicMock()

    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=get_response)
    mock_client.put = AsyncMock(return_value=put_response)

    with (
        patch("mcp_server.payments.settings") as mock_settings,
        patch("mcp_server.payments.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.supabase_service_role_key = "test-service-role-key"
        mock_settings.supabase_project_url = "https://test.supabase.co"

        result = await grant_premium("user-123")

    assert result is True
    # Verify PUT was called with premium scope added
    put_call = mock_client.put.call_args
    body = put_call.kwargs["json"]
    assert "mcp:tools:premium" in body["app_metadata"]["mcp_scopes"]
    assert "mcp:tools:free" in body["app_metadata"]["mcp_scopes"]


@pytest.mark.asyncio
async def test_revoke_premium_removes_scope():
    """revoke_premium removes mcp:tools:premium but keeps free."""
    from mcp_server.payments import revoke_premium

    mock_client = AsyncMock()

    get_response = MagicMock()
    get_response.json.return_value = {
        "id": "user-123",
        "app_metadata": {"mcp_scopes": ["mcp:tools:free", "mcp:tools:premium"]},
    }
    get_response.raise_for_status = MagicMock()

    put_response = MagicMock()
    put_response.raise_for_status = MagicMock()

    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=get_response)
    mock_client.put = AsyncMock(return_value=put_response)

    with (
        patch("mcp_server.payments.settings") as mock_settings,
        patch("mcp_server.payments.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.supabase_service_role_key = "test-service-role-key"
        mock_settings.supabase_project_url = "https://test.supabase.co"

        result = await revoke_premium("user-123")

    assert result is True
    put_call = mock_client.put.call_args
    body = put_call.kwargs["json"]
    assert "mcp:tools:premium" not in body["app_metadata"]["mcp_scopes"]
    assert "mcp:tools:free" in body["app_metadata"]["mcp_scopes"]


@pytest.mark.asyncio
async def test_grant_premium_fails_without_service_role_key():
    """grant_premium returns False when service_role key is not configured."""
    from mcp_server.payments import grant_premium

    with patch("mcp_server.payments.settings") as mock_settings:
        mock_settings.supabase_service_role_key = ""
        result = await grant_premium("user-123")
    assert result is False


# -- stripe_webhook.py (webhook handler) -----------------------------------


@pytest.mark.asyncio
async def test_webhook_rejects_invalid_signature():
    """Webhook returns 400 for invalid Stripe signature."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from mcp_server.stripe_webhook import stripe_webhook_endpoint

    test_app = Starlette(routes=[
        Route("/webhook/stripe", stripe_webhook_endpoint, methods=["POST"]),
    ])
    client = TestClient(test_app)

    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_webhook_secret = "whsec_test_xxx"
        resp = client.post(
            "/webhook/stripe",
            content=b'{"type": "test"}',
            headers={"stripe-signature": "bad-sig"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_checkout_completed_grants_premium():
    """checkout.session.completed event triggers grant_premium."""
    from mcp_server.stripe_webhook import _handle_checkout_completed

    with patch("mcp_server.stripe_webhook.grant_premium", new_callable=AsyncMock) as mock_grant:
        mock_grant.return_value = True
        await _handle_checkout_completed({
            "id": "cs_test_123",
            "client_reference_id": "user-abc",
            "customer_details": {"email": "test@example.com"},
        })
        mock_grant.assert_awaited_once_with("user-abc")


@pytest.mark.asyncio
async def test_webhook_checkout_without_user_id():
    """checkout.session.completed without client_reference_id is skipped."""
    from mcp_server.stripe_webhook import _handle_checkout_completed

    with patch("mcp_server.stripe_webhook.grant_premium", new_callable=AsyncMock) as mock_grant:
        await _handle_checkout_completed({
            "id": "cs_test_123",
            "customer_details": {"email": "test@example.com"},
        })
        mock_grant.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_subscription_deleted_revokes_premium():
    """customer.subscription.deleted event triggers revoke_premium."""
    from mcp_server.stripe_webhook import _handle_subscription_deleted

    with patch("mcp_server.stripe_webhook.revoke_premium", new_callable=AsyncMock) as mock_revoke:
        mock_revoke.return_value = True
        await _handle_subscription_deleted({
            "id": "sub_test_123",
            "metadata": {"supabase_user_id": "user-abc"},
        })
        mock_revoke.assert_awaited_once_with("user-abc")


@pytest.mark.asyncio
async def test_webhook_subscription_deleted_without_user_id():
    """subscription.deleted without metadata.supabase_user_id is skipped."""
    from mcp_server.stripe_webhook import _handle_subscription_deleted

    with patch("mcp_server.stripe_webhook.revoke_premium", new_callable=AsyncMock) as mock_revoke:
        await _handle_subscription_deleted({
            "id": "sub_test_123",
            "metadata": {},
        })
        mock_revoke.assert_not_awaited()


# -- stripe_webhook.py (checkout session creation) -------------------------


@pytest.mark.asyncio
async def test_checkout_returns_503_without_price():
    """Checkout endpoint returns 503 when STRIPE_PRICE_ID is not set."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from mcp_server.stripe_webhook import create_checkout_endpoint

    test_app = Starlette(routes=[
        Route("/checkout", create_checkout_endpoint, methods=["POST"]),
    ])
    client = TestClient(test_app)

    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_price_id = ""
        resp = client.post("/checkout", json={"user_id": "u1", "email": "a@b.com"})

    assert resp.status_code == 503
    assert resp.json()["error"] == "not_configured"


def _checkout_app(verify_result):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from mcp_server.stripe_webhook import create_checkout_endpoint

    async def verify(token: str):  # type: ignore[no-untyped-def]
        return verify_result

    app = Starlette(routes=[Route("/checkout", create_checkout_endpoint, methods=["POST"])])
    app.state.authenticator_factory = lambda: SimpleNamespace(jwt=SimpleNamespace(verify=verify))
    return TestClient(app)


def test_checkout_needs_a_login():
    """protects=/checkout takes the user from the token; fails_when=a body user_id is trusted"""
    client = _checkout_app(None)
    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_price_id = "price_test_123"
        resp = client.post("/checkout", json={"user_id": "someone-else", "email": "a@b.com"})
    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"


def test_checkout_refuses_an_invalid_token():
    from mcp_server.auth import INVALID

    client = _checkout_app(INVALID)
    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_price_id = "price_test_123"
        resp = client.post("/checkout", json={}, headers={"Authorization": "Bearer bad"})
    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid_token"


def test_checkout_uses_the_token_user_not_the_body():
    from mcp_server.auth import SCOPE_FREE, AuthContext

    caller = AuthContext(authenticated=True, user_id="token-user", email="t@example.test",
                         scopes=frozenset({SCOPE_FREE}), auth_method="session", failure=None)
    client = _checkout_app(caller)
    session = MagicMock(id="cs_1", url="https://checkout.stripe.test/cs_1")
    with patch("mcp_server.stripe_webhook.settings") as mock_settings, \
            patch("mcp_server.stripe_webhook.stripe.checkout.Session.create", return_value=session) as create:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_price_id = "price_test_123"
        resp = client.post("/checkout", json={"user_id": "someone-else"}, headers={"Authorization": "Bearer ok"})
    assert resp.status_code == 200
    assert create.call_args.kwargs["client_reference_id"] == "token-user"
    assert create.call_args.kwargs["customer_email"] == "t@example.test"
    assert create.call_args.kwargs["subscription_data"]["metadata"]["supabase_user_id"] == "token-user"


# -- stripe_enabled --------------------------------------------------------


def test_stripe_enabled_with_key():
    from mcp_server.stripe_webhook import stripe_enabled

    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        assert stripe_enabled() is True


def test_stripe_disabled_without_key():
    from mcp_server.stripe_webhook import stripe_enabled

    with patch("mcp_server.stripe_webhook.settings") as mock_settings:
        mock_settings.stripe_secret_key = ""
        assert stripe_enabled() is False
