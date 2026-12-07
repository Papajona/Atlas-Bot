from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

from scripts.provision_customer_paper_schema import (
    IDENTITY_SQL,
    ROLE_LOGIN_SQL,
    DATABASE_CONNECT_SQL,
    SCHEMA_EXISTS_SQL,
    VERIFY_SQL,
    _connection_env,
    _pgpass_escape,
    _role_login_verified,
    _role_connect_verified,
    _role_acl_repair_sql,
    _role_setup_sql,
    _runtime_connection_uri,
)


PROJECT_REF = "abcdefghijklmnopqrst"


def test_admin_connection_uses_private_pgpass_not_argv_or_environment(tmp_path: Path):
    passfile = tmp_path / "pgpass"
    uri = (
        f"postgresql://atlas_admin:password%3Awith%5C%5Cbackslash@"
        f"db.{PROJECT_REF}.supabase.co:5432/postgres"
    )
    env = _connection_env(uri, PROJECT_REF, passfile)

    assert env["PGHOST"] == f"db.{PROJECT_REF}.supabase.co"
    assert env["PGDATABASE"] == "postgres"
    assert env["PGUSER"] == "atlas_admin"
    assert env["PGSSLMODE"] == "require"
    assert "ATLAS_ADMIN_DATABASE_URL" not in env
    assert "DATABASE_URL" not in env
    assert "PGPASSWORD" not in env
    assert passfile.stat().st_mode & 0o777 == 0o600
    assert passfile.read_text(encoding="utf-8").startswith(
        f"db.{PROJECT_REF}.supabase.co:5432:postgres:atlas_admin:"
    )
    assert _pgpass_escape("colon:backslash\\") == "colon\\:backslash\\\\"




def test_admin_connection_accepts_project_bound_session_pooler_uri(tmp_path: Path):
    passfile = tmp_path / "pgpass-pooler"
    uri = (
        f"postgresql://postgres.{PROJECT_REF}:pass%3Aword@"
        "aws-0-eu-west-1.pooler.supabase.com:5432/postgres"
    )
    env = _connection_env(uri, PROJECT_REF, passfile)
    assert env["PGHOST"] == "aws-0-eu-west-1.pooler.supabase.com"
    assert env["PGPORT"] == "5432"
    assert env["PGUSER"] == f"postgres.{PROJECT_REF}"
    assert passfile.read_text(encoding="utf-8").startswith(
        f"aws-0-eu-west-1.pooler.supabase.com:5432:postgres:postgres.{PROJECT_REF}:"
    )


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://postgres.wrongproject:secret@aws-0-eu-west-1.pooler.supabase.com:5432/postgres",
        f"postgresql://postgres.{PROJECT_REF}:secret@aws-0-eu-west-1.pooler.supabase.com:6543/postgres",
        f"postgresql://postgres.{PROJECT_REF}:secret@not-a-pooler.supabase.com:5432/postgres",
    ],
)
def test_admin_connection_rejects_wrong_session_pooler_target(uri: str, tmp_path: Path):
    with pytest.raises(ValueError):
        _connection_env(uri, PROJECT_REF, tmp_path / "pgpass-invalid")


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://atlas_admin:secret@other-project.supabase.co:5432/postgres",
        f"postgresql://atlas_admin:secret@db.{PROJECT_REF}.supabase.co:6543/postgres",
        f"postgresql://atlas_admin:secret@db.{PROJECT_REF}.supabase.co:5432/other",
        f"https://atlas_admin:secret@db.{PROJECT_REF}.supabase.co:5432/postgres",
    ],
)
def test_admin_connection_rejects_wrong_host_port_database_or_scheme(uri: str, tmp_path: Path):
    with pytest.raises(ValueError):
        _connection_env(uri, PROJECT_REF, tmp_path / "pgpass")


def test_schema_apply_is_single_transaction_and_resets_old_acl_grants():
    sql = Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8")
    provisioner = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    assert "\\set ON_ERROR_STOP on" in sql
    assert "\\if :{?paper_runtime_role}" in sql
    assert (
        '_psql(\n            env,\n            "-v", f"paper_runtime_role={RUNTIME_ROLE}",\n'
        '            "-1",\n            "-f", str(SCHEMA_FILE),\n        )'
    ) in provisioner
    assert "if args.apply:" in provisioner
    assert '"-f", str(SCHEMA_FILE)' in provisioner
    assert "SCHEMA_EXISTS_SQL" not in provisioner.split('if args.apply:', 1)[1].split('if args.setup_role:', 1)[0]
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA customer_paper FROM %I" in sql
    assert "REVOKE ALL ON ALL SEQUENCES IN SCHEMA customer_paper FROM %I" in sql
    assert "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I" in sql
    assert "REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM PUBLIC" in sql
    assert "ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC" in sql
    assert "restricted_role IN ARRAY ARRAY[" in sql
    assert "'anon', 'authenticated', 'service_role', 'atlas_paper_reader'" in sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM %I" in sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM %I" in sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM %I" in sql
    assert "schema owner has global default ACLs for paper-restricted roles" in sql
    assert "role_name text := current_setting('app.paper_runtime_role', true);" in sql
    assert "role_name text := 'atlas_customer_paper';" not in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "CREATE POLICY customer_paper_tenant" in sql


def test_role_setup_accepts_only_supabase_managed_control_plane_membership():
    sql = _role_setup_sql("safe'password")

    assert sql.index("CREATE ROLE atlas_customer_paper") < sql.index(
        "ALTER ROLE atlas_customer_paper PASSWORD"
    ) < sql.index("GRANT CONNECT ON DATABASE postgres TO atlas_customer_paper")
    assert "REVOKE atlas_customer_paper FROM CURRENT_USER;" not in sql
    assert "PASSWORD 'safe''password';" in sql
    existing_no_login_role_sql = _role_setup_sql("safe'password", create_role=False)
    assert "CREATE ROLE atlas_customer_paper" not in existing_no_login_role_sql
    assert "ALTER ROLE atlas_customer_paper LOGIN NOINHERIT NOBYPASSRLS" in existing_no_login_role_sql
    assert existing_no_login_role_sql.startswith("BEGIN;\n")
    assert existing_no_login_role_sql.endswith("COMMIT;\n")
    assert "member_role.rolname='postgres'" in IDENTITY_SQL
    assert "grantor_role.rolname='supabase_admin'" in IDENTITY_SQL
    assert "to_jsonb(m) ? 'inherit_option'" in IDENTITY_SQL
    assert "to_jsonb(m) ? 'set_option'" in IDENTITY_SQL
    assert sql.rstrip().endswith("COMMIT;")

    for statement in (
        "REVOKE ALL PRIVILEGES ON SCHEMA public FROM atlas_customer_paper;",
        "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_customer_paper;",
        "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_customer_paper;",
        "REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_customer_paper;",
    ):
        assert statement in sql

    assert _role_login_verified("t") is True
    assert _role_login_verified("true") is True
    assert _role_login_verified("f") is False
    assert _role_login_verified("") is False
    assert _role_connect_verified("t") is True
    assert _role_connect_verified("true") is True
    assert _role_connect_verified("f") is False
    assert DATABASE_CONNECT_SQL == "SELECT has_database_privilege('atlas_customer_paper', 'postgres', 'CONNECT')::text;"
    assert SCHEMA_EXISTS_SQL == "SELECT (to_regnamespace('customer_paper') IS NOT NULL)::text;"
    repair_sql = _role_acl_repair_sql()
    assert repair_sql.startswith("BEGIN;")
    assert repair_sql.endswith("COMMIT;\n")
    assert "ALTER ROLE atlas_customer_paper PASSWORD" not in repair_sql
    assert "CREATE ROLE atlas_customer_paper" not in repair_sql
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_customer_paper;" in repair_sql
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA customer_paper FROM atlas_customer_paper" in repair_sql
    assert "REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM atlas_customer_paper" in repair_sql
    assert "to_regnamespace('customer_paper') IS NULL" in repair_sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM atlas_customer_paper" in repair_sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM atlas_customer_paper" in repair_sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM atlas_customer_paper" in repair_sql
    assert "schema owner has global default ACLs for paper-restricted roles" in repair_sql
    assert "GRANT CONNECT ON DATABASE postgres TO atlas_customer_paper;" in repair_sql
    assert "GRANT USAGE ON SCHEMA customer_paper TO atlas_customer_paper" in repair_sql
    assert "GRANT SELECT, INSERT ON customer_paper.identities TO atlas_customer_paper" in repair_sql
    assert "GRANT USAGE ON ALL SEQUENCES IN SCHEMA customer_paper TO atlas_customer_paper" in repair_sql
    assert "ALTER ROLE atlas_customer_paper PASSWORD" not in repair_sql
    assert ROLE_LOGIN_SQL in Path("scripts/provision_customer_paper_schema.py").read_text(
        encoding="utf-8"
    )
    provisioner = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    assert 'login_verified = _role_login_verified(_psql(env, "-c", ROLE_LOGIN_SQL))' in provisioner
    assert "or not login_verified" in provisioner
    assert "DATABASE_CONNECT_SQL" in provisioner
    assert "_role_connect_verified(_psql(env, \"-c\", DATABASE_CONNECT_SQL))" in provisioner
    assert "or not connect_verified" in provisioner
    assert "Refusing ACL repair: current database role cannot grant database CONNECT" in provisioner


