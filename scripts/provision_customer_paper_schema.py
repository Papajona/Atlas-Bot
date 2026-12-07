#!/usr/bin/env python3
"""Explicit, guarded customer-paper schema provisioning for the existing Supabase project.

This is an operator-run DDL tool. It is never called by the application or CI.
It does not create a Supabase project, paid branch, database role password, or backup.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit


PROJECT_REF_RE = re.compile(r"^[a-z0-9]{20}$")
SESSION_POOLER_HOST_RE = re.compile(r"^aws-\d+-[a-z0-9]+(?:-[a-z0-9]+)*\.pooler\.supabase\.com$")
RUNTIME_ROLE = "atlas_customer_paper"
SCHEMA_FILE = Path(__file__).resolve().with_name("customer_paper_ledger_schema.sql")

IDENTITY_SQL = """
SELECT current_database() || '|' || current_user || '|' ||
       current_setting('transaction_read_only') || '|' ||
       has_database_privilege(current_user, current_database(), 'CREATE')::text || '|' ||
       (NOT EXISTS (
          SELECT 1 FROM pg_namespace n
          WHERE n.nspname='customer_paper'
            AND pg_get_userbyid(n.nspowner) <> current_user
       ))::text || '|' ||
       EXISTS (
          SELECT 1 FROM pg_roles r
          WHERE r.rolname='atlas_customer_paper'
            AND NOT r.rolsuper AND NOT r.rolinherit
            AND NOT r.rolcreatedb AND NOT r.rolcreaterole
            AND NOT r.rolreplication AND NOT r.rolbypassrls
            AND NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)
            AND NOT EXISTS (
              SELECT 1
              FROM pg_auth_members m
              JOIN pg_roles member_role ON member_role.oid=m.member
              JOIN pg_roles grantor_role ON grantor_role.oid=m.grantor
              WHERE m.roleid=r.oid
                AND NOT (
                  member_role.rolname='postgres'
                  AND grantor_role.rolname='supabase_admin'
                  AND m.admin_option
                  AND (to_jsonb(m) ? 'inherit_option')
                  AND COALESCE((to_jsonb(m)->>'inherit_option')::boolean, false)=false
                  AND (to_jsonb(m) ? 'set_option')
                  AND COALESCE((to_jsonb(m)->>'set_option')::boolean, false)=false
                )
            )
            AND (SELECT count(*) FROM pg_auth_members m WHERE m.roleid=r.oid) <= 1
       )::text || '|' ||
       (SELECT (rolsuper OR rolcreaterole)::text FROM pg_roles WHERE rolname=current_user);
"""

ROLE_EXISTS_SQL = "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='atlas_customer_paper')::text;"
ROLE_LOGIN_SQL = "SELECT COALESCE((SELECT rolcanlogin FROM pg_roles WHERE rolname='atlas_customer_paper'), false)::text;"
SCHEMA_EXISTS_SQL = "SELECT (to_regnamespace('customer_paper') IS NOT NULL)::text;"
DATABASE_CONNECT_SQL = "SELECT has_database_privilege('atlas_customer_paper', 'postgres', 'CONNECT')::text;"


def _role_login_verified(readback: str) -> bool:
    """Accept only an explicit PostgreSQL true value from the role read-back."""
    return str(readback or "").strip().lower() in {"t", "true"}


def _role_connect_verified(readback: str) -> bool:
    """Accept only an explicit PostgreSQL true value for database CONNECT."""
    return str(readback or "").strip().lower() in {"t", "true"}


def _role_acl_repair_sql() -> str:
    """Revoke stale public access and restore the exact paper allowlist if its schema exists."""
    return """BEGIN;
REVOKE ALL PRIVILEGES ON SCHEMA public FROM atlas_customer_paper;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_customer_paper;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_customer_paper;
REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_customer_paper;
DO $revoke_public_column_acl$
DECLARE
    relation_row record;
