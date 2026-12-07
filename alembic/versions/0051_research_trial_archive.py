"""Append-only prospective research trial archive.

Revision ID: 0051_research_trial_archive
Revises: 0050_paper_execution_lifecycle

This table records future experiments. It does not itself certify historical
trial completeness or make promotion eligible.
"""
from alembic import op
import sqlalchemy as sa

revision = "0051_research_trial_archive"
down_revision = "0050_paper_execution_lifecycle"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "research_trial_archive",
        sa.Column("trial_key", sa.String(64), primary_key=True),
        sa.Column("trial_label", sa.String(180), nullable=False),
        sa.Column("asset_class", sa.String(30), nullable=False, server_default=""),
        sa.Column("venue", sa.String(80), nullable=False, server_default=""),
        sa.Column("market_type", sa.String(30), nullable=False, server_default=""),
        sa.Column("symbol", sa.String(100), nullable=False, server_default=""),
        sa.Column("timeframe", sa.String(20), nullable=False, server_default=""),
        sa.Column("config_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("code_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("dataset_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("oos_sample_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("protocol_version", sa.String(100), nullable=False, server_default=""),
        sa.Column("universe_evidence_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("cost_evidence_id", sa.String(180), nullable=False, server_default=""),
        sa.Column("annualized_sharpe", sa.Float(), nullable=True),
        sa.Column("oos_total_return", sa.Float(), nullable=True),
        sa.Column("max_drawdown", sa.Float(), nullable=True),
        sa.Column("trades", sa.Integer(), nullable=True),
        sa.Column("results_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("archive_status", sa.String(40), nullable=False, server_default="UNVERIFIED_MISSING_CONTEXT"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_research_trial_context_sample", "research_trial_archive",
        ["asset_class", "venue", "market_type", "symbol", "timeframe", "oos_sample_sha256"],
    )
    op.create_index("ix_research_trial_created_at", "research_trial_archive", ["created_at"])
    op.execute("ALTER TABLE public.research_trial_archive ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL PRIVILEGES ON TABLE public.research_trial_archive FROM PUBLIC")
    op.execute(
        """
        DO $atlas_research_trial_acl$
        DECLARE role_name text;
        BEGIN
            FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.research_trial_archive FROM %I', role_name);
                END IF;
            END LOOP;
            -- Application runtime roles are backend-only roles: LOGIN, NOINHERIT,
            -- BYPASSRLS, no elevated database/role capabilities, and no memberships.
            -- Grant only these roles table access; public API roles remain revoked.
            FOR role_name IN
                SELECT r.rolname
                FROM pg_roles r
                WHERE r.rolcanlogin AND r.rolbypassrls
                  AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
                  AND NOT r.rolreplication AND NOT r.rolinherit
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid
                  )
                  AND r.rolname NOT IN ('anon', 'authenticated', 'atlas_paper_reader', 'atlas_audit_reader')
            LOOP
                EXECUTE format('GRANT SELECT, INSERT ON TABLE public.research_trial_archive TO %I', role_name);
            END LOOP;
            -- The staging primary identity can read app_state only; it has no customer_profiles access.
            -- Revoke any pre-existing grant; do not expose research data to this role.
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'atlas_paper_reader') THEN
                EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.research_trial_archive FROM atlas_paper_reader';
            END IF;
        END
        $atlas_research_trial_acl$;
        """
    )
    op.execute(
        """
        CREATE FUNCTION public.atlas_research_trial_archive_immutable()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $atlas_trial_immutable$
        BEGIN
            RAISE EXCEPTION 'research_trial_archive is append-only; UPDATE/DELETE is prohibited'
                USING ERRCODE = '55000';
        END
        $atlas_trial_immutable$;
        """
    )
    # CREATE FUNCTION grants EXECUTE to PUBLIC by PostgreSQL default unless
    # the creating role has matching default ACLs. Revoke explicitly so this
    # trigger implementation never becomes a callable public function.
    op.execute(sa.text("""
        DO $atlas_research_trial_function_acl$
        DECLARE role_name text;
        BEGIN
            EXECUTE 'REVOKE EXECUTE ON FUNCTION public.atlas_research_trial_archive_immutable() FROM PUBLIC';
            FOREACH role_name IN ARRAY ARRAY[
                'anon', 'authenticated', 'service_role',
                'atlas_paper_reader', 'atlas_customer_paper',
                'atlas_api_runtime', 'atlas_audit_reader'
            ] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                    EXECUTE format(
                        'REVOKE EXECUTE ON FUNCTION public.atlas_research_trial_archive_immutable() FROM %I',
                        role_name
                    );
                END IF;
            END LOOP;
        END
        $atlas_research_trial_function_acl$;
    """))
    op.execute(
        """
        CREATE TRIGGER trg_research_trial_archive_immutable
        BEFORE UPDATE OR DELETE ON public.research_trial_archive
        FOR EACH ROW EXECUTE FUNCTION public.atlas_research_trial_archive_immutable();
        """
    )


def downgrade():
    # Preserve audit history and fail-safe posture. Table removal requires an explicit
    # reviewed data-retention operation, not an automatic migration rollback.
    pass
