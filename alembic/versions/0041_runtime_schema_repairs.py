"""Repair runtime schema columns and the deferred ledger trigger on existing databases."""
from alembic import context, op
import sqlalchemy as sa

revision = "0041_runtime_schema_repairs"
down_revision = "0040_database_integrity_and_ledger_immutability"
branch_labels = None
depends_on = None


def _has_col(bind, table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    if context.is_offline_mode():
        for n,t,d in [("proposal_digest",sa.String(64),""),("execution_operator",sa.String(120),""),("execution_started_at",sa.DateTime(timezone=True),None),("reconciled_at",sa.DateTime(timezone=True),None)]:
            kw={"nullable":False if n in ("proposal_digest","execution_operator") else True}
            if d is not None: kw["server_default"]=d
            op.add_column("withdrawals",sa.Column(n,t,**kw))
        op.add_column("oanda_reconciliation_state",sa.Column("consecutive_errors",sa.Integer(),nullable=False,server_default="0"))
        op.alter_column("customer_binance_accounts","api_key",existing_type=sa.String(180),type_=sa.Text(),existing_nullable=False)
        op.execute(sa.text("""CREATE OR REPLACE FUNCTION atlas_ledger_journal_deferred_check()
RETURNS trigger AS $
BEGIN
    IF TG_TABLE_NAME = 'ledger_journals' THEN
        PERFORM atlas_validate_ledger_journal(NEW.id);
    ELSE
        PERFORM atlas_validate_ledger_journal(COALESCE(NEW.journal_id, OLD.journal_id));
    END IF;
    RETURN COALESCE(NEW, OLD);
END;
$ LANGUAGE plpgsql;
"""))
        return
    additions = {
        "withdrawals": [
            sa.Column("proposal_digest", sa.String(64), nullable=False, server_default=""),
            sa.Column("execution_operator", sa.String(120), nullable=False, server_default=""),
            sa.Column("execution_started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        ],
        "oanda_reconciliation_state": [
            sa.Column("consecutive_errors", sa.Integer(), nullable=False, server_default="0"),
        ],
    }
    for table, columns in additions.items():
        existing = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column)

    # Fernet ciphertext can exceed the legacy VARCHAR(180) boundary. Alter only
    # when the existing database still has that bounded column.
    if _has_col(bind, "customer_binance_accounts", "api_key"):
        api_key = next(c for c in sa.inspect(bind).get_columns("customer_binance_accounts") if c["name"] == "api_key")
        if isinstance(api_key["type"], sa.String) and getattr(api_key["type"], "length", None) == 180:
            with op.batch_alter_table("customer_binance_accounts") as batch:
                batch.alter_column("api_key", existing_type=sa.String(180), type_=sa.Text(), existing_nullable=False)

    if bind.dialect.name == "postgresql":
        # Repair the deferred validation function/trigger on databases that reached
        # 0040 with an incomplete or missing trigger definition.
        # Split into one op.execute() per top-level statement -- asyncpg (this app's actual
        # async driver) refuses "cannot insert multiple commands into a prepared statement",
        # confirmed against a real Postgres instance; the original single-blob version here
        # would never have applied through this app's own engine.
        op.execute(sa.text("""
            CREATE OR REPLACE FUNCTION atlas_ledger_journal_deferred_check()
            RETURNS trigger AS $$
            BEGIN
                IF TG_TABLE_NAME = 'ledger_journals' THEN
                    PERFORM atlas_validate_ledger_journal(NEW.id);
                ELSE
                    PERFORM atlas_validate_ledger_journal(COALESCE(NEW.journal_id, OLD.journal_id));
                END IF;
                RETURN COALESCE(NEW, OLD);
            END;
            $$ LANGUAGE plpgsql;
        """))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_ledger_journal_deferred_check ON ledger_journals"))
        op.execute(sa.text("""
            CREATE CONSTRAINT TRIGGER trg_ledger_journal_deferred_check
            AFTER INSERT OR UPDATE OR DELETE ON ledger_journals
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION atlas_ledger_journal_deferred_check();
        """))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_ledger_line_deferred_check ON ledger_journal_lines"))
        op.execute(sa.text("""
            CREATE CONSTRAINT TRIGGER trg_ledger_line_deferred_check
            AFTER INSERT OR UPDATE OR DELETE ON ledger_journal_lines
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION atlas_ledger_journal_deferred_check();
        """))


def _return_ledger_trigger_owner_to_migration_role(bind) -> None:
    """Hand the deferred wrapper back before legacy migrations replace/drop it.

    Supabase's postgres operator is a non-superuser with a deliberately
    non-inheriting, non-SETtable ADMIN membership in the restricted owner role.
    A second, temporary membership granted by that operator supplies SET ROLE
    without inheriting trigger-owner privileges. It is revoked by
    its own grantor immediately after the handback, preserving the control-plane
    membership unchanged.
    """
    if bind.dialect.name != "postgresql":
        return

    op.execute(sa.text("""
        DO $atlas_ledger_trigger_owner_handoff$
        DECLARE
            role_name constant text := 'atlas_ledger_trigger_owner';
            migration_role text := current_user;
            role_oid oid;
            trigger_function_owner oid;
            membership_count integer;
            expected_membership_count integer;
        BEGIN
            SELECT oid INTO role_oid
            FROM pg_roles
            WHERE rolname = role_name;

            SELECT proowner INTO trigger_function_owner
            FROM pg_proc
            WHERE oid = to_regprocedure('public.atlas_ledger_journal_deferred_check()');

            IF role_oid IS NULL OR trigger_function_owner IS NULL
               OR trigger_function_owner <> role_oid THEN
                RETURN;
            END IF;

            IF migration_role <> 'postgres' THEN
                RAISE EXCEPTION
                    'legacy ledger migration handback requires the Supabase postgres migration operator';
            END IF;

            IF NOT has_schema_privilege(migration_role, 'public', 'CREATE') THEN
                RAISE EXCEPTION
                    'migration operator must retain CREATE on public to reclaim the deferred ledger wrapper';
            END IF;

            SELECT count(*) INTO membership_count
            FROM pg_auth_members
            WHERE roleid = role_oid OR member = role_oid;

            SELECT count(*) INTO expected_membership_count
            FROM pg_auth_members m
            JOIN pg_roles member_role ON member_role.oid = m.member
            JOIN pg_roles grantor_role ON grantor_role.oid = m.grantor
            WHERE m.roleid = role_oid
              AND member_role.rolname = migration_role
              AND grantor_role.rolname = 'supabase_admin'
              AND m.admin_option
              AND (to_jsonb(m) ? 'inherit_option')
              AND COALESCE((to_jsonb(m)->>'inherit_option')::boolean, false) = false
              AND (to_jsonb(m) ? 'set_option')
              AND COALESCE((to_jsonb(m)->>'set_option')::boolean, false) = false;

            IF membership_count <> expected_membership_count
               OR expected_membership_count <> 1 THEN
                RAISE EXCEPTION
                    'cannot hand back ledger wrapper: expected exactly one Supabase control-plane membership';
            END IF;

            -- The temporary grant gives postgres the owner's inherited privileges for
            -- ALTER FUNCTION. The grantor is current_user (postgres), distinct
            -- from supabase_admin on the preserved control-plane membership.
            EXECUTE format(
                'GRANT %I TO %I WITH INHERIT TRUE, SET TRUE',
                role_name,
                migration_role
            );

            BEGIN
                EXECUTE format(
                    'ALTER FUNCTION public.atlas_ledger_journal_deferred_check() OWNER TO %I',
                    migration_role
                );
            EXCEPTION WHEN OTHERS THEN
                EXECUTE format(
                    'REVOKE %I FROM %I GRANTED BY %I',
                    role_name,
                    migration_role,
                    migration_role
                );
                RAISE;
            END;

            EXECUTE format(
                'REVOKE %I FROM %I GRANTED BY %I',
                role_name,
                migration_role,
                migration_role
            );

            SELECT count(*) INTO membership_count
            FROM pg_auth_members
            WHERE roleid = role_oid OR member = role_oid;

            SELECT count(*) INTO expected_membership_count
            FROM pg_auth_members m
            JOIN pg_roles member_role ON member_role.oid = m.member
            JOIN pg_roles grantor_role ON grantor_role.oid = m.grantor
            WHERE m.roleid = role_oid
              AND member_role.rolname = migration_role
              AND grantor_role.rolname = 'supabase_admin'
              AND m.admin_option
              AND (to_jsonb(m) ? 'inherit_option')
              AND COALESCE((to_jsonb(m)->>'inherit_option')::boolean, false) = false
              AND (to_jsonb(m) ? 'set_option')
              AND COALESCE((to_jsonb(m)->>'set_option')::boolean, false) = false;

            IF membership_count <> expected_membership_count
               OR expected_membership_count <> 1
               OR NOT EXISTS (
                    SELECT 1
                    FROM pg_proc
                    WHERE oid = to_regprocedure('public.atlas_ledger_journal_deferred_check()')
                      AND proowner = (SELECT oid FROM pg_roles WHERE rolname = migration_role)
               ) THEN
                RAISE EXCEPTION
                    'legacy ledger wrapper ownership handback or membership cleanup did not complete';
            END IF;
        END
        $atlas_ledger_trigger_owner_handoff$;
    """))


def downgrade():
    bind = op.get_bind()
    _return_ledger_trigger_owner_to_migration_role(bind)
    for table, columns in {
        "withdrawals": ["reconciled_at", "execution_started_at", "execution_operator", "proposal_digest"],
        "oanda_reconciliation_state": ["consecutive_errors"],
    }.items():
        for column in columns:
            if _has_col(bind, table, column):
                op.drop_column(table, column)

    # Leave 0040's ledger triggers in place; this migration repairs them for
    # forward compatibility but does not own the base integrity policy.