BEGIN
    FOR relation_row IN
        SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
               string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_attribute a ON a.attrelid = c.oid
         WHERE n.nspname = 'public'
           AND c.relkind IN ('r', 'p', 'v', 'f')
           AND a.attnum > 0
           AND NOT a.attisdropped
         GROUP BY n.nspname, c.relname
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM atlas_customer_paper',
            relation_row.column_names,
            relation_row.qualified_name
        );
    END LOOP;
END
$revoke_public_column_acl$;

DO $repair_paper_schema_acl$
DECLARE
    relation_row record;
    policy_table text;
    restricted_role text;
    schema_owner text;
BEGIN
    -- A role may be activated before the base paper migrations are applied.
    -- In that case the public ACL reset above is still useful, but paper-schema
    -- statements must be skipped instead of aborting on a missing namespace.
    IF to_regnamespace('customer_paper') IS NULL THEN
        RETURN;
    END IF;

    SELECT pg_get_userbyid(nspowner)
      INTO schema_owner
      FROM pg_namespace
     WHERE nspname = 'customer_paper';
    IF schema_owner IS NULL THEN
        RAISE EXCEPTION 'customer_paper schema owner is missing; refusing ACL repair';
    END IF;

    IF EXISTS (
        SELECT 1
          FROM pg_default_acl d
          CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
         WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = schema_owner)
           AND d.defaclnamespace = 0
           AND d.defaclobjtype IN ('r', 'S', 'f')
           AND (
                acl.grantee = 0
                OR acl.grantee IN (
                    SELECT oid FROM pg_roles
                     WHERE rolname IN ('anon','authenticated','service_role','atlas_paper_reader')
                )
           )
    ) THEN
        RAISE EXCEPTION 'schema owner has global default ACLs for paper-restricted roles; refusing ACL repair';
    END IF;

    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM PUBLIC', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM PUBLIC', schema_owner);
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA customer_paper FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA customer_paper FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM PUBLIC';

    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM atlas_customer_paper';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA customer_paper FROM atlas_customer_paper';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA customer_paper FROM atlas_customer_paper';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA customer_paper FROM atlas_customer_paper';
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM atlas_customer_paper', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM atlas_customer_paper', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM atlas_customer_paper', schema_owner);
    FOREACH restricted_role IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = restricted_role) THEN
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM %I', schema_owner, restricted_role);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM %I', schema_owner, restricted_role);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM %I', schema_owner, restricted_role);
        END IF;
    END LOOP;

    FOR relation_row IN
        SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
               string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_attribute a ON a.attrelid = c.oid
         WHERE n.nspname = 'customer_paper'
           AND c.relkind IN ('r', 'p', 'v', 'f')
           AND a.attnum > 0
           AND NOT a.attisdropped
         GROUP BY n.nspname, c.relname
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM atlas_customer_paper',
            relation_row.column_names,
            relation_row.qualified_name
        );
    END LOOP;

    EXECUTE 'GRANT USAGE ON SCHEMA customer_paper TO atlas_customer_paper';
    FOREACH policy_table IN ARRAY ARRAY[
        'accounts','journals','journal_lines','orders','order_events','fills',
        'position_events','equity_snapshots'
    ] LOOP
        IF to_regclass('customer_paper.' || quote_ident(policy_table)) IS NOT NULL THEN
            EXECUTE format(
                'GRANT SELECT, INSERT ON customer_paper.%I TO atlas_customer_paper',
                policy_table
            );
        END IF;
    END LOOP;
    IF to_regclass('customer_paper.workspace_preferences') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON customer_paper.workspace_preferences TO atlas_customer_paper';
    END IF;
    IF to_regclass('customer_paper.identities') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT ON customer_paper.identities TO atlas_customer_paper';
    END IF;
    IF to_regclass('customer_paper.market_bar_budgets') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT ON customer_paper.market_bar_budgets TO atlas_customer_paper';
    END IF;
    IF to_regclass('customer_paper.market_bar_allocations') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT ON customer_paper.market_bar_allocations TO atlas_customer_paper';
    END IF;
    IF to_regprocedure('customer_paper.verify_market_bar_capacity_guards()') IS NOT NULL THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION customer_paper.verify_market_bar_capacity_guards() TO atlas_customer_paper';
    END IF;
    EXECUTE 'GRANT USAGE ON ALL SEQUENCES IN SCHEMA customer_paper TO atlas_customer_paper';
