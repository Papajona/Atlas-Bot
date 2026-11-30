from pathlib import Path

import pytest

from scripts.alembic_revision_contract import expected_alembic_heads


ROOT = Path(__file__).resolve().parents[1]


def test_repository_alembic_graph_has_the_expected_single_head():
    assert expected_alembic_heads(ROOT / "alembic" / "versions") == {
        "0066_live_fee_reconciliation_provenance"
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



def test_integrated_alembic_chain_has_the_expected_single_head():
    migration = (
        ROOT / "alembic" / "versions" / "0066_live_fee_reconciliation_provenance.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0066_live_fee_reconciliation_provenance"' in migration
    assert 'down_revision = "0065_internal_trigger_acl_hardening"' in migration
    assert expected_alembic_heads(ROOT / "alembic" / "versions") == {
        "0066_live_fee_reconciliation_provenance"
    }


def test_integrated_migration_chain_is_linear_and_keeps_all_feature_revisions():
    versions = ROOT / "alembic" / "versions"
    expected = {
        "0060_customer_identity_unmapped_index": "0059_research_integrity_controls",
        "0061_strategy_outcome_fill_aggregation": "0060_customer_identity_unmapped_index",
        "0062_customer_benchmark_capture": "0061_strategy_outcome_fill_aggregation",
        "0063_webhook_events_created_at_index": "0062_customer_benchmark_capture",
        "0064_strategy_outcome_recent_index": "0063_webhook_events_created_at_index",
        "0065_internal_trigger_acl_hardening": "0064_strategy_outcome_recent_index",
        "0066_live_fee_reconciliation_provenance": "0065_internal_trigger_acl_hardening",
    }
    for revision, parent in expected.items():
        migration = next(versions.glob(f"*{revision}.py")).read_text(encoding="utf-8")
        assert f'revision = "{revision}"' in migration
        assert f'down_revision = "{parent}"' in migration
    assert expected_alembic_heads(versions) == {"0066_live_fee_reconciliation_provenance"}



def test_0065_reapplies_internal_trigger_owner_and_research_archive_acl():
    migration = (
        ROOT / "alembic" / "versions" / "0065_internal_trigger_acl_hardening.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0065_internal_trigger_acl_hardening"' in migration
    assert 'down_revision = "0064_strategy_outcome_recent_index"' in migration
    assert "_secure_ledger_journal_trigger_owner" in migration
    assert "0059_research_integrity_controls.py" in migration
    assert "atlas_research_trial_archive_immutable()" in migration
    assert "REVOKE EXECUTE ON FUNCTION" in migration
    assert "FROM PUBLIC" in migration


def test_0066_fee_provenance_migration_preserves_existing_trade_rows():
    migration = (
        ROOT / "alembic" / "versions" / "0066_live_fee_reconciliation_provenance.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0066_live_fee_reconciliation_provenance"' in migration
    assert 'down_revision = "0065_internal_trigger_acl_hardening"' in migration
    assert "fee_reconciliation_provenance_json" in migration
    assert "nullable=False" in migration
    assert "def downgrade() -> None:" in migration
    assert "pass" in migration



def test_0066_migration_adds_fee_provenance_to_an_existing_trades_table():
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    migration_path = (
        ROOT / "alembic" / "versions" / "0066_live_fee_reconciliation_provenance.py"
    )
    spec = importlib.util.spec_from_file_location("atlas_migration_0066_test", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE trades (id INTEGER PRIMARY KEY, client_order_id TEXT NOT NULL)"
            ))
            connection.execute(text(
                "INSERT INTO trades (id, client_order_id) VALUES (1, 'pre-migration-order')"
            ))
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                migration.upgrade()

            columns = {
                column["name"]: column
                for column in inspect(connection).get_columns("trades")
            }
            assert "fee_reconciliation_provenance_json" in columns
            assert columns["fee_reconciliation_provenance_json"]["nullable"] is False
            assert connection.execute(text(
                "SELECT fee_reconciliation_provenance_json FROM trades WHERE id = 1"
            )).scalar_one() == "{}"
    finally:
        engine.dispose()
