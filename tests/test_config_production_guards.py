"""Runtime configuration guard tests for API hardening."""
from pathlib import Path

import pytest
from alembic.config import Config as AlembicConfig
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory

from app.config import Settings


def _settings():
    return Settings(environment="test")


def test_production_requires_admin_metrics_and_disables_api_docs():
    with pytest.raises(ValueError, match="METRICS_REQUIRE_ADMIN must remain true"):
        _settings().model_copy(update={
            "environment": "production",
            "metrics_require_admin": False,
        })._production_security_requirements()

    with pytest.raises(ValueError, match="DOCS_ENABLED must remain false"):
        _settings().model_copy(update={
            "environment": "production",
            "docs_enabled": True,
        })._production_security_requirements()


def test_paper_staging_market_scanner_is_staging_only_and_disabled_by_default():
    assert _settings().paper_staging_market_scanner_enabled is False
    # Keep the staging API's unrelated startup requirements satisfied so this
    # assertion isolates the market-scanner environment boundary.
    _settings().model_copy(update={
        "environment": "staging",
        "paper_staging_market_scanner_enabled": True,
        "supabase_url": "https://atlas-test.supabase.co",
        "supabase_anon_key": "test-supabase-anon-key",
        "funding_webhook_secret": "test-funding-webhook-secret",
        "forwarded_allow_ips": "127.0.0.1",
        "model_signing_public_key": "test-model-signing-public-key",
    })._production_security_requirements()
    with pytest.raises(ValueError, match="PAPER_STAGING_MARKET_SCANNER_ENABLED may only be true in staging"):
        _settings().model_copy(update={
            "environment": "production",
            "paper_staging_market_scanner_enabled": True,
        })._production_security_requirements()


def test_request_body_limit_must_be_non_negative_and_enabled_in_staging_and_production():
    with pytest.raises(ValueError, match="MAX_REQUEST_BODY_BYTES must be >= 0"):
        _settings().model_copy(update={
            "max_request_body_bytes": -1,
        })._production_security_requirements()

    with pytest.raises(ValueError, match="MAX_REQUEST_BODY_BYTES must be > 0"):
        _settings().model_copy(update={
            "environment": "staging",
            "max_request_body_bytes": 0,
        })._production_security_requirements()


def test_development_or_test_may_disable_request_body_limit():
    _settings().model_copy(update={
        "max_request_body_bytes": 0,
    })._production_security_requirements()

