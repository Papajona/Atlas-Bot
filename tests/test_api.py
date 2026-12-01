import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
pytest.importorskip("aiosqlite")
os.environ["ENVIRONMENT"] = "development"
# Keep the forced throw-away SQLite URL but isolate each pytest-xdist worker.
_worker = os.environ.get("PYTEST_XDIST_WORKER", "")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///./test_trading{'_' + _worker if _worker else ''}.db"
os.environ["BACKGROUND_RECONCILIATION_ENABLED"] = "false"
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token-for-pytest-only")

from fastapi.testclient import TestClient
from app import main as main_module
from app.main import app


def test_health_and_readiness_start():
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        r = client.get("/readyz")
        assert r.status_code == 200
        data = r.json()
        assert "checks" in data
        # 3.10+ renamed the paper-mode readiness check to "safe_trading_config"
        # (true whenever paper trading is on, or live trading is fully and
        # explicitly configured). Development/test env defaults to paper mode.
        assert data["checks"]["safe_trading_config"] is True


def test_metrics_endpoint_exists():
    with TestClient(app) as client:
        # /metrics is admin-gated by default (metrics_require_admin=True) since
        # Prometheus output can leak operational detail; unauthenticated access
        # must be rejected.
        r = client.get("/metrics")
        assert r.status_code == 401
        r = client.get("/metrics", headers={"x-admin-token": os.environ.get("ADMIN_TOKEN", "")})
        assert r.status_code == 200
        assert b"trader_http_requests_total" in r.content



class _CustomerQueryResult:
    def __init__(self, profile):
        self.profile = profile

    def scalar_one_or_none(self):
        return self.profile


class _CustomerIdentityDatabase:
    def __init__(self, profile):
        self.profile = profile

    async def execute(self, _statement):
        return _CustomerQueryResult(self.profile)

    async def flush(self):
        return None


def test_existing_active_profile_email_backfill_rejects_unconfirmed_auth_email(monkeypatch):
    auth_id = "11111111-2222-4333-8444-555555555555"
    profile = SimpleNamespace(
        auth_user_id=auth_id,
        email="",
        display_name="Existing customer",
        status="ACTIVE",
    )
    db = _CustomerIdentityDatabase(profile)

    async def verified_claims(_authorization, *, require_aal2=True):
        return {
            "sub": auth_id,
            "email": "existing@example.test",
            "email_confirmed_at": "2026-11-28T00:00:00Z",
        }

    async def auth_user(_token):
        return {
            "id": auth_id,
            "email": "unconfirmed@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main_module, "customer_claims", verified_claims)
    monkeypatch.setattr(main_module, "_supabase_user", auth_user)
    monkeypatch.setattr(main_module, "_bearer_token", lambda _authorization: "test-token")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(main_module.get_customer("Bearer test-token", db))

    assert raised.value.status_code == 403
    assert "confirmed email" in raised.value.detail.lower()



def test_active_profile_with_missing_jwt_email_requires_confirmed_auth_identity(monkeypatch):
    auth_id = "11111111-2222-4333-8444-555555555555"
    profile = SimpleNamespace(
        auth_user_id=auth_id,
        email="existing@example.test",
        display_name="Existing customer",
        status="ACTIVE",
    )
    db = _CustomerIdentityDatabase(profile)
    auth_calls = []
    identity_checks = []

    async def claims_without_email(_authorization, *, require_aal2=True):
        return {"sub": auth_id, "email": ""}

    async def confirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": auth_id,
            "email": "confirmed@example.test",
            "email_confirmed_at": "2026-12-01T00:00:00Z",
            "user_metadata": {},
        }

    async def legacy_email_conflict(_db, uid, email):
        identity_checks.append((uid, email))
        return False

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main_module, "customer_claims", claims_without_email)
    monkeypatch.setattr(main_module, "_supabase_user", confirmed_auth_user)
    monkeypatch.setattr(main_module, "_bearer_token", lambda _authorization: "test-token")
    monkeypatch.setattr(main_module, "_legacy_customer_email_conflict", legacy_email_conflict)
    monkeypatch.setattr(main_module, "_ensure_customer_subscription", ensure_subscription)

    returned_profile, _claims = asyncio.run(
        main_module.get_customer("Bearer test-token", db)
    )

    assert returned_profile is profile
    assert auth_calls == ["test-token"]
    # The current Auth email, not the stale persisted profile email, is checked.
    assert identity_checks == [(auth_id, "confirmed@example.test")]


