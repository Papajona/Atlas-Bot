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

_OWNERSHIP_MARKER_TABLE = "atlas_migration_0060_index_ownership"
_OWNERSHIP_COMMENT = "created_by:0060_customer_identity_unmapped_index"


def _record_created_index(name: str) -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(
            f"COMMENT ON INDEX public.{name} IS '{_OWNERSHIP_COMMENT}'"
        ))
    elif bind.dialect.name == "sqlite":
        if not sa.inspect(bind).has_table(_OWNERSHIP_MARKER_TABLE):
            op.create_table(
                _OWNERSHIP_MARKER_TABLE,
                sa.Column("index_name", sa.String(128), primary_key=True),
            )
        bind.execute(
            sa.text(f"INSERT INTO {_OWNERSHIP_MARKER_TABLE} (index_name) VALUES (:name)"),
            {"name": name},
        )


def _created_by_this_revision(name: str) -> bool:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        comment = bind.execute(
            sa.text("SELECT obj_description(to_regclass(:name), 'pg_class')"),
            {"name": f"public.{name}"},
        ).scalar_one_or_none()
        return comment == _OWNERSHIP_COMMENT
    if bind.dialect.name == "sqlite":
        if not sa.inspect(bind).has_table(_OWNERSHIP_MARKER_TABLE):
            return False
        return bind.execute(
            sa.text(f"SELECT 1 FROM {_OWNERSHIP_MARKER_TABLE} WHERE index_name = :name"),
            {"name": name},
        ).first() is not None
    return False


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
            _record_created_index(name)
        elif bind.dialect.name == "sqlite":
            op.create_index(
                name,
                "customer_profiles",
                ["auth_user_id"],
                unique=False,
                sqlite_where=sa.text(f"lower(auth_user_id) NOT GLOB '{_UUID_GLOB}'"),
            )
            _record_created_index(name)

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
            _record_created_index(outcome_index)
        elif bind.dialect.name == "sqlite":
            op.create_index(
                outcome_index,
                "strategy_outcomes",
                ["trade_id", "created_at"],
                unique=False,
                sqlite_where=outcome_where,
            )
            _record_created_index(outcome_index)


def downgrade() -> None:
    # Only remove indexes actually created by this revision. ORM metadata and
    # bootstrap databases may already contain identically named indexes before
    # Alembic reaches 0060; their ownership must not be inferred from the name.
    bind = op.get_bind()
    schema = "public" if bind.dialect.name == "postgresql" else None
    customer_index = "ix_customer_profiles_unmapped_auth_user_id"
    outcome_index = "ix_strategy_outcome_platform_closed_trade_time"

    customer_indexes = {
        item["name"]
        for item in sa.inspect(bind).get_indexes("customer_profiles", schema=schema)
    }
    if customer_index in customer_indexes and _created_by_this_revision(customer_index):
        op.drop_index(customer_index, table_name="customer_profiles", schema=schema)

    outcome_indexes = {
        item["name"]
        for item in sa.inspect(bind).get_indexes("strategy_outcomes", schema=schema)
    }
    if outcome_index in outcome_indexes and _created_by_this_revision(outcome_index):
        op.drop_index(outcome_index, table_name="strategy_outcomes", schema=schema)

    if (
        bind.dialect.name == "sqlite"
        and sa.inspect(bind).has_table(_OWNERSHIP_MARKER_TABLE)
    ):
        op.drop_table(_OWNERSHIP_MARKER_TABLE)
