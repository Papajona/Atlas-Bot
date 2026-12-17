"""Index unmapped customer Auth references for bounded identity checks."""
from alembic import op
import sqlalchemy as sa


revision = "0060_customer_identity_unmapped_index"
down_revision = "0059_research_integrity_controls"
branch_labels = None
depends_on = None

_UUID_PATTERN = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_UUID_GLOB = (
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-"
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]"
    "[0-9a-f][0-9a-f][0-9a-f][0-9a-f]"
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    indexes = {
        item["name"]
        for item in inspector.get_indexes(
            "customer_profiles",
            schema="public" if bind.dialect.name == "postgresql" else None,
        )
    }
    name = "ix_customer_profiles_unmapped_auth_user_id"
    if name not in indexes:
        if bind.dialect.name == "postgresql":
            op.create_index(
                name,
                "customer_profiles",
                ["auth_user_id"],
                unique=False,
                schema="public",
                postgresql_where=sa.text(f"auth_user_id !~* '{_UUID_PATTERN}'"),
            )
        elif bind.dialect.name == "sqlite":
            op.create_index(
                name,
                "customer_profiles",
                ["auth_user_id"],
                unique=False,
                sqlite_where=sa.text(f"lower(auth_user_id) NOT GLOB '{_UUID_GLOB}'"),
            )

    outcome_indexes = {
        item["name"]
        for item in inspector.get_indexes(
            "strategy_outcomes",
            schema="public" if bind.dialect.name == "postgresql" else None,
        )
    }
    outcome_index = "ix_strategy_outcome_platform_closed_trade_time"
    if outcome_index not in outcome_indexes:
        outcome_where = sa.text("customer_id IS NULL AND lifecycle_status = 'CLOSED'")
        if bind.dialect.name == "postgresql":
            op.create_index(
                outcome_index,
                "strategy_outcomes",
                ["trade_id", "created_at"],
                unique=False,
                schema="public",
                postgresql_where=outcome_where,
            )
        elif bind.dialect.name == "sqlite":
            op.create_index(
                outcome_index,
                "strategy_outcomes",
                ["trade_id", "created_at"],
                unique=False,
                sqlite_where=outcome_where,
            )


def downgrade() -> None:
    # These indexes are declared in the current ORM metadata and may predate this
    # migration (for example, databases bootstrapped with Base.metadata.create_all).
    # Upgrade is intentionally idempotent, so downgrade must not remove an index
    # it may not own. Keeping these performance indexes is non-destructive and
    # preserves the schema contract for any runtime still using this model.
    return
