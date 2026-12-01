import asyncio
import os
import uuid
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_strategy_benchmark_capture_is_opt_in_and_private_by_default():
    schemas = (ROOT / "app" / "schemas.py").read_text(encoding="utf-8")
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    migration = (ROOT / "alembic" / "versions" / "0062_customer_benchmark_capture.py").read_text(encoding="utf-8")
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    customer = (ROOT / "app" / "templates" / "customer.html").read_text(encoding="utf-8")

    assert schemas.count("benchmark_opt_in: bool = False") == 2
    assert "if req.benchmark_opt_in:" in main
    assert "prompt_ciphertext" in service and "native_output_ciphertext" in service
    assert 'encrypt_text("atlas-benchmark-prompt-v1:" + prompt)' in service
    assert 'encrypt_text(\n            "atlas-benchmark-output-v1:" + json.dumps(' in service
    assert "RETENTION_DAYS = 90" in service
    assert "MAX_CAPTURES_PER_24_HOURS = 20" in service
    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "REVOKE ALL PRIVILEGES" in migration
    assert "FROM PUBLIC" in migration
    assert "hmac.new(" in service
    assert "prompt_fingerprint" in service
    assert "hashlib.sha256(prompt.encode" not in service
    assert "strategyBenchmarkOptIn" in customer and "labBenchmarkOptIn" in customer
    assert 'type="checkbox"' in customer
    assert "Delete my benchmark submissions" in customer
    assert "id=\"labBenchmarkCaptureResult\"" in customer


def test_benchmark_submissions_can_only_be_deleted_by_the_authenticated_owner():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    start = main.index('@app.delete("/api/customer/benchmark-captures")')
    route = main[start:start + 1200]
    assert "get_customer(authorization, db, require_aal2=True)" in route
    assert "BenchmarkPromptCapture.customer_id == profile.id" in route
    assert "delete(BenchmarkPromptCapture)" in route


def test_benchmark_capture_guard_flags_obvious_emails_and_credentials():
    from app.benchmark_capture import contains_obvious_sensitive_text

    assert contains_obvious_sensitive_text("Use BTC for trading; contact me at person@example.com")
    assert contains_obvious_sensitive_text("The API key is abc123; use this prompt")
    assert not contains_obvious_sensitive_text(
        "Buy BTC after a 1h breakout, stop at 1.5 ATR, target 2R, and risk 0.5%."
    )


def test_benchmark_rate_limit_serializes_postgres_customer_writes():
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    assert "pg_advisory_xact_lock" in service
    assert "MAX_CAPTURES_PER_24_HOURS = 20" in service



def test_benchmark_capture_encrypts_user_text_even_when_it_starts_with_enc_prefix():
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    assert '"atlas-benchmark-prompt-v1:" + prompt' in service
    assert '"atlas-benchmark-output-v1:" + json.dumps(' in service



def test_expired_benchmark_capture_cleanup_is_a_real_delete_operation():
    from datetime import datetime, timezone
    from app.benchmark_capture import purge_expired_benchmark_captures

    class Result:
        rowcount = 3

    class Database:
        statement = None

        async def execute(self, statement):
            self.statement = statement
            return Result()

    db = Database()
    deleted = asyncio.run(purge_expired_benchmark_captures(
        db, now=datetime(2026, 11, 19, tzinfo=timezone.utc)
    ))
    assert deleted == 3
    assert "DELETE" in str(db.statement).upper()
    assert "expires_at" in str(db.statement)


def test_benchmark_capture_retention_has_monitored_application_fallback():
    main = (ROOT / "app/main.py").read_text(encoding="utf-8")
    service = (ROOT / "app/benchmark_capture.py").read_text(encoding="utf-8")
    migration = (ROOT / "alembic/versions/0062_customer_benchmark_capture.py").read_text(encoding="utf-8")
    assert "async def _benchmark_capture_retention_loop" in main
    assert '"benchmark-capture-retention"' in main
    assert "_mark_worker_loop_success" in main
    assert "_mark_worker_loop_failure" in main
    assert "purge_expired_benchmark_captures(db)" in main
    assert "delete(BenchmarkPromptCapture)" in service
    assert "benchmark_capture_permissions" in main
    assert "permissions[\"can_delete\"]" in main
    assert "pg_cron" not in migration


def test_benchmark_consent_is_reset_after_each_request_and_on_prompt_edits():
    js = (ROOT / "app/static/customer-dashboard.js").read_text(encoding="utf-8")
    customer = (ROOT / "app/templates/customer.html").read_text(encoding="utf-8")
    assert "const benchmarkOptIn=!!consent?.checked" in js
    assert "if(consent)consent.checked=false" in js
    assert "document.getElementById('strategyPrompt')?.addEventListener('input'" in js
    assert "document.getElementById('labPrompt')?.addEventListener('input'" in js
    assert "labBenchmarkCaptureResult" in js
    assert js.index("labBenchmarkCaptureResult") < js.index("await validateCandidate(d.id)")
    assert "I confirm it contains no personal, account, contact, credential or other sensitive information." in customer