def test_paper_schema_migration_revokes_service_and_reader_access():
    migration = Path(
        "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql"
    ).read_text(encoding="utf-8")
    assert "'anon', 'authenticated', 'service_role', 'atlas_paper_reader'" in migration
    assert "REVOKE ALL ON SCHEMA customer_paper FROM %I" in migration
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA customer_paper FROM %I" in migration
    assert "REVOKE ALL ON ALL SEQUENCES IN SCHEMA customer_paper FROM %I" in migration
    assert "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I" in migration
    assert "GRANT SELECT, INSERT ON customer_paper.%I TO %I" in migration
    for restricted_role in ("service_role", "atlas_paper_reader", "anon", "authenticated"):
        assert restricted_role in migration
    assert "REVOKE ALL ON SCHEMA customer_paper FROM %I" in migration
    assert "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I" in migration
    assert "REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %I" in migration
    assert "REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM PUBLIC" in migration
    assert "ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC" in migration
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM %I" in migration
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM %I" in migration
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM %I" in migration
    assert "schema owner has global default ACLs for paper-restricted roles" in migration
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I" in migration


def test_runtime_customer_paper_uri_requires_tls_and_encodes_credentials():
    password = "dummy:/? #credential"
    uri = _runtime_connection_uri(PROJECT_REF, password)
    parsed = urlsplit(uri)
    assert parsed.scheme == "postgresql+asyncpg"
    assert parsed.hostname == f"db.{PROJECT_REF}.supabase.co"
    assert parsed.port == 5432
    assert unquote(parsed.username or "") == "atlas_customer_paper"
    assert unquote(parsed.password or "") == password
    assert parse_qs(parsed.query) == {"ssl": ["require"]}



def test_runtime_uri_uses_session_pooler_username_suffix():
    host = "aws-0-eu-west-1.pooler.supabase.com"
    uri = _runtime_connection_uri(PROJECT_REF, "another secret", host)
    parsed = urlsplit(uri)
    assert parsed.hostname == host
    assert parsed.port == 5432
    assert unquote(parsed.username or "") == f"atlas_customer_paper.{PROJECT_REF}"
    assert parse_qs(parsed.query) == {"ssl": ["require"]}


def test_runtime_uri_rejects_unverified_host():
    with pytest.raises(ValueError):
        _runtime_connection_uri(PROJECT_REF, "secret", "pooler.invalid.example")


def test_runtime_customer_paper_uri_rejects_invalid_project_ref_or_empty_password():
    with pytest.raises(ValueError):
        _runtime_connection_uri("wrong-project-ref", "dummy")
    with pytest.raises(ValueError):
        _runtime_connection_uri(PROJECT_REF, "")


def test_gcp_bootstrap_reuses_provisioner_generated_paper_url_without_retyping_password():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    assert 'PAPER_URL_FILE="${HOME}/.atlas-customer-paper/database-url"' in script
    validate_call = script.index('PAPER_URL="$(validate_paper_url_file "$PAPER_URL_FILE")"')
    primary_secret_write = script.index('put_secret "$PRIMARY_SECRET" "$PRIMARY_URL"')
    paper_secret_write = script.index('put_secret "$PAPER_SECRET" "$PAPER_URL"')
    assert validate_call < primary_secret_write < paper_secret_write
    assert 'put_secret "$PAPER_SECRET" "$PAPER_URL"' in script
    assert "put_secret_file" not in script
    assert 'atlas_customer_paper.${SUPABASE_PROJECT_REF}' in script
    assert 'db.${SUPABASE_PROJECT_REF}.supabase.co' not in script


def test_gcp_bootstrap_grants_runtime_and_preflight_only_required_secret_access():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    runtime_block = script.split(
        "# Cloud Run can read only its three explicitly referenced secret values.", 1
    )[1].split("# The read-only preflight identity", 1)[0]
    preflight_block = script.split(
        "# The read-only preflight identity may inspect the two DB URLs", 1
    )[1].split("\necho\n", 1)[0]
    grant_helper = _extract_shell_function(script, "grant_secret_accessor")
    verify_helper = _extract_shell_function(script, "verify_secret_accessor_binding")

    assert 'for secret_name in "$PRIMARY_SECRET" "$PAPER_SECRET" "$ANON_KEY_SECRET"; do' in runtime_block
    assert 'grant_secret_accessor "$secret_name" "$RUNTIME_SA"' in runtime_block
    assert 'for secret_name in "$PRIMARY_SECRET" "$PAPER_SECRET"; do' in preflight_block
    assert 'grant_secret_accessor "$secret_name" "$PREFLIGHT_SA"' in preflight_block
    assert '--member="serviceAccount:${principal}"' in grant_helper
    assert '--role="roles/secretmanager.secretAccessor"' in grant_helper
    assert 'gcloud secrets get-iam-policy "$secret_name"' in verify_helper
    assert 'iam_member = f"serviceAccount:{principal}"' in verify_helper
    assert 'iam_member in binding.get("members", [])' in verify_helper
    assert "binding.get(\"condition\")" in verify_helper
    assert "gcloud projects add-iam-policy-binding" not in grant_helper

    # Inspect every project-level IAM command in the complete script. Only the
    # reviewed Cloud Run deploy/viewer roles are allowed; secret-capable, basic,
    # custom, dynamically supplied, or whole-policy grants fail closed.
    _assert_project_iam_commands_are_allowlisted(script)
    assert 'gcloud secrets add-iam-policy-binding "$secret_name"' in grant_helper


def test_gcp_bootstrap_secret_access_repair_is_idempotent_and_never_reads_or_rotates_secrets():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    repair = _extract_shell_function(script, "repair_secret_access_only")
    dispatch = script.split(
        'if [[ "${1:-}" == "--repair-secret-access" ]]; then', 1
    )[1].split("fi", 1)[0]

    assert '--repair-secret-access' in repair
    assert 'gcloud projects describe "$PROJECT_ID"' in repair
    assert 'gcloud iam service-accounts describe "$RUNTIME_SA"' in repair
    assert 'gcloud iam service-accounts describe "$PREFLIGHT_SA"' in repair
    assert 'for secret_name in "$PRIMARY_SECRET" "$PAPER_SECRET" "$ANON_KEY_SECRET"; do' in repair
    assert 'grant_secret_accessor "$secret_name" "$RUNTIME_SA"' in repair
    assert 'for secret_name in "$PRIMARY_SECRET" "$PAPER_SECRET"; do' in repair
    assert 'grant_secret_accessor "$secret_name" "$PREFLIGHT_SA"' in repair
    assert "put_secret" not in repair
    assert "versions add" not in repair
    assert "versions access" not in repair
    assert "PAPER_URL_FILE" not in repair
    assert "repair_secret_access_only \"$@\"" in dispatch



@pytest.mark.parametrize(
    "unsafe_project_grant",
    [
        '--role="roles/secretmanager.secretAccessor"',
        '--role="roles/secretmanager.admin"',
        '--role="$PROJECT_WIDE_IAM_ROLE"',
    ],
)
def test_project_iam_guard_rejects_unreviewed_or_dynamic_roles(unsafe_project_grant: str):
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    unsafe = script.replace('--role="roles/run.admin"', unsafe_project_grant, 1)
    assert unsafe != script
    with pytest.raises(AssertionError):
        _assert_project_iam_commands_are_allowlisted(unsafe)


def test_project_iam_guard_rejects_whole_project_policy_replacement():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    unsafe = script.replace(
        'gcloud projects add-iam-policy-binding "$PROJECT_ID" \\',
        'gcloud projects set-iam-policy "$PROJECT_ID" policy.json \\',
        1,
    )
    assert unsafe != script
    with pytest.raises(AssertionError):
        _assert_project_iam_commands_are_allowlisted(unsafe)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (
            '--member="serviceAccount:${DEPLOY_SA}"',
            '--member="serviceAccount:unapproved@example.invalid"',
        ),
        (
            '--member="serviceAccount:${PREFLIGHT_SA}"',
            '--member="serviceAccount:unapproved@example.invalid"',
        ),
        (
            'gcloud projects add-iam-policy-binding "$PROJECT_ID" \\',
            'gcloud projects add-iam-policy-binding "unapproved-project" \\',
        ),
    ],
)
def test_project_iam_guard_rejects_unreviewed_project_targets_and_principals(
    original: str, replacement: str
):
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    unsafe = script.replace(original, replacement, 1)
    assert unsafe != script
    with pytest.raises(AssertionError):
        _assert_project_iam_commands_are_allowlisted(unsafe)


def test_project_iam_guard_detects_project_grants_wrapped_in_if_not():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    hidden_grant = (
        '\nif ! gcloud projects add-iam-policy-binding "$PROJECT_ID" \\\n'
        '  --member="serviceAccount:${DEPLOY_SA}" --role="roles/run.admin" --quiet\n'
        "then\n"
        '  echo "project binding failed"\n'
        "fi\n"
    )
    unsafe = script + hidden_grant
    assert len(_extract_project_iam_policy_commands(unsafe)) == 3
    with pytest.raises(AssertionError):
        _assert_project_iam_commands_are_allowlisted(unsafe)