END
$repair_paper_schema_acl$;
GRANT CONNECT ON DATABASE postgres TO atlas_customer_paper;
COMMIT;
"""



# CREATE ROLE authority does not automatically confer authority to grant CONNECT.
# Accept database ownership/superuser authority or an explicit CONNECT grant option.
ROLE_GRANT_AUTHORITY_SQL = """
SELECT EXISTS (
  SELECT 1
  FROM pg_database target_db
  JOIN pg_roles operator_role ON operator_role.rolname = current_user
  WHERE target_db.datname = current_database()
    AND (
      operator_role.rolsuper
      OR pg_has_role(current_user, target_db.datdba, 'USAGE')
      OR has_database_privilege(
           current_user, current_database(), 'CONNECT WITH GRANT OPTION'
         )
    )
)::text;
"""


VERIFY_SQL = """
SELECT
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='customer_paper' AND c.relkind IN ('r','p')) || '|' ||
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='customer_paper' AND c.relkind IN ('r','p')
     AND c.relname IN ('accounts','journals','journal_lines','orders','fills','order_events',
                       'position_events','equity_snapshots','workspace_preferences','identities',
                       'market_bar_budgets','market_bar_allocations')) || '|' ||
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='customer_paper' AND c.relkind IN ('r','p')
     AND c.relname IN ('accounts','journals','journal_lines','orders','fills','order_events','position_events',
                       'equity_snapshots','workspace_preferences','identities')
     AND c.relrowsecurity AND c.relforcerowsecurity) || '|' ||
  (SELECT count(*) FROM pg_policies WHERE schemaname='customer_paper') || '|' ||
  (SELECT count(*) FROM pg_policies
   WHERE schemaname='customer_paper' AND policyname='customer_paper_tenant'
     AND tablename IN ('accounts','journals','journal_lines','orders','fills','order_events','position_events',
                     'equity_snapshots','workspace_preferences')) || '|' ||
  (SELECT count(*) FROM pg_policies
   WHERE schemaname='customer_paper' AND policyname='customer_paper_identity_owner'
     AND tablename='identities') || '|' ||
  (SELECT count(*) FROM pg_policies
   WHERE schemaname='customer_paper' AND policyname='customer_paper_bar_budget_backend'
     AND tablename IN ('market_bar_budgets','market_bar_allocations')) || '|' ||
  has_schema_privilege('atlas_customer_paper','customer_paper','USAGE')::text || '|' ||
  (NOT has_schema_privilege('atlas_customer_paper','customer_paper','CREATE'))::text || '|' ||
  (NOT has_schema_privilege('atlas_customer_paper','public','CREATE'))::text || '|' ||
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='customer_paper' AND c.relkind='S') || '|' ||
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='customer_paper' AND c.relkind='S'
     AND CASE
           WHEN c.relkind='S'
           THEN has_sequence_privilege('atlas_customer_paper',c.oid,'USAGE')
           ELSE false
         END) || '|' ||
  (NOT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public'
      AND c.relname IN ('customer_ledger_accounts','ledger_journals','ledger_journal_lines',
                        'ledger_entries','withdrawals','wallets','funding_transactions','tron_sweeps')
      AND (has_table_privilege('atlas_customer_paper',c.oid,'SELECT')
        OR has_table_privilege('atlas_customer_paper',c.oid,'INSERT')
        OR has_table_privilege('atlas_customer_paper',c.oid,'UPDATE')
        OR has_table_privilege('atlas_customer_paper',c.oid,'DELETE')
        OR has_table_privilege('atlas_customer_paper',c.oid,'TRUNCATE')
        OR has_table_privilege('atlas_customer_paper',c.oid,'REFERENCES')
        OR has_table_privilege('atlas_customer_paper',c.oid,'TRIGGER')
        -- MAINTAIN was added in PostgreSQL 17; include it in the public
        -- financial-table denial check without breaking older supported versions.
        OR CASE
             WHEN current_setting('server_version_num')::integer >= 170000
             THEN has_table_privilege('atlas_customer_paper',c.oid,'MAINTAIN')
             ELSE false
           END))
  )::text || '|' ||
  (NOT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='customer_paper' AND c.relkind IN ('r','p')
      AND (
        NOT has_table_privilege('atlas_customer_paper',c.oid,'SELECT')
        OR NOT has_table_privilege('atlas_customer_paper',c.oid,'INSERT')
        OR (
          (c.relname = 'workspace_preferences'
            AND NOT has_table_privilege('atlas_customer_paper',c.oid,'UPDATE'))
          OR
          (c.relname <> 'workspace_preferences'
            AND has_table_privilege('atlas_customer_paper',c.oid,'UPDATE'))
        )
        OR has_table_privilege('atlas_customer_paper',c.oid,'DELETE')
        OR has_table_privilege('atlas_customer_paper',c.oid,'TRUNCATE')
        OR has_table_privilege('atlas_customer_paper',c.oid,'REFERENCES')
        OR has_table_privilege('atlas_customer_paper',c.oid,'TRIGGER')
        -- MAINTAIN was added in PostgreSQL 17. Guard the call so older supported
        -- PostgreSQL versions never evaluate an unknown privilege name.
        OR CASE
             WHEN current_setting('server_version_num')::integer >= 170000
             THEN has_table_privilege('atlas_customer_paper',c.oid,'MAINTAIN')
             ELSE false
           END
      )
  ))::text;
