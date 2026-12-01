"""Reapply internal trigger-owner and research archive function ACL hardening.

Revision ID: 0065_internal_trigger_acl_hardening
Revises: 0064_strategy_outcome_recent_index
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op
import sqlalchemy as sa


revision = "0065_internal_trigger_acl_hardening"
down_revision = "0064_strategy_outcome_recent_index"
branch_labels = None
depends_on = None


def _load_0059_trigger_owner_hardening():
    migration_path = Path(__file__).with_name(
        "0059_research_integrity_controls.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_atlas_0059_research_integrity_controls",
        migration_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load the original 0059 trigger-owner hardening helper")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    helper = getattr(module, "_secure_ledger_journal_trigger_owner", None)
    if not callable(helper):
        raise RuntimeError("original 0059 trigger-owner hardening helper is unavailable")
    return helper


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Existing installations can already have 0059 in alembic_version, so
    # Alembic will not rerun that migration. Its helper is explicitly idempotent
    # and understands the original BYPASSRLS trigger-owner role it created.
    _load_0059_trigger_owner_hardening()(bind)

    # 0051 created the archive trigger function and revoked its default PUBLIC
    # EXECUTE grant in that revision. Reassert the boundary for databases that
    # had already applied 0051 before that revocation was added to its source.
    op.execute(sa.text("""
        DO $atlas_reapply_research_archive_acl$
        DECLARE
            function_signature constant text :=
                'public.atlas_research_trial_archive_immutable()';
            grantee_name text;
        BEGIN
            IF to_regprocedure(function_signature) IS NULL THEN
                RAISE EXCEPTION
                    'research trial archive immutability function is missing';
            END IF;

            EXECUTE format(
                'ALTER FUNCTION %s SET search_path = pg_catalog',
                function_signature
            );
            EXECUTE format(
                'REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC',
                function_signature
            );

            FOREACH grantee_name IN ARRAY ARRAY[
                'anon', 'authenticated', 'service_role',
                'atlas_paper_reader', 'atlas_customer_paper',
                'atlas_api_runtime', 'atlas_audit_reader'
            ] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee_name) THEN
                    EXECUTE format(
                        'REVOKE EXECUTE ON FUNCTION %s FROM %I',
                        function_signature,
                        grantee_name
                    );
                END IF;
            END LOOP;

            IF EXISTS (
                SELECT 1
                FROM pg_proc p
                CROSS JOIN LATERAL aclexplode(
                    coalesce(p.proacl, acldefault('f', p.proowner))
                ) acl
                WHERE p.oid = to_regprocedure(function_signature)
                  AND acl.grantee = 0
                  AND acl.privilege_type = 'EXECUTE'
            ) THEN
                RAISE EXCEPTION
                    'PUBLIC retains EXECUTE on the research trial archive trigger function';
            END IF;
        END
        $atlas_reapply_research_archive_acl$;
    """))


def downgrade() -> None:
    # Keep trigger-owner isolation and function ACL hardening on downgrade.
    pass