def test_project_iam_guard_rejects_unexpected_additional_project_grants():
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    unsafe = script + (
        '\ngcloud projects add-iam-policy-binding "$PROJECT_ID" '
        '--member="allUsers" --role="roles/secretmanager.admin" --quiet\\n'
    )
    with pytest.raises(AssertionError):
        _assert_project_iam_commands_are_allowlisted(unsafe)


def _run_secret_access_repair_with_fake_gcloud(tmp_path: Path, iam_policy: dict):
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    helpers = chr(10).join(
        _extract_shell_function(script, name)
        for name in (
            "verify_secret_accessor_binding",
            "grant_secret_accessor",
            "repair_secret_access_only",
        )
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gcloud_log = tmp_path / "gcloud.log"
    stub = fake_bin / "gcloud"
    stub.write_text(
        r'''#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$GCLOUD_LOG"
case "$1 $2" in
  'projects describe') printf '%s' 350896810949 ;;
  'secrets get-iam-policy') printf '%s' "$IAM_POLICY_JSON" ;;
esac
''',
        encoding="utf-8",
    )
    os.chmod(stub, 0o755)
    env = os.environ.copy()
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
        "GCLOUD_LOG": str(gcloud_log),
        "IAM_POLICY_JSON": json.dumps(iam_policy),
        "PROJECT_ID": "atlas-staging-510915",
        "PROJECT_NUMBER": "350896810949",
        "RUNTIME_SA_ID": "atlas-staging-runtime",
        "PREFLIGHT_SA_ID": "atlas-staging-preflight",
        "DEPLOY_SA_ID": "atlas-staging-deploy",
        "RUNTIME_SA": "atlas-staging-runtime@atlas-staging-510915.iam.gserviceaccount.com",
        "PREFLIGHT_SA": "atlas-staging-preflight@atlas-staging-510915.iam.gserviceaccount.com",
        "PRIMARY_SECRET": "atlas-staging-primary-db-url",
        "PAPER_SECRET": "atlas-staging-customer-paper-db-url",
        "ANON_KEY_SECRET": "atlas-staging-supabase-anon-key",
    })
    completed = subprocess.run(
        ["bash", "-c", helpers + chr(10) + "repair_secret_access_only --repair-secret-access"],
        env=env, capture_output=True, text=True, check=False,
    )
    return completed, gcloud_log


def test_gcp_secret_access_repair_applies_exact_five_bindings_without_secret_io(tmp_path: Path):
    runtime = "serviceAccount:atlas-staging-runtime@atlas-staging-510915.iam.gserviceaccount.com"
    preflight = "serviceAccount:atlas-staging-preflight@atlas-staging-510915.iam.gserviceaccount.com"
    policy = {"bindings": [{
        "role": "roles/secretmanager.secretAccessor",
        "members": [runtime, preflight],
    }]}
    completed, gcloud_log = _run_secret_access_repair_with_fake_gcloud(tmp_path, policy)

    assert completed.returncode == 0, completed.stderr
    calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    grants = [line for line in calls if line.startswith("secrets add-iam-policy-binding ")]
    assert len(grants) == 5
    assert sum(runtime in line for line in grants) == 3
    assert sum(preflight in line for line in grants) == 2
    assert any("atlas-staging-primary-db-url" in line and runtime in line for line in grants)
    assert any("atlas-staging-customer-paper-db-url" in line and runtime in line for line in grants)
    assert any("atlas-staging-supabase-anon-key" in line and runtime in line for line in grants)
    assert not any("atlas-staging-supabase-anon-key" in line and preflight in line for line in grants)
    assert all("--project=atlas-staging-510915" in line for line in grants)
    assert all("--role=roles/secretmanager.secretAccessor" in line for line in grants)
    assert any("secrets get-iam-policy" in line for line in calls)
    assert not any("secrets versions" in line for line in calls)
    assert "PASS: runtime and preflight Secret Manager access" in completed.stdout


def test_gcp_secret_access_repair_fails_closed_on_conditional_accessor_binding(tmp_path: Path):
    runtime = "serviceAccount:atlas-staging-runtime@atlas-staging-510915.iam.gserviceaccount.com"
    preflight = "serviceAccount:atlas-staging-preflight@atlas-staging-510915.iam.gserviceaccount.com"
    policy = {"bindings": [{
        "role": "roles/secretmanager.secretAccessor",
        "members": [runtime, preflight],
        "condition": {"title": "temporary", "expression": "request.time < timestamp('2030-01-01T00:00:00Z')"},
    }]}
    completed, gcloud_log = _run_secret_access_repair_with_fake_gcloud(tmp_path, policy)

    assert completed.returncode != 0
    assert "missing unconditional Secret Accessor" in completed.stderr
    calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    assert sum(line.startswith("secrets add-iam-policy-binding ") for line in calls) == 1
    assert not any("secrets versions" in line for line in calls)

def test_provision_verifier_matches_all_twelve_current_schema_tables_and_policy_types():
    schema = Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8")
    expected_tables = {
        "accounts", "journals", "journal_lines", "orders", "fills", "order_events",
        "position_events", "equity_snapshots", "workspace_preferences", "identities",
        "market_bar_budgets", "market_bar_allocations",
    }
    actual_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS customer_paper\.(\w+)", schema))
    assert actual_tables == expected_tables
    for table in (
        "accounts", "journals", "journal_lines", "orders", "fills", "order_events",
        "position_events", "equity_snapshots", "workspace_preferences", "identities",
    ):
        assert f"ALTER TABLE customer_paper.{table} FORCE ROW LEVEL SECURITY" in schema
    assert "CREATE POLICY customer_paper_tenant" in schema
    assert "CREATE POLICY customer_paper_identity_owner" in schema
    assert "CREATE POLICY customer_paper_bar_budget_backend" in schema
    assert "current_setting(''app.customer_id''::text, true) AS current_setting" in schema
    assert "current_setting(''app.auth_user_id''::text, true) AS current_setting" in schema
    assert "START WITH 8100000000000000000" in schema
    assert "DO $atlas_paper_identity_range$" in schema
    identity_range_guard = schema.split("DO $atlas_paper_identity_range$", 1)[1].split(
        "$atlas_paper_identity_range$;", 1
    )[0]
    assert "IF to_regclass('customer_paper.identities') IS NULL THEN" in identity_range_guard
    assert identity_range_guard.index("to_regclass('customer_paper.identities')") < (
        identity_range_guard.index("MAX(customer_id)")
    )
    assert "GREATEST(" in identity_range_guard
    for table in (
        "accounts", "journals", "journal_lines", "orders", "fills",
        "order_events", "position_events", "equity_snapshots", "workspace_preferences",
    ):
        assert f"FROM customer_paper.{table}" in identity_range_guard
    assert "existing_max >= 8100000000000000000" in identity_range_guard

    assert "'market_bar_budgets','market_bar_allocations'" in VERIFY_SQL
    assert "policyname='customer_paper_tenant'" in VERIFY_SQL
    assert "policyname='customer_paper_identity_owner'" in VERIFY_SQL
    assert "policyname='customer_paper_bar_budget_backend'" in VERIFY_SQL
    source = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    assert "len(verification) != 14" in source
    assert '"twelve_paper_tables_only": table_count == "12" and expected_table_count == "12"' in source



def _extract_shell_function(script: str, name: str) -> str:
    match = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{\n.*?^\}}\n", script)
    assert match is not None, f"{name}() must be present for behavioral testing"
    return match.group(0)


def _extract_project_iam_policy_commands(script: str) -> list[str]:
    # Join shell continuations before scanning. Search inside each logical line,
    # not only at column zero: if ! gcloud projects ... is still an IAM mutation.
    logical_lines: list[str] = []
    pending: list[str] = []
    for physical_line in script.splitlines():
        stripped = physical_line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        continues = stripped.endswith("\\")
        pending.append(stripped[:-1].rstrip() if continues else stripped)
        if continues:
            continue
        logical_lines.append(" ".join(pending))
        pending = []
    assert not pending, "unterminated shell continuation in staging bootstrap"

    mutation = re.compile(
        r"(?<![A-Za-z0-9_./-])gcloud\s+projects\s+"
        r"(?:add-iam-policy-binding|set-iam-policy)\b"
    )
    commands: list[str] = []
    for logical_line in logical_lines:
        matches = list(mutation.finditer(logical_line))
        for index, match in enumerate(matches):
            # The only reviewed shell wrapper is if !; reject any other
            # prefix (for example sudo, env, command, or a compound list)
            # instead of silently overlooking the nested project mutation.
            prefix = logical_line[: match.start()].strip()
            assert prefix in {"", "if !"}, (
                f"unreviewed shell wrapper around project IAM mutation: {prefix!r}"
            )
            end = matches[index + 1].start() if index + 1 < len(matches) else len(logical_line)
            commands.append(logical_line[match.start() : end].strip())
    return commands