@pytest.mark.parametrize(
    "field",
    ["max_slippage_bps", "max_spread_bps"],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_market_quality_ceilings_must_be_finite_and_non_negative(field, value):
    with pytest.raises(ValueError, match="MAX_SLIPPAGE_BPS and MAX_SPREAD_BPS"):
        Settings(environment="test", **{field: value})


def test_zero_market_quality_ceilings_are_valid():
    settings = Settings(
        environment="test",
        max_slippage_bps=0.0,
        max_spread_bps=0.0,
    )
    assert settings.max_slippage_bps == 0.0
    assert settings.max_spread_bps == 0.0

@pytest.mark.parametrize(
    "field",
    [
        "initial_equity",
        "max_leverage",
        "risk_per_trade",
        "max_drawdown",
        "daily_loss_limit",
        "max_notional_usd",
        "max_position_notional_usd",
        "max_total_exposure_usd",
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_position_sizing_and_exposure_limits_reject_non_finite_or_negative(field, value):
    with pytest.raises(ValueError):
        Settings(environment="test", **{field: value})


@pytest.mark.parametrize("field", ["max_drawdown", "daily_loss_limit"])
def test_loss_limits_must_remain_fractional(field):
    with pytest.raises(ValueError, match="finite fractions"):
        Settings(environment="test", **{field: 1.0})


def test_zero_limits_are_explicit_trade_halts_not_unbounded_values():
    settings = Settings(
        environment="test",
        max_leverage=0.0,
        risk_per_trade=0.0,
        max_drawdown=0.0,
        daily_loss_limit=0.0,
        max_notional_usd=0.0,
        max_position_notional_usd=0.0,
        max_total_exposure_usd=0.0,
        max_open_positions=0,
    )
    assert settings.max_leverage == 0.0
    assert settings.risk_per_trade == 0.0
    assert settings.max_open_positions == 0

def test_initial_equity_and_open_position_count_cannot_disable_validation():
    with pytest.raises(ValueError, match="INITIAL_EQUITY"):
        Settings(environment="test", initial_equity=0.0)
    with pytest.raises(ValueError, match="MAX_OPEN_POSITIONS"):
        Settings(environment="test", max_open_positions=-1)

@pytest.mark.parametrize(
    "database_url",
    [
        "sqlite+aiosqlite:///./data/trading.db",
        "postgresql+asyncpg://atlas:secret@localhost:5432/atlas",
        "postgresql+asyncpg://atlas:secret@127.0.0.1:5432/atlas",
        "postgresql+asyncpg://atlas:secret@[::1]:5432/atlas",
        "postgresql+asyncpg://atlas:secret@localhost:5432/atlas?host=127.0.0.1:5432",
        "postgresql+asyncpg://atlas:secret@localhost:5432/atlas?hostaddr=::1",
    ],
)
def test_development_accepts_only_local_database_urls(database_url):
    Settings(
        environment="development",
        database_url=database_url,
        admin_token="dev-fixture-token",
    )


@pytest.mark.parametrize(
    "customer_paper_database_url",
    [
        "postgresql+asyncpg://atlas:secret@db.abcdefghijklmnop.supabase.co:5432/postgres",
        "postgresql+asyncpg://atlas:secret@aws-0-eu-west-1.pooler.supabase.com:5432/postgres",
    ],
)
def test_development_rejects_remote_customer_paper_database_url(customer_paper_database_url):
    with pytest.raises(
        ValueError,
        match="development environment may not point at a remote customer paper database",
    ):
        Settings(
            environment="development",
            database_url="sqlite+aiosqlite:///./data/trading.db",
            customer_paper_database_url=customer_paper_database_url,
        )


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://atlas:secret@db.example.com:5432/atlas",
        "postgresql+asyncpg://atlas:secret@localhost.attacker.example:5432/atlas",
        "postgresql+asyncpg://atlas:secret@127.0.0.1.attacker.example:5432/atlas",
        "postgresql+asyncpg://atlas:secret@localhost:5432/atlas?host=remote.example:5432",
        "postgresql+asyncpg://atlas:secret@127.0.0.1:5432/atlas?hostaddr=203.0.113.10",
        "postgresql+asyncpg://atlas:secret@localhost:5432/atlas?host=localhost:5432&host=remote.example:5432",
    ],
)
def test_development_rejects_remote_database_without_legacy_admin_token(database_url):
    with pytest.raises(
        ValueError,
        match="development environment may not point at a remote database",
    ):
        Settings(environment="development", database_url=database_url, admin_token="")


def test_development_rejects_legacy_admin_token_with_remote_database():
    with pytest.raises(
        ValueError,
        match="legacy ADMIN_TOKEN is not allowed against a remote database",
    ):
        Settings(
            environment="development",
            database_url="postgresql+asyncpg://atlas:secret@db.example.com:5432/atlas",
            admin_token="legacy-shared-token",
        )

def test_development_rejects_remote_host_query_override_with_legacy_admin_token():
    with pytest.raises(
        ValueError,
        match="legacy ADMIN_TOKEN is not allowed against a remote database",
    ):
        Settings(
            environment="development",
            database_url="postgresql+asyncpg://atlas:secret@localhost:5432/atlas?host=remote.example:5432",
            admin_token="legacy-shared-token",
        )


def test_test_environment_can_use_remote_postgresql_database():
    Settings(
        environment="test",
        database_url="postgresql+asyncpg://atlas:secret@db.example.com:5432/atlas",
    )



@pytest.mark.parametrize("value", [-0.1, float("nan"), float("inf"), float("-inf")])
def test_customer_paper_spot_taker_fee_must_be_finite_and_non_negative(value):
    with pytest.raises(ValueError, match="CUSTOMER_PAPER_SPOT_TAKER_BPS"):
        Settings(environment="test", customer_paper_spot_taker_bps=value)


def test_request_body_timeout_settings_are_finite_positive_and_ordered():
    Settings(
        environment="test",
        request_body_idle_timeout_seconds=5.0,
        request_body_total_timeout_seconds=60.0,
    )
    with pytest.raises(ValueError, match="request body timeouts"):
        Settings(environment="test", request_body_idle_timeout_seconds=float("nan"))
    with pytest.raises(ValueError, match="REQUEST_BODY_TOTAL_TIMEOUT_SECONDS"):
        Settings(
            environment="test",
            request_body_idle_timeout_seconds=10.0,
            request_body_total_timeout_seconds=5.0,
        )

def test_remote_development_database_is_allowed_only_during_active_alembic_context(monkeypatch):
    database_url = "postgresql+asyncpg://atlas:secret@recovery.example.com:5432/recovery"

    # CI may define a legacy shared token globally; isolate the remote-target
    # check so it proves the database guard itself, then test the token ban below.
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("admin_token", raising=False)

    # A caller-supplied environment variable must not grant a runtime bypass.
    monkeypatch.setenv("ATLAS_ALEMBIC_MIGRATION_MODE", "1")
    with pytest.raises(ValueError, match="development environment may not point at a remote database"):
        Settings(environment="development", database_url=database_url, admin_token="")

    monkeypatch.delenv("ATLAS_ALEMBIC_MIGRATION_MODE", raising=False)
    with pytest.raises(ValueError, match="development environment may not point at a remote database"):
        Settings(environment="development", database_url=database_url, admin_token="")

    config_source = (Path(__file__).resolve().parents[1] / "app" / "config.py").read_text(
        encoding="utf-8"
    )
    assert "except (AttributeError, ImportError, NameError, RuntimeError)" in config_source
    assert "ATLAS_ALEMBIC_MIGRATION_MODE" not in config_source

    root = Path(__file__).resolve().parents[1]
    alembic_config = AlembicConfig(str(root / "alembic.ini"))
    script_directory = ScriptDirectory.from_config(alembic_config)
    with EnvironmentContext(alembic_config, script_directory):
        Settings(environment="development", database_url=database_url, admin_token="")

        # The migration context never relaxes the legacy shared-admin-token ban.
        with pytest.raises(ValueError, match="legacy ADMIN_TOKEN is not allowed"):
            Settings(
                environment="development",
                database_url=database_url,
                admin_token="legacy-token",
            )

    alembic_env = (root / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "from app.db import Base" in alembic_env
    assert "ATLAS_ALEMBIC_MIGRATION_MODE" not in alembic_env
