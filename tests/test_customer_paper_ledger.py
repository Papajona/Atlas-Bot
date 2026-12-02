from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
import os
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.config import settings
from app import customer_paper_ledger as paper_ledger
from app import customer_paper_lifecycle as paper_lifecycle
from app.customer_paper_lifecycle import (
    CustomerPaperOrderConflict,
    cancel_customer_paper_order,
    get_customer_paper_order,
    expire_customer_paper_order,
    get_customer_paper_positions,
    list_open_customer_paper_orders,
    record_customer_paper_fill,
    reverse_customer_paper_fill,
    submit_customer_paper_order,
)
from app.customer_paper_ledger import (
    CustomerPaperIdempotencyConflict,
    CustomerPaperLedgerBlocked,
    _tenant_policy_expression_is_exact,
    _identity_policy_expression_is_exact,
    _identity_policy_validation_error,
    _single_line_policy_diagnostic,
    _tenant_policy_validation_error,
    _validated_paper_journal,
    _configured_database_role,
    get_customer_paper_balances,
    post_customer_paper_journal,
    preflight_isolated_customer_paper_ledger,
    validate_database_url_pair,
    is_transient_database_error,
)


def test_database_failure_classifier_only_marks_connection_failures_as_outages():
    assert is_transient_database_error(
        OperationalError("SELECT 1", {}, Exception("connection refused"))
    )
    assert not is_transient_database_error(
        SQLAlchemyError("permission denied or malformed query")
    )


def _seed_lines(amount: str = "100"):
    return [
        {"account_code": "PAPER_CASH", "signed_amount": amount},
        {"account_code": "PAPER_EQUITY", "signed_amount": str(-Decimal(amount))},
    ]


def _fresh_group_mark(price: str, *, at: datetime | None = None) -> dict[str, str]:
    timestamp = at or datetime.now(timezone.utc)
    return {"price": price, "quote_timestamp_utc": timestamp.isoformat()}


@pytest.mark.parametrize(
    ("fail_lock_commit", "fail_unlock", "fail_lock_wait"),
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
)
def test_customer_paper_fill_fetches_marks_before_write_and_legacy_locks_after_order_bar(
    monkeypatch, fail_lock_commit, fail_unlock, fail_lock_wait,
):
    from app.correlation_risk import RISK_GROUPS

    events = []

    class StopBeforeFill(RuntimeError):
        pass

    class FakeResult:
        def __init__(self, *, row=None, scalar=True):
            self.row = row
            self.scalar = scalar

        def mappings(self):
            return self

        def first(self):
            return self.row

        def scalar_one(self):
            return self.scalar

    class FakeConnection:
        def __init__(self):
            self._in_transaction = False
            self.session_locks = set()
            self.invalidated = False
            self.fail_next_commit = False
            self.fail_unlock_consumed = False
            self.legacy_group_locks = []

        def in_transaction(self):
            return self._in_transaction

        def begin(self):
            return FakeTransaction(self)

        async def execute(self, statement, params=None):
            query = str(statement)
            params = params or {}
            if not self._in_transaction:
                self._in_transaction = True
                events.append("implicit_begin")

            if "SELECT side FROM customer_paper.orders" in query:
                events.append(("preflight_order", self._in_transaction))
                return FakeResult(row={"side": "BUY"})

            if "pg_advisory_unlock(" in query:
                lock_key = params["lock_key"]
                if fail_unlock and not self.fail_unlock_consumed:
                    self.fail_unlock_consumed = True
                    released = False
                else:
                    released = lock_key in self.session_locks
                    self.session_locks.discard(lock_key)
                events.append(("unlock", lock_key, released))
                return FakeResult(scalar=released)

            if "pg_advisory_lock(" in query:
                lock_key = params["lock_key"]
                if fail_lock_wait:
                    events.append(("session_lock_wait_failed", lock_key, self._in_transaction))
                    raise RuntimeError("simulated risk-budget lock wait timeout")
                self.session_locks.add(lock_key)
                events.append(("session_lock", lock_key, self._in_transaction))
                if fail_lock_commit:
                    # Simulate COMMIT failing after the session lock was acquired.
                    self.fail_next_commit = True
                return FakeResult()

            if "SELECT id, venue, market_type, symbol, side" in query:
                events.append(("write_order_read", self._in_transaction))
                return FakeResult(row={
                    "id": "test-order-id",
                    "venue": "binance",
                    "market_type": "spot",
                    "symbol": "BTC/USDT",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": Decimal("1"),
                    "limit_price": None,
                    "currency": "USDT",
                    "metadata_json": {},
                })

            if "pg_advisory_xact_lock(" in query:
                lock_key = params["lock_key"]
                if lock_key.startswith("paper-order-fill:"):
                    events.append(("order_xact_lock", lock_key))
                elif lock_key.startswith("paper-market-bar:"):
                    events.append(("bar_xact_lock", lock_key))
                elif lock_key.startswith("paper-correlation-group:"):
                    self.legacy_group_locks.append(lock_key)
                    events.append(("legacy_group_xact_lock", lock_key))
                    if len(self.legacy_group_locks) == len(RISK_GROUPS):
                        raise StopBeforeFill(
                            "stop after verifying legacy locks follow order and bar locks"
                        )
                return FakeResult()

            return FakeResult()

        async def commit(self):
            events.append(("commit", self._in_transaction))
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise RuntimeError("simulated commit failure after session lock acquisition")
            self._in_transaction = False

        async def rollback(self):
            events.append(("rollback", self._in_transaction))
            self._in_transaction = False

        async def invalidate(self):
            events.append("invalidate")
            self.invalidated = True
            self._in_transaction = False
            self.session_locks.clear()

    class FakeTransaction:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            assert not self.connection.in_transaction()
            self.connection._in_transaction = True
            events.append("transaction_begin")
            return self.connection

        async def __aexit__(self, exc_type, exc, traceback):
            if exc_type is None:
                await self.connection.commit()
            else:
                await self.connection.rollback()
            return False

    class FakeConnectionContext:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            events.append("connection_open")
            return self.connection

        async def __aexit__(self, exc_type, exc, traceback):
            events.append("connection_close")
            return False

    class FakeEngine:
        def __init__(self):
            self.connection = FakeConnection()
            self.disposed = False

        def connect(self):
            return FakeConnectionContext(self.connection)

        async def dispose(self):
            self.disposed = True
            events.append("engine_dispose")

    engine = FakeEngine()
    conn = engine.connection

    async def readiness_preflight():
        events.append("readiness_preflight")

    async def set_tenant(_connection, customer_id):
        events.append(("set_tenant", customer_id))

    async def load_group_marks():
        events.append(("marks", conn.in_transaction(), set(conn.session_locks)))
        assert not conn.in_transaction()
        assert conn.session_locks == {"paper-risk-budget:92001"}
        assert conn.legacy_group_locks == []
        return {("binance", "spot", "BTC/USDT"): _fresh_group_mark("100")}

    monkeypatch.setattr(paper_lifecycle, "_assert_customer_paper_ready", readiness_preflight)
    monkeypatch.setattr(paper_lifecycle, "_set_tenant", set_tenant)
    monkeypatch.setattr(paper_lifecycle, "_paper_engine", lambda: engine)

    expected_exception = RuntimeError if (fail_lock_commit or fail_lock_wait) else StopBeforeFill
    expected_message = (
        "simulated risk-budget lock wait timeout"
        if fail_lock_wait
        else "simulated commit failure"
        if fail_lock_commit
        else "legacy locks follow order and bar locks"
    )
    with pytest.raises(expected_exception, match=expected_message):
        asyncio.run(record_customer_paper_fill(
            customer_id=92001,
            client_order_id="session-lock-order",
            idempotency_key="session-lock-fill",
            bar_key="session-lock-bar",
            quantity="1",
            price="100",
            group_mark_prices_loader=load_group_marks,
            enforce_market_bar_budget=True,
        ))

    mark_events = [item for item in events if isinstance(item, tuple) and item[0] == "marks"]
    write_event_indexes = [
        index for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "write_order_read"
    ]
    order_lock_indexes = [
        index for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "order_xact_lock"
    ]
    bar_lock_indexes = [
        index for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "bar_xact_lock"
    ]
    legacy_lock_indexes = [
        index for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "legacy_group_xact_lock"
    ]
    unlock_events = [item for item in events if isinstance(item, tuple) and item[0] == "unlock"]

    if fail_lock_commit or fail_lock_wait:
        assert not mark_events
        assert not write_event_indexes
        assert not legacy_lock_indexes
    else:
        assert len(mark_events) == 1
        assert mark_events[0][1] is False
        assert mark_events[0][2] == {"paper-risk-budget:92001"}
        assert len(write_event_indexes) == 1
        assert len(order_lock_indexes) == 1
        assert len(bar_lock_indexes) == 1
        assert len(legacy_lock_indexes) == len(RISK_GROUPS)
        assert write_event_indexes[0] < order_lock_indexes[0] < bar_lock_indexes[0]
        assert bar_lock_indexes[0] < legacy_lock_indexes[0]
        assert [events[index][1] for index in legacy_lock_indexes] == [
            f"paper-correlation-group:92001:{group}" for group in RISK_GROUPS
        ]
        assert events.index(mark_events[0]) < write_event_indexes[0]

    if fail_lock_wait:
        assert unlock_events == []
        assert conn.invalidated is True
    else:
        assert len(unlock_events) == 1
        if fail_unlock:
            assert unlock_events[0][2] is False
            assert conn.invalidated is True
        else:
            assert unlock_events[0][2] is True
            assert conn.invalidated is False
    assert conn.session_locks == set()
    assert engine.disposed is True


