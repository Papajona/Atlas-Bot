"""Persist provenance for unresolved live broker fee observations.

Revision ID: 0066_live_fee_reconciliation_provenance
Revises: 0065_internal_trigger_acl_hardening
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0066_live_fee_reconciliation_provenance"
down_revision = "0065_internal_trigger_acl_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    schema = "public" if bind.dialect.name == "postgresql" else None
    columns = {
        column["name"]
        for column in sa.inspect(bind).get_columns("trades", schema=schema)
    }
    if "fee_reconciliation_provenance_json" not in columns:
        op.add_column(
            "trades",
            sa.Column(
                "fee_reconciliation_provenance_json",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
            schema=schema,
        )


def downgrade() -> None:
    # Keep broker fee provenance: dropping it could destroy the only stored
    # explanation for a withheld fee that still needs an authoritative true-up.
    pass