def _assert_project_iam_commands_are_allowlisted(script: str) -> None:
    # Lock the target project and service-account identities used by the
    # project-wide grants. All assignments must remain the reviewed literals.
    expected_assignments = {
        "PROJECT_ID": '"atlas-staging-510915"',
        "PROJECT_NUMBER": '"350896810949"',
        "DEPLOY_SA_ID": '"atlas-staging-deploy"',
        "PREFLIGHT_SA_ID": '"atlas-staging-preflight"',
        "DEPLOY_SA": '"${DEPLOY_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"',
        "PREFLIGHT_SA": '"${PREFLIGHT_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"',
    }
    for name, expected in expected_assignments.items():
        assignments = re.findall(
            rf"(?m)^\s*(?:(?:readonly|export|local)\s+)*{re.escape(name)}=(.*?)\s*$",
            script,
        )
        assert assignments and all(value.strip() == expected for value in assignments), (
            f"{name} must remain assigned only its reviewed staging value"
        )

    commands = _extract_project_iam_policy_commands(script)
    assert len(commands) == 2, (
        "unexpected project-wide IAM mutation; review it before adding it to the allowlist"
    )
    expected_members_by_role = {
        "roles/run.admin": "serviceAccount:${DEPLOY_SA}",
        "roles/run.viewer": "serviceAccount:${PREFLIGHT_SA}",
    }
    observed_roles: list[str] = []
    for command in commands:
        try:
            tokens = shlex.split(command, comments=True, posix=True)
        except ValueError as exc:
            raise AssertionError(f"malformed project-wide IAM command: {exc}") from exc
        assert tokens[:3] == ["gcloud", "projects", "add-iam-policy-binding"], (
            "project-wide set-iam-policy is forbidden"
        )
        assert len(tokens) == 7 and tokens[3] == "$PROJECT_ID", (
            "project-wide IAM mutation must target the exact configured staging project"
        )
        member_args = [token.removeprefix("--member=") for token in tokens[4:] if token.startswith("--member=")]
        role_args = [token.removeprefix("--role=") for token in tokens[4:] if token.startswith("--role=")]
        assert len(member_args) == 1, "project-wide IAM principal must be a single explicit value"
        assert len(role_args) == 1, "project-wide IAM role must be a single explicit value"
        role = role_args[0]
        assert role in expected_members_by_role, f"unreviewed project-wide IAM role: {role}"
        assert member_args[0] == expected_members_by_role[role], (
            f"{role} must be granted only to its reviewed staging service account"
        )
        assert set(tokens[4:]) == {
            f"--member={expected_members_by_role[role]}",
            f"--role={role}",
            "--quiet",
        }, "unexpected project-wide IAM option or argument"
        observed_roles.append(role)
    assert set(observed_roles) == set(expected_members_by_role)