def test_public_customer_paper_journal_writer_only_accepts_positive_seed():
    valid = _seed_lines("10")

    with pytest.raises(ValueError, match="only PAPER_SEED"):
        asyncio.run(post_customer_paper_journal(
            customer_id=7,
            idempotency_key="forbidden-direct-fill-journal",
            event_type="SIMULATED_FILL",
            currency="USDT",
            lines=valid,
        ))

    with pytest.raises(ValueError, match="positive PAPER_CASH"):
        asyncio.run(post_customer_paper_journal(
            customer_id=7,
            idempotency_key="negative-cash-seed",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=[
                {"account_code": "PAPER_CASH", "signed_amount": "-10"},
                {"account_code": "PAPER_EQUITY", "signed_amount": "10"},
            ],
        ))


def test_customer_paper_database_pair_rejects_same_database_even_with_separate_role():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@db.example:5432/atlas"
    paper = "postgresql+asyncpg://atlas_paper:paper_password@db.example:5432/atlas"
    with pytest.raises(ValueError, match="separate PostgreSQL database"):
        validate_database_url_pair(primary, paper)


def test_customer_paper_database_pair_treats_omitted_default_port_as_same_database():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@db.example:5432/postgres"
    paper = "postgresql+asyncpg://atlas_paper:paper_password@db.example/postgres"

    # PostgreSQL's implicit port is 5432. Omitting it must not make the same
    # host/database appear isolated from the primary runtime database.
    with pytest.raises(ValueError, match="separate PostgreSQL database"):
        validate_database_url_pair(primary, paper)

    pair = validate_database_url_pair(primary, paper, allow_same_database=True)
    assert pair["same_database"] is True
    assert pair["same_server"] is True
    assert pair["isolation_mode"] == "shared_database_schema"


def test_customer_paper_shared_database_mode_requires_explicit_opt_in_and_distinct_credentials():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@db.example:5432/postgres"
    paper = "postgresql+asyncpg://atlas_paper:paper_password@db.example:5432/postgres"

    with pytest.raises(ValueError, match="explicitly enabled"):
        validate_database_url_pair(primary, paper)

    pair = validate_database_url_pair(primary, paper, allow_same_database=True)
    assert pair["same_database"] is True
    assert pair["isolation_mode"] == "shared_database_schema"
    assert pair["same_server"] is True
    assert pair["distinct_runtime_roles"] is True
    assert pair["distinct_credentials"] is True


def test_customer_paper_shared_database_mode_rejects_reused_role_or_password():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@db.example:5432/postgres"
    same_role = "postgresql+asyncpg://atlas_primary:paper_password@db.example:5432/postgres"
    same_password = "postgresql+asyncpg://atlas_paper:primary_password@db.example:5432/postgres"

    with pytest.raises(ValueError, match="distinct PostgreSQL runtime role"):
        validate_database_url_pair(primary, same_role, allow_same_database=True)
    with pytest.raises(ValueError, match="distinct database credential"):
        validate_database_url_pair(primary, same_password, allow_same_database=True)


@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_SHARED_PRIMARY_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_TEST_DATABASE_URL")),
    reason="requires the disposable PostgreSQL paper schema and separate runtime role provisioned by CI",
)
def test_customer_paper_shared_database_schema_preflight_isolated_from_primary_relations(monkeypatch):
    primary_url = os.environ["ATLAS_PAPER_SHARED_PRIMARY_TEST_DATABASE_URL"]
    paper_url = os.environ["ATLAS_PAPER_TEST_DATABASE_URL"]
    pair = validate_database_url_pair(primary_url, paper_url, allow_same_database=True)
    assert pair["same_database"] is True

    monkeypatch.setattr(settings, "database_url", primary_url)
    monkeypatch.setattr(settings, "customer_paper_database_url", paper_url)
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)
    monkeypatch.setattr(settings, "customer_paper_shared_database_enabled", True)

    result = asyncio.run(preflight_isolated_customer_paper_ledger())
    assert result["status"] == "PASS", result
    assert result["isolation_mode"] == "shared_database_schema"
    assert result["same_database_schema_isolation"] is True
    assert result["enables_customer_paper_trading"] is False


def test_customer_paper_database_pair_allows_distinct_databases_on_same_server():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@db.example:5432/atlas"
    paper = "postgresql+asyncpg://atlas_paper:paper_password@db.example:5432/atlas_paper"
    pair = validate_database_url_pair(primary, paper)
    assert pair["primary_database"] == "atlas"
    assert pair["paper_database"] == "atlas_paper"
    assert pair["same_server"] is True
    assert pair["distinct_runtime_roles"] is True
    assert pair["distinct_credentials"] is True


def test_customer_paper_database_pair_accepts_distinct_database_clusters():
    primary = "postgresql+asyncpg://atlas_primary:primary_password@primary.example:5432/atlas"
    paper = "postgresql+asyncpg://atlas_paper:paper_password@paper.example:5432/atlas_paper"
    pair = validate_database_url_pair(primary, paper)
    assert pair["same_server"] is False
    assert pair["primary_host"] == "primary.example"
    assert pair["paper_host"] == "paper.example"
    assert pair["distinct_runtime_roles"] is True
    assert pair["distinct_credentials"] is True


def test_primary_security_definer_scan_exempts_only_the_shared_paper_guard_probe():
    source = Path("app/customer_paper_ledger.py").read_text(encoding="utf-8")
    query = source.split("primary_security_definer_rows", 1)[1].split(
        "for row in primary_security_definer_rows", 1
    )[0]
    # Exempt only the exact read-only boolean guard probe using catalog fields.
    # Do not resolve a qualified function name: the checked role must not need
    # USAGE on customer_paper merely to inspect primary-database privileges.
    assert "n.nspname <> 'customer_paper'" in query
    assert "p.proname <> 'verify_market_bar_capacity_guards'" in query
    assert "p.pronargs <> 0" in query
    assert "p.oid IS DISTINCT FROM to_regprocedure" not in query
    assert "p.prorettype <> 'boolean'::regtype" in query
    assert "AND p.prosecdef" in query
    assert "has_function_privilege(r.oid, p.oid, 'EXECUTE')" in query



def test_primary_database_preflight_checks_only_relations_reachable_through_schema_usage():
    source = Path("app/customer_paper_ledger.py").read_text(encoding="utf-8")
    # Supabase grants PUBLIC SELECT on extensions.pg_stat_statements views, but the
    # paper role has no USAGE on the extensions schema. These object ACLs alone are
    # not reachable by that role and must not make shared-schema isolation fail.
    assert source.count("AND has_schema_privilege(r.oid, n.oid, 'USAGE')") == 3
    assert "has_table_privilege(r.oid, c.oid, 'SELECT') AS can_select" in source
    assert "has_sequence_privilege(r.oid, c.oid, 'USAGE') AS can_use" in source
    assert "has_function_privilege(r.oid, p.oid, 'EXECUTE')" in source


def test_primary_privilege_preflight_tolerates_paper_role_absent_from_primary_cluster():
    source = Path("app/customer_paper_ledger.py").read_text(encoding="utf-8")
    # Roles are cluster-local. Every primary-database ACL probe must join pg_roles
    # before calling a has_*_privilege function, so an absent cross-cluster principal
    # produces no rows rather than raising PostgreSQL's "role does not exist" error.
    assert source.count("JOIN pg_roles r ON r.rolname = CAST(:paper_role AS name)") == 4
    assert "has_schema_privilege(CAST(:paper_role AS name)" not in source
    assert "has_table_privilege(CAST(:paper_role AS name)" not in source
    assert "has_sequence_privilege(CAST(:paper_role AS name)" not in source
    assert "has_function_privilege(CAST(:paper_role AS name)" not in source
    assert "WHERE r.rolname=current_user), \"" in source
    assert "m.roleid=(SELECT oid FROM pg_roles WHERE rolname=current_user)" in source
    assert "grantor_role.rolname='supabase_admin'" in source
    assert "to_jsonb(m) ? 'inherit_option'" in source
    assert "to_jsonb(m) ? 'set_option'" in source


def test_customer_paper_journal_validation_is_exact_and_balanced():
    payload = _validated_paper_journal(
        customer_id=7,
        idempotency_key="seed-7",
        event_type="PAPER_SEED",
        currency="USDT",
        lines=_seed_lines("1.000000000000000001"),
        reference="paper-seed",
        metadata={"note": "test"},
    )
    assert payload["payload_sha256"]
    assert payload["lines"][0]["signed_amount"] == "1.000000000000000001"
    with pytest.raises(ValueError, match="sum exactly to zero"):
        _validated_paper_journal(
            customer_id=7, idempotency_key="unbalanced", event_type="PAPER_SEED",
            currency="USDT",
            lines=[
                {"account_code": "PAPER_CASH", "signed_amount": "2"},
                {"account_code": "PAPER_EQUITY", "signed_amount": "-1"},
            ],
            reference="", metadata=None,
        )
    with pytest.raises(ValueError, match="exact decimal"):
        _validated_paper_journal(
            customer_id=7, idempotency_key="float", event_type="PAPER_SEED",
            currency="USDT",
            lines=[
                {"account_code": "PAPER_CASH", "signed_amount": 1.1},
                {"account_code": "PAPER_EQUITY", "signed_amount": "-1.1"},
            ],
            reference="", metadata=None,
        )


