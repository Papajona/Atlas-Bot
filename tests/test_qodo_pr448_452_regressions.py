import os
import pytest
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from app import execution, main
from app.db import _UUID_AUTH_REFERENCE_GLOB, _UUID_AUTH_REFERENCE_PATTERN
from app.customer_identity import (
    _UUID_AUTH_REFERENCE_GLOB as _IDENTITY_UUID_AUTH_REFERENCE_GLOB,
    _UUID_AUTH_REFERENCE_PATTERN as _IDENTITY_UUID_AUTH_REFERENCE_PATTERN,
)


ROOT = Path(__file__).resolve().parents[1]


def test_customer_profile_backfill_encrypts_auth_pii_and_checks_legacy_identity():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    block = source[
        source.index("async def _legacy_customer_email_conflict"):
        source.index("def _funding_signature_valid")
    ]
    assert "_supabase_user(_bearer_token(authorization))" in block
    assert 'user.get("email_confirmed_at")' in block
    assert "profile.email = email" in block
    assert "profile.display_name = name" in block
    assert "PENDING_IDENTITY_REVIEW" in block
    assert 'jwt_email_unconfirmed = (' in block
    assert "jwt_email_missing = not email" in block
    assert '"email_confirmed_at" in claims' in block
    assert '"email_verified" in claims' in block
    assert 'claims.get("email_verified") is not True' in block
    normalized_block = " ".join(block.split())
    assert 'needs_auth_identity = ( jwt_email_missing or jwt_email_unconfirmed or profile is None or not str(profile.email or "").strip() )' in normalized_block
    assert "await _has_unmapped_legacy_customer_profile(db, uid)" in block
    assert "await _legacy_customer_email_conflict(db, uid, email)" in block
    assert "casefold()" in block


def test_legacy_email_duplicate_detection_uses_decrypted_orm_values_not_sql_like():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    conflict_block = source[
        source.index("async def _legacy_customer_email_conflict"):
        source.index("async def _has_unmapped_legacy_customer_profile")
    ]
    unmapped_block = source[
        source.index("async def _has_unmapped_legacy_customer_profile"):
        source.index("async def _customer_profile_effectively_active")
    ]
    block = conflict_block + unmapped_block
    normalized_conflict = " ".join(conflict_block.split())
    assert "select( CustomerProfile.auth_user_id, CustomerProfile.email )" in normalized_conflict
    assert "select(CustomerProfile.id)" in unmapped_block
    assert "uuid.UUID" in block
    assert 'CustomerProfile.auth_user_id.op("!~*")' in block
    assert 'func.lower(CustomerProfile.auth_user_id).op("NOT GLOB")' in block
    assert "literal_column" in conflict_block
    assert "uuid_pattern = _UUID_AUTH_REFERENCE_PATTERN" in unmapped_block
    assert "literal_column(f\"'{uuid_pattern}'\")" in unmapped_block
    assert ".ilike(" not in block


def test_edge_provisioning_keeps_pii_encrypted_and_paper_portfolio_is_guarded():
    edge = (ROOT / "supabase/functions/customer-profile-provision/index.ts").read_text(encoding="utf-8")
    insert = edge[edge.index(".insert({"):edge.index("})", edge.index(".insert({")) + 2]
    assert "auth_user_id: userId" in insert
    assert "email:" not in insert
    assert "display_name:" not in insert

    paper = (ROOT / "app/paper_staging.py").read_text(encoding="utf-8")
    portfolio = paper[
        paper.index("async def paper_customer_portfolio"):
        paper.index("app.include_router")
    ]
    assert "await _paper_state_guard()" in portfolio
    assert portfolio.index("get_existing_customer(authorization, db)") < portfolio.index("await _paper_state_guard()")
    assert portfolio.index("await _paper_state_guard()") < portfolio.index("get_customer_paper_balances")
    summary = paper[
        paper.index("async def paper_customer_me"):
        paper.index('@app.get("/api/customer/portfolio")')
    ]
    assert "_supabase_user(_bearer_token(authorization))" in summary
    assert "CustomerProfile.email" not in summary
    assert "CustomerProfile.display_name" not in summary


def test_profile_conflict_returns_actionable_409_not_auth_outage():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    helper = source[source.index("async def _supabase_request"):source.index("async def _supabase_user")]
    assert "response.status_code == 409" in helper
    assert '"/functions/v1/customer-profile-provision"' in helper
    assert "Manual identity review is required" in helper
    assert "raise HTTPException(" in helper


def test_risk_dashboard_queries_bounded_completed_trade_summaries():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    assert source.count("rows = await _recent_closed_platform_outcome_returns(db)") == 2
    assert "latest_closed =" not in source
    helper = source[
        source.index("async def _recent_closed_platform_outcome_returns"):
        source.index("async def risk_dashboard_metrics")
    ]
    assert "candidate.closing_notional > 0" in helper
    assert ".order_by(candidate.created_at.desc(), candidate.id.desc())" in helper
    assert "has_newer_lifecycle = exists(" in helper
    assert "StrategyOutcome.trade_id == candidate.trade_id" in helper
    assert ".limit(100)" in helper
    model = (ROOT / "app/db.py").read_text(encoding="utf-8")
    assert 'Index("ix_strategy_outcome_platform_completed", "customer_id", "lifecycle_status", "created_at")' in model
    assert "closing_notional:" in model
    ratios = (ROOT / "app/risk_metrics.py").read_text(encoding="utf-8")
    assert "MIN_ANNUALIZATION_SPAN_SECONDS = 30 * 86400" in ratios
    assert "interval_count = len(times) - 1" in ratios