def _run_paper_bootstrap_subset(
    tmp_path: Path,
    file_bytes: bytes,
    *,
    fail_paper_add: bool = False,
    primary_password: str = "primary-not-real",
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    validator = _extract_shell_function(script, "validate_paper_url_file")
    put_secret = _extract_shell_function(script, "put_secret")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gcloud_log = tmp_path / "gcloud.log"
    payload_dir = tmp_path / "payloads"
    payload_dir.mkdir()
    gcloud_stub = fake_bin / "gcloud"
    gcloud_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "printf '%s\\n' \"$*\" >> \"$GCLOUD_LOG\"\n"
        "if [[ \"$1\" == \"secrets\" && \"$2\" == \"versions\" && \"$3\" == \"add\" ]]; then\n"
        "  cat > \"$SECRET_PAYLOAD_DIR/$4\"\n"
        "  if [[ \"$4\" == \"$PAPER_SECRET\" && \"$GCLOUD_FAIL_PAPER_ADD\" == \"1\" ]]; then exit 9; fi\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    os.chmod(gcloud_stub, 0o755)

    url_file = tmp_path / "database-url"
    url_file.write_bytes(file_bytes)
    url_file.chmod(0o600)
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
            "GCLOUD_LOG": str(gcloud_log),
            "SECRET_PAYLOAD_DIR": str(payload_dir),
            "PROJECT_ID": "atlas-staging-510915",
            "GCLOUD_FAIL_PAPER_ADD": "1" if fail_paper_add else "0",
            "SUPABASE_PROJECT_REF": "abcdefghijklmnopqrst",
            "SUPABASE_DB_HOST": "aws-0-eu-west-1.pooler.supabase.com",
            "PAPER_URL_FILE": str(url_file),
            "PRIMARY_SECRET": "atlas-staging-primary-db-url",
            "PAPER_SECRET": "atlas-staging-customer-paper-db-url",
            "PRIMARY_PASSWORD": primary_password,
            "PRIMARY_URL": "postgresql+asyncpg://atlas_paper_reader.abcdefghijklmnopqrst:primary-not-real@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require",
        }
    )
    # This is the production order: validate/capture first, then mutate either DB secret.
    command = (
        "set -euo pipefail\n"
        + validator
        + "\n"
        + put_secret
        + "\n"
        + 'if ! PAPER_URL="$(validate_paper_url_file "$PAPER_URL_FILE")"; then exit 17; fi\n'
        + 'if [[ -z "$PAPER_URL" ]]; then exit 18; fi\n'
        + 'put_secret "$PRIMARY_SECRET" "$PRIMARY_URL"\n'
        + 'put_secret "$PAPER_SECRET" "$PAPER_URL"\n'
    )
    completed = subprocess.run(
        ["bash", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, gcloud_log, payload_dir


@pytest.mark.parametrize(
    "file_bytes",
    [
        b"",
        b"postgresql://user:pass@host/db\nextra\n",
        b"postgresql://user:pass@host/db\r\n",
        b"postgresql://user:pass@host/db\x00",
        b"\xff",
        b"not-a-database-url",
        b"postgresql://atlas_customer_paper.abcdefghijklmnopqrst:secret@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require",
        b"postgresql+asyncpg://atlas_customer_paper.wrongproject:secret@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require",
        b"postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:secret@wronghost.example:5432/postgres?ssl=require",
        b"postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:secret@aws-0-eu-west-1.pooler.supabase.com:6543/postgres?ssl=require",
        b"postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:secret@aws-0-eu-west-1.pooler.supabase.com:5432/other?ssl=require",
        b"postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:secret@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=disable",
        b"postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:bad%ZZescape@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require",
    ],
)
def test_gcp_paper_url_validation_fails_before_any_secret_manager_call(
    tmp_path: Path, file_bytes: bytes
):
    completed, gcloud_log, _ = _run_paper_bootstrap_subset(tmp_path, file_bytes)

    assert completed.returncode != 0
    assert not gcloud_log.exists() or gcloud_log.read_bytes() == b""


def test_gcp_paper_url_is_validated_before_primary_secret_is_touched(tmp_path: Path):
    script = Path("scripts/bootstrap_atlas_paper_staging_gcp.sh").read_text(encoding="utf-8")
    validate_call = script.index('PAPER_URL="$(validate_paper_url_file "$PAPER_URL_FILE")"')
    primary_secret_write = script.index('put_secret "$PRIMARY_SECRET" "$PRIMARY_URL"')
    paper_secret_write = script.index('put_secret "$PAPER_SECRET" "$PAPER_URL"')

    assert validate_call < primary_secret_write < paper_secret_write
    assert "put_secret_file" not in script


def test_gcp_paper_url_upload_is_exact_and_keeps_uri_out_of_gcloud_argv(tmp_path: Path):
    uri = (
        "postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:URI_SENTINEL_ONLY_ON_STDIN"
        "@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require"
    )
    completed, gcloud_log, payload_dir = _run_paper_bootstrap_subset(
        tmp_path, (uri + "\n").encode("utf-8")
    )

    assert completed.returncode == 0, completed.stderr
    assert (payload_dir / "atlas-staging-customer-paper-db-url").read_bytes() == uri.encode("utf-8")
    logged_args = gcloud_log.read_text(encoding="utf-8")
    assert "URI_SENTINEL_ONLY_ON_STDIN" not in logged_args
    assert "secrets describe atlas-staging-primary-db-url" in logged_args
    assert "secrets versions add atlas-staging-primary-db-url" in logged_args
    assert "secrets describe atlas-staging-customer-paper-db-url" in logged_args
    assert "secrets versions add atlas-staging-customer-paper-db-url" in logged_args


def test_gcp_paper_secret_upload_failure_returns_nonzero(tmp_path: Path):
    uri = (
        "postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:dummy"
        "@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require"
    )
    completed, _, _ = _run_paper_bootstrap_subset(
        tmp_path, uri.encode("utf-8"), fail_paper_add=True
    )

    assert completed.returncode != 0




def test_file_backed_bootstrap_rejects_matching_primary_password_before_secret_writes(
    tmp_path: Path,
):
    secret = "same-password-not-for-logs"
    uri = (
        "postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:"
        f"{quote(secret, safe='')}@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require"
    )
    result, gcloud_log, _ = _run_paper_bootstrap_subset(
        tmp_path, uri.encode("utf-8"), primary_password=secret
    )

    assert result.returncode != 0
    assert not gcloud_log.exists() or gcloud_log.read_bytes() == b""
    assert "different passwords" in result.stderr
    assert secret not in result.stdout + result.stderr


def test_file_backed_bootstrap_accepts_distinct_passwords_without_disclosing_them(
    tmp_path: Path,
):
    paper_password = "distinct-paper-secret"
    primary_password = "different-primary-secret"
    uri = (
        "postgresql+asyncpg://atlas_customer_paper.abcdefghijklmnopqrst:"
        f"{quote(paper_password, safe='')}@aws-0-eu-west-1.pooler.supabase.com:5432/postgres?ssl=require"
    )
    result, gcloud_log, payload_dir = _run_paper_bootstrap_subset(
        tmp_path, (uri + "\n").encode("utf-8"), primary_password=primary_password
    )

    assert result.returncode == 0, result.stderr
    assert (payload_dir / "atlas-staging-primary-db-url").exists()
    assert (payload_dir / "atlas-staging-customer-paper-db-url").read_bytes() == uri.encode("utf-8")
    logged_args = gcloud_log.read_text(encoding="utf-8")
    assert "secrets versions add atlas-staging-primary-db-url" in logged_args
    assert "secrets versions add atlas-staging-customer-paper-db-url" in logged_args
    assert "distinct credential" not in result.stdout + result.stderr
    assert paper_password not in result.stdout + result.stderr
    assert primary_password not in result.stdout + result.stderr



def test_provision_verifier_fails_closed_on_unsafe_privilege_observations():
    from scripts.provision_customer_paper_schema import _schema_verification_checks

    valid = [
        "12", "12", "10", "12", "9", "1", "2",
        "t", "t", "t", "6", "6", "t", "t",
    ]
    safe_checks = _schema_verification_checks(valid)
    assert safe_checks["paper_tables_allow_only_select_insert_and_preferences_update"] is True
    assert safe_checks["real_money_table_privileges_denied"] is True
    assert all(safe_checks.values())

    # The final SQL observation is false when any paper table has an
    # unexpected UPDATE/DELETE/MAINTAIN or is missing SELECT/INSERT.
    unsafe = list(valid)
    unsafe[-1] = "f"
    unsafe_checks = _schema_verification_checks(unsafe)
    assert unsafe_checks["paper_tables_allow_only_select_insert_and_preferences_update"] is False
    assert not all(unsafe_checks.values())

    unsafe_real_money = list(valid)
    unsafe_real_money[-2] = "f"
    real_money_checks = _schema_verification_checks(unsafe_real_money)
    assert real_money_checks["real_money_table_privileges_denied"] is False
    assert not all(real_money_checks.values())



@pytest.mark.postgres
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires the disposable PostgreSQL database provisioned by the mandatory CI gate",
)
def test_provisioner_privilege_query_detects_real_unsafe_table_grants():
    """Execute the real VERIFY_SQL, then prove a bad effective grant makes it fail."""
    import uuid
    import asyncpg

    from scripts.provision_customer_paper_schema import VERIFY_SQL

    dsn = os.environ["ATLAS_POSTGRES_URL"].replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"atlas_qodo_paper_{suffix}"
    role_name = f"atlas_qodo_role_{suffix}"
    tenant_tables = (
        "accounts", "journals", "journal_lines", "orders", "fills",
        "order_events", "position_events", "equity_snapshots",
        "workspace_preferences",
    )
    global_tables = ("market_bar_budgets", "market_bar_allocations")
    all_tables = (*tenant_tables, "identities", *global_tables)
    sequence_names = (
        "accounts_id_seq", "journal_lines_id_seq", "order_events_id_seq",
        "position_events_id_seq", "equity_snapshots_id_seq",
        "identities_customer_id_seq",
    )

    async def run():
        connection = await asyncpg.connect(dsn)
        transaction = connection.transaction()
        await transaction.start()
        try:
            # All catalog objects are transaction-local in effect: rollback removes
            # the test role/schema and restores the PUBLIC schema ACL afterwards.
            await connection.execute(
                f'CREATE ROLE "{role_name}" LOGIN NOINHERIT NOBYPASSRLS '
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
            )
            await connection.execute(f'CREATE SCHEMA "{schema_name}" AUTHORIZATION CURRENT_USER')
            await connection.execute(f'REVOKE ALL ON SCHEMA "{schema_name}" FROM PUBLIC')
            await connection.execute('REVOKE ALL ON SCHEMA public FROM PUBLIC')
            await connection.execute(f'GRANT USAGE ON SCHEMA "{schema_name}" TO "{role_name}"')

            for table in tenant_tables:
                await connection.execute(
                    f'CREATE TABLE "{schema_name}"."{table}" (customer_id bigint)'
                )
            await connection.execute(
                f'CREATE TABLE "{schema_name}".identities (auth_user_id uuid)'
            )
            for table in global_tables:
                await connection.execute(
                    f'CREATE TABLE "{schema_name}"."{table}" (id bigint)'
                )
            for sequence in sequence_names:
                await connection.execute(
                    f'CREATE SEQUENCE "{schema_name}"."{sequence}"'
                )

            for table in all_tables:
                await connection.execute(
                    f'ALTER TABLE "{schema_name}"."{table}" '
                    "ENABLE ROW LEVEL SECURITY"
                )
                await connection.execute(
                    f'ALTER TABLE "{schema_name}"."{table}" '
                    "FORCE ROW LEVEL SECURITY"
                )

            for table in tenant_tables:
                predicate = (
                    "(NULLIF(current_setting('app.customer_id', true), '')::bigint) "
                    "IS NOT NULL AND customer_id = "
                    "(NULLIF(current_setting('app.customer_id', true), '')::bigint)"
                )
                await connection.execute(
                    f'CREATE POLICY customer_paper_tenant ON "{schema_name}"."{table}" '
                    f'FOR ALL TO "{role_name}" USING ({predicate}) WITH CHECK ({predicate})'
                )
            identity_predicate = (
                "auth_user_id = "
                "(NULLIF(current_setting('app.auth_user_id', true), '')::uuid)"
            )
            await connection.execute(
                f'CREATE POLICY customer_paper_identity_owner ON "{schema_name}".identities '
                f'FOR ALL TO "{role_name}" USING ({identity_predicate}) '
                f'WITH CHECK ({identity_predicate})'
            )
            for table in global_tables:
                await connection.execute(
                    f'CREATE POLICY customer_paper_bar_budget_backend '
                    f'ON "{schema_name}"."{table}" FOR ALL TO "{role_name}" '
                    "USING (true) WITH CHECK (true)"
                )

            await connection.execute(
                f'GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA "{schema_name}" TO "{role_name}"'
            )
            await connection.execute(
                f'GRANT UPDATE ON "{schema_name}".workspace_preferences TO "{role_name}"'
            )
            await connection.execute(
                f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA "{schema_name}" TO "{role_name}"'
            )

            # Retarget only the schema and role identifiers in the production SQL.
            query = (
                VERIFY_SQL
                .replace("'customer_paper'", f"'{schema_name}'")
                .replace("customer_paper.", f"{schema_name}.")
                .replace("atlas_customer_paper", role_name)
            )
            safe_observation = (await connection.fetchval(query)).split("|")
            assert len(safe_observation) == 14
            assert safe_observation[-1].strip().lower() in {"t", "true"}

            # This is a real PostgreSQL ACL change, not a mocked result or a source
            # assertion. The same verifier must reject the missing SELECT grant.
            await connection.execute(
                f'REVOKE SELECT ON "{schema_name}".accounts FROM "{role_name}"'
            )
            unsafe_observation = (await connection.fetchval(query)).split("|")
            assert len(unsafe_observation) == 14
            assert unsafe_observation[-1].strip().lower() in {"f", "false"}
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(run())



def test_provision_verifier_rejects_incomplete_privilege_observations():
    from scripts.provision_customer_paper_schema import _schema_verification_checks

    with pytest.raises(RuntimeError, match="verification output was incomplete"):
        _schema_verification_checks(["12"] * 13)


def test_provision_verifier_allows_updates_only_on_workspace_preferences():
    provisioner = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    assert "len(verification) != 14" in provisioner
    assert '"paper_tables_allow_only_select_insert_and_preferences_update"' in provisioner
    assert "server_version_num" in provisioner
    assert ">= 170000" in provisioner
    assert "THEN has_table_privilege(\'atlas_customer_paper\',c.oid,\'MAINTAIN\')" in provisioner
    assert VERIFY_SQL.count("THEN has_table_privilege('atlas_customer_paper',c.oid,'MAINTAIN')") == 2
    public_check_start = VERIFY_SQL.index("n.nspname='public'")
    public_check_end = VERIFY_SQL.index(")::text ||", public_check_start)
    assert "MAINTAIN" in VERIFY_SQL[public_check_start:public_check_end]
    assert "CASE" in VERIFY_SQL
    assert "WHEN c.relkind='S'" in VERIFY_SQL
    assert "THEN has_sequence_privilege('atlas_customer_paper',c.oid,'USAGE')" in VERIFY_SQL
    forbidden = ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
    for privilege in forbidden:
        assert (
            f"has_table_privilege('atlas_customer_paper',c.oid,'{privilege}')"
            in VERIFY_SQL
        )
    assert "NOT has_table_privilege('atlas_customer_paper',c.oid,'SELECT')" in VERIFY_SQL
    assert "NOT has_table_privilege('atlas_customer_paper',c.oid,'INSERT')" in VERIFY_SQL
    assert "n.nspname='customer_paper' AND c.relkind IN ('r','p')" in VERIFY_SQL

def test_role_setup_preflights_database_grant_authority_before_generating_credentials():
    from scripts import provision_customer_paper_schema as provisioner

    assert "pg_has_role(current_user, target_db.datdba, 'USAGE')" in provisioner.ROLE_GRANT_AUTHORITY_SQL
    assert "operator_role.rolsuper" in provisioner.ROLE_GRANT_AUTHORITY_SQL
    assert "has_database_privilege(" in provisioner.ROLE_GRANT_AUTHORITY_SQL
    assert "'CONNECT WITH GRANT OPTION'" in provisioner.ROLE_GRANT_AUTHORITY_SQL
    source = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    setup_start = source.index("        if args.setup_role:")
    setup_end = source.index("        if not backup_ref:", setup_start)
    setup = source[setup_start:setup_end]
    assert setup.index("ROLE_GRANT_AUTHORITY_SQL") < setup.index(
        'output_path.write_text(connection_uri + "\\n", encoding="utf-8")'
    )
    assert setup.index("ROLE_GRANT_AUTHORITY_SQL") < setup.index(
        "role_sql = _role_setup_sql(password, create_role=not role_exists)"
    )

def test_customer_paper_preflight_excludes_dedicated_schema_only_when_database_is_shared():
    source = Path("app/customer_paper_ledger.py").read_text(encoding="utf-8")
    assert source.count("(NOT :same_database OR n.nspname <> 'customer_paper')") == 3
    query = source.split("primary_security_definer_rows", 1)[1].split(
        "for row in primary_security_definer_rows", 1
    )[0]
    assert "n.nspname <> 'customer_paper'" in query
    assert "p.proname <> 'verify_market_bar_capacity_guards'" in query
    assert "p.pronargs <> 0" in query
    assert "p.oid IS DISTINCT FROM to_regprocedure" not in query


def test_mandatory_postgres_workflow_covers_config_and_real_shared_primary_relations():
    workflow = Path(".github/workflows/ledger-concurrency-check.yml").read_text(encoding="utf-8")
    assert "      - 'app/config.py'" in workflow
    assert "GRANT CONNECT ON DATABASE atlas_test TO atlas_paper_app" in workflow
    assert "-d atlas_test" in workflow
    assert "-v paper_runtime_role=atlas_paper_app -f scripts/customer_paper_ledger_schema.sql" in workflow
    assert "ATLAS_PAPER_SHARED_PRIMARY_TEST_DATABASE_URL: postgresql+asyncpg://atlas:test_password@127.0.0.1:5432/atlas_test" in workflow
    assert "ATLAS_PAPER_TEST_DATABASE_URL: postgresql+asyncpg://atlas_paper_app:paper_test_password@127.0.0.1:5432/atlas_test" in workflow
    assert "pg-paper-shared.xml" in workflow

def test_customer_paper_trigger_functions_pin_search_path_and_account_key_is_not_duplicated():
    sql = Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8")

    function_end_markers = {
        "reject_mutation": "$paper_immutable$;",
        "assert_market_bar_capacity": "$paper_bar_capacity$;",
        "assert_balanced_journal": "$paper_balance$;",
        "assert_order_event_state": "$paper_event_state$;",
    }
    for function_name, end_marker in function_end_markers.items():
        start = sql.index(f"CREATE OR REPLACE FUNCTION customer_paper.{function_name}()")
        end = sql.index(end_marker, start) + len(end_marker)
        definition = sql[start:end]
        assert "SET search_path = pg_catalog, customer_paper" in definition, function_name

    # The named unique index is the canonical uniqueness mechanism. Drop the
    # equivalent table-declared unique constraint before creating/retaining it.
    constraint_drop = (
        "ALTER TABLE customer_paper.accounts "
        "DROP CONSTRAINT IF EXISTS accounts_customer_id_currency_account_code_key;"
    )
    index_create = (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_customer_paper_account_code"
    )
    assert constraint_drop in sql
    assert sql.index(constraint_drop) < sql.index(index_create)

    # The tenant GUC is statement-constant. The operator script builds the
    # policy with format() so it can bind the explicit runtime role and table name.
    # Verify the generated policy is still the exact scalar-subquery predicate.
    assert "CREATE POLICY customer_paper_tenant ON customer_paper.%I FOR ALL TO %I" in sql
    assert "USING (customer_id = (NULLIF((SELECT current_setting(''app.customer_id''::text, true)" in sql
    assert "WITH CHECK (customer_id = (NULLIF((SELECT current_setting(''app.customer_id''::text, true)" in sql
    assert "auth_user_id''::text, true)" in sql

    # Each child-side composite foreign key has a leading-column index.
    for index_name in (
        "ix_customer_paper_fills_order_customer",
        "ix_customer_paper_journal_lines_account_customer_currency",
        "ix_customer_paper_journal_lines_journal_customer",
        "ix_customer_paper_order_events_order_customer",
        "ix_customer_paper_position_events_fill_customer",
        "ix_customer_paper_position_events_reversal_fill_customer",
    ):
        assert f"CREATE INDEX IF NOT EXISTS {index_name}" in sql



@pytest.mark.postgres
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires the disposable PostgreSQL database provisioned by the mandatory CI gate",
)
def test_role_grant_preflight_accepts_delegated_connect_grant_option_only():
    """A non-owner CREATEROLE operator may proceed only with CONNECT grant authority."""
    import uuid

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from scripts.provision_customer_paper_schema import ROLE_GRANT_AUTHORITY_SQL

    async def run():
        engine = create_async_engine(os.environ["ATLAS_POSTGRES_URL"])
        suffix = uuid.uuid4().hex[:12]
        delegated_role = f"atlas_qodo_connect_grant_{suffix}"
        no_grant_role = f"atlas_qodo_connect_plain_{suffix}"
        try:
            async with engine.begin() as conn:
                database = str((await conn.execute(text("SELECT current_database()"))).scalar_one())
                database_ident = '"' + database.replace('"', '""') + '"'
                delegated_ident = '"' + delegated_role + '"'
                no_grant_ident = '"' + no_grant_role + '"'

                # Both operators can create roles but are not database owners and
                # do not inherit the database owner's role.
                await conn.execute(text(f"CREATE ROLE {delegated_ident} CREATEROLE"))
                await conn.execute(text(f"CREATE ROLE {no_grant_ident} CREATEROLE"))
                await conn.execute(text(
                    f"GRANT CONNECT ON DATABASE {database_ident} "
                    f"TO {delegated_ident} WITH GRANT OPTION"
                ))

                await conn.execute(text(f"SET ROLE {delegated_ident}"))
                delegated_authority = str(
                    (await conn.execute(text(ROLE_GRANT_AUTHORITY_SQL))).scalar_one()
                ).lower()
                await conn.execute(text("RESET ROLE"))

                await conn.execute(text(f"SET ROLE {no_grant_ident}"))
                ordinary_authority = str(
                    (await conn.execute(text(ROLE_GRANT_AUTHORITY_SQL))).scalar_one()
                ).lower()
                await conn.execute(text("RESET ROLE"))

                assert delegated_authority in {"true", "t"}
                assert ordinary_authority in {"false", "f"}

                # Remove the temporary database ACL dependency before dropping its grantee.
                await conn.execute(text(
                    f"REVOKE CONNECT ON DATABASE {database_ident} FROM {delegated_ident}"
                ))
                await conn.execute(text(f"DROP ROLE {delegated_ident}"))
                await conn.execute(text(f"DROP ROLE {no_grant_ident}"))
        finally:
            await engine.dispose()

    asyncio.run(run())