def test_customer_paper_ledger_is_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", False)
    result = asyncio.run(preflight_isolated_customer_paper_ledger(require_enabled=True))
    assert result == {
        "status": "BLOCKED",
        "reason": "CUSTOMER_PAPER_LEDGER_FEATURE_DISABLED",
    }


@pytest.mark.skipif(
    not os.getenv("ATLAS_PAPER_TEST_DATABASE_URL"),
    reason="requires the dedicated disposable PostgreSQL paper database provisioned by CI",
)
def test_isolated_customer_paper_ledger_posting_replay_and_tenant_isolation(monkeypatch):
    paper_url = os.environ["ATLAS_PAPER_TEST_DATABASE_URL"]
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", paper_url)
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)

    async def run():
        preflight = await preflight_isolated_customer_paper_ledger()
        assert preflight["status"] == "PASS", preflight

        first = await post_customer_paper_journal(
            customer_id=91001,
            idempotency_key="stress-seed-91001",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("100"),
            reference="test-only-paper-seed",
            metadata={"environment": "disposable-ci"},
        )
        assert first["status"] == "APPENDED"

        replay = await post_customer_paper_journal(
            customer_id=91001,
            idempotency_key="stress-seed-91001",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("100"),
            reference="test-only-paper-seed",
            metadata={"environment": "disposable-ci"},
        )
        assert replay["status"] == "REPLAYED"
        assert replay["journal_id"] == first["journal_id"]

        with pytest.raises(CustomerPaperIdempotencyConflict):
            await post_customer_paper_journal(
                customer_id=91001,
                idempotency_key="stress-seed-91001",
                event_type="PAPER_SEED",
                currency="USDT",
                lines=_seed_lines("101"),
                reference="test-only-paper-seed",
                metadata={"environment": "disposable-ci"},
            )

        # This writer is intentionally limited to positive seed journals. Simulated
        # fills must use submit_customer_paper_order/record_customer_paper_fill so
        # cash, positions, fees, and lifecycle events commit atomically.
        balances = await get_customer_paper_balances(customer_id=91001)
        indexed = {(row["currency"], row["account_code"]): Decimal(row["balance"]) for row in balances}
        assert indexed[("USDT", "PAPER_CASH")] == Decimal("100")
        assert indexed[("USDT", "PAPER_EQUITY")] == Decimal("-100")
        assert indexed.get(("USDT", "PAPER_CLEARING"), Decimal("0")) == Decimal("0")

        # RLS hides every account and journal line belonging to a different tenant.
        assert await get_customer_paper_balances(customer_id=91002) == []

    asyncio.run(run())


def test_customer_paper_rls_preflight_accepts_only_exact_tenant_predicate():
    exact = (
        "(customer_id = NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text)::bigint)"
    )
    assert _tenant_policy_expression_is_exact(exact) is True
    # PostgreSQL may render the cast input with redundant parentheses:
    # customer_id = (NULLIF(...))::bigint. This is the same tenant predicate.
    deparsed = (
        "(customer_id = (NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text))::bigint)"
    )
    assert _tenant_policy_expression_is_exact(deparsed) is True
    # Parentheses tolerance must not admit a widened predicate.
    assert _tenant_policy_expression_is_exact(
        deparsed[:-1] + " OR true)"
    ) is False
    assert _tenant_policy_expression_is_exact(
        exact[:-1] + " OR true)"
    ) is False
    assert _tenant_policy_expression_is_exact(
        "(customer_id = NULLIF(current_setting('app.other_id'::text, true), ''::text)::bigint)"
    ) is False
    assert _tenant_policy_expression_is_exact("") is False


def test_customer_paper_policy_validation_checks_permissive_mode_and_all_predicates():
    predicate = (
        "(customer_id = NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text)::bigint)"
    )
    policy = {
        "policyname": "customer_paper_tenant",
        "permissive": "PERMISSIVE",
        "cmd": "ALL",
        "qual": predicate,
        "with_check": predicate,
        "roles": ["atlas_paper_app"],
    }
    assert _tenant_policy_validation_error(policy, "atlas_paper_app") is None

    restrictive = {**policy, "permissive": "RESTRICTIVE"}
    assert _tenant_policy_validation_error(restrictive, "atlas_paper_app") == "NOT_PERMISSIVE"

    widened = {**policy, "qual": predicate[:-1] + " OR true)"}
    assert _tenant_policy_validation_error(widened, "atlas_paper_app") == "USING_EXPRESSION"

    broader_role = {**policy, "roles": ["atlas_paper_app", "PUBLIC"]}
    assert _tenant_policy_validation_error(broader_role, "atlas_paper_app") == "ROLE"

    wrong_command = {**policy, "cmd": "SELECT"}
    assert _tenant_policy_validation_error(wrong_command, "atlas_paper_app") == "COMMAND"



@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the isolated disposable PostgreSQL customer paper databases provisioned by CI",
)
def test_customer_paper_numeric_format_supports_postgres_numeric_precision():
    from decimal import Decimal

    from app.customer_paper_lifecycle import _fmt

    assert _fmt(Decimal("99999999999999999999.123456789012345678")) == (
        "99999999999999999999.123456789012345678"
    )


def test_customer_paper_lifecycle_rejects_derivatives_and_mismatched_quote_currency():
    import asyncio

    from app.customer_paper_lifecycle import submit_customer_paper_order

    async def run():
        with pytest.raises(ValueError, match="spot only"):
            await submit_customer_paper_order(
                customer_id=92099,
                client_order_id="unsupported-swap",
                venue="binance",
                market_type="swap",
                symbol="BTC/USDT",
                side="BUY",
                quantity="1",
                currency="USDT",
            )
        with pytest.raises(ValueError, match="QUOTE must match"):
            await submit_customer_paper_order(
                customer_id=92099,
                client_order_id="mismatched-quote",
                venue="binance",
                market_type="spot",
                symbol="BTC/BTC",
                side="BUY",
                quantity="1",
                currency="USDT",
            )

    asyncio.run(run())