"""


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _runtime_connection_uri(
    expected_ref: str, password: str, database_host: str | None = None
) -> str:
    """Build a TLS-required runtime URL for the same verified direct or session-pooler endpoint."""
    if not PROJECT_REF_RE.fullmatch(expected_ref):
        raise ValueError("Expected an explicit 20-character Supabase project ref")
    if not password:
        raise ValueError("Runtime database password must not be empty")
    host = (database_host or f"db.{expected_ref}.supabase.co").lower()
    if host == f"db.{expected_ref}.supabase.co":
        username_value = RUNTIME_ROLE
    elif SESSION_POOLER_HOST_RE.fullmatch(host):
        # Supavisor requires the project reference suffix in pooler usernames.
        username_value = f"{RUNTIME_ROLE}.{expected_ref}"
    else:
        raise ValueError("Runtime DB host must be the configured project's direct endpoint or a Supabase session pooler host")
    username = quote(username_value, safe="")
    encoded_password = quote(password, safe="")
    return urlunsplit((
        "postgresql+asyncpg",
        f"{username}:{encoded_password}@{host}:5432",
        "/postgres",
        "ssl=require",
        "",
    ))


def _connection_env(database_url: str, expected_ref: str, passfile: Path) -> dict[str, str]:
    parsed = urlsplit(database_url)
    if parsed.scheme not in {"postgres", "postgresql", "postgresql+asyncpg", "postgresql+psycopg"}:
        raise ValueError("ATLAS_ADMIN_DATABASE_URL must be a PostgreSQL URI")
    host = (parsed.hostname or "").lower()
    direct_host = f"db.{expected_ref}.supabase.co"
    is_pooler = bool(SESSION_POOLER_HOST_RE.fullmatch(host))
    if host != direct_host and not is_pooler:
        raise ValueError("Admin database host must be the configured project's direct endpoint or a Supabase session pooler host")
    if (parsed.path or "").lstrip("/") != "postgres":
        raise ValueError("Admin database URL must target the existing postgres database")
    if not parsed.username or not parsed.password:
        raise ValueError("Admin database URL must include username and password")
    if parsed.port not in (None, 5432):
        raise ValueError("Provisioning requires port 5432 (the Supabase session pooler, not transaction pooler)")
    if is_pooler and unquote(parsed.username) != f"postgres.{expected_ref}":
        raise ValueError("Session-pooler admin username must be postgres.<configured-project-ref>")
    password = unquote(parsed.password)
    fields = [
        _pgpass_escape(parsed.hostname),
        _pgpass_escape(str(parsed.port or 5432)),
        _pgpass_escape("postgres"),
        _pgpass_escape(unquote(parsed.username)),
        _pgpass_escape(password),
    ]
    passfile.write_text(":".join(fields) + "\n", encoding="utf-8")
    passfile.chmod(0o600)
    env = os.environ.copy()
    # Never pass the admin URI/password in psql argv or the child process environment.
    env.pop("ATLAS_ADMIN_DATABASE_URL", None)
    env.pop("DATABASE_URL", None)
    env.pop("PGPASSWORD", None)
    env.update({
        "PGHOST": parsed.hostname,
        "PGPORT": str(parsed.port or 5432),
        "PGDATABASE": "postgres",
        "PGUSER": unquote(parsed.username),
        "PGPASSFILE": str(passfile),
        "PGSSLMODE": "require",
        "PGOPTIONS": "-c statement_timeout=15000",
    })
    for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        env.pop(key, None)
    return env


def _role_setup_sql(password: str, *, create_role: bool = True) -> str:
    """Provision LOGIN only after the migration-created NOLOGIN role is verified."""
    escaped_password = password.replace("'", "''")
    if create_role:
        role_ddl = (
            "CREATE ROLE atlas_customer_paper LOGIN NOINHERIT NOBYPASSRLS "
            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;\n"
        )
    else:
        role_ddl = (
            "ALTER ROLE atlas_customer_paper LOGIN NOINHERIT NOBYPASSRLS "
            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;\n"
        )
    return (
        "BEGIN;\n"
        + role_ddl
        # Supabase may add postgres as a non-inheriting, non-settable ADMIN OPTION
        # member, granted by supabase_admin. IDENTITY_SQL validates its safe shape.
        + f"ALTER ROLE atlas_customer_paper PASSWORD '{escaped_password}';\n"
        + "REVOKE ALL PRIVILEGES ON SCHEMA public FROM atlas_customer_paper;\n"
        + "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_customer_paper;\n"
        + "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_customer_paper;\n"
        + "REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_customer_paper;\n"
        + "DO $revoke_public_column_acl$\n"
        + "DECLARE\n"
        + "    relation_row record;\n"
        + "BEGIN\n"
        + "    FOR relation_row IN\n"
        + "        SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,\n"
        + "               string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names\n"
        + "          FROM pg_class c\n"
        + "          JOIN pg_namespace n ON n.oid = c.relnamespace\n"
        + "          JOIN pg_attribute a ON a.attrelid = c.oid\n"
        + "         WHERE n.nspname = 'public'\n"
        + "           AND c.relkind IN ('r', 'p', 'v', 'f')\n"
        + "           AND a.attnum > 0\n"
        + "           AND NOT a.attisdropped\n"
        + "         GROUP BY n.nspname, c.relname\n"
        + "    LOOP\n"
        + "        EXECUTE format(\n"
        + "            'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM atlas_customer_paper',\n"
        + "            relation_row.column_names,\n"
        + "            relation_row.qualified_name\n"
        + "        );\n"
        + "    END LOOP;\n"
        + "END\n"
        + "$revoke_public_column_acl$;\n"
        + "GRANT CONNECT ON DATABASE postgres TO atlas_customer_paper;\n"
        + "COMMIT;\n"
    )

def _psql(env: dict[str, str], *args: str) -> str:
    result = subprocess.run(
        ["psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        # Do not print the connection URI or any environment values.
        message = result.stderr.strip().splitlines()
        raise RuntimeError("psql failed: " + (message[-1] if message else "database operation failed"))
    return result.stdout.strip()


def _run_role_acl_repair(env: dict[str, str], temporary: Path) -> None:
    """Revoke stale grants and restore the narrow paper allowlist without password rotation."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="atlas-paper-acl-",
        suffix=".sql",
        dir=temporary,
        delete=False,
    ) as repair_file:
        repair_file.write(_role_acl_repair_sql())
        repair_file.flush()
        os.fchmod(repair_file.fileno(), 0o600)
        repair_path = Path(repair_file.name)
    try:
        _psql(env, "-f", str(repair_path))
    finally:
        repair_path.unlink(missing_ok=True)


