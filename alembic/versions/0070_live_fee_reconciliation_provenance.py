"""Persist provenance for unresolved live broker fee observations.

Revision ID: 0070_live_fee_reconciliation_provenance
Revises: 0069_customer_equity_history_and_workspace_preferences
"""
from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa


revision = "0070_live_fee_reconciliation_provenance"
down_revision = "0069_customer_equity_history_and_workspace_preferences"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The downgrade intentionally retains this audit column; make a re-upgrade
    # safe after Alembic's version marker has moved back to revision 0069.
    # Offline (--sql) generation has no live connection to reflect against.
    # Online re-upgrades remain idempotent because downgrade intentionally keeps
    # this audit column.
    if not context.is_offline_mode():
        bind = op.get_bind()
        existing_columns = {
            column["name"] for column in sa.inspect(bind).get_columns("trades")
        }
        if "fee_reconciliation_provenance_json" in existing_columns:
            return
    op.add_column(
        "trades",
        sa.Column(
            "fee_reconciliation_provenance_json",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )


def downgrade() -> None:
    # Provenance is audit evidence for withheld customer fees; retain it even
    # when reverting application code rather than silently discarding it.
    return