@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the dedicated disposable PostgreSQL paper databases provisioned by CI",
)
def test_customer_paper_lifecycle_is_atomic_idempotent_and_recoverable(monkeypatch):
    customer_id = 92001
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", os.environ["ATLAS_PAPER_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)
    # This test targets immutable lifecycle/recovery semantics. The separate discipline
    # regression below verifies rate limits with the configured controls enabled.
    monkeypatch.setattr(settings, "discipline_enabled", False)

    async def run():
        await post_customer_paper_journal(
            customer_id=customer_id,
            idempotency_key="lifecycle-seed-92001",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("1000"),
            reference="disposable-lifecycle-test-seed",
            metadata={"environment": "disposable-ci"},
        )

        # The database-level deferred trigger rejects a balanced journal that tries
        # to reduce cash through a forged PAPER_SEED, bypassing the Python writer.
        from sqlalchemy import text

        engine = paper_lifecycle._paper_engine()
        try:
            account_rows = await get_customer_paper_balances(customer_id=customer_id)
            assert {row["account_code"] for row in account_rows} >= {"PAPER_CASH", "PAPER_EQUITY"}
            with pytest.raises(Exception, match="PAPER_SEED must add positive PAPER_CASH"):
                async with engine.begin() as conn:
                    await conn.execute(
                        text("SELECT set_config('app.customer_id', :customer_id, true)"),
                        {"customer_id": str(customer_id)},
                    )
                    accounts = (await conn.execute(text(
                        """
                        SELECT account_code, id FROM customer_paper.accounts
                        WHERE customer_id=:customer_id AND currency='USDT'
                          AND account_code IN ('PAPER_CASH','PAPER_EQUITY')
                        """
                    ), {"customer_id": customer_id})).mappings().all()
                    account_ids = {row["account_code"]: row["id"] for row in accounts}
                    journal_id = "92001000-0000-4000-8000-000000000001"
                    await conn.execute(text(
                        """
                        INSERT INTO customer_paper.journals
                            (id, customer_id, idempotency_key, event_type, reference, metadata_json)
                        VALUES
                            (:id, :customer_id, 'forged-negative-seed-92001', 'PAPER_SEED',
                             'negative-seed-database-guard', '{}'::jsonb)
                        """
                    ), {"id": journal_id, "customer_id": customer_id})
                    await conn.execute(text(
                        """
                        INSERT INTO customer_paper.journal_lines
                            (journal_id, account_id, customer_id, currency, signed_amount)
                        VALUES
                            (:journal_id, :cash_account, :customer_id, 'USDT', -1),
                            (:journal_id, :equity_account, :customer_id, 'USDT', 1)
                        """
                    ), {
                        "journal_id": journal_id, "customer_id": customer_id,
                        "cash_account": account_ids["PAPER_CASH"],
                        "equity_account": account_ids["PAPER_EQUITY"],
                    })
        finally:
            await engine.dispose()

        order = await submit_customer_paper_order(
            customer_id=customer_id,
            client_order_id="lifecycle-btc-buy-92001",
            venue="binance",
            market_type="spot",
            symbol="BTC/USDT",
            side="BUY",
            quantity="2",
            currency="USDT",
            order_type="LIMIT",
            limit_price="100",
        )
        assert order["status"] == "APPENDED"

        # Price validation and a fault injected after the fill insert both fail
        # inside the transaction; neither is allowed to leave a partial fill.
        with pytest.raises(CustomerPaperOrderConflict, match="limit price"):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="lifecycle-btc-buy-92001",
                idempotency_key="lifecycle-fill-1",
                bar_key="btc-bar-1",
                quantity="1",
                price="101",
                fee_amount="1",
            )

        original_append = paper_lifecycle._append_journal_on_connection

        async def fail_after_fill_insert(*args, **kwargs):
            raise RuntimeError("injected journal fault to verify transaction rollback")

        monkeypatch.setattr(paper_lifecycle, "_append_journal_on_connection", fail_after_fill_insert)
        with pytest.raises(RuntimeError, match="injected journal fault"):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="lifecycle-btc-buy-92001",
                idempotency_key="lifecycle-fill-1",
                bar_key="btc-bar-1",
                quantity="1",
                price="95",
                fee_amount="1",
            )
        monkeypatch.setattr(paper_lifecycle, "_append_journal_on_connection", original_append)

        recovered = await get_customer_paper_order(
            customer_id=customer_id, client_order_id="lifecycle-btc-buy-92001"
        )
        assert recovered["status"] == "SUBMITTED"
        assert recovered["filled_quantity"] == "0.000000000000000000"

        first = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="lifecycle-btc-buy-92001",
            idempotency_key="lifecycle-fill-1",
            bar_key="btc-bar-1",
            quantity="1",
            price="95",
            fee_amount="1",
        )
        assert first["status"] == "APPENDED"
        assert first["order_status"] == "PARTIALLY_FILLED"
        replay = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="lifecycle-btc-buy-92001",
            idempotency_key="lifecycle-fill-1",
            bar_key="btc-bar-1",
            quantity="1",
            price="95",
            fee_amount="1",
        )
        assert replay["status"] == "REPLAYED"
        with pytest.raises(CustomerPaperIdempotencyConflict, match="different fill payload"):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="lifecycle-btc-buy-92001",
                idempotency_key="lifecycle-fill-1",
                bar_key="btc-bar-1",
                quantity="1",
                price="96",
                fee_amount="1",
            )

        second = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="lifecycle-btc-buy-92001",
            idempotency_key="lifecycle-fill-2",
            bar_key="btc-bar-2",
            quantity="1",
            price="100",
            fee_amount="1",
            group_mark_prices={("binance", "spot", "BTC/USDT"): _fresh_group_mark("100")},
        )
        assert second["order_status"] == "FILLED"
        final_order = await get_customer_paper_order(
            customer_id=customer_id, client_order_id="lifecycle-btc-buy-92001"
        )
        assert final_order["status"] == "FILLED"
        assert final_order["filled_quantity"] == "2.000000000000000000"
        assert await list_open_customer_paper_orders(customer_id=customer_id) == []
        positions = await get_customer_paper_positions(customer_id=customer_id)
        assert len(positions) == 1
        assert positions[0]["symbol"] == "BTC/USDT"
        assert positions[0]["quantity"] == "2.000000000000000000"
        assert positions[0]["cost_basis"] == "195.000000000000000000"

        # A protective SELL created by an older autonomous cycle must not be
        # recoverable against a manual/ownerless legacy position. Insert the
        # stale durable intent directly to model an order that predates the
        # current submission-time ownership guard.
        stale_exit_id = "92001000-0000-4000-8000-000000000004"
        lifecycle_engine = paper_lifecycle._paper_engine()
        try:
            async with lifecycle_engine.begin() as conn:
                await conn.execute(
                    text("SELECT set_config('app.customer_id', :customer_id, true)"),
                    {"customer_id": str(customer_id)},
                )
                await conn.execute(text(
                    """
                    INSERT INTO customer_paper.orders
                        (id, customer_id, client_order_id, venue, market_type, symbol,
                         side, order_type, quantity, limit_price, currency,
                         payload_sha256, metadata_json)
                    VALUES
                        (:id, :customer_id, 'stale-autonomous-protective-exit-92001',
                         'binance', 'spot', 'BTC/USDT', 'SELL', 'MARKET', 1,
                         NULL, 'USDT', :payload_sha256, CAST(:metadata AS jsonb))
                    """
                ), {
                    "id": stale_exit_id,
                    "customer_id": customer_id,
                    "payload_sha256": "a" * 64,
                    "metadata": json.dumps({
                        "paper_flow_version": 1,
                        "execution_owner": "autonomous_customer_bot",
                        "order_role": "PROTECTIVE_EXIT",
                    }),
                })
                await paper_lifecycle._insert_order_event(
                    conn,
                    customer_id=customer_id,
                    order_id=stale_exit_id,
                    event_key="stale-autonomous-protective-exit-submitted-92001",
                    event_type="SUBMITTED",
                    filled_quantity=Decimal("0"),
                    metadata={"legacy_stale_exit_fixture": True},
                )
        finally:
            await lifecycle_engine.dispose()

        with pytest.raises(
            CustomerPaperOrderConflict,
            match="SELL fill owner does not match the owner of the open customer paper position",
        ):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="stale-autonomous-protective-exit-92001",
                idempotency_key="stale-autonomous-protective-exit-fill-92001",
                bar_key="stale-autonomous-protective-exit-bar-92001",
                quantity="1",
                price="100",
            )
        stale_exit = await get_customer_paper_order(
            customer_id=customer_id,
            client_order_id="stale-autonomous-protective-exit-92001",
        )
        assert stale_exit["status"] == "SUBMITTED"
        cancelled_stale_exit = await cancel_customer_paper_order(
            customer_id=customer_id,
            client_order_id="stale-autonomous-protective-exit-92001",
            idempotency_key="retire-stale-autonomous-exit-92001",
        )
        assert cancelled_stale_exit["state"] == "CANCELLED"

        # Test the stale BUY only after the protective SELL intent is terminal;
        # the two cross-owner fixtures must not mask the fill-owner assertion
        # with the independent pending-order coexistence guard.
        lifecycle_engine = paper_lifecycle._paper_engine()
        try:
            async with lifecycle_engine.begin() as conn:
                await conn.execute(
                    text("SELECT set_config('app.customer_id', :customer_id, true)"),
                    {"customer_id": str(customer_id)},
                )
                stale_buy_id = "92001000-0000-4000-8000-000000000005"
                await conn.execute(text(
                    """
                    INSERT INTO customer_paper.orders
                        (id, customer_id, client_order_id, venue, market_type, symbol,
                         side, order_type, quantity, limit_price, currency,
                         payload_sha256, metadata_json)
                    VALUES
                        (:id, :customer_id, 'stale-autonomous-buy-against-manual-92001',
                         'binance', 'spot', 'BTC/USDT', 'BUY', 'LIMIT', 0.1,
                         100, 'USDT', :payload_sha256, CAST(:metadata AS jsonb))
                    """
                ), {
                    "id": stale_buy_id,
                    "customer_id": customer_id,
                    "payload_sha256": "b" * 64,
                    "metadata": json.dumps({
                        "paper_flow_version": 1,
                        "execution_owner": "autonomous_customer_bot",
                    }),
                })
                await paper_lifecycle._insert_order_event(
                    conn,
                    customer_id=customer_id,
                    order_id=stale_buy_id,
                    event_key="stale-autonomous-buy-submitted-92001",
                    event_type="SUBMITTED",
                    filled_quantity=Decimal("0"),
                    metadata={"legacy_stale_buy_fixture": True},
                )
        finally:
            await lifecycle_engine.dispose()

        with pytest.raises(
            CustomerPaperOrderConflict,
            match="BUY fill owner does not match the owner of the open customer paper position",
        ):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="stale-autonomous-buy-against-manual-92001",
                idempotency_key="stale-autonomous-buy-against-manual-fill-92001",
                bar_key="stale-autonomous-buy-against-manual-bar-92001",
                quantity="0.1",
                price="100",
                group_mark_prices={
                    ("binance", "spot", "BTC/USDT"): _fresh_group_mark("100"),
                },
            )
        stale_buy = await get_customer_paper_order(
            customer_id=customer_id,
            client_order_id="stale-autonomous-buy-against-manual-92001",
        )
        assert stale_buy["status"] == "SUBMITTED"
        cancelled_stale_buy = await cancel_customer_paper_order(
            customer_id=customer_id,
            client_order_id="stale-autonomous-buy-against-manual-92001",
            idempotency_key="retire-stale-autonomous-buy-92001",
        )
        assert cancelled_stale_buy["state"] == "CANCELLED"
        unchanged_positions = await get_customer_paper_positions(customer_id=customer_id)
        btc_position = next(row for row in unchanged_positions if row["symbol"] == "BTC/USDT")
        assert btc_position["quantity"] == "2.000000000000000000"

        reversed_fill = await reverse_customer_paper_fill(
            customer_id=customer_id, fill_id=second["fill_id"], idempotency_key="lifecycle-reverse-2"
        )
        assert reversed_fill["status"] == "APPENDED"
        reversal_replay = await reverse_customer_paper_fill(
            customer_id=customer_id, fill_id=second["fill_id"], idempotency_key="lifecycle-reverse-2"
        )
        assert reversal_replay["status"] == "REPLAYED"
        # The most recent position event is now a reversal, so an older fill may not
        # be reversed out of order and silently restate later P&L.
        with pytest.raises(CustomerPaperOrderConflict, match="latest non-reversed fill"):
            await reverse_customer_paper_fill(
                customer_id=customer_id, fill_id=first["fill_id"], idempotency_key="lifecycle-reverse-1"
            )
        positions_after_reversal = await get_customer_paper_positions(customer_id=customer_id)
        assert positions_after_reversal[0]["quantity"] == "1.000000000000000000"
        assert positions_after_reversal[0]["cost_basis"] == "95.000000000000000000"
        balances = await get_customer_paper_balances(customer_id=customer_id)
        by_code = {row["account_code"]: Decimal(row["balance"]) for row in balances}
        assert by_code["PAPER_CASH"] == Decimal("904")
        assert by_code["PAPER_POSITION"] == Decimal("95")
        assert by_code["PAPER_FEES"] == Decimal("1")
        assert by_code["PAPER_EQUITY"] == Decimal("-1000")



        # Submit the SOL BUY before the later bar fills an existing ETH BUY.
        # The ETH market mark rises before SOL's pending order fills, so the
        # final atomic cap must value ETH at the fresh mark rather than entry.
        monkeypatch.setattr(settings, "correlation_group_cap_usd", 250.0)
        await submit_customer_paper_order(
            customer_id=customer_id, client_order_id="risk-eth-entry-92001",
            venue="binance", market_type="spot", symbol="ETH/USDT", side="BUY",
            quantity="1", currency="USDT", order_type="LIMIT", limit_price="100",
        )
        await submit_customer_paper_order(
            customer_id=customer_id, client_order_id="risk-sol-entry-92001",
            venue="binance", market_type="spot", symbol="SOL/USDT", side="BUY",
            quantity="1", currency="USDT", order_type="LIMIT", limit_price="100",
        )
        eth_fill = await record_customer_paper_fill(
            customer_id=customer_id, client_order_id="risk-eth-entry-92001",
            idempotency_key="risk-eth-fill-92001", bar_key="risk-eth-bar-92001",
            quantity="1", price="90",
        )
        assert eth_fill["status"] == "APPENDED"

        sol_fill = await record_customer_paper_fill(
            customer_id=customer_id, client_order_id="risk-sol-entry-92001",
            idempotency_key="risk-sol-fill-92001", bar_key="risk-sol-bar-92001",
            quantity="1", price="100", group_mark_prices={("binance", "spot", "ETH/USDT"): _fresh_group_mark("200")},
        )
        assert sol_fill["status"] == "APPENDED"
        assert sol_fill["filled_quantity"] == "0.500000000000000000"
        assert sol_fill["position_quantity"] == "0.500000000000000000"

        # A current same-group position missing from the validated mark map must
        # fail closed rather than being omitted from the correlated cap calculation.
        await submit_customer_paper_order(
            customer_id=customer_id, client_order_id="risk-bnb-entry-92001",
            venue="binance", market_type="spot", symbol="BNB/USDT", side="BUY",
            quantity="1", currency="USDT", order_type="LIMIT", limit_price="100",
        )
        with pytest.raises(CustomerPaperLedgerBlocked, match="current mark is missing for an open correlation-group position"):
            await record_customer_paper_fill(
                customer_id=customer_id, client_order_id="risk-bnb-entry-92001",
                idempotency_key="risk-bnb-fill-92001", bar_key="risk-bnb-bar-92001",
                quantity="1", price="100", group_mark_prices={("binance", "spot", "ETH/USDT"): _fresh_group_mark("200")},
            )

        # An otherwise complete mark map must still be rejected when one quote is stale.
        stale_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        with pytest.raises(CustomerPaperLedgerBlocked, match="mark is stale or from the future"):
            await record_customer_paper_fill(
                customer_id=customer_id, client_order_id="risk-bnb-entry-92001",
                idempotency_key="risk-bnb-fill-stale-92001", bar_key="risk-bnb-bar-stale-92001",
                quantity="1", price="100",
                group_mark_prices={
                    ("binance", "spot", "ETH/USDT"): _fresh_group_mark("200", at=stale_at),
                    ("binance", "spot", "SOL/USDT"): _fresh_group_mark("100"),
                },
            )

        # The same-symbol historical fill price is not a substitute for a fresh
        # independently timestamped quote when an existing position already exists.
        monkeypatch.setattr(settings, "correlation_group_cap_usd", 1000.0)
        await submit_customer_paper_order(
            customer_id=customer_id, client_order_id="lifecycle-btc-repeat-entry-92001",
            venue="binance", market_type="spot", symbol="BTC/USDT", side="BUY",
            quantity="1", currency="USDT", order_type="LIMIT", limit_price="100",
        )
        with pytest.raises(CustomerPaperLedgerBlocked, match="current mark is missing for an open correlation-group position"):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="lifecycle-btc-repeat-entry-92001",
                idempotency_key="lifecycle-btc-repeat-fill-92001",
                bar_key="btc-repeat-bar-92001",
                quantity="1", price="100",
            )

        # Queries are tenant-filtered; a different customer cannot inspect this order.
        assert await get_customer_paper_order(
            customer_id=92002, client_order_id="lifecycle-btc-buy-92001"
        ) is None
        with pytest.raises(CustomerPaperOrderConflict, match="does not exist for this tenant"):
            await cancel_customer_paper_order(
                customer_id=92002,
                client_order_id="lifecycle-btc-buy-92001",
                idempotency_key="tenant-cross-cancel",
            )
        with pytest.raises(CustomerPaperOrderConflict, match="state FILLED"):
            await cancel_customer_paper_order(
                customer_id=customer_id,
                client_order_id="lifecycle-btc-buy-92001",
                idempotency_key="cancel-filled-order",
            )

        # The public client-order identifier allows 180 characters while the
        # order-event key column is also bounded. Derive the event key from the
        # fixed-length SHA-256 payload digest so maximum-length IDs remain valid.
        long_client_id = "x" * 180
        long_order = await submit_customer_paper_order(
            customer_id=customer_id,
            client_order_id=long_client_id,
            venue="binance",
            market_type="spot",
            symbol="ETH/USDT",
            side="BUY",
            quantity="1",
            currency="USDT",
            order_type="LIMIT",
            limit_price="100",
        )
        assert long_order["status"] == "APPENDED"
        long_order_replay = await submit_customer_paper_order(
            customer_id=customer_id,
            client_order_id=long_client_id,
            venue="binance",
            market_type="spot",
            symbol="ETH/USDT",
            side="BUY",
            quantity="1",
            currency="USDT",
            order_type="LIMIT",
            limit_price="100",
        )
        assert long_order_replay["status"] == "REPLAYED"

    asyncio.run(run())