def test_recent_platform_risk_returns_select_only_latest_closed_row_per_trade(
    tmp_path, monkeypatch
):
    from datetime import datetime, timezone

    from cryptography.fernet import Fernet
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.config import settings
    from app.db import StrategyOutcome
    from app.main import _recent_closed_platform_outcome_returns

    monkeypatch.setattr(
        settings,
        "app_encryption_keys_json",
        json.dumps({"v1": Fernet.generate_key().decode("ascii")}),
    )
    monkeypatch.setattr(settings, "app_encryption_active_key_id", "v1")

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            captured = []

            def capture_query(conn, cursor, statement, parameters, context, executemany):
                sql_upper = statement.upper()
                if (
                    "STRATEGY_OUTCOMES" in sql_upper
                    and ("NOT EXISTS" in sql_upper or "NOT (EXISTS" in sql_upper)
                ):
                    captured.append((statement, parameters))

            event.listen(engine.sync_engine, "before_cursor_execute", capture_query)
            async with engine.begin() as connection:
                await connection.run_sync(StrategyOutcome.__table__.create)

            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                db.add_all(
                    [
                        StrategyOutcome(
                            trade_id=10,
                            sequence=1,
                            customer_id=None,
                            strategy="native",
                            regime="UNKNOWN",
                            asset="crypto",
                            symbol="BTC/USDT",
                            lifecycle_status="CLOSED",
                            closing_notional=100,
                            fee_basis_complete=True,
                            net_return_bps=100,
                            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        ),
                        StrategyOutcome(
                            trade_id=10,
                            sequence=2,
                            customer_id=None,
                            strategy="native",
                            regime="UNKNOWN",
                            asset="crypto",
                            symbol="BTC/USDT",
                            lifecycle_status="CLOSED",
                            closing_notional=100,
                            fee_basis_complete=True,
                            net_return_bps=250,
                            created_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
                        ),
                        StrategyOutcome(
                            trade_id=11,
                            sequence=1,
                            customer_id=None,
                            strategy="native",
                            regime="UNKNOWN",
                            asset="crypto",
                            symbol="ETH/USDT",
                            lifecycle_status="CLOSED",
                            closing_notional=100,
                            fee_basis_complete=True,
                            net_return_bps=300,
                            created_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                        ),
                    ]
                )
                await db.commit()

                rows = await _recent_closed_platform_outcome_returns(db)

                assert len(rows) == 2
                assert {int(row.net_return_bps) for row in rows} == {250, 300}
                assert captured, "risk query SQL was not captured"
                sql, parameters = captured[-1]
                assert "ROW_NUMBER" not in sql.upper()
                assert "LIMIT" in sql.upper()

                connection = await db.connection()
                plan = (
                    await connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + sql, parameters
                    )
                ).all()
                plan_text = " ".join(str(row[-1]) for row in plan)
                # The correlated latest-lifecycle lookup must use the deterministic
                # composite partial index, not the legacy trade_id-only index.
                assert "USING INDEX ix_strategy_outcome_platform_completed" in plan_text
                assert "USING INDEX ix_strategy_outcome_platform_closed_trade_time" in plan_text
                assert "SCAN strategy_outcomes" not in plan_text

                index_columns = (
                    await connection.exec_driver_sql(
                        "PRAGMA index_info('ix_strategy_outcome_platform_closed_trade_time')"
                    )
                ).all()
                assert [row[2] for row in index_columns] == [
                    "trade_id",
                    "created_at",
                    "id",
                ]

                index_definition = (
                    await connection.exec_driver_sql(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type = 'index' "
                        "AND name = 'ix_strategy_outcome_platform_closed_trade_time'"
                    )
                ).scalar_one()
                normalized_index_definition = " ".join(
                    str(index_definition).lower().split()
                )
                assert "(trade_id, created_at, id)" in normalized_index_definition
                assert (
                    "where customer_id is null and lifecycle_status = 'closed'"
                    in normalized_index_definition
                )

            event.remove(engine.sync_engine, "before_cursor_execute", capture_query)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_partial_closing_fills_aggregate_to_one_complete_trade_return():
    first = SimpleNamespace(
        id=1, sequence=1, closing_notional=Decimal("100"),
        net_pnl=Decimal("1.90"), realized_pnl=Decimal("2.00"),
        fee=Decimal("0.10"), return_bps=200.0, net_return_bps=190.0,
        closing_quantity=Decimal("1"), fee_basis_complete=True,
        lifecycle_status="OPEN", metadata_json="{}",
    )
    final = SimpleNamespace(
        id=2, sequence=2, closing_notional=Decimal("300"),
        net_pnl=Decimal("5.70"), realized_pnl=Decimal("6.00"),
        fee=Decimal("0.30"), return_bps=200.0, net_return_bps=190.0,
        closing_quantity=Decimal("3"), fee_basis_complete=True,
        lifecycle_status="CLOSED", metadata_json="{}",
    )

    result = execution._aggregate_completed_strategy_outcomes([first, final])

    assert result is final
    assert first.lifecycle_status == "PARTIAL_CLOSED"
    assert final.lifecycle_status == "CLOSED"
    assert final.closing_notional == Decimal("400")
    assert final.closing_quantity == Decimal("4")
    assert final.net_pnl == Decimal("7.60")
    assert final.realized_pnl == Decimal("8.00")
    assert final.fee == Decimal("0.40")
    assert final.return_bps == 200.0
    assert final.net_return_bps == 190.0
    assert '"aggregate_fill_count": 2' in final.metadata_json
    assert '"final_fill_closing_quantity": "3"' in final.metadata_json
    assert '"final_fill_closing_notional": "300"' in final.metadata_json


def test_execution_safety_windows_use_only_completed_trade_outcomes():
    source = (ROOT / "app/execution.py").read_text(encoding="utf-8")
    health_start = source.index("async def _execution_health_block")
    health_end = source.index("\nasync def ", health_start + 1)
    health = source[health_start:health_end]
    assert 'StrategyOutcome.lifecycle_status == "CLOSED"' in health

    edge_start = source.index("qout = (")
    edge_end = source.index("realized =", edge_start)
    edge_decay = source[edge_start:edge_end]
    assert 'StrategyOutcome.lifecycle_status == "CLOSED"' in edge_decay
    assert "StrategyOutcome.closing_notional > 0" in health
    assert "StrategyOutcome.closing_notional > 0" in edge_decay
    router = (ROOT / "app/main.py").read_text(encoding="utf-8")
    adaptive = router[
        router.index("if settings.adaptive_strategy_router_enabled"):
        router.index("current_strategy =")
    ]
    assert "StrategyOutcome.closing_notional > 0" in adaptive


def test_risk_websocket_publishes_annualization_and_sample_metadata():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    websocket = source[
        source.index("async def websocket_risk_telemetry"):
        source.index('@app.get("/api/trades")')
    ]
    assert '"ratios_annualized": ratios["annualized"]' in websocket
    assert '"ratio_sample_size": ratios["sample_size"]' in websocket


def test_strategy_candidate_maps_invalid_symbol_to_422():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    route = source[
        source.index('@app.post("/api/customer/strategy-lab/candidates")'):
        source.index("def _candidate_backtest_config")
    ]
    assert "except NativeAIInputError" in route
    assert "422" in route


def test_android_can_sign_in_with_short_existing_password_and_recover_after_totp():
    source = (ROOT / "app/src/main/java/com/atlas/trading/ui/UserDashboardScreen.kt").read_text(encoding="utf-8")
    assert "if (creatingAccount) password.length >= 8 else password.isNotBlank()" in source
    verify = source[
        source.index("onVerifyAuthenticator = { code ->"):
        source.index("onVerifyAuthenticator = { code ->") + 1800
    ]
    assert verify.index("customerMfaChallenge = null") < verify.index("auth.provisionProfile")
    assert verify.index("customerMfaSetupSecret = null") < verify.index("auth.provisionProfile")


