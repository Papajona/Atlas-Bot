"""Regression coverage for offline SQL generation of migration 0070.

The migration must render SQL without attempting to inspect a live database.
"""
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def test_0070_migration_renders_offline_sql_without_a_database_connection():
    env = os.environ.copy()
    env["ENVIRONMENT"] = "development"
    # A syntactically valid URL is enough: Alembic's --sql mode must not connect.
    env["DATABASE_URL"] = (
        "postgresql+asyncpg://offline:offline@127.0.0.1:5432/atlas_offline"
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            (
                "0069_customer_equity_history_and_workspace_preferences:"
                "0070_live_fee_reconciliation_provenance"
            ),
            "--sql",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, (
        "offline migration SQL generation failed:\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "ALTER TABLE trades ADD COLUMN" in result.stdout
    assert "fee_reconciliation_provenance_json" in result.stdout