@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the isolated disposable PostgreSQL customer paper databases provisioned by CI",
)
def test_customer_paper_cash_is_serialized_across_symbols(monkeypatch):
    # These tests cover ledger lifecycle/cash invariants; discipline is asserted separately.
    monkeypatch.setattr(settings, "discipline_enabled", False)
    customer_id = 92003
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", os.environ["ATLAS_PAPER_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)

    async def run():
        await post_customer_paper_journal(
            customer_id=customer_id,
            idempotency_key="cross-symbol-seed-92003",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("100"),
            reference="disposable-cash-lock-test-seed",
            metadata={"environment": "disposable-ci"},
        )
        for symbol, client_id in (("BTC/USDT", "cash-btc-order"), ("ETH/USDT", "cash-eth-order")):
            await submit_customer_paper_order(
                customer_id=customer_id,
                client_order_id=client_id,
                venue="binance",
                market_type="spot",
                symbol=symbol,
                side="BUY",
                quantity="1",
                currency="USDT",
                order_type="LIMIT",
                limit_price="100",
            )

        # The database rejects an order-state event that claims a fill when no
        # corresponding immutable fill exists, even if a buggy caller bypasses helpers.
        from sqlalchemy import text

        order_record = await get_customer_paper_order(
            customer_id=customer_id, client_order_id="cash-btc-order"
        )
        engine = paper_lifecycle._paper_engine()
        try:
            with pytest.raises(Exception, match="filled_quantity must equal the sum of persisted fills"):
                async with engine.begin() as conn:
                    await conn.execute(
                        text("SELECT set_config('app.customer_id', :customer_id, true)"),
                        {"customer_id": str(customer_id)},
                    )
                    await conn.execute(text(
                        """
                        INSERT INTO customer_paper.order_events
                            (customer_id, order_id, event_key, event_type, filled_quantity, metadata_json)
                        VALUES
                            (:customer_id, :order_id, 'tampered-cumulative-fill', 'PARTIALLY_FILLED', 1, '{}'::jsonb)
                        """
                    ), {"customer_id": customer_id, "order_id": order_record["order_id"]})
        finally:
            await engine.dispose()
        unchanged = await get_customer_paper_order(
            customer_id=customer_id, client_order_id="cash-btc-order"
        )
        assert unchanged["status"] == "SUBMITTED"
        assert unchanged["filled_quantity"] == "0.000000000000000000"

        async def try_fill(client_id, bar):
            try:
                return await record_customer_paper_fill(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="cross-symbol-fill-" + client_id,
                    bar_key=bar,
                    quantity="1",
                    price="90",
                )
            except CustomerPaperOrderConflict as exc:
                return exc

        results = await asyncio.gather(
            try_fill("cash-btc-order", "cash-btc-bar"),
            try_fill("cash-eth-order", "cash-eth-bar"),
        )
        assert sum(isinstance(result, dict) and result["status"] == "APPENDED" for result in results) == 1
        assert sum(isinstance(result, CustomerPaperOrderConflict) for result in results) == 1
        balances = await get_customer_paper_balances(customer_id=customer_id)
        by_code = {row["account_code"]: Decimal(row["balance"]) for row in balances}
        assert by_code["PAPER_CASH"] == Decimal("10")
        positions = await get_customer_paper_positions(customer_id=customer_id)
        assert len(positions) == 1
        assert positions[0]["quantity"] == "1.000000000000000000"

    asyncio.run(run())