def test_auth_identity_migration_is_idempotent_after_operator_schema_provisioning():
    migration = Path(
        "supabase/migrations/20261202164456_atlas_customer_paper_auth_identities.sql"
    ).read_text(encoding="utf-8")
    schema = Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8")

    # The operator provisioner and Supabase migration must be safe in either
    # order. A pre-existing identity table can legitimately contain high-range
    # IDs, so the collision check applies only when the table is first created.
    assert "IF to_regclass('customer_paper.identities') IS NULL THEN" in migration
    assert "CREATE TABLE IF NOT EXISTS customer_paper.identities" in migration
    assert "CREATE TABLE IF NOT EXISTS customer_paper.identities" in schema
    assert "START WITH 8100000000000000000 INCREMENT BY 1" in migration
    assert "START WITH 8100000000000000000 INCREMENT BY 1" in schema

def test_supabase_paper_migration_bootstraps_schema_and_no_login_role_on_fresh_database():
    migration = Path(
        "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql"
    ).read_text(encoding="utf-8")

    assert "CREATE ROLE atlas_customer_paper NOLOGIN NOINHERIT NOBYPASSRLS" in migration
    assert "existing atlas_customer_paper role is not the reviewed least-privilege role" in migration
    assert "CREATE SCHEMA IF NOT EXISTS customer_paper" in migration
    for table in (
        "accounts", "journals", "journal_lines", "orders", "order_events",
        "fills", "position_events", "equity_snapshots", "workspace_preferences",
        "identities", "market_bar_budgets", "market_bar_allocations",
    ):
        assert f"CREATE TABLE IF NOT EXISTS customer_paper.{table}" in migration
    assert "CREATE OR REPLACE FUNCTION customer_paper.reject_mutation()" in migration
    assert "CREATE POLICY customer_paper_identity_owner" in migration
    assert "CREATE POLICY customer_paper_tenant" in migration
    assert "\\\\set " not in migration
    assert "current_setting('app.paper_runtime_role'" not in migration
    assert "COMMIT;" not in migration
    assert "CREATE ROLE atlas_customer_paper LOGIN" not in migration


