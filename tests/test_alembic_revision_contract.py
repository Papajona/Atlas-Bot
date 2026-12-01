from pathlib import Path

import pytest

from scripts.alembic_revision_contract import expected_alembic_heads


ROOT = Path(__file__).resolve().parents[1]


def test_repository_alembic_graph_has_the_expected_single_head():
    assert expected_alembic_heads(ROOT / "alembic" / "versions") == {
        "0062_customer_benchmark_capture"
    }


def test_alembic_revision_contract_supports_multiple_heads_and_merge_revisions(tmp_path):
    (tmp_path / "0001_root.py").write_text(
        "revision = '0001_root'\ndown_revision = None\n", encoding="utf-8"
    )
    (tmp_path / "0002_left.py").write_text(
        "revision = '0002_left'\ndown_revision = '0001_root'\n", encoding="utf-8"
    )
    (tmp_path / "0002_right.py").write_text(
        "revision = '0002_right'\ndown_revision = '0001_root'\n", encoding="utf-8"
    )
    assert expected_alembic_heads(tmp_path) == {"0002_left", "0002_right"}
    (tmp_path / "0003_merge.py").write_text(
        "revision = '0003_merge'\ndown_revision = ('0002_left', '0002_right')\n",
        encoding="utf-8",
    )
    assert expected_alembic_heads(tmp_path) == {"0003_merge"}


def test_alembic_revision_contract_rejects_missing_parent(tmp_path):
    (tmp_path / "0002_orphan.py").write_text(
        "revision = '0002_orphan'\ndown_revision = '0001_missing'\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing parents"):
        expected_alembic_heads(tmp_path)


def test_alembic_revision_contract_rejects_cycles(tmp_path):
    (tmp_path / "0001_a.py").write_text(
        "revision = '0001_a'\ndown_revision = '0002_b'\n", encoding="utf-8"
    )
    (tmp_path / "0002_b.py").write_text(
        "revision = '0002_b'\ndown_revision = '0001_a'\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="cycle"):
        expected_alembic_heads(tmp_path)



def test_benchmark_capture_revision_follows_strategy_outcomes_and_is_single_head():
    migration = (
        ROOT / "alembic" / "versions" / "0062_customer_benchmark_capture.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0062_customer_benchmark_capture"' in migration
    assert 'down_revision = "0061_strategy_outcome_fill_aggregation"' in migration
    assert expected_alembic_heads(ROOT / "alembic" / "versions") == {
        "0062_customer_benchmark_capture"
    }

def _load_customer_identity_index_migration():
    import importlib.util

    migration_path = ROOT / "alembic" / "versions" / "0060_customer_identity_unmapped_index.py"
    spec = importlib.util.spec_from_file_location("atlas_migration_0060_test", migration_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_customer_identity_index_migration(connection, migration, operation):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    context = MigrationContext.configure(connection)
    with Operations.context(context):
        getattr(migration, operation)()


def test_customer_identity_index_downgrade_preserves_preexisting_indexes():
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine("sqlite:///:memory:")
    migration = _load_customer_identity_index_migration()
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE customer_profiles (id INTEGER PRIMARY KEY, auth_user_id TEXT)"
            ))
            connection.execute(text(
                "CREATE TABLE strategy_outcomes (id INTEGER PRIMARY KEY, customer_id INTEGER, "
                "lifecycle_status TEXT, trade_id INTEGER, created_at DATETIME)"
            ))
            connection.execute(text(
                "CREATE INDEX ix_customer_profiles_unmapped_auth_user_id "
                "ON customer_profiles (auth_user_id)"
            ))
            connection.execute(text(
                "CREATE INDEX ix_strategy_outcome_platform_closed_trade_time "
                "ON strategy_outcomes (trade_id, created_at)"
            ))

            _run_customer_identity_index_migration(connection, migration, "upgrade")
            _run_customer_identity_index_migration(connection, migration, "downgrade")

            customer_indexes = {
                item["name"] for item in inspect(connection).get_indexes("customer_profiles")
            }
            outcome_indexes = {
                item["name"] for item in inspect(connection).get_indexes("strategy_outcomes")
            }
            assert "ix_customer_profiles_unmapped_auth_user_id" in customer_indexes
            assert "ix_strategy_outcome_platform_closed_trade_time" in outcome_indexes
            assert not inspect(connection).has_table("atlas_migration_0060_index_ownership")
    finally:
        engine.dispose()


def test_customer_identity_index_downgrade_removes_only_indexes_created_by_revision():
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine("sqlite:///:memory:")
    migration = _load_customer_identity_index_migration()
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE customer_profiles (id INTEGER PRIMARY KEY, auth_user_id TEXT)"
            ))
            connection.execute(text(
                "CREATE TABLE strategy_outcomes (id INTEGER PRIMARY KEY, customer_id INTEGER, "
                "lifecycle_status TEXT, trade_id INTEGER, created_at DATETIME)"
            ))

            _run_customer_identity_index_migration(connection, migration, "upgrade")
            customer_indexes = {
                item["name"] for item in inspect(connection).get_indexes("customer_profiles")
            }
            outcome_indexes = {
                item["name"] for item in inspect(connection).get_indexes("strategy_outcomes")
            }
            assert "ix_customer_profiles_unmapped_auth_user_id" in customer_indexes
            assert "ix_strategy_outcome_platform_closed_trade_time" in outcome_indexes
            assert inspect(connection).has_table("atlas_migration_0060_index_ownership")

            _run_customer_identity_index_migration(connection, migration, "downgrade")
            customer_indexes = {
                item["name"] for item in inspect(connection).get_indexes("customer_profiles")
            }
            outcome_indexes = {
                item["name"] for item in inspect(connection).get_indexes("strategy_outcomes")
            }
            assert "ix_customer_profiles_unmapped_auth_user_id" not in customer_indexes
            assert "ix_strategy_outcome_platform_closed_trade_time" not in outcome_indexes
            assert not inspect(connection).has_table("atlas_migration_0060_index_ownership")
    finally:
        engine.dispose()