@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the isolated disposable PostgreSQL customer paper databases provisioned by CI",
)
def test_customer_paper_sell_pnl_terminal_events_and_reversal_cash_guard(monkeypatch):
    # These tests cover ledger lifecycle/cash invariants; discipline is asserted separately.
    monkeypatch.setattr(settings, "discipline_enabled", False)
    customer_id = 92004
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", os.environ["ATLAS_PAPER_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)

    async def submit_spot_order(client_order_id, symbol, side, limit_price):
        return await submit_customer_paper_order(
            customer_id=customer_id,
            client_order_id=client_order_id,
            venue="binance",
            market_type="spot",
            symbol=symbol,
            side=side,
            quantity="1",
            currency="USDT",
            order_type="LIMIT",
            limit_price=limit_price,
        )

    async def run():
        await post_customer_paper_journal(
            customer_id=customer_id,
            idempotency_key="sell-seed-92004",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("100"),
            reference="disposable-sell-test-seed",
            metadata={"environment": "disposable-ci"},
        )
        await submit_spot_order("eth-buy-92004", "ETH/USDT", "BUY", "100")
        await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="eth-buy-92004",
            idempotency_key="eth-buy-fill-92004",
            bar_key="eth-bar-buy",
            quantity="1",
            price="90",
        )
        await submit_spot_order("eth-sell-92004", "ETH/USDT", "SELL", "95")
        sell = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="eth-sell-92004",
            idempotency_key="eth-sell-fill-92004",
            bar_key="eth-bar-sell",
            quantity="1",
            price="95",
            fee_amount="1",
        )
        assert sell["realized_pnl"] == "5.000000000000000000"

        # Cash from ETH sale is subsequently spent on BTC. Reversing that sale
        # would debit more cash than remains and must not mutate any append-only rows.
        await submit_spot_order("btc-buy-92004", "BTC/USDT", "BUY", "100")
        await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="btc-buy-92004",
            idempotency_key="btc-buy-fill-92004",
            bar_key="btc-bar-buy",
            quantity="1",
            price="100",
        )
        # Build marks from the persisted open-position identities rather than
        # assuming the database's canonical venue/market/symbol casing.
        open_positions = await get_customer_paper_positions(customer_id=customer_id)
        reversal_marks = {
            (
                position["venue"].strip().lower(),
                position["market_type"].strip().lower(),
                position["symbol"].strip().upper(),
            ): _fresh_group_mark("100")
            for position in open_positions
        }
        # The SELL being reversed is currently flat, but reversal restores it.
        reversal_marks[("binance", "spot", "ETH/USDT")] = _fresh_group_mark("100")
        with pytest.raises(CustomerPaperOrderConflict, match="overdraw paper cash"):
            await reverse_customer_paper_fill(
                customer_id=customer_id,
                fill_id=sell["fill_id"],
                idempotency_key="reverse-eth-sale-after-spend",
                group_mark_prices=reversal_marks,
            )
        balances = await get_customer_paper_balances(customer_id=customer_id)
        by_code = {row["account_code"]: Decimal(row["balance"]) for row in balances}
        assert by_code["PAPER_CASH"] == Decimal("4")
        assert by_code["PAPER_POSITION"] == Decimal("100")
        assert by_code["PAPER_FEES"] == Decimal("1")
        assert by_code["PAPER_PNL"] == Decimal("-5")
        assert by_code["PAPER_EQUITY"] == Decimal("-100")

        await submit_spot_order("sol-cancel-92004", "SOL/USDT", "BUY", "10")
        cancelled = await cancel_customer_paper_order(
            customer_id=customer_id,
            client_order_id="sol-cancel-92004",
            idempotency_key="sol-cancel-key",
        )
        assert cancelled["state"] == "CANCELLED"
        replay_cancel = await cancel_customer_paper_order(
            customer_id=customer_id,
            client_order_id="sol-cancel-92004",
            idempotency_key="sol-cancel-key",
        )
        assert replay_cancel["status"] == "REPLAYED"
        with pytest.raises(CustomerPaperOrderConflict, match="state CANCELLED"):
            await record_customer_paper_fill(
                customer_id=customer_id,
                client_order_id="sol-cancel-92004",
                idempotency_key="fill-cancelled-sol",
                bar_key="sol-after-cancel",
                quantity="1",
                price="9",
            )

        await submit_spot_order("xrp-expire-92004", "XRP/USDT", "BUY", "10")
        expired = await expire_customer_paper_order(
            customer_id=customer_id,
            client_order_id="xrp-expire-92004",
            idempotency_key="xrp-expiry-key",
        )
        assert expired["state"] == "EXPIRED"
        replay_expiry = await expire_customer_paper_order(
            customer_id=customer_id,
            client_order_id="xrp-expire-92004",
            idempotency_key="xrp-expiry-key",
        )
        assert replay_expiry["status"] == "REPLAYED"
        assert (await get_customer_paper_order(
            customer_id=customer_id, client_order_id="xrp-expire-92004"
        ))["status"] == "EXPIRED"
        assert await list_open_customer_paper_orders(customer_id=customer_id) == []
        positions = await get_customer_paper_positions(customer_id=customer_id)
        assert len(positions) == 1 and positions[0]["symbol"] == "BTC/USDT"

    asyncio.run(run())



def test_pooler_login_is_normalized_to_role_only_for_configured_project(monkeypatch):
    project_ref = "wauaelzyugjuepmrewaw"
    monkeypatch.setattr(
        settings, "supabase_url", f"https://{project_ref}.supabase.co"
    )
    pooler = (
        "postgresql+asyncpg://atlas_customer_paper."
        f"{project_ref}:private-password@aws-0-eu-west-1.pooler.supabase.com:5432/"
        "postgres?ssl=require"
    )
    assert _configured_database_role(pooler) == "atlas_customer_paper"

    direct = (
        f"postgresql+asyncpg://atlas_customer_paper:private-password@db.{project_ref}."
        "supabase.co:5432/postgres?ssl=require"
    )
    assert _configured_database_role(direct) == "atlas_customer_paper"


def test_pooler_login_rejects_wrong_project_suffix(monkeypatch):
    project_ref = "wauaelzyugjuepmrewaw"
    monkeypatch.setattr(
        settings, "supabase_url", f"https://{project_ref}.supabase.co"
    )
    wrong_project_url = (
        "postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:"
        "private-password@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require"
    )
    with pytest.raises(ValueError, match="configured project reference"):
        _configured_database_role(wrong_project_url)