def test_stale_pending_totp_factor_is_deleted_before_reenrollment():
    source = (ROOT / "app/paper_staging.py").read_text(encoding="utf-8")
    enroll = source[
        source.index("async def paper_customer_mfa_enroll"):
        source.index('@app.post("/api/auth/mfa/challenge")')
    ]
    assert 'factor_type") or "").lower() != "totp"' in enroll
    assert 'factor.get("status") or "").lower() != "unverified"' in enroll
    assert 'method="DELETE"' in enroll
    assert enroll.index('method="DELETE"') < enroll.index('payload={"factor_type": "totp"')



def test_unmapped_legacy_identity_fails_closed_for_new_profiles():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    helper = source[
        source.index("async def _legacy_customer_email_conflict"):
        source.index("async def get_customer")
    ]
    assert 'if not str(stored_email or "").strip():\n            return True' in helper

    edge = (ROOT / "supabase/functions/customer-profile-provision/index.ts").read_text(encoding="utf-8")
    provisioning = edge[
        edge.index("const profiles = ctx.supabaseAdmin.from"):
        edge.index("const now = new Date().toISOString()")
    ]
    assert "ALREADY_PROVISIONED" in provisioning
    assert "hasUnmappedLegacyIdentity" in provisioning
    assert "New customer provisioning is paused" in provisioning
    assert "}, 409)" in provisioning



def test_unmapped_legacy_profile_with_blank_email_blocks_new_identity():
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    class Database:
        def __init__(self, rows):
            self.rows = rows

        async def execute(self, _statement):
            return Result(self.rows)

    legacy = asyncio.run(
        main._legacy_customer_email_conflict(
            Database([("legacy-tron-reference", "")]),
            "new-supabase-uuid",
            "new@example.invalid",
        )
    )
    unrelated_uuid = asyncio.run(
        main._legacy_customer_email_conflict(
            Database([("8e9c7e76-f8b6-4caa-96c4-0e451f4e2fb7", "")]),
            "new-supabase-uuid",
            "new@example.invalid",
        )
    )
    assert legacy is True
    assert unrelated_uuid is False



def test_core_customer_summary_can_show_own_auth_pii_during_review_without_unlocking_customer_access():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    summary = source[
        source.index('@app.get("/api/customer/me")'):
        source.index('@app.get("/api/customer/wallets")')
    ]
    assert "allow_identity_review_summary=True" in summary
    assert '"identity_review_required": bool(getattr(profile, "identity_review_required", False))' in summary

    get_customer = source[
        source.index("async def get_customer("):
        source.index("def _funding_signature_valid")
    ]
    assert "if identity_review_required and not allow_identity_review_summary" in get_customer
    assert "await _quarantine_customer_identity_review(profile.id)" in get_customer
    assert "await db.commit()" not in get_customer
    assert "if not identity_review_required:" in get_customer
    assert "allow_identity_review_summary" in get_customer
    assert "PENDING_IDENTITY_REVIEW" in get_customer


def test_conflicted_identity_quarantine_commits_without_committing_caller_writes(
    tmp_path, monkeypatch
):
    import pytest
    from cryptography.fernet import Fernet
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.config import settings
    from app.db import Base, CustomerProfile

    async def run():
        monkeypatch.setattr(settings, "app_encryption_key", Fernet.generate_key().decode())
        monkeypatch.setattr(settings, "app_encryption_keys_json", "")
        monkeypatch.setattr(settings, "app_encryption_active_key_id", "v1")
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'identity-quarantine.db'}",
            connect_args={"timeout": 15},
        )
        try:
            async with engine.connect() as connection:
                await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
                await connection.commit()
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)

            sessions = async_sessionmaker(
                engine, expire_on_commit=False, autoflush=False
            )
            monkeypatch.setattr(main, "IdentityQuarantineSessionLocal", sessions)

            auth_calls = []

            async def verified_claims(_authorization, *, require_aal2=True):
                assert require_aal2 is False
                return {"sub": "existing-customer"}

            async def verified_auth_user(_token):
                auth_calls.append("auth")
                return {
                    "id": "existing-customer",
                    "email": "customer@example.test",
                    "email_confirmed_at": "2026-11-24T00:00:00Z",
                    "user_metadata": {},
                }

            legacy_conflict_calls = []

            async def conflicting_legacy_identity(_db, auth_user_id, email):
                legacy_conflict_calls.append((auth_user_id, email))
                return True

            monkeypatch.setattr(main, "customer_claims", verified_claims)
            monkeypatch.setattr(main, "_supabase_user", verified_auth_user)
            monkeypatch.setattr(
                main, "_legacy_customer_email_conflict", conflicting_legacy_identity
            )

            async with sessions() as seed_db:
                profile = CustomerProfile(
                    auth_user_id="existing-customer",
                    email="",
                    display_name="Customer",
                    status="ACTIVE",
                )
                seed_db.add(profile)
                await seed_db.commit()
                profile_id = int(profile.id)

            async with sessions() as caller_db:
                unrelated = CustomerProfile(
                    auth_user_id="unrelated-caller-write",
                    email="unrelated@example.test",
                    display_name="Unrelated",
                    status="ACTIVE",
                )
                caller_db.add(unrelated)
                assert unrelated in caller_db.new

                with pytest.raises(main.HTTPException) as caught:
                    await main.get_customer(
                        "Bearer verified-token",
                        caller_db,
                        require_aal2=False,
                    )
                assert caught.value.status_code == 409
                # The read helper did not commit the caller's pending write.
                assert unrelated in caller_db.new
                await caller_db.rollback()

            async with sessions() as verify_db:
                quarantined = await verify_db.get(CustomerProfile, profile_id)
                assert quarantined is not None
                assert quarantined.status == "PENDING_IDENTITY_REVIEW"
                unrelated = (await verify_db.execute(
                    select(CustomerProfile).where(
                        CustomerProfile.auth_user_id == "unrelated-caller-write"
                    )
                )).scalar_one_or_none()
                assert unrelated is None

            assert auth_calls == ["auth"]
            assert legacy_conflict_calls == [
                ("existing-customer", "customer@example.test")
            ]
        finally:
            await engine.dispose()

    asyncio.run(run())

def test_paper_customer_access_fails_closed_while_legacy_auth_references_remain():
    source = (ROOT / "app/paper_staging.py").read_text(encoding="utf-8")
    gate = source[
        source.index("async def _has_unmapped_legacy_customer_profile"):
        source.index("async def _paper_state_guard")
    ]
    assert 'op("!~*")' in gate
    assert 'op("NOT GLOB")' in gate
    assert ".limit(1)" in gate
    assert '"has_stored_email"' in gate
    assert 'status = str(row.status or "").upper()' in gate
    assert 'identity_review_required = status == "PENDING_IDENTITY_REVIEW"' in gate
    assert 'status == "ACTIVE" and not has_stored_email' in gate
    assert "await _has_unmapped_legacy_customer_profile(db, uid)" in gate
    assert "Paper access is paused until legacy customer identities are manually reviewed" in gate