def test_benchmark_capture_runtime_role_has_only_required_table_access():
    migration = (ROOT / "alembic/versions/0062_customer_benchmark_capture.py").read_text(encoding="utf-8")
    provision = (ROOT / "scripts/provision_atlas_api_runtime.sql").read_text(encoding="utf-8")
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    assert "GRANT SELECT, INSERT, DELETE ON TABLE public.customer_benchmark_captures TO atlas_api_runtime" in migration
    assert "GRANT USAGE, SELECT ON SEQUENCE public.customer_benchmark_captures_id_seq TO atlas_api_runtime" in migration
    assert "GRANT SELECT, INSERT, DELETE" in provision
    # The runtime is explicitly a BYPASSRLS service role; grants and application
    # owner scoping, not end-user Postgres policies, govern this deployment.
    assert "LOGIN NOINHERIT BYPASSRLS" in provision
    assert "SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user" in service
    assert '"can_select": bypasses_rls and bool(row["can_select"])' in service
    assert '"can_insert": bypasses_rls and bool(row["can_insert"])' in service
    assert '"can_delete": bypasses_rls and bool(row["can_delete"])' in service
    assert "atlas_benchmark_capture_runtime_guard" in provision
    assert "runtime_bypasses_rls IS DISTINCT FROM true" in provision
    assert "benchmark_capture_select" in provision and "benchmark_capture_insert" in provision
    assert "ON TABLE public.customer_benchmark_captures TO atlas_api_runtime" in provision
    assert "ON SEQUENCE public.customer_benchmark_captures_id_seq TO atlas_api_runtime" in provision
    assert "'customer_benchmark_captures'" in provision
    assert "benchmark_capture_update" in provision
    assert "atlas_benchmark_capture_delete_guard" in provision
    assert "requires row-level security" in provision
    assert "must not TRUNCATE benchmark captures" in provision
    assert "must retain the explicit owner-authorized benchmark capture DELETE grant" in provision
    assert "atlas_api_runtime must not UPDATE benchmark consent" in provision
    for forbidden in ("anon", "authenticated", "service_role", "PUBLIC"):
        assert f"GRANT SELECT, INSERT, DELETE ON TABLE public.customer_benchmark_captures TO {forbidden}" not in migration


def test_benchmark_consent_is_consumed_before_async_submission():
    js = (ROOT / "app/static/customer-dashboard.js").read_text(encoding="utf-8")
    for function_name, end_name in (
        ("async function buildStrategy(){", "async function loadDeposit()"),
        ("async function createLabCandidate(){", "async function loadBenchmarkCaptureStatus()"),
    ):
        start = js.index(function_name)
        end = js.index(end_name, start)
        block = js[start:end]
        snapshot = block.index("const benchmarkOptIn=!!consent?.checked")
        reset = block.index("if(consent)consent.checked=false")
        first_await = block.index("await api(")
        assert snapshot < reset < first_await
        assert "finally" not in block



def test_read_only_paper_runtime_does_not_attempt_benchmark_capture_queries():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    status_start = main.index('@app.get("/api/customer/benchmark-captures")')
    status = main[status_start:main.index('@app.delete("/api/customer/benchmark-captures")', status_start)]
    delete_start = main.index('@app.delete("/api/customer/benchmark-captures")')
    delete_route = main[delete_start:main.index('@app.post("/api/customer/strategy-lab/candidates")', delete_start)]
    assert 'if not permissions["can_select"]:' in status
    assert "purge_expired_benchmark_captures" not in status
    assert '"status": "UNAVAILABLE"' in status
    assert 'if not permissions["can_delete"]:' in delete_route
    assert '"status": "SKIPPED_STORAGE_UNAVAILABLE"' in service



def test_staging_read_only_role_reports_capture_unavailable_without_table_access():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    service = (ROOT / "app" / "benchmark_capture.py").read_text(encoding="utf-8")
    assert "has_table_privilege" in service
    assert 'permissions["can_select"]' in main
    assert 'permissions["can_delete"]' in main
    assert '"status": "UNAVAILABLE"' in main
    assert "SKIPPED_STORAGE_UNAVAILABLE" in service
    assert "Benchmark submissions are unavailable in this read-only runtime" in main