def _schema_verification_checks(verification: list[str]) -> dict[str, bool]:
    """Turn the 14 read-only SQL observations into fail-closed provisioning gates."""
    if len(verification) != 14:
        raise RuntimeError(
            "Schema DDL ran, but post-DDL verification output was incomplete; keep feature disabled"
        )
    (
        table_count,
        expected_table_count,
        forced_rls_count,
        policy_count,
        tenant_policy_count,
        identity_policy_count,
        backend_policy_count,
        schema_usage,
        schema_create_denied,
        public_create_denied,
        sequence_count,
        sequence_usage_count,
        real_tables_denied,
        paper_table_privileges_safe,
    ) = verification
    def truth(value: str) -> bool:
        return value.strip().lower() in {"true", "t"}
    return {
        "twelve_paper_tables_only": table_count == "12" and expected_table_count == "12",
        "forced_rls_on_ten_customer_tables": forced_rls_count == "10",
        "twelve_expected_policies": policy_count == "12",
        "tenant_policy_on_nine_customer_tables": tenant_policy_count == "9",
        "auth_uuid_identity_policy": identity_policy_count == "1",
        "backend_policy_on_two_capacity_tables": backend_policy_count == "2",
        "paper_schema_usage": truth(schema_usage),
        "paper_schema_create_denied": truth(schema_create_denied),
        "public_schema_create_denied": truth(public_create_denied),
        "six_identity_sequences_only": sequence_count == "6",
        "all_identity_sequences_have_usage": sequence_usage_count == "6",
        "real_money_table_privileges_denied": truth(real_tables_denied),
        "paper_tables_allow_only_select_insert_and_preferences_update": truth(
            paper_table_privileges_safe
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--setup-role", action="store_true",
        help="Create the least-privilege runtime role and write its connection URI to a mode-0600 local file",
    )
    mode.add_argument(
        "--apply", action="store_true",
        help="Explicitly apply the reviewed, transactional customer-paper schema DDL",
    )
    args = parser.parse_args()

    admin_url = os.environ.get("ATLAS_ADMIN_DATABASE_URL", "")
    staging_ref = os.environ.get("ATLAS_STAGING_SUPABASE_PROJECT_REF", "")
    production_ref = os.environ.get("ATLAS_PRODUCTION_SUPABASE_PROJECT_REF", "")
    backup_ref = os.environ.get("ATLAS_CUSTOMER_PAPER_BACKUP_EVIDENCE_URI", "").strip()

    if not admin_url:
        raise ValueError("ATLAS_ADMIN_DATABASE_URL is required (keep it in a protected local environment)")
    if not PROJECT_REF_RE.fullmatch(staging_ref) or not PROJECT_REF_RE.fullmatch(production_ref):
        raise ValueError("Both explicit 20-character Supabase project refs are required")
    if staging_ref != production_ref:
        raise ValueError("This operator flow is for the approved existing single Supabase project only")
    if args.apply:
        if not backup_ref:
            raise ValueError("Set ATLAS_CUSTOMER_PAPER_BACKUP_EVIDENCE_URI after independently checking a recoverable backup/export")
        backup = urlsplit(backup_ref)
        if backup.scheme not in {"https", "gs"} or not backup.netloc:
            raise ValueError("Backup evidence reference must be an https:// or gs:// URI")
        if not SCHEMA_FILE.is_file():
            raise ValueError("Reviewed scripts/customer_paper_ledger_schema.sql is missing")

    with tempfile.TemporaryDirectory(prefix="atlas-paper-provision-") as temporary:
        passfile = Path(temporary) / "pgpass"
        env = _connection_env(admin_url, staging_ref, passfile)
        identity = _psql(env, "-c", IDENTITY_SQL).split("|")
        if len(identity) != 7:
            raise RuntimeError("Could not verify connected PostgreSQL identity")
        database, role, read_only, can_create, schema_owner_ok, paper_role_ok, can_manage_roles = identity
        if database != "postgres":
            raise RuntimeError("Refusing operation: connected database is not postgres")
        if read_only.strip().lower() not in {"off", "false", "f"}:
            raise RuntimeError("Refusing operation: database connection is read-only")
        if schema_owner_ok.strip().lower() not in {"true", "t"}:
            raise RuntimeError("Refusing operation: an existing customer_paper schema has a different owner")
        if role in {"atlas_customer_paper", "anon", "authenticated", "service_role", "supabase_admin", "supabase_auth_admin", "authenticator"}:
            raise RuntimeError("Refusing operation: current connection role is not an appropriate reviewed owner")
        print("Target verified: existing Supabase project ref, database=postgres.")
        print(f"Current database role: {role}. Paper runtime role: {RUNTIME_ROLE}.")
        confirmation = input(
            "Type the exact existing Supabase project ref to continue this operator operation: "
        ).strip()
        if confirmation != staging_ref:
            raise RuntimeError("Confirmation did not match the configured existing Supabase project ref")

        if args.setup_role:
            role_exists = _psql(env, "-c", ROLE_EXISTS_SQL).strip().lower() in {"t", "true"}
            if role_exists:
                if paper_role_ok.strip().lower() not in {"true", "t"}:
                    raise RuntimeError("Refusing login provisioning: existing atlas_customer_paper role has unsafe attributes or memberships")
                already_login = _role_login_verified(_psql(env, "-c", ROLE_LOGIN_SQL))
                if already_login:
                    if can_manage_roles.strip().lower() not in {"true", "t"}:
                        raise RuntimeError("Refusing ACL repair: current database role lacks CREATEROLE/SUPERUSER authority")
                    grant_authority = _psql(env, "-c", ROLE_GRANT_AUTHORITY_SQL).strip().lower()
                    if grant_authority not in {"true", "t"}:
                        raise RuntimeError("Refusing ACL repair: current database role cannot grant database CONNECT")
                    # Repair an activated role in place; preserve its current password and
                    # Secret Manager URL; restore schema grants and the database CONNECT privilege.
                    _run_role_acl_repair(env, Path(temporary))
                    repaired_identity = _psql(env, "-c", IDENTITY_SQL).split("|")
                    login_verified = _role_login_verified(_psql(env, "-c", ROLE_LOGIN_SQL))
                    connect_verified = _role_connect_verified(_psql(env, "-c", DATABASE_CONNECT_SQL))
                    if (
                        len(repaired_identity) != 7
                        or repaired_identity[5].strip().lower() not in {"true", "t"}
                        or not login_verified
                        or not connect_verified
                    ):
                        raise RuntimeError("Existing paper role ACL repair did not pass safe-attribute, LOGIN and database CONNECT read-back verification; keep paper trading disabled")
                    print("PASS: existing paper role retains LOGIN and its password; schema grants and database CONNECT were repaired and verified.")
                    print("No connection URI was written or rotated. Existing Secret Manager credentials remain unchanged.")
                    return 0
            if can_manage_roles.strip().lower() not in {"true", "t"}:
                raise RuntimeError("Refusing role provisioning: current database role lacks CREATEROLE/SUPERUSER authority")
            grant_authority = _psql(env, "-c", ROLE_GRANT_AUTHORITY_SQL).strip().lower()
            if grant_authority not in {"true", "t"}:
                raise RuntimeError(
                    "Refusing role provisioning: current database role must own the target database "
                    "or be a superuser to grant CONNECT"
                )
            # An existing migration-created NOLOGIN role can carry historical
            # schema ACLs. Remove those grants while it is still unable to connect,
            # then restore the exact paper allowlist before enabling LOGIN.
            if role_exists and not already_login:
                if _psql(env, "-c", SCHEMA_EXISTS_SQL).strip().lower() in {"t", "true"}:
                    _run_role_acl_repair(env, Path(temporary))
            repo_root = Path(__file__).resolve().parents[1]
            output_path = Path.home().resolve() / ".atlas-customer-paper" / "database-url"
            try:
                output_path.relative_to(repo_root)
            except ValueError:
                pass
            else:
                raise RuntimeError("Refusing to write the paper database URL inside the repository")
            if output_path.exists() or output_path.is_symlink():
                raise RuntimeError("Refusing to overwrite an existing customer paper URL file")
            output_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if output_path.parent.stat().st_mode & 0o077:
                raise RuntimeError("Credential output directory must be private (permissions 0700 or stricter)")
            password = secrets.token_urlsafe(48)
            connection_uri = _runtime_connection_uri(staging_ref, password, urlsplit(admin_url).hostname)
            # Keep a protected copy before attempting role DDL so an ambiguous connection
            # failure cannot leave an orphan role with a lost generated password.
            output_path.write_text(connection_uri + "\n", encoding="utf-8")
            output_path.chmod(0o600)
            role_sql = _role_setup_sql(password, create_role=not role_exists)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="atlas-paper-role-", suffix=".sql",
                dir=temporary, delete=False,
            ) as role_file:
                role_file.write(role_sql)
                role_file.flush()
                os.fchmod(role_file.fileno(), 0o600)
                role_file_path = Path(role_file.name)
            try:
                _psql(env, "-f", str(role_file_path))
            finally:
                role_file_path.unlink(missing_ok=True)
            verify_role = _psql(env, "-c", IDENTITY_SQL).split("|")
            login_verified = _role_login_verified(_psql(env, "-c", ROLE_LOGIN_SQL))
            connect_verified = _role_connect_verified(_psql(env, "-c", DATABASE_CONNECT_SQL))
            if (
                len(verify_role) != 7
                or verify_role[5].strip().lower() not in {"true", "t"}
                or not login_verified
                or not connect_verified
            ):
                raise RuntimeError("Role creation may have committed but safe-attribute or LOGIN read-back verification failed; preserve the protected URL file, inspect manually, and keep the feature disabled")
            print("PASS: least-privilege atlas_customer_paper login created and verified.")
            print("A mode-0600 connection URI file was written; the generated password was not printed.")
            print(f"Securely transfer this file into the approved secret store as CUSTOMER_PAPER_DATABASE_URL: {output_path}")
            print("Delete the local URL file after confirming the secret version was stored; do not commit or paste its contents.")
            return 0

        if not backup_ref:
            raise ValueError("Set ATLAS_CUSTOMER_PAPER_BACKUP_EVIDENCE_URI after independently checking a recoverable backup/export")
        if can_create.strip().lower() not in {"true", "t"}:
            raise RuntimeError("Refusing DDL: current role lacks CREATE on the existing database")
        if paper_role_ok.strip().lower() not in {"true", "t"}:
            raise RuntimeError("Refusing DDL: atlas_customer_paper is missing or its role attributes/memberships are unsafe")
        if _psql(env, "-c", ROLE_LOGIN_SQL).strip().lower() not in {"t", "true"}:
            raise RuntimeError("Refusing DDL: atlas_customer_paper must have LOGIN before operator schema application")
        print("Backup evidence reference was supplied; this script does not independently verify the referenced backup.")
        _psql(
            env,
            "-v", f"paper_runtime_role={RUNTIME_ROLE}",
            "-1",
            "-f", str(SCHEMA_FILE),
        )
        verification = _psql(env, "-c", VERIFY_SQL).split("|")
        checks = _schema_verification_checks(verification)
        for name, passed in checks.items():
            print(f"{'PASS' if passed else 'FAIL'} {name}")
        print("Next: store the separate runtime credential in the approved secret store, run the read-only application preflight, and leave CUSTOMER_PAPER_LEDGER_ENABLED=false until it reports PASS.")
        print("This script does not run customer trades, certify restore/reconciliation, or enable live money movement.")
        return 0 if all(checks.values()) else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        raise SystemExit(2)