@pytest.mark.parametrize(
    "negative_claims",
    [
        {"email_confirmed_at": None},
        {"email_verified": False},
        {"app_metadata": {"atlas_email_confirmed": False}},
        {"user_metadata": {"atlas_email_confirmed": True}},
    ],
)
def test_active_profile_rechecks_auth_for_missing_or_negative_confirmation_claims(
    monkeypatch, negative_claims
):
    auth_id = "11111111-2222-4333-8444-555555555555"
    profile = SimpleNamespace(
        auth_user_id=auth_id,
        email="existing@example.test",
        display_name="Existing customer",
        status="ACTIVE",
    )
    db = _CustomerIdentityDatabase(profile)
    auth_calls = []

    async def claims_with_untrusted_confirmation(_authorization, *, require_aal2=True):
        return {
            "sub": auth_id,
            "email": "existing@example.test",
            **negative_claims,
        }

    async def unconfirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": auth_id,
            "email": "existing@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main_module, "customer_claims", claims_with_untrusted_confirmation)
    monkeypatch.setattr(main_module, "_supabase_user", unconfirmed_auth_user)
    monkeypatch.setattr(main_module, "_bearer_token", lambda _authorization: "test-token")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(main_module.get_customer("Bearer test-token", db))

    assert raised.value.status_code == 403
    assert "confirmed email" in raised.value.detail.lower()
    assert auth_calls == ["test-token"]


def test_active_profile_with_positive_server_confirmation_claim_keeps_auth_fast_path(
    monkeypatch,
):
    auth_id = "11111111-2222-4333-8444-555555555555"
    profile = SimpleNamespace(
        auth_user_id=auth_id,
        email="existing@example.test",
        display_name="Existing customer",
        status="ACTIVE",
    )
    db = _CustomerIdentityDatabase(profile)

    async def confirmed_claims(_authorization, *, require_aal2=True):
        return {
            "sub": auth_id,
            "email": "existing@example.test",
            "app_metadata": {"atlas_email_confirmed": True},
            "user_metadata": {"atlas_email_confirmed": False},
        }

    async def unexpected_auth_call(_token):
        pytest.fail("a positively signed server confirmation claim should use the fast path")

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main_module, "customer_claims", confirmed_claims)
    monkeypatch.setattr(main_module, "_supabase_user", unexpected_auth_call)
    monkeypatch.setattr(main_module, "_ensure_customer_subscription", ensure_subscription)

    returned_profile, claims = asyncio.run(
        main_module.get_customer("Bearer test-token", db)
    )

    assert returned_profile is profile
    assert claims["app_metadata"]["atlas_email_confirmed"] is True


def test_existing_profile_without_display_name_backfills_from_verified_auth_metadata(monkeypatch):
    auth_id = "11111111-2222-4333-8444-555555555555"
    profile = SimpleNamespace(
        auth_user_id=auth_id,
        email="existing@example.test",
        display_name="",
        status="ACTIVE",
    )
    db = _CustomerIdentityDatabase(profile)
    auth_calls = []
    identity_checks = []

    async def confirmed_claims(_authorization, *, require_aal2=True):
        return {
            "sub": auth_id,
            "email": "existing@example.test",
            "app_metadata": {"atlas_email_confirmed": True},
            "user_metadata": {},
        }

    async def auth_user(token):
        auth_calls.append(token)
        return {
            "id": auth_id,
            "email": "existing@example.test",
            "email_confirmed_at": "2026-12-01T00:00:00Z",
            "user_metadata": {
                "given_name": "Atlas",
                "family_name": "Customer",
            },
        }

    async def no_legacy_email_conflict(_db, uid, email):
        identity_checks.append((uid, email))
        return False

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main_module, "customer_claims", confirmed_claims)
    monkeypatch.setattr(main_module, "_supabase_user", auth_user)
    monkeypatch.setattr(main_module, "_bearer_token", lambda _authorization: "test-token")
    monkeypatch.setattr(main_module, "_legacy_customer_email_conflict", no_legacy_email_conflict)
    monkeypatch.setattr(main_module, "_ensure_customer_subscription", ensure_subscription)

    returned_profile, _claims = asyncio.run(
        main_module.get_customer("Bearer test-token", db)
    )

    assert returned_profile is profile
    assert returned_profile.display_name == "Atlas Customer"
    assert auth_calls == ["test-token"]
    assert identity_checks == [(auth_id, "existing@example.test")]