@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the disposable isolated PostgreSQL paper ledger provisioned by CI",
)
def test_customer_paper_entry_discipline_and_position_ownership_are_enforced(monkeypatch):
    customer_id = 925551
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", os.environ["ATLAS_PAPER_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)
    monkeypatch.setattr(settings, "discipline_enabled", True)
    monkeypatch.setattr(settings, "discipline_max_entries_per_day", 20)
    monkeypatch.setattr(settings, "discipline_entry_cooldown_seconds", 900)

    async def run():
        await post_customer_paper_journal(
            customer_id=customer_id,
            idempotency_key="discipline-seed-925551",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("1000"),
            reference="paper-entry-discipline-regression",
            metadata={"environment": "disposable-ci"},
        )
        common = {
            "customer_id": customer_id,
            "venue": "binance",
            "market_type": "spot",
            "currency": "USDT",
            "order_type": "MARKET",
        }
        bot_entry = {
            "paper_flow_version": 1,
            "execution_owner": "autonomous_customer_bot",
            "order_role": "ENTRY",
            "timeframe": "1h",
            "signal_bar_timestamp": datetime.now(timezone.utc).isoformat(),
        }
        first = await submit_customer_paper_order(
            **common, client_order_id="discipline-btc-entry-925551",
            symbol="BTC/USDT", side="BUY", quantity="1", metadata=bot_entry,
        )
        assert first["status"] == "APPENDED"

        with pytest.raises(CustomerPaperOrderConflict, match="cooldown is active"):
            await submit_customer_paper_order(
                **common, client_order_id="discipline-eth-entry-925551",
                symbol="ETH/USDT", side="BUY", quantity="1", metadata=bot_entry,
            )

        # Exercise the daily count independently of cooldown.
        monkeypatch.setattr(settings, "discipline_entry_cooldown_seconds", 0)
        monkeypatch.setattr(settings, "discipline_max_entries_per_day", 1)
        with pytest.raises(CustomerPaperOrderConflict, match="daily entry limit reached"):
            await submit_customer_paper_order(
                **common, client_order_id="discipline-sol-entry-925551",
                symbol="SOL/USDT", side="BUY", quantity="1", metadata=bot_entry,
            )

        fill = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="discipline-btc-entry-925551",
            idempotency_key="discipline-btc-fill-925551",
            bar_key="discipline-btc-bar-925551",
            quantity="1",
            price="100",
            fee_amount="0",
        )
        assert fill["status"] == "APPENDED"

        manual_exit = {
            "execution_owner": "manual_customer_api",
            "order_role": "STRATEGY_EXIT",
            "timeframe": "1h",
        }
        with pytest.raises(CustomerPaperOrderConflict, match="same open position"):
            await submit_customer_paper_order(
                **common, client_order_id="discipline-manual-sell-925551",
                symbol="BTC/USDT", side="SELL", quantity="1", metadata=manual_exit,
            )

        # Entry cooldown/daily caps never block a protective exit from its owning flow.
        protection = await submit_customer_paper_order(
            **common, client_order_id="discipline-protective-exit-925551",
            symbol="BTC/USDT", side="SELL", quantity="1",
            metadata={
                **bot_entry,
                "order_role": "PROTECTIVE_EXIT",
            },
        )
        assert protection["status"] == "APPENDED"

    asyncio.run(run())

def test_customer_paper_policy_diagnostic_collapses_multiline_expression_to_one_line():
    expression = (
        "customer_id =\n"
        "    (SELECT NULLIF(current_setting('app.customer_id ', true),\n"
        "    '')::bigint)"
    )
    diagnostic = _single_line_policy_diagnostic(expression)
    assert diagnostic == (
        "customer_id = (SELECT NULLIF(current_setting('app.customer_id ', true), '')::bigint)"
    )
    assert "\n" not in diagnostic
    assert "\r" not in diagnostic


def test_customer_paper_policy_validator_accepts_exact_statement_constant_subquery_only():
    scalar = (
        "(customer_id = (SELECT NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text)::bigint))"
    )
    assert _tenant_policy_expression_is_exact(scalar) is True

    # pg_policies may render a scalar subquery's target-list output with an alias.
    deparsed_scalar = (
        "(customer_id = ( SELECT NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text) AS nullif ))"
    )
    assert _tenant_policy_expression_is_exact(deparsed_scalar) is True

    deparsed_cast = (
        "(customer_id = ( SELECT NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text)::bigint AS nullif ))"
    )
    assert _tenant_policy_expression_is_exact(deparsed_cast) is True

    deparsed_quoted_alias = (
        "(customer_id = ( SELECT (NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text))::bigint AS \"nullif\" ))"
    )
    assert _tenant_policy_expression_is_exact(deparsed_quoted_alias) is True

    deparsed_parenthesized_setting = (
        "(customer_id = ( SELECT (NULLIF((current_setting('app.customer_id'::text, true)), "
        "''::text))::bigint AS \"nullif\" ))"
    )
    assert _tenant_policy_expression_is_exact(deparsed_parenthesized_setting) is True

    # Actual Supabase/PostgreSQL pg_policies rendering observed in staging:
    # NULLIF wraps a scalar SELECT whose target-list alias is current_setting.
    live_supabase_deparse = (
        "(customer_id = (NULLIF(( SELECT current_setting('app.customer_id'::text, true) "
        "AS current_setting), ''::text))::bigint)"
    )
    assert _tenant_policy_expression_is_exact(live_supabase_deparse) is True
    assert _tenant_policy_expression_is_exact(
        live_supabase_deparse.replace("AS current_setting", 'AS "current_setting"')
    ) is True
    assert _tenant_policy_expression_is_exact(
        live_supabase_deparse.replace("app.customer_id", "app.other_id")
    ) is False
    assert _tenant_policy_expression_is_exact(
        live_supabase_deparse.replace("AS current_setting", "AS current_settingx")
    ) is False

    widened = (
        "(customer_id = (SELECT NULLIF(current_setting('app.customer_id'::text, true), "
        "''::text)::bigint) OR true)"
    )
    assert _tenant_policy_expression_is_exact(widened) is False

    wrong_guc = (
        "(customer_id = (SELECT NULLIF(current_setting('app.other_id'::text, true), "
        "''::text)::bigint))"
    )
    assert _tenant_policy_expression_is_exact(wrong_guc) is False

    # Whitespace and case inside SQL string literals are significant. They must not
    # be normalized into the expected tenant GUC, or preflight could accept a policy
    # that reads a different setting from the one paper transactions actually set.
    wrong_guc_with_trailing_space = (
        "(customer_id = (SELECT NULLIF(current_setting('app.customer_id '::text, true), "
        "''::text)::bigint))"
    )
    assert _tenant_policy_expression_is_exact(wrong_guc_with_trailing_space) is False

    wrong_guc_with_uppercase = (
        "(customer_id = (SELECT NULLIF(current_setting('APP.customer_id'::text, true), "
        "''::text)::bigint))"
    )
    assert _tenant_policy_expression_is_exact(wrong_guc_with_uppercase) is False

def test_paper_identity_policy_validator_accepts_only_auth_uuid_owner_predicate():
    exact = (
        "(auth_user_id = (NULLIF(( SELECT current_setting('app.auth_user_id'::text, true) "
        "AS current_setting), ''::text))::uuid)"
    )
    assert _identity_policy_expression_is_exact(exact) is True
    assert _identity_policy_expression_is_exact(
        exact.replace("AS current_setting", 'AS "current_setting"')
    ) is True
    assert _identity_policy_expression_is_exact(
        exact.replace("app.auth_user_id", "app.other_user_id")
    ) is False
    assert _identity_policy_expression_is_exact(
        exact.replace("auth_user_id =", "auth_user_id =").replace("::uuid", "::text")
    ) is False
    assert _identity_policy_expression_is_exact(exact[:-1] + " OR true)") is False

    policy = {
        "policyname": "customer_paper_identity_owner",
        "permissive": "PERMISSIVE",
        "cmd": "ALL",
        "qual": exact,
        "with_check": exact,
        "roles": ["atlas_customer_paper"],
    }
    assert _identity_policy_validation_error(policy, "atlas_customer_paper") is None
    assert _identity_policy_validation_error(
        {**policy, "roles": ["atlas_customer_paper", "PUBLIC"]},
        "atlas_customer_paper",
    ) == "ROLE"


def test_paper_identity_create_is_auth_scoped_and_idempotent(monkeypatch):
    auth_user_id = "8e9c7e76-f8b6-4caa-96c4-0e451f4e2fb7"
    expected_customer_id = 8100000000000000000

    class Result:
        def __init__(self, row=None, scalar=None):
            self.row = row
            self.scalar = scalar

        def first(self):
            return self.row

        def scalar_one_or_none(self):
            return self.scalar

    class Connection:
        def __init__(self, *, created):
            self.created = created
            self.settings = []
            self.statements = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            query = str(statement)
            params = params or {}
            self.statements.append((query, params))
            if "set_config('app.auth_user_id'" in query:
                self.settings.append(params["auth_user_id"])
                return Result()
            if "INSERT INTO customer_paper.identities" in query:
                return Result(row=(expected_customer_id,) if self.created else None)
            if "SELECT customer_id" in query:
                return Result(scalar=expected_customer_id)
            raise AssertionError(f"Unexpected identity query: {query}")

    class Engine:
        def __init__(self, *, created):
            self.connection = Connection(created=created)
            self.disposed = False

        def begin(self):
            return self.connection

        async def dispose(self):
            self.disposed = True

    async def readiness():
        return {"status": "PASS"}

    monkeypatch.setattr(paper_ledger, "_assert_customer_paper_ready", readiness)

    created_engine = Engine(created=True)
    monkeypatch.setattr(paper_ledger, "_paper_engine", lambda: created_engine)
    created = asyncio.run(
        paper_ledger.get_or_create_customer_paper_identity(auth_user_id=auth_user_id)
    )
    assert created == {"customer_id": expected_customer_id, "created": True}
    assert created_engine.connection.settings == [auth_user_id]
    assert created_engine.disposed is True

    existing_engine = Engine(created=False)
    monkeypatch.setattr(paper_ledger, "_paper_engine", lambda: existing_engine)
    existing = asyncio.run(
        paper_ledger.get_or_create_customer_paper_identity(auth_user_id=auth_user_id)
    )
    assert existing == {"customer_id": expected_customer_id, "created": False}
    assert existing_engine.connection.settings == [auth_user_id]
    assert existing_engine.disposed is True