def test_operator_can_activate_only_a_safe_migration_created_no_login_role():
    from scripts import provision_customer_paper_schema as provisioner

    source = Path("scripts/provision_customer_paper_schema.py").read_text(encoding="utf-8")
    assert "ROLE_LOGIN_SQL" in source
    assert "if paper_role_ok.strip().lower() not in" in source
    assert "if already_login:" in source
    assert "_role_acl_repair_sql()" in source
    assert "SCHEMA_EXISTS_SQL" in source
    assert 'if _psql(env, "-c", SCHEMA_EXISTS_SQL).strip().lower() in {"t", "true"}:' in source
    assert "_run_role_acl_repair(env, Path(temporary))" in source
    assert "No connection URI was written or rotated." in source
    assert "preserve its current password" in source
    assert "_role_setup_sql(password, create_role=not role_exists)" in source
    assert "ROLE_LOGIN_SQL" in provisioner.__dict__
    activate_sql = provisioner._role_setup_sql("dummy", create_role=False)
    assert "ALTER ROLE atlas_customer_paper LOGIN" in activate_sql
    assert "CREATE ROLE atlas_customer_paper" not in activate_sql
    activation_start = source.index("if role_exists and not already_login:")
    acl_repair = source.index("_run_role_acl_repair(env, Path(temporary))", activation_start)
    login_ddl = source.index("role_sql = _role_setup_sql(password, create_role=not role_exists)")
    assert acl_repair < login_ddl

def test_paper_identity_range_guard_includes_order_only_legacy_tenants():
    tenant_tables = (
        "accounts", "journals", "journal_lines", "orders", "fills",
        "order_events", "position_events", "equity_snapshots", "workspace_preferences",
    )
    sources = (
        Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8"),
        Path(
            "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql"
        ).read_text(encoding="utf-8"),
        Path(
            "supabase/migrations/20261202164456_atlas_customer_paper_auth_identities.sql"
        ).read_text(encoding="utf-8"),
    )
    for source in sources:
        assert "DO $atlas_paper_identity_range$" in source
        guard = source.split("DO $atlas_paper_identity_range$", 1)[1].split(
            "$atlas_paper_identity_range$;", 1
        )[0]
        assert "GREATEST(" in guard
        for table in tenant_tables:
            assert f"FROM customer_paper.{table}" in guard
        # This regression is specifically for a legacy orders-only tenant whose
        # ID is absent from accounts: it must still push the new identity sequence
        # start above that order's tenant ID.
        assert "FROM customer_paper.orders" in guard
        assert "existing_max >= 8100000000000000000" in guard

@pytest.mark.postgres
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires the disposable PostgreSQL database provisioned by the mandatory customer-paper CI gate",
)
@pytest.mark.parametrize(
    "schema_path",
    [
        "scripts/customer_paper_ledger_schema.sql",
        "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql",
    ],
)
def test_future_customer_paper_objects_do_not_grant_restricted_role_access(schema_path):
    """Execute owner-scoped production default-ACL revokes and inspect later objects."""
    import asyncio
    import uuid

    import asyncpg

    source = Path(schema_path).read_text(encoding="utf-8")
    default_acl_templates = {
        "tables": (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper "
            "REVOKE ALL ON TABLES FROM %I"
        ),
        "sequences": (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper "
            "REVOKE ALL ON SEQUENCES FROM %I"
        ),
        "functions": (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper "
            "REVOKE ALL ON FUNCTIONS FROM %I"
        ),
        "public_tables": (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper "
            "REVOKE ALL ON TABLES FROM PUBLIC"
        ),
        "public_sequences": (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper "
            "REVOKE ALL ON SEQUENCES FROM PUBLIC"
        ),
    }
    for template in default_acl_templates.values():
        assert template in source

    dsn = os.environ["ATLAS_POSTGRES_URL"].replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )
    suffix = uuid.uuid4().hex[:12]
    owner_role = f"atlas_acl_owner_{suffix}"
    restricted_role = f"atlas_acl_service_{suffix}"
    probe_role = f"atlas_acl_probe_{suffix}"
    schema_name = f"atlas_acl_{suffix}"
    quoted_schema = '"' + schema_name + '"'

    async def run():
        connection = await asyncpg.connect(dsn)
        transaction = connection.transaction()
        await transaction.start()
        try:
            await connection.execute(f'CREATE ROLE "{owner_role}" NOLOGIN')
            await connection.execute(f'CREATE ROLE "{restricted_role}" NOLOGIN')
            await connection.execute(f'CREATE ROLE "{probe_role}" NOLOGIN')
            await connection.execute(
                f'CREATE SCHEMA {quoted_schema} AUTHORIZATION "{owner_role}"'
            )
            await connection.execute(
                f'GRANT USAGE ON SCHEMA {quoted_schema} TO "{restricted_role}", "{probe_role}"'
            )

            # Reproduce the stale defaults the migration is designed to remove.
            await connection.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA {quoted_schema} '
                f'GRANT SELECT ON TABLES TO "{restricted_role}"'
            )
            await connection.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA {quoted_schema} '
                f'GRANT USAGE, SELECT ON SEQUENCES TO "{restricted_role}"'
            )
            await connection.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA {quoted_schema} '
                f'GRANT EXECUTE ON FUNCTIONS TO "{restricted_role}"'
            )
            await connection.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA {quoted_schema} '
                'GRANT SELECT ON TABLES TO PUBLIC'
            )
            await connection.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA {quoted_schema} '
                'GRANT USAGE, SELECT ON SEQUENCES TO PUBLIC'
            )

            # Materialize one object of each type before the repair to prove the
            # deliberately unsafe defaults are active in this isolated schema.
            await connection.execute(f'SET ROLE "{owner_role}"')
            await connection.execute(f"CREATE TABLE {quoted_schema}.before_acl(id bigint)")
            await connection.execute(f"CREATE SEQUENCE {quoted_schema}.before_acl_seq")
            await connection.execute(
                f"CREATE FUNCTION {quoted_schema}.before_acl_fn() RETURNS integer "
                "LANGUAGE sql IMMUTABLE AS 'SELECT 1'"
            )
            await connection.execute("RESET ROLE")
            assert await connection.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')",
                restricted_role, f"{schema_name}.before_acl"
            )
            assert await connection.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')",
                probe_role, f"{schema_name}.before_acl"
            )
            assert await connection.fetchval(
                "SELECT has_sequence_privilege($1, $2, 'USAGE')",
                restricted_role, f"{schema_name}.before_acl_seq"
            )
            assert await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_default_acl d
                    CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
                    WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = $1)
                      AND d.defaclnamespace = to_regnamespace($2)
                      AND d.defaclobjtype = 'f'
                      AND acl.grantee = (SELECT oid FROM pg_roles WHERE rolname = $3)
                      AND acl.privilege_type = 'EXECUTE'
                )
                """,
                owner_role, schema_name, restricted_role
            )

            # Execute the exact ALTER DEFAULT PRIVILEGES templates found in each
            # production schema path, retargeting only the disposable schema/roles.
            for key, template in default_acl_templates.items():
                rendered_template = template.replace("customer_paper", schema_name)
                if key.startswith("public_"):
                    statement = await connection.fetchval(
                        "SELECT format($1::text, $2::text)",
                        rendered_template, owner_role
                    )
                else:
                    statement = await connection.fetchval(
                        "SELECT format($1::text, $2::text, $3::text)",
                        rendered_template, owner_role, restricted_role
                    )
                await connection.execute(statement)

            # Objects created after the repair must not inherit the old service or
            # PUBLIC grants. Create them as the same owner that owns the schema.
            await connection.execute(f'SET ROLE "{owner_role}"')
            await connection.execute(f"CREATE TABLE {quoted_schema}.after_acl(id bigint)")
            await connection.execute(f"CREATE SEQUENCE {quoted_schema}.after_acl_seq")
            await connection.execute(
                f"CREATE FUNCTION {quoted_schema}.after_acl_fn() RETURNS integer "
                "LANGUAGE sql IMMUTABLE AS 'SELECT 1'"
            )
            await connection.execute("RESET ROLE")

            for grantee in (restricted_role, probe_role):
                assert not await connection.fetchval(
                    "SELECT has_table_privilege($1, $2, 'SELECT')",
                    grantee, f"{schema_name}.after_acl"
                )
            for grantee in (restricted_role, probe_role):
                assert not await connection.fetchval(
                    "SELECT has_sequence_privilege($1, $2, 'USAGE')",
                    grantee, f"{schema_name}.after_acl_seq"
                )
            assert not await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_default_acl d
                    CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
                    WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = $1)
                      AND d.defaclnamespace = to_regnamespace($2)
                      AND d.defaclobjtype = 'f'
                      AND acl.grantee = (SELECT oid FROM pg_roles WHERE rolname = $3)
                      AND acl.privilege_type = 'EXECUTE'
                )
                """,
                owner_role, schema_name, restricted_role
            )
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(run())