def test_paper_customer_summary_is_read_only_and_marks_identity_review():
    source = (ROOT / "app/paper_staging.py").read_text(encoding="utf-8")
    summary = source[
        source.index("async def paper_customer_me"):
        source.index('@app.get("/api/customer/portfolio")')
    ]
    assert "allow_identity_review_summary=True" in summary
    assert '"identity_review_required": bool(profile.identity_review_required)' in summary

    access = source[
        source.index("async def get_existing_customer"):
        source.index("async def _paper_state_guard")
    ]
    assert "if identity_review_required and not allow_identity_review_summary:" in access
    assert "identity_review_required=identity_review_required" in access
    assert "effective_status = row.status" in access
    assert "identity_review_required=identity_review_required" in access
    assert "status=effective_status" in access


def test_customer_identity_backfill_avoids_name_only_auth_and_persists_review_quarantine():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    customer = source[
        source.index("async def get_customer("):
        source.index("def _funding_signature_valid")
    ]
    assert "not str(profile.display_name or" not in customer
    assert 'jwt_email_unconfirmed = (' in customer
    assert "jwt_email_missing = not email" in customer
    assert '"email_confirmed_at" in claims' in customer
    assert '"email_verified" in claims' in customer
    assert 'claims.get("email_verified") is not True' in customer
    normalized_customer = " ".join(customer.split())
    assert 'needs_auth_identity = ( jwt_email_missing or jwt_email_unconfirmed or profile is None or not str(profile.email or "").strip() )' in normalized_customer
    quarantine = source[
        source.index("async def _quarantine_customer_identity_review("):
        source.index("async def get_customer(")
    ]
    assert "await _quarantine_customer_identity_review(profile.id)" in customer
    assert "await db.commit()" not in customer
    assert "async with IdentityQuarantineSessionLocal() as quarantine_db" in quarantine
    assert 'profile.status = "PENDING_IDENTITY_REVIEW"' in quarantine
    assert "await quarantine_db.commit()" in quarantine
    assert "profile.identity_review_required = identity_review_required" in customer
    assert "profile.status = \"ACTIVE\"" not in customer
    assert "await _has_unmapped_legacy_customer_profile(db, uid)" in customer
    assert "pending_identity_quarantine" in customer
    assert "stale_legacy_quarantine" not in customer


def test_edge_legacy_identity_offset_paging_has_a_stable_order():
    edge = (ROOT / "supabase/functions/customer-profile-provision/index.ts").read_text(encoding="utf-8")
    paging = edge[
        edge.index("const pageSize = 500"):
        edge.index("// Atlas stores customer_profiles.email")
    ]
    assert '.order("id", { ascending: true })' in paging
    assert paging.index('.order("id", { ascending: true })') < paging.index(".range(offset, offset + pageSize - 1)")


def test_outcome_aggregation_excludes_unknown_quantity_or_notional():
    unknown = SimpleNamespace(
        id=3, sequence=1, closing_quantity=Decimal("0"),
        closing_notional=Decimal("0"), net_pnl=Decimal("0"),
        realized_pnl=Decimal("0"), fee=Decimal("0"),
        return_bps=0.0, net_return_bps=0.0,
        lifecycle_status="OPEN", metadata_json="{}",
    )
    result = execution._aggregate_completed_strategy_outcomes([unknown])
    assert result is unknown
    assert result.lifecycle_status == "CLOSED"
    assert result.closing_quantity == Decimal("0")
    assert result.closing_notional == Decimal("0")
    assert result.net_return_bps is None


def test_revision_0060_is_batched_online_only_and_refuses_a_false_downgrade():
    migration = (
        ROOT / "alembic/versions/0061_strategy_outcome_fill_aggregation.py"
    ).read_text(encoding="utf-8")
    assert "context.is_offline_mode()" in migration
    assert "SELECT DISTINCT trade_id" in migration
    assert "_BATCH_SIZE = 100" in migration
    assert "lifecycle_status IN ('OPEN', 'CLOSED')" in migration
    assert "return_bps" in migration and "realized_pnl" in migration
    assert "filled_quantity" in migration and "average_fill_price" in migration
    assert ".mappings().all()" in migration
    assert "raise RuntimeError(" in migration
    assert '"closing_quantity",' in migration
    assert '"entry_fee",' in migration


def test_fill_outcomes_use_per_fill_fees_and_reversal_close_only_quantity():
    source = (ROOT / "app/execution.py").read_text(encoding="utf-8")
    function = source[
        source.index("async def _apply_fill_to_position"):
        source.index("async def _release_unneeded_order_reserve")
    ]
    assert "current_fill_fee" in function
    assert "current_fee_decimal" in function
    assert "closing_order_fee_decimal" in function
    assert "closing_quantity=closing_decimal" in function
    assert "position_flipped or abs(float(position.quantity or 0.0)) < 1e-12" in function
    assert "current_fee_decimal = Decimal(str(current_fill_fee or 0))" in function
    assert "closing_fee_decimal = closing_order_fee_decimal" in function
    assert "fee_for_completed_trade = closing_fee_decimal + allocated_entry_fee_decimal" in function
    assert "for outcome in completed_outcomes:" not in function



def test_strategy_outcome_aggregates_only_current_lifecycle_and_carries_fee_completeness():
    partial = SimpleNamespace(
        id=10, sequence=2, lifecycle_status="OPEN",
        closing_notional=Decimal("100"), closing_quantity=Decimal("1"),
        net_pnl=Decimal("0.8"), realized_pnl=Decimal("1"), fee=Decimal("0.2"),
        fee_basis_complete=True, metadata_json="{}",
    )
    final = SimpleNamespace(
        id=11, sequence=3, lifecycle_status="CLOSED",
        closing_notional=Decimal("100"), closing_quantity=Decimal("1"),
        net_pnl=Decimal("-1.2"), realized_pnl=Decimal("-1"), fee=Decimal("0.2"),
        fee_basis_complete=False, metadata_json="{}",
    )
    old_lifecycle = SimpleNamespace(
        id=9, sequence=1, lifecycle_status="CLOSED",
        closing_notional=Decimal("500"), closing_quantity=Decimal("5"),
        net_pnl=Decimal("4"), realized_pnl=Decimal("5"), fee=Decimal("1"),
        fee_basis_complete=True, metadata_json="{}",
    )

    aggregate = execution._aggregate_completed_strategy_outcomes([partial, final])
    assert aggregate is final
    assert final.fee_basis_complete is False
    assert final.net_pnl is None
    assert final.net_return_bps is None
    metadata = json.loads(final.metadata_json)
    assert metadata["aggregate_fee_basis_complete"] is False
    assert metadata["net_pnl"] is None
    assert old_lifecycle.lifecycle_status == "CLOSED"