def test_paper_identity_lookup_is_read_only_and_requires_a_valid_auth_uuid(monkeypatch):
    auth_user_id = "8e9c7e76-f8b6-4caa-96c4-0e451f4e2fb7"
    expected_customer_id = 8100000000000000001

    class Result:
        def scalar_one_or_none(self):
            return expected_customer_id

    class Connection:
        def __init__(self):
            self.settings = []
            self.queries = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            query = str(statement)
            params = params or {}
            self.queries.append(query)
            if "set_config('app.auth_user_id'" in query:
                self.settings.append(params["auth_user_id"])
                return Result()
            if "SELECT customer_id" in query:
                return Result()
            raise AssertionError("Read-only identity lookup attempted a write")

    class Engine:
        def __init__(self):
            self.connection = Connection()
            self.disposed = False

        def begin(self):
            return self.connection

        async def dispose(self):
            self.disposed = True

    async def readiness():
        return {"status": "PASS"}

    monkeypatch.setattr(paper_ledger, "_assert_customer_paper_ready", readiness)
    engine = Engine()
    monkeypatch.setattr(paper_ledger, "_paper_engine", lambda: engine)

    customer_id = asyncio.run(
        paper_ledger.get_customer_paper_identity(auth_user_id=auth_user_id)
    )
    assert customer_id == expected_customer_id
    assert engine.connection.settings == [auth_user_id]
    assert not any("INSERT" in query.upper() for query in engine.connection.queries)
    assert engine.disposed is True

    with pytest.raises(ValueError):
        asyncio.run(paper_ledger.get_customer_paper_identity(auth_user_id="legacy-not-a-uuid"))


@pytest.mark.postgres
@pytest.mark.skipif(
    not (os.getenv("ATLAS_PAPER_TEST_DATABASE_URL") and os.getenv("ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL")),
    reason="requires the isolated disposable PostgreSQL customer paper databases provisioned by CI",
)
def test_reversing_sell_cannot_restore_exposure_above_shared_risk_budget(monkeypatch):
    import asyncio

    customer_id = 92002
    monkeypatch.setattr(settings, "database_url", os.environ["ATLAS_PAPER_PRIMARY_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_database_url", os.environ["ATLAS_PAPER_TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "customer_paper_ledger_enabled", True)
    monkeypatch.setattr(settings, "discipline_enabled", False)
    monkeypatch.setattr(settings, "correlation_group_cap_usd", 250.0)

    async def submit_order(client_order_id, symbol, side, quantity, price):
        return await submit_customer_paper_order(
            customer_id=customer_id,
            client_order_id=client_order_id,
            venue="binance",
            market_type="spot",
            symbol=symbol,
            side=side,
            quantity=quantity,
            currency="USDT",
            order_type="LIMIT",
            limit_price=price,
        )

    async def run():
        await post_customer_paper_journal(
            customer_id=customer_id,
            idempotency_key="sell-reversal-risk-seed-92002",
            event_type="PAPER_SEED",
            currency="USDT",
            lines=_seed_lines("1000"),
            reference="sell-reversal-risk-seed",
            metadata={"environment": "disposable-ci"},
        )

        # Start with an unclassified holding, reduce it through a SELL, then use
        # the apparent headroom for a known-group BUY. Reversing the SELL would
        # restore the unclassified exposure and exceed the shared cap.
        await submit_order("risk-unknown-buy-92002", "ZZZ/USDT", "BUY", "2", "100")
        unknown_buy = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="risk-unknown-buy-92002",
            idempotency_key="risk-unknown-buy-fill-92002",
            bar_key="risk-unknown-buy-bar-92002",
            quantity="2",
            price="100",
        )
        assert unknown_buy["status"] == "APPENDED"

        await submit_order("risk-unknown-sell-92002", "ZZZ/USDT", "SELL", "1", "100")
        unknown_sell = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="risk-unknown-sell-92002",
            idempotency_key="risk-unknown-sell-fill-92002",
            bar_key="risk-unknown-sell-bar-92002",
            quantity="1",
            price="100",
        )
        assert unknown_sell["status"] == "APPENDED"

        await submit_order("risk-btc-buy-92002", "BTC/USDT", "BUY", "1", "100")
        btc_buy = await record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id="risk-btc-buy-92002",
            idempotency_key="risk-btc-buy-fill-92002",
            bar_key="risk-btc-buy-bar-92002",
            quantity="1",
            price="100",
            group_mark_prices={
                ("binance", "spot", "ZZZ/USDT"): _fresh_group_mark("100"),
            },
        )
        assert btc_buy["status"] == "APPENDED"

        fresh_marks = {
            ("binance", "spot", "ZZZ/USDT"): _fresh_group_mark("100"),
            ("binance", "spot", "BTC/USDT"): _fresh_group_mark("100"),
        }
        with pytest.raises(
            CustomerPaperOrderConflict,
            match="shared correlation-group exposure cap",
        ):
            await reverse_customer_paper_fill(
                customer_id=customer_id,
                fill_id=unknown_sell["fill_id"],
                idempotency_key="risk-unknown-sell-reversal-92002",
                group_mark_prices=fresh_marks,
            )

        unchanged = await get_customer_paper_positions(customer_id=customer_id)
        quantities = {row["symbol"]: Decimal(row["quantity"]) for row in unchanged}
        assert quantities["ZZZ/USDT"] == Decimal("1.000000000000000000")
        assert quantities["BTC/USDT"] == Decimal("1.000000000000000000")

        # At exactly the cap the same immutable reversal is permitted and remains
        # idempotent; the rejected attempt above wrote no journal or position event.
        monkeypatch.setattr(settings, "correlation_group_cap_usd", 300.0)
        allowed = await reverse_customer_paper_fill(
            customer_id=customer_id,
            fill_id=unknown_sell["fill_id"],
            idempotency_key="risk-unknown-sell-reversal-92002",
            group_mark_prices=fresh_marks,
        )
        assert allowed["status"] == "APPENDED"
        replay = await reverse_customer_paper_fill(
            customer_id=customer_id,
            fill_id=unknown_sell["fill_id"],
            idempotency_key="risk-unknown-sell-reversal-92002",
        )
        assert replay["status"] == "REPLAYED"

        restored = await get_customer_paper_positions(customer_id=customer_id)
        restored_quantities = {row["symbol"]: Decimal(row["quantity"]) for row in restored}
        assert restored_quantities["ZZZ/USDT"] == Decimal("2.000000000000000000")
        assert restored_quantities["BTC/USDT"] == Decimal("1.000000000000000000")

    asyncio.run(run())

def test_customer_paper_workspace_preference_upsert_binds_static_sql_and_only_updates_requested_fields(monkeypatch):
    captured = {}

    class Result:
        def mappings(self):
            return self

        def one(self):
            return {
                "reduce_motion": False,
                "compact_markets": False,
                "touch_feedback": True,
                "mobile_default_timeframe_days": 30,
                "mobile_chart_crosshair_enabled": False,
            }

    class Connection:
        async def execute(self, statement, parameters=None):
            statement_text = str(statement)
            if "set_config('app.customer_id'" in statement_text:
                captured["tenant_context"] = parameters
                return None
            captured["statement"] = statement_text
            captured["parameters"] = parameters
            return Result()

    class Transaction:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *_args):
            return False

    class Engine:
        def begin(self):
            return Transaction()

        async def dispose(self):
            captured["disposed"] = True

    async def ready():
        captured["ready"] = True

    monkeypatch.setattr(paper_ledger, "_assert_customer_paper_ready", ready)
    monkeypatch.setattr(paper_ledger, "_paper_engine", lambda: Engine())

    result = asyncio.run(
        paper_ledger.update_customer_paper_workspace_preferences(
            customer_id=314,
            updates={"mobile_chart_crosshair_enabled": False},
        )
    )

    statement = captured["statement"]
    parameters = captured["parameters"]
    assert "ON CONFLICT (customer_id) DO UPDATE SET" in statement
    assert "CASE WHEN :update_reduce_motion" in statement
    assert "CASE WHEN :update_mobile_default_timeframe_days" in statement
    assert parameters["customer_id"] == 314
    assert parameters["reduce_motion"] is False
    assert parameters["compact_markets"] is False
    assert parameters["touch_feedback"] is True
    assert parameters["mobile_default_timeframe_days"] == 30
    assert parameters["mobile_chart_crosshair_enabled"] is False
    assert parameters["update_reduce_motion"] is False
    assert parameters["update_compact_markets"] is False
    assert parameters["update_touch_feedback"] is False
    assert parameters["update_mobile_default_timeframe_days"] is False
    assert parameters["update_mobile_chart_crosshair_enabled"] is True
    assert captured["tenant_context"] == {"customer_id": "314"}
    assert captured["disposed"] is True
    assert captured["ready"] is True
    assert result == {
        "configured": True,
        "preferences": {
            "reduce_motion": False,
            "compact_markets": False,
            "touch_feedback": True,
            "mobile_default_timeframe_days": 30,
            "mobile_chart_crosshair_enabled": False,
        },
    }