def test_existing_paper_identity_sequence_is_resynced_above_all_tenant_tables():
    sources = (
        Path("scripts/customer_paper_ledger_schema.sql").read_text(encoding="utf-8"),
        Path(
            "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql"
        ).read_text(encoding="utf-8"),
        Path(
            "supabase/migrations/20261202164456_atlas_customer_paper_auth_identities.sql"
        ).read_text(encoding="utf-8"),
    )
    tenant_tables = (
        "accounts", "journals", "journal_lines", "orders", "fills",
        "order_events", "position_events", "equity_snapshots", "workspace_preferences",
    )
    for source in sources:
        assert "DO $atlas_paper_identity_sequence_sync$" in source
        range_guard_end = source.index("$atlas_paper_identity_range$;")
        sync_start = source.index("DO $atlas_paper_identity_sequence_sync$")
        assert sync_start > range_guard_end, "sequence repair must execute outside the create-only collision guard"
        sync = source.split("DO $atlas_paper_identity_sequence_sync$", 1)[1].split(
            "$atlas_paper_identity_sequence_sync$;", 1
        )[0]
        assert "FROM customer_paper.identities" in sync
        assert "FROM customer_paper.identities_customer_id_seq" in sync
        assert "CASE WHEN is_called THEN last_value ELSE last_value - 1 END" in sync
        assert "LOCK TABLE customer_paper.identities IN ACCESS EXCLUSIVE MODE" in sync
        assert "NO FORCE ROW LEVEL SECURITY" in sync
        assert "FORCE ROW LEVEL SECURITY" in sync
        assert "caller_is_superuser" in sync
        assert "refusing an RLS-filtered tenant scan" in sync
        assert "LOCK TABLE customer_paper.accounts," in sync
        assert "PERFORM setval(" in sync
        assert "'customer_paper.identities_customer_id_seq'::regclass" in sync
        assert "next_customer_id" in sync
        assert "next_customer_id,\n        false" in sync
        assert "customer paper tenant ID space is exhausted" in sync
        for table in tenant_tables:
            assert f"FROM customer_paper.{table}" in sync

@pytest.mark.postgres
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires the disposable PostgreSQL database provisioned by the mandatory customer-paper CI gate",
)
@pytest.mark.parametrize(
    "schema_path",
    [
        "scripts/customer_paper_ledger_schema.sql",
        "supabase/migrations/20261202162954_atlas_customer_paper_equity_history_and_workspace_preferences.sql",
        "supabase/migrations/20261202164456_atlas_customer_paper_auth_identities.sql",
    ],
)
def test_identity_sequence_sync_executes_against_order_only_legacy_tenant(schema_path):
    """Execute production sequence repair twice as a non-BYPASSRLS owner under FORCE RLS."""
    import asyncio
    import uuid

    import asyncpg

    root = Path(__file__).resolve().parents[1]
    source = (root / schema_path).read_text(encoding="utf-8")
    marker = "DO $atlas_paper_identity_sequence_sync$"
    terminator = "$atlas_paper_identity_sequence_sync$;"
    assert source.count(marker) == 1
    sync_block = marker + source.split(marker, 1)[1].split(terminator, 1)[0] + terminator
    assert "LOCK TABLE customer_paper.identities IN ACCESS EXCLUSIVE MODE" in sync_block
    assert "NO FORCE ROW LEVEL SECURITY" in sync_block
    assert "FORCE ROW LEVEL SECURITY" in sync_block

    dsn = os.environ["ATLAS_POSTGRES_URL"].replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )
    schema_name = f"atlas_identity_sync_{uuid.uuid4().hex[:12]}"
    owner_role = f"atlas_seq_owner_{uuid.uuid4().hex[:12]}"
    runtime_role = f"atlas_seq_runtime_{uuid.uuid4().hex[:12]}"
    quoted_schema = '"' + schema_name + '"'
    sequence_regclass = f'"{schema_name}".identities_customer_id_seq'
    tenant_tables = (
        "accounts",
        "journals",
        "journal_lines",
        "orders",
        "fills",
        "order_events",
        "position_events",
        "equity_snapshots",
        "workspace_preferences",
    )
    all_tables = (*tenant_tables, "identities")

    async def run():
        connection = await asyncpg.connect(dsn)
        transaction = connection.transaction()
        await transaction.start()
        try:
            # The actual schema/table owner is deliberately neither superuser nor
            # BYPASSRLS. Runtime-only policies plus FORCE RLS hide legacy rows from
            # this owner unless the production sync correctly removes FORCE briefly.
            await connection.execute(
                f"CREATE ROLE {owner_role} NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS"
            )
            await connection.execute(
                f"CREATE ROLE {runtime_role} NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS"
            )
            await connection.execute(
                f"CREATE SCHEMA {quoted_schema} AUTHORIZATION {owner_role}"
            )
            await connection.execute(f"GRANT USAGE ON SCHEMA {quoted_schema} TO {runtime_role}")
            await connection.execute(f"SET ROLE {owner_role}")

            for table in tenant_tables:
                await connection.execute(
                    f"CREATE TABLE {quoted_schema}.\"{table}\" (customer_id bigint NOT NULL)"
                )
            await connection.execute(
                f"""
                CREATE TABLE {quoted_schema}.identities (
                    customer_id bigint GENERATED ALWAYS AS IDENTITY
                        (START WITH 8100000000000000000 INCREMENT BY 1) PRIMARY KEY,
                    auth_user_id uuid NOT NULL UNIQUE
                )
                """
            )
            for table in all_tables:
                await connection.execute(
                    f"ALTER TABLE {quoted_schema}.\"{table}\" ENABLE ROW LEVEL SECURITY"
                )
                await connection.execute(
                    f"ALTER TABLE {quoted_schema}.\"{table}\" FORCE ROW LEVEL SECURITY"
                )
                await connection.execute(
                    f"""
                    CREATE POLICY runtime_only ON {quoted_schema}.\"{table}\"
                    FOR ALL TO {runtime_role}
                    USING (false) WITH CHECK (false)
                    """
                )
            await connection.execute("RESET ROLE")

            role_flags = await connection.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = $1",
                owner_role,
            )
            assert role_flags is not None
            assert role_flags["rolsuper"] is False
            assert role_flags["rolbypassrls"] is False

            # An orders-only legacy tenant has no account row, while the existing
            # identity sequence is deliberately rewound below that tenant ID.
            legacy_customer_id = 8100000000000009000
            existing_identity_id = await connection.fetchval(
                f"INSERT INTO {quoted_schema}.identities(auth_user_id) "
                "VALUES ($1) RETURNING customer_id",
                uuid.uuid4(),
            )
            await connection.execute(
                f"INSERT INTO {quoted_schema}.orders(customer_id) VALUES ($1)",
                legacy_customer_id,
            )
            assert await connection.fetchval(
                f"SELECT count(*) FROM {quoted_schema}.accounts"
            ) == 0
            assert existing_identity_id < legacy_customer_id
            await connection.fetchval(
                f"SELECT setval('{sequence_regclass}'::regclass, "
                "8100000000000000000, false)"
            )

            # Retarget the production block's schema references and namespace
            # lookup, but leave its SQL logic unchanged.
            executable = (
                sync_block
                .replace("customer_paper.", f'"{schema_name}".')
                .replace("'customer_paper'", f"'{schema_name}'")
            )

            await connection.execute(f"SET ROLE {owner_role}")
            assert await connection.fetchval(
                f"SELECT count(*) FROM {quoted_schema}.orders"
            ) == 0, "FORCE RLS must hide the legacy order row from its non-bypass owner"
            await connection.execute(executable)
            assert await connection.fetchval(
                f"SELECT count(*) FROM {quoted_schema}.orders"
            ) == 0, "the sync must restore FORCE RLS after its privileged owner scan"
            assert await connection.fetchval(
                """
                SELECT count(*)
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = $1
                   AND c.relname = ANY($2::text[])
                   AND c.relforcerowsecurity
                """,
                schema_name,
                list(all_tables),
            ) == len(all_tables)
            await connection.execute("RESET ROLE")

            new_identity_id = await connection.fetchval(
                f"INSERT INTO {quoted_schema}.identities(auth_user_id) "
                "VALUES ($1) RETURNING customer_id",
                uuid.uuid4(),
            )
            assert new_identity_id > legacy_customer_id
            assert new_identity_id > existing_identity_id

            # A later schema re-run discovers another order-only legacy tenant.
            # The same production block must see it despite FORCE RLS and move
            # nextval above it without permanently relaxing any policy.
            second_legacy_customer_id = new_identity_id + 500
            await connection.execute(
                f"INSERT INTO {quoted_schema}.orders(customer_id) VALUES ($1)",
                second_legacy_customer_id,
            )
            await connection.execute(f"SET ROLE {owner_role}")
            assert await connection.fetchval(
                f"SELECT count(*) FROM {quoted_schema}.orders"
            ) == 0, "the second legacy row must also be hidden by FORCE RLS"
            await connection.execute(executable)
            assert await connection.fetchval(
                f"SELECT count(*) FROM {quoted_schema}.orders"
            ) == 0, "FORCE RLS must remain in place after the repeated repair"
            await connection.execute("RESET ROLE")

            rerun_identity_id = await connection.fetchval(
                f"INSERT INTO {quoted_schema}.identities(auth_user_id) "
                "VALUES ($1) RETURNING customer_id",
                uuid.uuid4(),
            )
            assert rerun_identity_id > second_legacy_customer_id
            assert rerun_identity_id > new_identity_id
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(run())