def _load_strategy_outcome_migration():
    import importlib.util

    path = ROOT / "alembic/versions/0061_strategy_outcome_fill_aggregation.py"
    spec = importlib.util.spec_from_file_location("strategy_outcome_0061", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_historical_fee_reconstruction_counts_each_source_order_once():
    migration = _load_strategy_outcome_migration()
    source_trades = {
        10: {"id": 10, "fee": "2.25", "mode": "PAPER"},
        20: {"id": 20, "fee": "1.50", "mode": "PAPER"},
        30: {"id": 30, "fee": "0.75", "mode": "PAPER"},
    }
    assert migration._reconstruct_trade_fee_total(
        10, [20, 20, 30], source_trades
    ) == Decimal("4.50")
    live_sources = {
        key: {**value, "mode": "LIVE"} for key, value in source_trades.items()
    }
    assert migration._reconstruct_trade_fee_total(
        10, [20, 30], live_sources
    ) is None
    assert migration._reconstruct_trade_fee_total(
        10, [20, 99], source_trades
    ) is None


def test_open_position_entry_fee_backfill_requires_full_quantity_reconciliation():
    migration = _load_strategy_outcome_migration()
    entry_trade = {"filled_quantity": "4", "fee": "8", "mode": "PAPER"}
    assert migration._reconstruct_remaining_entry_fee(
        entry_trade, Decimal("1"), Decimal("3")
    ) == Decimal("2")
    # A top-up, missing close, or incomplete history cannot silently become zero fee.
    assert migration._reconstruct_remaining_entry_fee(
        entry_trade, Decimal("2"), Decimal("1")
    ) is None
    assert migration._reconstruct_remaining_entry_fee(
        None, Decimal("1"), Decimal("3")
    ) is None



def test_exchange_fee_quality_distinguishes_reported_from_estimated_values():
    from app.live_fees import EXACT, CONVERTED, ESTIMATED, fee_quality_is_verified

    assert fee_quality_is_verified(EXACT) is True
    assert fee_quality_is_verified(CONVERTED) is True
    assert fee_quality_is_verified(ESTIMATED) is False
    assert fee_quality_is_verified(None) is False
    assert fee_quality_is_verified("unexpected") is False


def test_historical_variable_price_fill_notional_reconciles_by_quantity():
    migration = _load_strategy_outcome_migration()
    # Two fills for one order: 1 @ 100 and 2 @ 120. The recorded order's
    # cumulative notional may be 3 @ 120 = 360; actual fill notional is 340.
    # Quantity and per-fill evidence are complete despite different notionals.
    assert migration._reconcile_closing_order_fill_evidence(
        Decimal("3"), Decimal("3"), Decimal("340")
    ) is True
    assert migration._reconcile_closing_order_fill_evidence(
        Decimal("3"), Decimal("2"), Decimal("340")
    ) is False
    assert migration._reconcile_closing_order_fill_evidence(
        Decimal("3"), Decimal("3"), Decimal("0")
    ) is False


def test_metadata_declares_the_partial_indexes_created_by_revision_0060():
    from app.db import CustomerProfile, StrategyOutcome

    customer = {
        item.name: item for item in CustomerProfile.__table__.indexes
    }
    outcomes = {
        item.name: item for item in StrategyOutcome.__table__.indexes
    }
    assert "ix_customer_profiles_unmapped_auth_user_id" in customer
    assert "auth_user_id !~*" in str(
        customer["ix_customer_profiles_unmapped_auth_user_id"].dialect_options["postgresql"]["where"]
    )
    assert "NOT GLOB" in str(
        customer["ix_customer_profiles_unmapped_auth_user_id"].dialect_options["sqlite"]["where"]
    )
    assert "ix_strategy_outcome_platform_closed_trade_time" in outcomes
    predicate = str(
        outcomes["ix_strategy_outcome_platform_closed_trade_time"].dialect_options["postgresql"]["where"]
    )
    assert "customer_id IS NULL" in predicate
    assert "lifecycle_status = 'CLOSED'" in predicate



def test_missing_currency_fee_is_not_debited_or_saved_as_authoritative(monkeypatch):
    from app.live_fees import UNVERIFIED

    trade = SimpleNamespace(
        id=7701, customer_id=91, symbol="BTC/USDT", fee=Decimal("0")
    )
    delta, cumulative, quality, note = execution._prepare_live_fee(
        trade,
        {"fee": {"cost": "0.25"}},
        filled=0.1,
        fill_price=60000,
        taker_bps=5.5,
    )

    assert delta == Decimal("0")
    assert cumulative == Decimal("0.000000")
    assert quality == UNVERIFIED
    assert trade.fee == Decimal("0")
    calls = {"settle": [], "incident": []}

    async def fake_settle(*args, **kwargs):
        calls["settle"].append((args, kwargs))

    async def fake_incident(*args, **kwargs):
        calls["incident"].append((args, kwargs))

    monkeypatch.setattr(execution, "settle_trading_fee", fake_settle)
    monkeypatch.setattr(execution, "record_ledger_incident", fake_incident)

    asyncio.run(
        execution._post_live_fee(
            None, trade, delta, cumulative, quality, note
        )
    )

    assert calls["settle"] == []
    assert len(calls["incident"]) == 1
    assert calls["incident"][0][1]["detail"]["fee_quality"] == UNVERIFIED


def test_later_verified_fee_snapshot_charges_only_unsettled_authoritative_delta():
    trade = SimpleNamespace(id=7702, customer_id=92, symbol="BTC/USDT", fee=Decimal("0"))
    missing_delta, _cumulative, missing_quality, _note = execution._prepare_live_fee(
        trade, {"fee": {"cost": "0.25"}}, 0.1, 60000, taker_bps=5.5
    )
    assert missing_delta == Decimal("0")
    assert trade.fee == Decimal("0")

    delta, cumulative, quality, _note = execution._prepare_live_fee(
        trade, {"fee": {"currency": "USDT", "cost": "0.25"}, "_atlas_fee_history_complete": True},
        0.1, 60000, taker_bps=5.5
    )
    assert quality == "exact"
    assert delta == Decimal("0.250000")
    assert cumulative == Decimal("0.250000")
    assert trade.fee == Decimal("0.250000")

def test_identity_conflict_clear_does_not_reactivate_pending_profile_without_persisted_active_status():
    pending = SimpleNamespace(
        status="PENDING_IDENTITY_REVIEW",
        auth_user_id="customer-auth-id",
        email="customer@example.test",
    )
    active = SimpleNamespace(
        status="ACTIVE",
        auth_user_id="customer-auth-id",
        email="customer@example.test",
    )
    suspended = SimpleNamespace(
        status="SUSPENDED",
        auth_user_id="customer-auth-id",
        email="customer@example.test",
    )

    # A cleared conflict does not change the persisted quarantine status.
    assert asyncio.run(main._customer_profile_effectively_active(object(), pending)) is False
    # Only an explicit, separately audited status transition reopens execution.
    assert asyncio.run(main._customer_profile_effectively_active(object(), active)) is True
    assert asyncio.run(main._customer_profile_effectively_active(object(), suspended)) is False


def test_adaptive_and_live_executor_gates_use_effective_customer_identity_status():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    adaptive_start = source.index("async def _adaptive_bot_runtime_gate")
    adaptive_end = source.index("\nasync def ", adaptive_start + 1)
    adaptive = source[adaptive_start:adaptive_end]
    executor_start = source.index("async def _executor_controller_loop")
    executor_end = source.index("\nasync def ", executor_start + 1)
    executor = source[executor_start:executor_end]
    cycle_start = source.index("async def _run_persisted_adaptive_bot_cycle")
    cycle_end = source.index("\nasync def ", cycle_start + 1)
    cycle = source[cycle_start:cycle_end]
    assert "await _customer_profile_effectively_active(db, profile)" in adaptive
    assert "await _customer_profile_effectively_active(db, profile)" in executor
    assert "await _customer_profile_effectively_active(db, profile)" in cycle
    assert 'profile.status != "ACTIVE"' not in adaptive
    assert 'profile.status == "ACTIVE"' not in executor
    assert 'profile.status == "ACTIVE"' not in cycle
    assert 'bot.last_stage = "customer_identity"' in cycle
    # Customer-owned PAPER executors also recheck identity before the LIVE/PAPER split.
    assert executor.index("if cid is not None and (") < executor.index('if mode == "LIVE":')
    assert 'row.last_error = "Customer identity is pending manual review or remains conflicted"' in executor







@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires PostgreSQL (ATLAS_POSTGRES_URL)",
)
async def test_identity_quarantine_completes_when_all_request_pool_connections_are_held(
    monkeypatch,
):
    """A second quarantine connection must not be borrowed from the saturated request pool."""
    import asyncio
    import uuid
    from sqlalchemy import delete, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db import CustomerProfile
    from app import main as main_module

    database_url = os.environ["ATLAS_POSTGRES_URL"]
    connect_args = {"statement_cache_size": 0}
    request_engine = create_async_engine(
        database_url,
        pool_size=30,
        max_overflow=0,
        pool_timeout=10,
        connect_args=connect_args,
    )
    quarantine_engine = create_async_engine(
        database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=10,
        connect_args=connect_args,
    )
    request_sessions = async_sessionmaker(
        request_engine, expire_on_commit=False
    )
    quarantine_sessions = async_sessionmaker(
        quarantine_engine, expire_on_commit=False
    )
    monkeypatch.setattr(main_module, "SessionLocal", request_sessions)
    monkeypatch.setattr(
        main_module, "IdentityQuarantineSessionLocal", quarantine_sessions
    )

    marker = uuid.uuid4().hex
    profile_id = None
    held_sessions = []
    primary_error = None
    cleanup_error = None
    try:
        async with request_sessions() as db:
            profile = CustomerProfile(
                auth_user_id=f"pool-quarantine-{marker}",
                email=f"{marker}@example.invalid",
                display_name="Pool exhaustion regression",
                status="ACTIVE",
            )
            db.add(profile)
            await db.commit()
            profile_id = int(profile.id)

        held_sessions = [request_sessions() for _ in range(30)]
        await asyncio.gather(
            *(db.execute(text("SELECT 1")) for db in held_sessions)
        )
        assert request_engine.pool.checkedout() == 30

        quarantined = await asyncio.wait_for(
            main_module._quarantine_customer_identity_review(profile_id),
            timeout=10,
        )
        assert quarantined is True

        async with quarantine_sessions() as db:
            persisted = await db.get(CustomerProfile, profile_id)
            assert persisted is not None
            assert persisted.status == "PENDING_IDENTITY_REVIEW"
    except BaseException as exc:
        primary_error = exc
    finally:
        try:
            await asyncio.gather(
                *(db.close() for db in held_sessions),
                return_exceptions=False,
            )
            if profile_id is not None:
                async with request_sessions() as db:
                    await db.execute(
                        delete(CustomerProfile).where(
                            CustomerProfile.id == profile_id
                        )
                    )
                    await db.commit()
        except BaseException as exc:
            cleanup_error = exc
        for engine in (quarantine_engine, request_engine):
            try:
                await engine.dispose()
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc

    if primary_error is not None:
        raise primary_error.with_traceback(primary_error.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error


def test_identity_quarantine_has_reserved_pool_for_postgres_requests():
    source = (ROOT / "app/db.py").read_text(encoding="utf-8")
    assert "identity_quarantine_engine_kwargs" in source
    assert '"pool_size": 1' in source
    assert '"max_overflow": 0' in source
    assert "IdentityQuarantineSessionLocal = async_sessionmaker(" in source
    assert "IdentityQuarantineSessionLocal = SessionLocal" in source
    assert "async with IdentityQuarantineSessionLocal() as quarantine_db" in (
        ROOT / "app/main.py"
    ).read_text(encoding="utf-8")
    from app.db import (
        IdentityQuarantineSessionLocal,
        SessionLocal,
        engine,
        identity_quarantine_engine,
    )
    assert IdentityQuarantineSessionLocal.kw["bind"] is (
        identity_quarantine_engine if identity_quarantine_engine is not None else engine
    )
    if engine.dialect.name == "postgresql":
        assert identity_quarantine_engine is not engine
        assert identity_quarantine_engine.pool.size() == 1
        assert identity_quarantine_engine.pool._max_overflow == 0
    else:
        assert identity_quarantine_engine is None
        assert IdentityQuarantineSessionLocal is SessionLocal


def test_stale_identity_quarantine_denies_protected_customer_access_after_conflict_clears(monkeypatch):
    import asyncio
    import pytest
    from types import SimpleNamespace
    from fastapi import HTTPException

    profile = SimpleNamespace(
        id=71,
        auth_user_id="pending-customer",
        email="customer@example.test",
        display_name="Pending customer",
        status="PENDING_IDENTITY_REVIEW",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def verified_claims(_authorization, *, require_aal2=True):
        return {"sub": "pending-customer", "email": "customer@example.test", "email_confirmed_at": "2026-11-25T00:00:00Z", "user_metadata": {}}

    async def no_remaining_conflict(_db, _uid, _email):
        return False

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main, "customer_claims", verified_claims)
    monkeypatch.setattr(main, "_legacy_customer_email_conflict", no_remaining_conflict)
    monkeypatch.setattr(main, "_ensure_customer_subscription", ensure_subscription)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(main.get_customer("Bearer test-token", Database()))

    assert raised.value.status_code == 403
    assert profile.status == "PENDING_IDENTITY_REVIEW"


def test_identity_summary_can_show_pending_status_without_reactivating_account(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    profile = SimpleNamespace(
        id=72,
        auth_user_id="pending-summary-customer",
        email="customer@example.test",
        display_name="Pending customer",
        status="PENDING_IDENTITY_REVIEW",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def verified_claims(_authorization, *, require_aal2=True):
        return {"sub": "pending-summary-customer", "email": "customer@example.test", "email_confirmed_at": "2026-11-25T00:00:00Z", "user_metadata": {}}

    async def no_remaining_conflict(_db, _uid, _email):
        return False

    subscription_calls = []

    async def ensure_subscription(_db, _profile):
        subscription_calls.append(_profile.id)

    monkeypatch.setattr(main, "customer_claims", verified_claims)
    monkeypatch.setattr(main, "_legacy_customer_email_conflict", no_remaining_conflict)
    monkeypatch.setattr(main, "_ensure_customer_subscription", ensure_subscription)

    returned, claims = asyncio.run(
        main.get_customer(
            "Bearer test-token",
            Database(),
            allow_identity_review_summary=True,
        )
    )

    assert claims["sub"] == "pending-summary-customer"
    assert returned.status == "PENDING_IDENTITY_REVIEW"
    assert returned.identity_review_required is False
    assert subscription_calls == []

def test_customer_auth_rechecks_empty_jwt_email_even_when_profile_has_persisted_email(
    monkeypatch,
):
    import pytest
    from fastapi import HTTPException
    from types import SimpleNamespace
    from app import main

    profile = SimpleNamespace(
        id=906,
        auth_user_id="existing-customer-with-empty-jwt-email",
        email="stored@example.test",
        display_name="Existing Customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    auth_calls = []

    async def claims_with_empty_email(_authorization, *, require_aal2=True):
        return {
            "sub": "existing-customer-with-empty-jwt-email",
            "email": "",
            "user_metadata": {"full_name": "Existing Customer"},
        }

    async def unconfirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": "existing-customer-with-empty-jwt-email",
            "email": "stored@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main, "customer_claims", claims_with_empty_email)
    monkeypatch.setattr(main, "_supabase_user", unconfirmed_auth_user)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(
            main.get_customer(
                "Bearer verified-token",
                Database(),
                require_aal2=False,
            )
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "A confirmed email address is required"
    assert auth_calls == ["verified-token"]


@pytest.mark.parametrize(
    "confirmation_claim",
    [
        pytest.param(("email_confirmed_at", None), id="null-email-confirmed-at"),
        pytest.param(("email_verified", False), id="false-email-verified"),
        
    ],
)
def test_customer_auth_rechecks_existing_profile_for_explicitly_unconfirmed_jwt_claims(
    monkeypatch, confirmation_claim
):
    from fastapi import HTTPException

    profile = SimpleNamespace(
        id=904,
        auth_user_id="existing-unconfirmed-customer",
        email="stored@example.test",
        display_name="Existing Customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    auth_calls = []

    async def claims_with_unconfirmed_email(_authorization, *, require_aal2=True):
        token_claims = {
            "sub": "existing-unconfirmed-customer",
            "email": "stored@example.test",
            "user_metadata": {"full_name": "Existing Customer", "atlas_email_confirmed": True},
        }
        if confirmation_claim is not None:
            claim_name, claim_value = confirmation_claim
            token_claims[claim_name] = claim_value
        return token_claims

    async def unconfirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": "existing-unconfirmed-customer",
            "email": "stored@example.test",
            "email_confirmed_at": None,
            "user_metadata": {"atlas_email_confirmed": True},
        }

    monkeypatch.setattr(main, "customer_claims", claims_with_unconfirmed_email)
    monkeypatch.setattr(main, "_supabase_user", unconfirmed_auth_user)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(
            main.get_customer(
                "Bearer unconfirmed-token",
                Database(),
                require_aal2=False,
            )
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "A confirmed email address is required"
    assert auth_calls == ["unconfirmed-token"]

def test_customer_uuid_predicates_share_the_sqlite_index_pattern():
    assert _UUID_AUTH_REFERENCE_PATTERN == _IDENTITY_UUID_AUTH_REFERENCE_PATTERN
    assert _UUID_AUTH_REFERENCE_GLOB == _IDENTITY_UUID_AUTH_REFERENCE_GLOB

    main_source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    db_source = (ROOT / "app/db.py").read_text(encoding="utf-8")
    assert "uuid_pattern = _UUID_AUTH_REFERENCE_PATTERN" in main_source
    assert "uuid_glob = _UUID_AUTH_REFERENCE_GLOB" in main_source
    assert "_UUID_AUTH_REFERENCE_GLOB" in db_source
    assert "_UUID_AUTH_REFERENCE_PATTERN" in db_source


def test_existing_active_identified_customer_is_not_blocked_by_unrelated_legacy_rows(monkeypatch):
    profile = SimpleNamespace(
        id=902,
        auth_user_id="existing-active-customer",
        email="customer@example.test",
        display_name="Existing customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def verified_claims(_authorization, *, require_aal2=True):
        return {
            "sub": "existing-active-customer",
            "email": "customer@example.test",
            "email_confirmed_at": "2026-11-25T00:00:00Z",
            "user_metadata": {},
        }

    conflict_calls = []
    subscription_calls = []

    async def unexpected_identity_comparison(_db, _uid, _email):
        conflict_calls.append(True)
        raise AssertionError(
            "an active identified profile must not be checked against unrelated legacy rows"
        )

    async def unexpected_global_legacy_scan(_db, _uid):
        raise AssertionError(
            "an active identified profile must not be blocked by a global legacy-row scan"
        )

    async def ensure_subscription(_db, customer):
        subscription_calls.append(customer.id)

    monkeypatch.setattr(main, "customer_claims", verified_claims)
    monkeypatch.setattr(main, "_legacy_customer_email_conflict", unexpected_identity_comparison)
    monkeypatch.setattr(main, "_has_unmapped_legacy_customer_profile", unexpected_global_legacy_scan)
    monkeypatch.setattr(main, "_ensure_customer_subscription", ensure_subscription)

    returned, claims = asyncio.run(
        main.get_customer(
            "Bearer verified-token",
            Database(),
            require_aal2=False,
        )
    )

    assert returned is profile
    assert claims["sub"] == "existing-active-customer"
    assert returned.status == "ACTIVE"
    assert returned.identity_review_required is False
    assert conflict_calls == []
    assert subscription_calls == [profile.id]


def test_existing_customer_profile_with_unconfirmed_auth_email_is_denied(monkeypatch):
    profile = SimpleNamespace(
        id=990,
        auth_user_id="existing-customer-unconfirmed",
        email="stored@example.test",
        display_name="Existing Customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

    async def claims(_authorization, *, require_aal2=True):
        return {
            "sub": "existing-customer-unconfirmed",
            "email": "stored@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    auth_calls = []

    async def auth_user(token):
        auth_calls.append(token)
        return {
            "id": "existing-customer-unconfirmed",
            "email": "stored@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main, "customer_claims", claims)
    monkeypatch.setattr(main, "_supabase_user", auth_user)

    with pytest.raises(main.HTTPException) as exc:
        asyncio.run(
            main.get_customer(
                "Bearer token",
                Database(),
                require_aal2=False,
            )
        )
    assert exc.value.status_code == 403
    assert auth_calls == ["token"]




def test_existing_customer_jwt_with_email_and_no_optional_confirmation_claim_uses_legacy_fast_path(
    monkeypatch,
):
    from app import main

    profile = SimpleNamespace(
        id=991,
        auth_user_id="existing-customer-ordinary-jwt",
        email="stored@example.test",
        display_name="Existing Customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def ordinary_claims(_authorization, *, require_aal2=True):
        # Legacy Supabase tokens include the signed email but omit optional
        # confirmation claims. Only existing persisted profiles use this path.
        return {
            "sub": "existing-customer-ordinary-jwt",
            "email": "stored@example.test",
            "user_metadata": {},
        }

    async def unexpected_auth_lookup(_token):
        raise AssertionError("legacy JWTs with a signed email must not recheck Auth per request")

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main, "customer_claims", ordinary_claims)
    monkeypatch.setattr(main, "_supabase_user", unexpected_auth_lookup)
    monkeypatch.setattr(main, "_ensure_customer_subscription", ensure_subscription)

    returned, claims = asyncio.run(
        main.get_customer("Bearer token", Database(), require_aal2=False)
    )

    assert returned is profile
    assert claims["email"] == "stored@example.test"
    assert returned.status == "ACTIVE"


@pytest.mark.parametrize(
    "confirmation_claim",
    [
        pytest.param(("app_metadata", {"atlas_email_confirmed": False}), id="false-server-claim"),
        pytest.param(("user_metadata", {"atlas_email_confirmed": True}), id="user-metadata-spoof"),
    ],
)
def test_customer_auth_rechecks_existing_profile_for_untrusted_confirmation_metadata(
    monkeypatch, confirmation_claim
):
    from fastapi import HTTPException
    from app import main

    profile = SimpleNamespace(
        id=993,
        auth_user_id="existing-customer-untrusted-confirmation",
        email="stored@example.test",
        display_name="Existing Customer",
        status="ACTIVE",
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

    auth_calls = []

    async def claims_with_untrusted_metadata(_authorization, *, require_aal2=True):
        claim_name, claim_value = confirmation_claim
        return {
            "sub": "existing-customer-untrusted-confirmation",
            "email": "stored@example.test",
            "user_metadata": {},
            claim_name: claim_value,
        }

    async def unconfirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": "existing-customer-untrusted-confirmation",
            "email": "stored@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main, "customer_claims", claims_with_untrusted_metadata)
    monkeypatch.setattr(main, "_supabase_user", unconfirmed_auth_user)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(main.get_customer("Bearer token", Database(), require_aal2=False))

    assert raised.value.status_code == 403
    assert raised.value.detail == "A confirmed email address is required"
    assert auth_calls == ["token"]


def test_customer_auth_uses_server_signed_app_metadata_confirmation_claim(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app import main

    profile = SimpleNamespace(
        id=907,
        auth_user_id="server-confirmed-customer",
        email="confirmed@example.test",
        display_name="Confirmed Customer",
        status="ACTIVE",
        identity_review_required=False,
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def server_confirmed_claims(_authorization, *, require_aal2=True):
        return {
            "sub": "server-confirmed-customer",
            "email": "confirmed@example.test",
            "app_metadata": {"atlas_email_confirmed": True},
            # User-editable metadata is deliberately not the trust source.
            "user_metadata": {"atlas_email_confirmed": False},
        }

    async def unexpected_auth_lookup(_token):
        raise AssertionError("server-signed confirmation must preserve the customer fast path")

    async def no_legacy_conflict(_db, _uid, _email):
        return False

    async def ensure_subscription(_db, _profile):
        return None

    monkeypatch.setattr(main, "customer_claims", server_confirmed_claims)
    monkeypatch.setattr(main, "_supabase_user", unexpected_auth_lookup)
    monkeypatch.setattr(main, "_legacy_customer_email_conflict", no_legacy_conflict)
    monkeypatch.setattr(main, "_ensure_customer_subscription", ensure_subscription)

    returned, claims = asyncio.run(
        main.get_customer(
            "Bearer server-confirmed-token",
            Database(),
            require_aal2=False,
        )
    )

    assert returned is profile
    assert claims["app_metadata"]["atlas_email_confirmed"] is True

def test_customer_auth_without_confirmation_claims_requires_auth_lookup(monkeypatch):
    """Legacy tokens without the server-issued claim must use the Auth fallback."""
    import asyncio
    import pytest
    from fastapi import HTTPException
    from types import SimpleNamespace
    from app import main

    profile = SimpleNamespace(
        id=908,
        auth_user_id="legacy-token-customer",
        email="legacy@example.test",
        display_name="Legacy Customer",
        status="ACTIVE",
        identity_review_required=False,
    )

    class Result:
        def scalar_one_or_none(self):
            return profile

    class Database:
        async def execute(self, _statement):
            return Result()

        async def flush(self):
            return None

    async def legacy_claims(_authorization, *, require_aal2=True):
        return {
            "sub": "legacy-token-customer",
            "email": "legacy@example.test",
            "user_metadata": {"atlas_email_confirmed": True},
        }

    auth_calls = []

    async def unconfirmed_auth_user(token):
        auth_calls.append(token)
        return {
            "id": "legacy-token-customer",
            "email": "legacy@example.test",
            "email_confirmed_at": None,
            "user_metadata": {},
        }

    monkeypatch.setattr(main, "customer_claims", legacy_claims)
    monkeypatch.setattr(main, "_supabase_user", unconfirmed_auth_user)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(
            main.get_customer(
                "Bearer legacy-token",
                Database(),
                require_aal2=False,
            )
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "A confirmed email address is required"
    assert auth_calls == ["legacy-token"]