def test_benchmark_report_uses_the_application_pydantic_output_contract():
    evaluator = (ROOT / "scripts" / "eval_native_ai.py").read_text(encoding="utf-8")
    assert "from app.strategy_ai import AIStrategySpec" in evaluator
    assert "AIStrategySpec.model_validate(spec)" in evaluator
    assert "output includes unsupported fields or invalid structure" in evaluator



def test_benchmark_capture_status_marks_success_available_for_the_ui():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    route_start = main.index('@app.get("/api/customer/benchmark-captures")')
    route_end = main.index('@app.delete("/api/customer/benchmark-captures")', route_start)
    route = main[route_start:route_end]
    assert '"status": "UNAVAILABLE"' in route
    assert '"status": "AVAILABLE"' in route
    assert '"count": count' in route
    # Expiry purges span customers; their aggregate count is never exposed here.
    assert '"deleted_expired"' not in route


@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires migrated PostgreSQL (ATLAS_POSTGRES_URL)",
)
async def test_postgres_concurrent_benchmark_capture_enforces_twenty_per_24_hours(monkeypatch):
    """Exercise the cap and permission checks through a dedicated runtime-like login.

    The bootstrap connection is used only to provision/clean up the disposable role
    and customer fixture. Permission probes and all capture reads/writes run as a
    NOSUPERUSER BYPASSRLS login with only the production capture-table grants.
    """
    from cryptography.fernet import Fernet
    from sqlalchemy import delete, func, select, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.benchmark_capture import (
        MAX_CAPTURES_PER_24_HOURS,
        benchmark_capture_permissions,
        capture_strategy_prompt,
    )
    from app.config import settings
    from app.db import BenchmarkPromptCapture, CustomerProfile

    monkeypatch.setattr(settings, "app_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "app_encryption_keys_json", "")
    monkeypatch.setattr(settings, "app_encryption_active_key_id", "v1")

    admin_url = make_url(os.environ["ATLAS_POSTGRES_URL"])
    database_name = admin_url.database
    if not database_name or not database_name.replace("_", "").isalnum():
        raise AssertionError("ATLAS_POSTGRES_URL must identify a simple test database name")

    role_name = f"atlas_benchmark_test_{uuid.uuid4().hex[:12]}"
    role_password = uuid.uuid4().hex
    quoted_role = f'"{role_name}"'
    quoted_database = f'"{database_name}"'
    admin_engine = create_async_engine(
        admin_url,
        pool_size=4,
        max_overflow=0,
        connect_args={"statement_cache_size": 0},
    )
    admin_sessions = async_sessionmaker(admin_engine, expire_on_commit=False)
    runtime_engine = None
    customer_id = None
    role_created = False
    primary_error: BaseException | None = None
    cleanup_error: BaseException | None = None

    try:
        # Create a unique throw-away login. It deliberately is not a superuser and
        # receives only the schema/table/sequence rights required by this feature.
        async with admin_engine.begin() as connection:
            await connection.execute(text(
                f"CREATE ROLE {quoted_role} LOGIN NOINHERIT BYPASSRLS "
                f"NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                f"PASSWORD '{role_password}'"
            ))
            await connection.execute(text(
                f"GRANT CONNECT ON DATABASE {quoted_database} TO {quoted_role}"
            ))
            await connection.execute(text(
                f"GRANT USAGE ON SCHEMA public TO {quoted_role}"
            ))
            await connection.execute(text(
                f"GRANT SELECT, INSERT, DELETE ON TABLE "
                f"public.customer_benchmark_captures TO {quoted_role}"
            ))
            await connection.execute(text(
                f"GRANT USAGE, SELECT ON SEQUENCE "
                f"public.customer_benchmark_captures_id_seq TO {quoted_role}"
            ))
        role_created = True

        runtime_url = admin_url.set(username=role_name, password=role_password)
        runtime_engine = create_async_engine(
            runtime_url,
            pool_size=30,
            max_overflow=0,
            connect_args={"statement_cache_size": 0},
        )
        runtime_sessions = async_sessionmaker(runtime_engine, expire_on_commit=False)

        marker = uuid.uuid4().hex
        async with admin_sessions() as db:
            customer = CustomerProfile(
                auth_user_id=f"benchmark-cap-{marker}",
                email=f"benchmark-cap-{marker}@example.invalid",
                display_name="Benchmark capture concurrency test",
                status="ACTIVE",
            )
            db.add(customer)
            await db.commit()
            customer_id = customer.id

        async with runtime_sessions() as db:
            identity = (await db.execute(text("""
                SELECT current_user AS role_name,
                       role.rolsuper AS is_superuser,
                       role.rolbypassrls AS bypasses_rls
                FROM pg_roles AS role
                WHERE role.rolname = current_user
            """))).mappings().one()
            assert identity["role_name"] == role_name
            assert identity["is_superuser"] is False
            assert identity["bypasses_rls"] is True

            permissions = await benchmark_capture_permissions(db)
            assert permissions["bypasses_rls"] is True
            assert permissions["can_select"] is True
            assert permissions["can_insert"] is True
            assert permissions["can_delete"] is True

        async def submit(index):
            async with runtime_sessions() as db:
                result = await capture_strategy_prompt(
                    db,
                    customer_id=customer_id,
                    prompt=(
                        f"Research BTC trend entry after confirmed 1h breakout, "
                        f"case {index}; use a fixed 0.5 percent risk cap."
                    ),
                    native_output={"strategy": {"title": f"Concurrency case {index}"}},
                    asset="crypto",
                    symbol="BTC/USDT",
                    exchange="binance",
                    timeframe="1h",
                )
                await db.commit()
                return result["status"]

        submissions = await asyncio.gather(
            *(submit(index) for index in range(MAX_CAPTURES_PER_24_HOURS + 5)),
            return_exceptions=True,
        )
        submission_errors = [
            result for result in submissions if isinstance(result, BaseException)
        ]
        assert not submission_errors, (
            f"{len(submission_errors)} concurrent capture transaction(s) failed"
        )
        assert submissions.count("STORED") == MAX_CAPTURES_PER_24_HOURS
        assert submissions.count("SKIPPED_DAILY_LIMIT") == 5

        # Read the total through the bootstrap fixture connection, not the runtime
        # login, so the assertion itself cannot be hidden by a permission failure.
        async with admin_sessions() as db:
            stored = int(
                (await db.execute(
                    select(func.count(BenchmarkPromptCapture.id)).where(
                        BenchmarkPromptCapture.customer_id == customer_id
                    )
                )).scalar_one()
            )
            assert stored == MAX_CAPTURES_PER_24_HOURS
    except BaseException as exc:
        # Preserve the real assertion/permission failure while cleanup proceeds.
        primary_error = exc

    try:
        if runtime_engine is not None:
            await runtime_engine.dispose()
        async with admin_engine.begin() as connection:
            if customer_id is not None:
                await connection.execute(
                    delete(BenchmarkPromptCapture).where(
                        BenchmarkPromptCapture.customer_id == customer_id
                    )
                )
                await connection.execute(
                    delete(CustomerProfile).where(CustomerProfile.id == customer_id)
                )
            if role_created:
                await connection.execute(text(f"DROP OWNED BY {quoted_role}"))
                await connection.execute(text(f"DROP ROLE IF EXISTS {quoted_role}"))
    except BaseException as exc:
        cleanup_error = exc
    finally:
        await admin_engine.dispose()

    if primary_error is not None:
        raise primary_error.with_traceback(primary_error.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error

def test_capture_permission_probe_failure_is_rolled_back_to_a_savepoint(monkeypatch):
    from types import SimpleNamespace
    from app import benchmark_capture

    class Savepoint:
        async def __aenter__(self):
            db.in_savepoint = True
            return self

        async def __aexit__(self, exc_type, _exc, _tb):
            db.in_savepoint = False
            db.savepoint_rolled_back = exc_type is not None
            return False

    class Database:
        in_savepoint = False
        savepoint_rolled_back = False

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def begin_nested(self):
            return Savepoint()

        async def execute(self, statement, *_args, **_kwargs):
            if "has_table_privilege" in str(statement):
                assert self.in_savepoint
                raise RuntimeError("permission probe failed")
            return SimpleNamespace()

    db = Database()
    monkeypatch.setattr(benchmark_capture, "encrypt_text", lambda value: "enc:" + value)
    # The HMAC fingerprint uses configured application key material. Disable the
    # key ring explicitly so this test exercises the synthetic fallback key.
    monkeypatch.setattr(benchmark_capture.settings, "app_encryption_keys_json", "")
    monkeypatch.setattr(
        benchmark_capture.settings,
        "app_encryption_key",
        "synthetic-benchmark-fingerprint-key",
    )
    result = asyncio.run(benchmark_capture.capture_strategy_prompt(
        db,
        customer_id=7,
        prompt="Research BTC trend after a confirmed 1h breakout.",
        native_output={"title": "Synthetic strategy"},
        asset="crypto",
        symbol="BTC/USDT",
        exchange="binance",
        timeframe="1h",
    ))

    assert result["status"] == "SKIPPED_STORAGE_ERROR"
    assert db.savepoint_rolled_back is True
    assert db.in_savepoint is False
    assert awaitable_result(asyncio.run(db.execute("SELECT 1")))

def awaitable_result(value):
    return value is not None
