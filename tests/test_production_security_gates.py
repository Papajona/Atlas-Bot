from pathlib import Path
import tomllib
import os
import subprocess
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _customer_profile_provision_jwt_verification_enabled(config_text: str) -> bool:
    config = tomllib.loads(config_text)
    functions = config.get("functions", {})
    if not isinstance(functions, dict):
        return False
    function_config = functions.get("customer-profile-provision", {})
    return (
        isinstance(function_config, dict)
        and function_config.get("verify_jwt") is True
    )


def test_android_release_never_uses_debug_keystore():
    src = (ROOT / "app" / "build.gradle.kts").read_text()
    release = src[src.index('release {'):]
    assert 'signingConfig = signingConfigs.getByName("debugConfig")' not in release
    assert "ATLAS_RELEASE_STORE_PASSWORD" in src
    assert "ATLAS_RELEASE_KEY_ALIAS" in src
    assert "ATLAS_RELEASE_KEY_PASSWORD" in src


def test_risk_telemetry_is_not_public():
    src = (ROOT / "app" / "main.py").read_text()
    start = src.index('@app.get("/api/risk-dashboard/metrics")')
    end = src.index('@app.websocket("/ws/risk-telemetry")', start)
    block = src[start:end]
    assert "authorization: str | None = Header(default=None)" in block
    assert "claims = await auth(x_admin_token, authorization)" in block
    assert 'await require_role(claims, "RISK_OFFICER")' in block


def test_risk_websocket_authenticates_before_accept():
    src = (ROOT / "app" / "main.py").read_text()
    start = src.index('@app.websocket("/ws/risk-telemetry")')
    block = src[start:src.index('@app.get("/api/trades")', start)]
    assert "authorization: str | None = Header(default=None)" in block
    assert 'authorization = authorization or websocket.headers.get("authorization")' in block
    assert "await auth(None, authorization)" in block
    assert 'await websocket.close(code=1008' in block
    assert "await websocket.accept()" in block


def test_android_risk_controls_require_authenticated_server_session():
    auth = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "auth" / "AdminAuthClient.kt").read_text()
    main = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "MainActivity.kt").read_text()
    risk = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "ui" / "RiskDashboard.kt").read_text()
    assert "/api/admin/auth/login" in auth
    assert "/api/admin/auth/mfa/challenge" in auth
    assert "/api/admin/auth/mfa/verify" in auth
    assert "/api/risk/kill" in auth
    assert "/api/risk/reset" in auth
    assert 'Authorization", "Bearer $bearer"' in auth
    assert "setKillSwitch(isHalted, token)" in main
    assert "accessToken: String? = null" in risk
    assert "WebSocketManager" in risk
    assert "fetchLiveRiskMetrics" not in risk
    assert "HttpURLConnection" not in risk


def test_android_risk_dashboard_has_no_fabricated_healthy_defaults():
    risk = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "ui" / "RiskDashboard.kt").read_text()
    assert "val equity: Double = 10000.0" not in risk
    assert "val currentDrawdownPct: Double = 4.30" not in risk
    assert "val sharpeRatio: Double = 1.84" not in risk
    assert "TRENDING LOW-VOL" not in risk
    assert 'streamType: String = "OFFLINE"' in risk
    assert "telemetryAvailable: Boolean = false" in risk


def test_worker_health_and_local_security_audit_are_wired():
    main = (ROOT / "app" / "main.py").read_text()
    audit = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "security" / "SecurityAuditLog.kt").read_text()
    activity = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "MainActivity.kt").read_text()
    risk = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "ui" / "RiskDashboard.kt").read_text()
    manager = (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "network" / "WebSocketManager.kt").read_text()
    assert "_worker_health_snapshot" in main
    assert "/api/risk-dashboard/worker-health" in main
    assert '"worker_health": worker_health' in main
    assert "AndroidKeyStore" in audit
    assert "AES/GCM/NoPadding" in audit
    assert "noBackupFilesDir" in audit
    assert "BIOMETRIC_AUTH_FAILED" in activity
    assert "RISK_KILL_SWITCH_CONFIRMED" in activity
    assert "worker_health_status" in risk
    assert "scheduleReconnect" in manager
    assert "initiateConnection(wsUrl, token)" in manager



def test_database_role_guard_fails_closed_for_rls_incompatible_or_privileged_roles():
    import pytest
    from app.rls_role_policy import require_rls_bypass_role

    with pytest.raises(RuntimeError, match="not authorized to bypass row-level security"):
        require_rls_bypass_role("atlas_app", is_superuser=False, bypass_rls=False)
    with pytest.raises(RuntimeError, match="not authorized to bypass row-level security"):
        require_rls_bypass_role("postgres", is_superuser=False, bypass_rls=True)
    with pytest.raises(RuntimeError, match="not authorized to bypass row-level security"):
        require_rls_bypass_role(
            "atlas_backend", is_superuser=False, bypass_rls=True, can_create_roles=True
        )
    with pytest.raises(RuntimeError, match="not authorized to bypass row-level security"):
        require_rls_bypass_role(
            "atlas_table_owner", is_superuser=False, bypass_rls=True, owned_public_table_count=57
        )


def test_database_role_guard_accepts_only_dedicated_non_owner_non_admin_bypass_role():
    from app.rls_role_policy import require_rls_bypass_role

    require_rls_bypass_role("atlas_backend", is_superuser=False, bypass_rls=True)

def test_database_role_guard_rejects_superuser_database_admin_and_reserved_service_roles():
    import pytest
    from app.rls_role_policy import require_rls_bypass_role

    invalid_roles = [
        {"role_name": "atlas_superuser", "is_superuser": True, "bypass_rls": True},
        {"role_name": "atlas_create_db", "is_superuser": False, "bypass_rls": True, "can_create_databases": True},
        {"role_name": "atlas_replication", "is_superuser": False, "bypass_rls": True, "can_replicate": True},
        {"role_name": "service_role", "is_superuser": False, "bypass_rls": True},
        {"role_name": "supabase_admin", "is_superuser": False, "bypass_rls": True},
        {"role_name": "atlas_inherited", "is_superuser": False, "bypass_rls": True, "role_membership_count": 1},
    ]
    for values in invalid_roles:
        role_name = values.pop("role_name")
        with pytest.raises(RuntimeError, match="not authorized to bypass row-level security"):
            require_rls_bypass_role(role_name, **values)




def test_rls_role_compatibility_guard_runs_before_database_initialization():
    src = (ROOT / "app" / "main.py").read_text()
    startup = (ROOT / "app" / "startup_guards.py").read_text(encoding="utf-8")
    assert "session_user AS login_role" in startup
    assert 'if str(row["login_role"]) != str(row["role_name"]):' in startup
    migration_check = src.index("await assert_database_migrations_current()")
    role_check = src.index("await assert_database_role_compatible_with_rls_lockdown()")
    database_init = src.index("await init_db()", role_check)
    assert migration_check < role_check < database_init


def test_public_schema_rls_guard_rejects_unprotected_or_empty_schema():
    import pytest
    from app.rls_role_policy import require_public_schema_rls_complete

    with pytest.raises(RuntimeError, match="RLS lockdown is incomplete"):
        require_public_schema_rls_complete(public_table_count=57, tables_without_rls=1)
    with pytest.raises(RuntimeError, match="RLS lockdown is incomplete"):
        require_public_schema_rls_complete(public_table_count=0, tables_without_rls=0)


def test_public_schema_rls_guard_accepts_all_tables_protected():
    from app.rls_role_policy import require_public_schema_rls_complete

    require_public_schema_rls_complete(public_table_count=57, tables_without_rls=0)

def test_production_deploy_wires_required_research_evidence_settings():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text()
    deploy = (ROOT / "deploy" / "cloud-run-deploy.sh").read_text()

    for name in (
        "RESEARCH_FEE_SOURCE",
        "RESEARCH_FEE_EVIDENCE_ID",
        "RESEARCH_MIN_DEFLATED_SHARPE",
    ):
        assert f"vars.{name}" in workflow
        assert f"${{{name}}}" in deploy
        assert f': "${{{name}:?' in deploy

    assert "threshold < 0.95" in deploy
    assert "@RESEARCH_FEE_SOURCE=" in deploy
    assert "@RESEARCH_FEE_EVIDENCE_ID=" in deploy
    assert "@RESEARCH_MIN_DEFLATED_SHARPE=" in deploy

def test_tron_ambiguous_deposit_uses_one_persistent_incident_without_reopening_resolved():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    funds = (ROOT / "app" / "customer_funds.py").read_text(encoding="utf-8")
    assert "TRON_DEPOSIT_IDENTITY_AMBIGUOUS:{wallet.id}:{txid}" in main
    assert "reopen_resolved=False" in main
    assert "async def record_ledger_incident(" in funds
    assert 'in {"RESOLVED", "CLOSED"}' in funds
    assert "row.resolved_at = None" in funds


def test_withdrawal_idempotency_key_is_payload_bound_and_sent_by_customer_ui():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    html = (ROOT / "app" / "templates" / "customer.html").read_text(encoding="utf-8")
    customer_js = (ROOT / "app" / "static" / "customer-dashboard.js").read_text(encoding="utf-8")
    html = html + customer_js
    start = main.index("async def customer_create_withdrawal(")
    end = main.index('@app.get("/api/customer/withdrawals")', start)
    block = main[start:end]
    assert 'alias="Idempotency-Key"' in block
    assert "keyed_request_id" in block
    assert "Idempotency-Key was already used for a different withdrawal payload" in block
    assert block.index("keyed_existing") < block.index("_parse_stepup_token(")
    assert "'Idempotency-Key':idemKey" in html
    assert "atlas_withdrawal_idem_payload" in html


def test_tron_broadcast_result_cannot_overwrite_terminal_or_unknown_outcomes():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    start = main.index("async def admin_record_tron_sweep_broadcast(")
    end = main.index('@app.post("/api/admin/custody/tron/sweeps/{sweep_id}/reconcile")', start)
    block = main[start:end]
    assert "terminal_sweep_states" in block
    assert 'sweep.status != "READY_FOR_SIGNER"' in block
    assert "A rejection cannot override a prior timeout or known transaction" in block
    assert 'stored_txid = str(sweep.transaction_id or "").strip().lower()' in block
    assert 'sweep.status == "SUBMITTED" and stored_txid == txid' in block
    assert 'func.lower(TronSweep.transaction_id) == txid' in block
    assert 'sweep.transaction_id = txid' in block


def test_production_deploy_requires_an_explicit_valid_administrator_bootstrap():
    deploy = (ROOT / "deploy" / "cloud-run-deploy.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    assert ': "${ADMIN_ROLE_ASSIGNMENTS:?' in deploy
    assert "at least one explicit ADMINISTRATOR assignment is required" in deploy
    assert "every bootstrap role assignment must be present in ADMIN_SUPABASE_USER_IDS" in deploy
    assert "@ADMIN_ROLE_ASSIGNMENTS=${ADMIN_ROLE_ASSIGNMENTS}" in deploy
    assert "ADMIN_ROLE_ASSIGNMENTS: ${{ secrets.ADMIN_ROLE_ASSIGNMENTS }}" in workflow

def test_production_deploy_requires_verified_signed_android_artifact_for_exact_commit():
    android = (ROOT / ".github" / "workflows" / "android-release.yml").read_text(encoding="utf-8")
    deploy = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in android
    assert "github.ref == 'refs/heads/main'" in android
    assert "ATLAS_RELEASE_CERT_SHA256" in android
    assert "atlas-release-apk" in android
    assert 'select(.name=="android-release")' in deploy
    assert "atlas-release-apk" in deploy
    assert "sha256sum --check atlas-release.sha256" in deploy
    assert "EXPECTED_CERT_SHA256" in deploy
    assert "EXPECTED_CERT_SHA256: ${{ secrets.ATLAS_RELEASE_CERT_SHA256 }}" in deploy
    assert "EXPECTED_CERT_SHA256: ${{ vars.ATLAS_RELEASE_CERT_SHA256 }}" not in deploy
    assert 'test "$package_name" = "com.atlas.trading"' in deploy

def test_production_deploy_requires_manual_exact_commit_native_ai_verification():
    deploy = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    start = deploy.index("require_native_ai_verification()")
    end = deploy.index("require_staging_identity_success()", start)
    gate = deploy[start:end]
    assert "--event workflow_dispatch" in gate
    assert '.event == "workflow_dispatch"' in gate
    assert 'select(.name == "Atlas Native AI offline verification (no provider calls)")' in gate
    assert '[ "$run_event" != "workflow_dispatch" ]' in gate
    assert '[ "$run_status" != "completed" ]' in gate
    assert '[ "$run_conclusion" != "success" ]' in gate
    assert '[ "$native_conclusion" != "success" ]' in gate


def test_deployment_independently_verifies_downloaded_apk_not_only_metadata():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    block_start = workflow.index("Download and independently verify selected Android artifact and backend origin")
    block_end = workflow.index("Authenticate to Google Cloud with GitHub OIDC", block_start)
    block = workflow[block_start:block_end]
    assert ' -name apksigner' in block
    assert ' -name aapt' in block
    assert 'verify --verbose --print-certs "$apk"' in block
    assert 'dump badging "$apk"' in block
    assert 'test "$actual_cert" = "$expected_cert"' in block
    assert 'test "$package_name" = "com.atlas.trading"' in block
    assert 'test "$metadata_package" = "$package_name"' in block
    assert 'test "$metadata_cert" = "$actual_cert"' in block
    assert 'test "$report_cert" = "$actual_cert"' in block
    assert 'expected certificate fingerprint must be 64 hex characters' in block


def test_deployment_selects_an_explicit_successful_signed_release_run_for_exact_sha():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    block_start = workflow.index("Require all release CI gates on this exact commit")
    block_end = workflow.index("Download and independently verify selected Android artifact and backend origin", block_start)
    block = workflow[block_start:block_end]
    assert "android_release_run_id:" in workflow
    assert 'android_run="$ANDROID_RELEASE_RUN_ID"' in block
    assert "run_sha" in block
    assert '"$run_sha" != "$GITHUB_SHA"' in block
    assert 'select(.name=="android-release")' in block
    assert 'if [ "$artifact_count" -ne 1 ]' in block
    assert "never select the first run by commit" in block
    assert "while IFS= read -r candidate" not in block


def test_staging_identity_preflight_is_manual_main_only_and_read_only():
    workflow = (ROOT / ".github" / "workflows" / "staging-identity-preflight.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    trigger_block = workflow.split("\npermissions:", 1)[0]
    assert "push:" not in trigger_block
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "environment: staging" in workflow
    assert "ATLAS_STAGING_SUPABASE_PROJECT_REF" in workflow
    assert "ATLAS_STAGING_DATABASE_SECRET" in workflow
    assert "ATLAS_STAGING_PAPER_DATABASE_SECRET" in workflow
    assert "ATLAS_STAGING_RUNTIME_DB_ROLE" in workflow
    assert "ATLAS_STAGING_PAPER_DB_ROLE" in workflow
    assert "gcloud secrets versions access latest" in workflow
    assert "db.{expected}.supabase.co" in workflow
    assert "current_user, session_user" in workflow
    assert "default_transaction_read_only=on" in workflow
    assert "no migration or write was executed" in workflow
    assert "alembic upgrade" not in workflow
    assert "app.paper_staging:app" in workflow
    assert "CUSTOMER_PAPER_DATABASE_URL" in workflow
    assert "ATLAS_STAGING_SUPABASE_ANON_KEY_SECRET" in workflow
    assert "service not found in the configured project/region" in workflow
    assert "roles/run.viewer" in workflow
    assert "raw output withheld" in workflow


def test_staging_identity_preflight_allows_same_project_and_checks_read_only_paper_runtime():
    workflow = (ROOT / ".github" / "workflows" / "staging-identity-preflight.yml").read_text(encoding="utf-8")
    assert "ATLAS_PRODUCTION_SUPABASE_PROJECT_REF" in workflow
    assert "STAGING_SUPABASE_PROJECT_REF" in workflow
    assert "same-project supported" in workflow
    assert 'if [[ "$STAGING_SUPABASE_PROJECT_REF" == "$PRODUCTION_SUPABASE_PROJECT_REF" ]]; then' in workflow
    assert '[[ "$STAGING_SUPABASE_PROJECT_REF" != "$PRODUCTION_SUPABASE_PROJECT_REF" ]]' not in workflow
    assert "ATLAS_STAGING_CLOUD_RUN_SERVICE" in workflow
    assert "ATLAS_STAGING_RUNTIME_SERVICE_ACCOUNT" in workflow
    assert '"gcloud", "run", "services", "describe"' in workflow
    assert "DATABASE_URL must reference the configured atlas_paper_reader secret" in workflow
    assert "CUSTOMER_PAPER_DATABASE_URL must reference the configured atlas_customer_paper secret" in workflow
    assert "SUPABASE_ANON_KEY must reference the configured Supabase publishable/anon key secret" in workflow
    assert "primary DB URL is not the configured read-only runtime role" in workflow
    assert "session_role != role" in workflow
    assert "primary runtime role has administrative privileges or cannot login" in workflow
    assert "must be NOINHERIT/BYPASSRLS, with no inherited roles or unsafe Supabase-managed membership" in workflow
    assert "grantor_role.rolname='supabase_admin'" in workflow
    assert "to_jsonb(m) ? 'inherit_option'" in workflow
    assert "to_jsonb(m) ? 'set_option'" in workflow
    assert "no migration or write was executed" in workflow
    assert "can read only app_state. customer_profiles access is not granted" in workflow
    assert "EXPECTED_ALEMBIC_HEAD" not in workflow
    assert "alembic upgrade" not in workflow


def test_staging_preflight_runtime_role_is_non_owner_and_non_admin():
    workflow = (ROOT / ".github" / "workflows" / "staging-identity-preflight.yml").read_text(encoding="utf-8")
    guard = (ROOT / "app" / "startup_guards.py").read_text(encoding="utf-8")
    assert "owned_tables" in workflow
    assert "c.relowner=r.oid" in workflow
    assert "if any(int(v) for v in (other_schema, unexpected_tables, public_sequences, callable_definers, owned_tables))" in workflow
    assert "c.relowner = r.oid" in guard
    assert "r.rolcreaterole AS can_create_roles" in guard
    assert "r.rolcreatedb AS can_create_databases" in guard
    assert "pg_auth_members AS membership" in guard
    assert 'role_membership_count=int(row["role_membership_count"])' in guard


def test_production_deploy_checks_database_role_before_any_deployment():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    check_start = workflow.index("Verify production database runtime role before deployment")
    deploy_start = workflow.index("Deploy immutable API release", check_start)
    block = workflow[check_start:deploy_start]
    assert 'gcloud secrets versions access "$SECRET_DATABASE_VERSION"' in block
    assert "default_transaction_read_only=on" in block
    assert "current_database(), current_user, session_user" in block
    assert "pg_auth_members" in block
    assert "BLOCKED: production runtime cannot use a reserved" in block
    assert "BLOCKED: production runtime role must own no public tables and inherit no other roles" in block
    assert 'print("BLOCKED: read-only production database role check failed; database output withheld")' in block
    assert 'db_url_file="$RUNNER_TEMP/atlas-production-db-url"' in block
    assert "trap 'rm -f \"$db_url_file\"' EXIT" in block

def test_production_deploy_requires_successful_staging_identity_job_for_exact_main_commit():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    assert "require_staging_identity_success" in workflow
    assert 'require_success "staging-identity-preflight.yml" "Supabase staging identity preflight"' not in workflow
    assert '--workflow "staging-identity-preflight.yml"' in workflow
    assert '--commit "$GITHUB_SHA"' in workflow
    assert 'select(.headBranch == "main")' in workflow
    assert 'select(.name == "verify-staging-identity")][0].conclusion // "missing"' in workflow
    assert '[ "$job_conclusion" != "success" ]' in workflow


def test_production_startup_smoke_uses_non_admin_runtime_role_fixture():
    workflow = (ROOT / ".github" / "workflows" / "production-verification.yml").read_text(encoding="utf-8")
    fixture_start = workflow.index("Create disposable least-privilege runtime-role fixture")
    smoke_start = workflow.index("Production startup smoke test", fixture_start)
    block = workflow[fixture_start:smoke_start]
    assert "CREATE ROLE atlas_runtime LOGIN" in block
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS" in block
    assert "GRANT SELECT, INSERT, UPDATE, DELETE" in block
    assert "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES" in block
    smoke_end = workflow.index("Full regression suite in safe mode", smoke_start)
    smoke = workflow[smoke_start:smoke_end]
    assert "DATABASE_URL: postgresql+asyncpg://atlas_runtime:" in smoke
    assert "postgresql+asyncpg://atlas:verification_password" not in smoke


def test_production_verification_runs_native_ai_offline_without_credentials():
    workflow = (ROOT / ".github" / "workflows" / "production-verification.yml").read_text(encoding="utf-8")
    start = workflow.index("Atlas Native AI offline verification (no provider calls)")
    end = workflow.index("Production-oriented static and security gates", start)
    step = workflow[start:end]
    assert "id: native_ai_verification" in step
    assert "python -m scripts.check_native_ai" in step
    assert "GEMINI_API_KEY" not in step
    assert "GROQ_API_KEY" not in step
    assert "CEREBRAS_API_KEY" not in step
    assert "continue-on-error: true" not in step


def test_supabase_future_default_grants_are_opt_in():
    migration = (
        ROOT / "alembic" / "versions" / "0053_supabase_public_default_acl_lockdown.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0053_supabase_public_default_acl_lockdown"' in migration
    assert 'down_revision = "0052_schema_metadata_reconciliation"' in migration
    assert (
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE ALL PRIVILEGES ON TABLES FROM service_role"
    ) in migration
    assert (
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE ALL PRIVILEGES ON SEQUENCES FROM service_role"
    ) in migration
    assert (
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "REVOKE EXECUTE ON FUNCTIONS FROM service_role"
    ) in migration
    # Existing-object grants must be left intact; only defaults for future objects change.
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES" not in migration
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES" not in migration

    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "alembic upgrade 0053_supabase_public_default_acl_lockdown" in workflow
    assert "migration unexpectedly removed service_role access from an existing table" in workflow
    assert "has_table_privilege('service_role', 'public.atlas_default_acl_probe', 'SELECT')" in workflow

def test_supabase_service_role_existing_public_grants_are_restricted():
    migration = (
        ROOT / "alembic" / "versions" / "0067_service_role_customer_profiles_acl.py"
    ).read_text(encoding="utf-8")
    assert 'revision = "0067_service_role_customer_profiles_acl"' in migration
    assert 'down_revision = "0066_pin_research_trigger_path"' in migration
    assert "GRANT SELECT, INSERT ON TABLE public.customer_profiles TO service_role" in migration
    assert "GRANT USAGE, SELECT ON SEQUENCE public.customer_profiles_id_seq TO service_role" in migration
    assert "GRANT UPDATE" not in migration
    assert "c.relowner = migration_role_oid" in migration
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public" not in migration
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public" not in migration
    assert "FROM pg_default_acl" in migration
    assert "aclexplode(defaults.defaclacl)" in migration
    assert "acl.grantee IN (service_role_oid, 0)" in migration
    assert "COALESCE(grantee_role.rolname, 'PUBLIC')" in migration
    assert "0067 refuses to continue" in migration
    assert "current_setting('server_version_num')::integer >= 170000" in migration
    assert "EXECUTE $atlas_service_role_maintain_check$" in migration


def test_paper_staging_deployment_is_restricted_and_keeps_risk_features_off():
    deploy = (ROOT / ".github" / "workflows" / "staging-paper-deploy.yml").read_text(encoding="utf-8")
    preflight = (ROOT / ".github" / "workflows" / "staging-identity-preflight.yml").read_text(encoding="utf-8")
    paper_app = (ROOT / "app" / "paper_staging.py").read_text(encoding="utf-8")
    assert "github.ref == 'refs/heads/main'" in deploy
    assert "ATLAS_ASGI_APP=app.paper_staging:app" in deploy
    for name, value in (
        ("PAPER_TRADING", "true"),
        ("LIVE_TRADING_ENABLED", "false"),
        ("CUSTOMER_LIVE_TRADING_ENABLED", "false"),
        ("PAYOUT_LIVE_ENABLED", "false"),
        ("BROKER_SANDBOX", "true"),
        ("USDT_TRON_ENABLED", "false"),
        ("USDT_TRON_SWEEP_ENABLED", "false"),
        ("DERIV_LIVE_ENABLED", "false"),
        ("CUSTOMER_PAPER_LEDGER_ENABLED", "true"),
        ("CUSTOMER_PAPER_SHARED_DATABASE_ENABLED", "true"),
        ("CUSTOMER_TOTP_REQUIRED", "true"),
        ("ADAPTIVE_AI_ENABLED", "false"),
    ):
        assert f"{name}={value}" in deploy
        assert f'"{name}": "{value}"' in preflight
    assert "atlas-staging-primary-db-url" not in deploy
    assert "atlas-staging-customer-paper-db-url" not in deploy
    assert "atlas-staging-supabase-anon-key" not in deploy
    assert "set-secrets" in deploy
    assert "current_setting('transaction_read_only')" in paper_app
    assert 'app.middleware("http")(api_rate_limit)' in paper_app
    assert '"transaction_read_only"] or "").lower() not in {"on", "true", "t"}' in paper_app
    assert "Paper profile must be provisioned after email confirmation and authenticator verification" in paper_app
    assert "app.main:app" not in deploy



def test_staging_deployment_keeps_inflight_runs_alive_and_rechecks_sha_before_deploy():
    deploy = (ROOT / ".github" / "workflows" / "staging-paper-deploy.yml").read_text(encoding="utf-8")
    # Do not cancel a parent run while its dispatched identity/acceptance children
    # are still working. The parent polls main and exits stale before any mutation.
    assert "cancel-in-progress: false" in deploy
    assert "Keep the parent run alive" in deploy
    assert "gate_wait_seconds=7200" in deploy
    assert 'cat > "$RUNNER_TEMP/atlas-gh-retry.sh"' in deploy
    assert 'echo "ATLAS_GH_RETRY_HELPER=$RUNNER_TEMP/atlas-gh-retry.sh" >> "$GITHUB_ENV"' in deploy
    assert deploy.count('source "$ATLAS_GH_RETRY_HELPER"') == 3
    assert "max_attempts=6" in deploy
    assert "HTTP (429|5[0-9][0-9])" in deploy
    assert "gh_retry run list" in deploy
    assert "gh_retry run view" in deploy
    assert "gh api " not in deploy
    assert "gh run list " not in deploy
    assert "gh run view " not in deploy

    deploy_step = deploy.split(
        "      - name: Deploy restricted paper-only Cloud Run service", 1
    )[1].split("\n      - name:", 1)[0]
    guard = deploy_step.index('current_main_sha="$(gh_retry api')
    comparison = deploy_step.index("scripts/verify_staging_dispatch.py main-sha", guard)
    image = deploy_step.index('IMAGE="$(cat "$RUNNER_TEMP/atlas-paper-staging-image")', comparison)
    mutation = deploy_step.index('gcloud run deploy "$STAGING_SERVICE"', image)
    assert guard < comparison < image < mutation

    post_deploy_guard = deploy.split(
        "      - name: Dispatch and require read-only staging identity preflight on this exact commit", 1
    )[1].split("\n      - name:", 1)[0]
    assert 'current_main_sha="$(gh_retry api' in post_deploy_guard
    assert "scripts/verify_staging_dispatch.py main-sha" in post_deploy_guard
    assert "scripts/verify_staging_dispatch.py workflow-run" in post_deploy_guard

def test_staging_deployment_runs_for_every_main_push_and_waits_for_exact_commit_gates():
    deploy = (ROOT / ".github" / "workflows" / "staging-paper-deploy.yml").read_text(encoding="utf-8")
    trigger_header = deploy.split("\npermissions:", 1)[0]
    job = deploy.split("  deploy-paper-staging:", 1)[1].split("\n    steps:", 1)[0]

    assert "workflow_dispatch:" in trigger_header
    assert "push:" in trigger_header
    assert "branches:\n      - main" in trigger_header
    assert "workflow_run:" not in trigger_header
    assert "github.event_name == 'push' || github.event_name == 'workflow_dispatch'" in job
    assert "atlas-paper-staging-deploy-once-20261023" not in deploy
    assert "github.ref == 'refs/heads/main'" in job
    assert "Wait for required CI gates to pass on this exact commit" in deploy
    assert '--commit "$GITHUB_SHA"' in deploy
    assert "verification_event" in deploy
    assert '.event == "workflow_dispatch"' in deploy
    assert '.event == "push"' in deploy
    assert 'Atlas Native AI offline verification (no provider calls)' in deploy

    preflight_step = deploy.split(
        "      - name: Dispatch and require read-only staging identity preflight on this exact commit", 1
    )[1].split("\n      - name:", 1)[0]
    acceptance_step = deploy.split(
        "      - name: Dispatch and require customer-paper acceptance on this exact deployment", 1
    )[1].split("\n      - name:", 1)[0]
    assert "scripts/verify_staging_dispatch.py workflow-run" in preflight_step
    assert "scripts/verify_staging_dispatch.py workflow-run" in acceptance_step
    for required_workflow in ("ci.yml", "ledger-concurrency-check.yml", "production-verification.yml"):
        assert f'"{required_workflow}"' in deploy
    assert "gh workflow run staging-identity-preflight.yml" in deploy
    assert '-f "request_id=$request_id"' in deploy
    assert 'gh_retry run view "$preflight_run_id"' in deploy
    assert "Dispatch and require customer-paper acceptance on this exact deployment" in deploy
    assert "gh workflow run customer-paper-staging-acceptance.yml" in deploy
    assert '-f "target_sha=$GITHUB_SHA"' in deploy
    assert '-f "deployment_run_id=$GITHUB_RUN_ID"' in deploy
    assert '-f "deployment_run_attempt=$GITHUB_RUN_ATTEMPT"' in deploy
    assert '-f "dispatch_id=$dispatch_id"' in deploy
    assert 'secrets.token_hex(16)' in deploy
    assert 'acceptance_wait_seconds=5400' in deploy
    assert 'acceptance_poll_interval_seconds=30' in deploy
    assert 'timeout-minutes: 300' in deploy
    assert 'gh_retry run view "$acceptance_run_id"' in deploy
    assert "PASS: customer-paper acceptance run" in deploy
    acceptance_dispatch = deploy.split(
        "      - name: Dispatch and require customer-paper acceptance on this exact deployment", 1
    )[1]
    assert not any(line.endswith(chr(92) * 2) for line in acceptance_dispatch.splitlines())
    assert 'dispatch_url="$(grep -Eo "https://github[.]com/${GITHUB_REPOSITORY}/actions/runs/[0-9]+"' in deploy
    assert 'preflight_run_id="${dispatch_url##*/}"' in deploy
    assert 'acceptance_run_url="$(grep -Eo "https://github[.]com/${GITHUB_REPOSITORY}/actions/runs/[0-9]+"' in deploy
    assert 'acceptance_run_id="${acceptance_run_url##*/}"' in deploy
    assert "select(.displayTitle == $expected)" not in deploy
    assert "uniquely correlated staging preflight run was not observed" not in deploy
    assert "main advanced during staging preflight" in deploy
    gate_wait = deploy.split(
        "      - name: Wait for required CI gates to pass on this exact commit", 1
    )[1].split("      - name: Validate staging inputs", 1)[0]
    assert "gate_wait_seconds=7200" in gate_wait
    assert "gate_poll_interval_seconds=30" in gate_wait
    assert "while true; do" in gate_wait
    assert 'sleep "$gate_poll_interval_seconds"' in gate_wait
    assert "id: wait-required-gates" in deploy
    assert 'if [[ "$current_main_sha" != "$GITHUB_SHA" ]]' in gate_wait
    assert 'echo "stale=true" >> "$GITHUB_OUTPUT"' in gate_wait
    assert gate_wait.index("current_main_sha=") < gate_wait.index("run_json=")
    for downstream_step in (
        "Validate staging inputs",
        "Checkout exact main commit",
        "Authenticate to Google Cloud with main-only workload identity",
        "Set up Google Cloud SDK",
        "Build and push exact commit image to Artifact Registry",
        "Deploy restricted paper-only Cloud Run service",
        "Dispatch and require read-only staging identity preflight on this exact commit",
        "Dispatch and require customer-paper acceptance on this exact deployment",
    ):
        step = deploy.split(f"      - name: {downstream_step}", 1)[1].split("\n      - name:", 1)[0]
        assert "steps.wait-required-gates.outputs.stale != 'true'" in step, downstream_step
    diagnostic_step = deploy.split(
        "      - name: Capture Cloud Run startup diagnostics after deployment failure", 1
    )[1].split("\n      - name:", 1)[0]
    assert "failure() && steps.wait-required-gates.outputs.stale != 'true'" in diagnostic_step
    deploy_step = deploy.index("      - name: Deploy restricted paper-only Cloud Run service")
    freshness_guard = deploy.index(
        'if ! python3 scripts/verify_staging_dispatch.py main-sha', deploy_step
    )
    cloud_run_change = deploy.index('gcloud run deploy "$STAGING_SERVICE"', deploy_step)
    assert freshness_guard < cloud_run_change
    assert 'GH_TOKEN: ${{ github.token }}' in deploy[deploy_step:cloud_run_change]
    assert "timeout-minutes: 300" in deploy
    assert "actions: write" in deploy


def _load_workflow(name: str) -> dict:
    loaded = yaml.safe_load(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    )
    assert isinstance(loaded, dict), f"{name} is not a YAML mapping"
    return loaded


def test_staging_workflows_are_valid_yaml_with_the_expected_named_jobs():
    deploy = _load_workflow("staging-paper-deploy.yml")
    preflight = _load_workflow("staging-identity-preflight.yml")
    acceptance = _load_workflow("customer-paper-staging-acceptance.yml")
    assert "deploy-paper-staging" in deploy["jobs"], "paper staging deploy job missing"
    assert "verify-staging-identity" in preflight["jobs"], "staging identity preflight job missing"
    assert "customer-paper-acceptance" in acceptance["jobs"], "customer paper acceptance job missing"

def test_paper_reader_provisioning_is_no_write_and_no_public_schema_create():
    sql = (ROOT / "scripts" / "provision_atlas_paper_reader.sql").read_text(encoding="utf-8")
    assert "CREATE ROLE atlas_paper_reader" in sql
    assert "LOGIN NOINHERIT BYPASSRLS" in sql
    assert "GRANT SELECT ON TABLE public.app_state" in sql
    assert "GRANT SELECT ON TABLE public.customer_profiles" not in sql
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_paper_reader" in sql
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_paper_reader" in sql
    assert "REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_paper_reader" in sql
    assert "has_table_privilege('atlas_paper_reader', 'public.customer_profiles', 'SELECT')" in sql
    assert "has_any_column_privilege('atlas_paper_reader', 'public.customer_profiles', 'SELECT')" in sql
    assert "existing atlas_paper_reader has role memberships" in sql
    assert "ALTER ROLE atlas_paper_reader SET default_transaction_read_only = on" in sql
    assert "GRANT INSERT" not in sql
    assert "GRANT UPDATE" not in sql
    assert "GRANT DELETE" not in sql



def test_staging_identity_preflight_is_dispatched_after_paper_service_deployment():
    workflow = (ROOT / ".github" / "workflows" / "staging-identity-preflight.yml").read_text(encoding="utf-8")
    trigger_header = workflow.split("\npermissions:", 1)[0]
    assert "workflow_dispatch:" in trigger_header
    assert "\n  push:" not in trigger_header
    assert "verify-staging-identity:" in workflow
    deploy = (ROOT / ".github" / "workflows" / "staging-paper-deploy.yml").read_text(encoding="utf-8")
    assert "gh workflow run staging-identity-preflight.yml" in deploy
    assert deploy.index("Deploy restricted paper-only Cloud Run service") < deploy.index("Dispatch and require read-only staging identity preflight")


def _run_production_staging_job_gate(tmp_path: Path, job_conclusion: str):
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    start = workflow.index("          require_staging_identity_success() {")
    end = workflow.index("\n          require_staging_identity_success\n", start)
    shell_source = workflow[start:end + len("\n          require_staging_identity_success")]
    assert start >= 0 and end >= 0, "production workflow must expose the exact staging job gate"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gh = fake_bin / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "if [[ \"$2\" == \"list\" ]]; then echo 123; exit 0; fi\n"
        "if [[ \"$2\" == \"view\" ]]; then\n"
        "  if [[ \"$*\" == *\"--json status\"* ]]; then echo completed; exit 0; fi\n"
        "  if [[ \"$*\" == *\"--json conclusion\"* ]]; then echo success; exit 0; fi\n"
        "  if [[ \"$*\" == *\"--json jobs\"* ]]; then echo \"$STAGING_JOB_CONCLUSION\"; exit 0; fi\n"
        "fi\n"
        "echo unexpected-gh-invocation >&2\n"
        "exit 70\n",
        encoding="utf-8",
    )
    gh.chmod(0o700)
    shell_block = "\n".join(
        line[10:] if line.startswith("          ") else line
        for line in shell_source.splitlines()
    )
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + shell_block],
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "GITHUB_REPOSITORY": "Papajona/Atlas-Bot",
            "GITHUB_SHA": "f" * 40,
            "STAGING_JOB_CONCLUSION": job_conclusion,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result


def test_production_staging_gate_rejects_successful_workflow_with_skipped_job(tmp_path: Path):
    result = _run_production_staging_job_gate(tmp_path, "skipped")

    assert result.returncode != 0
    assert "requires verify-staging-identity to succeed" in result.stdout


def test_production_staging_gate_accepts_successful_exact_commit_job(tmp_path: Path):
    result = _run_production_staging_job_gate(tmp_path, "success")

    assert result.returncode == 0, result.stderr
    assert "verify-staging-identity succeeded" in result.stdout


def test_production_deploy_workflow_is_valid_yaml_with_unique_named_steps():
    workflow = _load_workflow("production-deploy.yml")
    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
    ]
    names = [step["name"] for step in steps if isinstance(step, dict) and step.get("name")]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert not duplicates, f"duplicate production deployment step names: {', '.join(duplicates)}"
    assert "Require all release CI gates on this exact commit" in names, "exact staging identity job gate missing"



def test_audit_delivery_outbox_grants_only_qualifying_backend_runtime_roles():
    migration = (
        ROOT / "alembic" / "versions" / "0056_audit_log_external_delivery.py"
    ).read_text(encoding="utf-8")

    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "FROM PUBLIC" in migration
    assert "ARRAY['anon', 'authenticated']" in migration
    assert "WHERE r.rolcanlogin AND r.rolbypassrls" in migration
    assert "AND NOT r.rolsuper" in migration
    assert "AND NOT r.rolcreaterole" in migration
    assert "AND NOT r.rolcreatedb" in migration
    assert "AND NOT r.rolreplication" in migration
    assert "AND NOT r.rolinherit" in migration
    assert "AND r.rolname NOT IN (" in migration
    assert "'service_role'" in migration
    assert "'anon', 'authenticated'" in migration
    assert "AND r.rolname = 'atlas_runtime'" not in migration
    assert "has_table_privilege(r.rolname, 'public.audit_log', 'INSERT')" in migration
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.audit_log_external_delivery" in migration
    assert "'atlas_paper_reader'" in migration


def test_read_only_staging_reader_is_excluded_from_audit_outbox_and_retry_grants():
    for relative_path in (
        "alembic/versions/0056_audit_log_external_delivery.py",
        "alembic/versions/0057_customer_paper_submission_audit_retries.py",
    ):
        migration = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "AND r.rolname NOT IN (" in migration
        assert "'atlas_paper_reader'" in migration
        assert "has_table_privilege(r.rolname, 'public.audit_log', 'INSERT')" in migration

def test_staging_attestation_selects_latest_manual_or_push_exact_commit_before_checking_success():
    deploy = (ROOT / ".github" / "workflows" / "staging-paper-deploy.yml").read_text(encoding="utf-8")
    verification_gate = deploy.split(
        'if [[ "$workflow" == "production-verification.yml" ]]; then', 1
    )[1].split("\n              else", 1)[0]
    selector = verification_gate.split("--jq ", 1)[1]

    # Select the newest manual or push-triggered exact-main-commit run before
    # inspecting its outcome. PR and scheduled runs are not eligible; a newer
    # failed or cancelled eligible run supersedes an earlier successful run.
    assert '.headBranch == "main"' in selector
    assert '.event == "workflow_dispatch"' in selector
    assert '.event == "push"' in selector
    assert '.headSha == ' in selector
    assert '.status == "completed"' not in selector
    assert '.conclusion == "success"' not in selector
    assert selector.index('.headSha == ') < selector.index("sort_by(.databaseId) | last")
    assert "sort_by(.databaseId) | last //" in selector

    # The selected run is evaluated afterward, and any completed non-success blocks staging.
    assert 'if [[ "$run_status" == "completed" ]]; then' in deploy
    assert 'if [[ "$run_conclusion" != "success" ]]; then' in deploy


def test_production_deploy_uses_latest_exact_main_gate_run_before_checking_outcome():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    success_gate = workflow.split("          require_success() {", 1)[1].split(
        '          require_success "ci.yml"', 1
    )[0]
    ci_selector = success_gate.split("--jq ", 1)[1].split("')", 1)[0]

    # Select the newest exact-main-commit CI/PG run before evaluating its result.
    assert "--json databaseId,headSha,headBranch" in success_gate
    assert '.headSha == ' in ci_selector
    assert '.headBranch == "main"' in ci_selector
    assert '.status' not in ci_selector
    assert '.conclusion' not in ci_selector
    assert "sort_by(.databaseId) | last | .databaseId // empty" in ci_selector
    assert '[ "$run_status" != "completed" ]' in success_gate
    assert '[ "$run_conclusion" != "success" ]' in success_gate

    native_gate = workflow.split("          require_native_ai_verification() {", 1)[1].split(
        "          require_staging_identity_success() {", 1
    )[0]
    native_selector = native_gate.split("--jq ", 1)[1].split("')", 1)[0]
    assert '--event workflow_dispatch' in native_gate
    assert '.event == "workflow_dispatch"' in native_selector
    assert '.headSha == ' in native_selector
    assert '.headBranch == "main"' in native_selector
    assert '.status' not in native_selector
    assert '.conclusion' not in native_selector
    assert "sort_by(.databaseId) | last | .databaseId // empty" in native_selector
    assert "for run_id in run_ids" not in native_gate
    assert '[ "$run_status" != "completed" ]' in native_gate
    assert '[ "$run_conclusion" != "success" ]' in native_gate
    assert '[ "$native_conclusion" != "success" ]' in native_gate


def test_production_deploy_blocks_database_behind_repository_alembic_head():
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    start = workflow.index("- name: Verify production database runtime role before deployment")
    end = workflow.index("- name: Deploy immutable API release", start)
    audit = workflow[start:end]
    assert "expected_alembic_heads(Path(\"alembic/versions\"))" in audit
    assert "current_heads != expected_heads" in audit
    assert "stale or divergent" in audit
    assert "after verifying a current backup" in audit
    assert "has_table_privilege(r.rolname, 'public.audit_log', 'INSERT')" in audit
    assert "has_table_privilege(r.rolname, 'public.trades', 'INSERT')" in audit
    assert "has_table_privilege(r.rolname, 'public.customer_ledger_accounts', 'UPDATE')" in audit
    assert "audit_insert.lower() != \"true\"" in audit
    assert "a read-only paper/staging identity cannot be used as the production API role" in audit


def test_audit_reader_provisioning_is_strictly_read_only_and_separate_from_paper_reader():
    sql = (ROOT / "scripts" / "provision_atlas_audit_reader.sql").read_text(encoding="utf-8")
    assert "CREATE ROLE atlas_audit_reader" in sql
    assert "LOGIN NOINHERIT BYPASSRLS" in sql
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_audit_reader" in sql
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_audit_reader" in sql
    assert "REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_audit_reader" in sql
    assert "ALTER ROLE atlas_audit_reader SET default_transaction_read_only = on" in sql
    assert "GRANT SELECT (created_at, request_id, provider_id, provider, amount, currency, status, provider_status)" in sql
    assert "GRANT SELECT (id, entry_type, idempotency_key, reference_type, reference_id, created_at)" in sql
    verifier = (ROOT / "scripts" / "verify_staging_restore.py").read_text(encoding="utf-8")
    assert '"ledger_journals": ("id", "entry_type", "idempotency_key", "reference_type", "reference_id", "created_at")' in verifier
    assert "GRANT SELECT ON TABLE" not in sql
    for forbidden in ("GRANT INSERT", "GRANT UPDATE", "GRANT DELETE", "GRANT TRUNCATE", "GRANT EXECUTE"):
        assert forbidden not in sql
    for migration in (
        "0051_research_trial_archive.py",
        "0056_audit_log_external_delivery.py",
        "0057_customer_paper_submission_audit_retries.py",
        "0059_research_integrity_controls.py",
    ):
        source = (ROOT / "alembic" / "versions" / migration).read_text(encoding="utf-8")
        assert "'atlas_audit_reader'" in source


def test_production_api_role_is_dedicated_and_does_not_receive_ddl_or_immutable_table_writes():
    sql = (ROOT / "scripts" / "provision_atlas_api_runtime.sql").read_text(encoding="utf-8")
    assert "CREATE ROLE atlas_api_runtime" in sql
    assert "LOGIN NOINHERIT BYPASSRLS" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.%I TO atlas_api_runtime" in sql
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO atlas_api_runtime" not in sql
    assert "has_table_privilege('atlas_api_runtime', c.oid, 'DELETE')" in sql
    assert "has_function_privilege('atlas_api_runtime', p.oid, 'EXECUTE')" in sql
    assert "GRANT SELECT, UPDATE ON TABLE public.research_trial_ledger_head" in sql
    assert "GRANT SELECT, INSERT ON TABLE public.research_holdout_registry" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE\n    public.customer_ledger_accounts, public.withdrawals, public.trades" in sql
    generic_grants = sql.split("AND c.relname NOT IN (", 1)[1].split(")", 1)[0]
    assert "'customer_ledger_accounts'" in generic_grants
    assert "'withdrawals'" in generic_grants
    assert "'trades'" in generic_grants
    assert "ledger_delete" in sql and "withdrawal_delete" in sql and "trades_delete" in sql
    assert "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public" in sql
    assert "CASE WHEN c.relkind='S' THEN has_sequence_privilege(r.rolname,c.oid,'UPDATE') ELSE false END" in sql
    for forbidden in ("GRANT TRUNCATE", "GRANT REFERENCES", "GRANT TRIGGER", "GRANT EXECUTE", "GRANT CREATE"):
        assert forbidden not in sql
    workflow = (ROOT / ".github" / "workflows" / "production-deploy.yml").read_text(encoding="utf-8")
    assert 'if role != "atlas_api_runtime"' in workflow
    assert "a read-only paper/staging identity cannot be used as the production API role" in workflow


def test_restore_and_provider_auditors_use_the_separate_read_only_identity():
    restore = (ROOT / "scripts" / "verify_staging_restore.py").read_text(encoding="utf-8")
    provider = (ROOT / "scripts" / "verify_provider_ledger_reconciliation.py").read_text(encoding="utf-8")
    restore_workflow = (ROOT / ".github" / "workflows" / "staging-restore-audit.yml").read_text(encoding="utf-8")
    provider_workflow = (ROOT / ".github" / "workflows" / "provider-ledger-reconciliation.yml").read_text(encoding="utf-8")
    assert 'AUDIT_ROLE_NAME = "atlas_audit_reader"' in restore
    for check in (
        "public_tables_with_write_privileges",
        "public_sequences_with_privileges",
        "public_functions_with_execute",
        "unexpected_select",
    ):
        assert check in restore
    assert "audit_role_failures(" in provider
    for workflow in (restore_workflow, provider_workflow):
        assert "ATLAS_STAGING_AUDIT_DATABASE_SECRET" in workflow
        assert "ATLAS_STAGING_AUDIT_DB_ROLE" in workflow
        assert '"atlas_audit_reader"' in workflow
        assert "--expected-audit-role" in workflow
    assert "STAGING_DATABASE_SECRET" not in restore_workflow
    assert "STAGING_DATABASE_SECRET" not in provider_workflow


def test_restore_audit_rejects_same_project_source_and_restore_target():
    verifier = (ROOT / "scripts" / "verify_staging_restore.py").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "staging-restore-audit.yml").read_text(encoding="utf-8")
    assert "full restore audit requires a distinct non-production target" in verifier
    assert '[[ "$STAGING_SUPABASE_PROJECT_REF" != "$PRODUCTION_SUPABASE_PROJECT_REF" ]]' in workflow



def test_api_runtime_grants_preserve_financial_custody_execution_and_audit_history():
    provisioner = (ROOT / "scripts" / "provision_atlas_api_runtime.sql").read_text(encoding="utf-8")
    protected_tables = (
        "funding_transactions", "custody_transfers", "tron_sweeps",
        "revenue_ledger", "cost_ledger", "referral_commissions",
        "positions", "order_commands", "audit_chain_state",
    )
    for table in protected_tables:
        assert f"'{table}'" in provisioner
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I" not in provisioner
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.%I TO atlas_api_runtime" in provisioner
    assert "public_tables_with_delete_privileges" in provisioner
    assert "has_table_privilege('atlas_api_runtime', c.oid, 'DELETE')" in provisioner
    assert "GRANT SELECT ON TABLE public.referral_commissions TO atlas_api_runtime" in provisioner
    assert "GRANT SELECT, INSERT ON TABLE public.revenue_ledger, public.cost_ledger TO atlas_api_runtime" in provisioner


def _assert_bypassrls_grant_loops_exclude_audit_reader(migrations: Path) -> None:
    import re

    loop_pattern = re.compile(
        r"(?is)\bFOR\s+\w+\s+IN\s+(?P<kind>SELECT|EXECUTE)\b"
        r"(?P<query>.*?)\bLOOP\b(?P<body>.*?)\bEND\s+LOOP\b"
    )
    for path in sorted(migrations.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        revision = re.search(r'(?m)^revision\s*=\s*["\'](\d{4})_', source)
        if not revision or int(revision.group(1)) <= 59:
            continue

        for match in loop_pattern.finditer(source):
            kind = match.group("kind").upper()
            raw_query = match.group("query")
            loop_body = match.group("body")
            if not re.search(r"(?i)\bGRANT\b", loop_body):
                continue

            if kind == "EXECUTE":
                # Inspect only statically declared SQL string fragments. Dynamic
                # identifiers/variables or opaque builders fail closed so a
                # future GRANT loop cannot silently evade this release gate.
                literals = re.findall(r"'((?:''|[^'])*)'", raw_query)
                remainder = re.sub(r"'(?:''|[^'])*'", "", raw_query)
                if remainder.replace("||", "").strip() or not literals:
                    raise AssertionError(
                        f"{path.name} contains a dynamic GRANT loop whose role query cannot be statically verified"
                    )
                role_query = " ".join(part.replace("''", "'") for part in literals)
                if not re.search(
                    r"(?i)\bFROM\s+(?:pg_catalog\.)?pg_roles\b",
                    role_query,
                ):
                    raise AssertionError(
                        f"{path.name} contains a dynamic GRANT loop whose role query cannot be statically verified"
                    )
            else:
                role_query = raw_query

            selects_login_bypass_roles = (
                re.search(r"(?i)\bFROM\s+(?:pg_catalog\.)?pg_roles\b", role_query)
                and re.search(r"(?i)\brolcanlogin\b", role_query)
                and re.search(r"(?i)\brolbypassrls\b", role_query)
                and not re.search(r"(?i)\bNOT\s+(?:\w+\.)?rolbypassrls\b", role_query)
            )
            if kind == "EXECUTE" and not selects_login_bypass_roles:
                raise AssertionError(
                    f"{path.name} contains a dynamic GRANT loop whose role query is not restricted to login BYPASSRLS roles"
                )

            if selects_login_bypass_roles:
                excludes_audit_reader = re.search(
                    r"(?is)\brolname\b\s+NOT\s+IN\s*\([^)]*['\"]atlas_audit_reader['\"]",
                    role_query,
                ) or re.search(
                    r"(?is)\brolname\b\s*(?:<>|!=)\s*['\"]atlas_audit_reader['\"]",
                    role_query,
                )
                assert excludes_audit_reader, (
                    f"{path.name} grants privileges to BYPASSRLS login roles without excluding atlas_audit_reader"
                )

def test_future_bypassrls_grant_loop_migrations_must_exclude_audit_reader():
    _assert_bypassrls_grant_loops_exclude_audit_reader(ROOT / "alembic" / "versions")


def test_bypassrls_guard_detects_from_before_where_future_grant_query(tmp_path):
    import pytest

    (tmp_path / "0066_future_role_grant.py").write_text(
        '''
revision = "0066_future_role_grant"
sql = """
FOR role_name IN
    SELECT r.rolname
    FROM pg_roles r
    WHERE r.rolcanlogin AND r.rolbypassrls
LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
END LOOP;
"""
''',
        encoding="utf-8",
    )
    with pytest.raises(
        AssertionError,
        match="without excluding atlas_audit_reader",
    ):
        _assert_bypassrls_grant_loops_exclude_audit_reader(tmp_path)



def test_bypassrls_guard_detects_execute_dynamic_future_grant_query(tmp_path):
    import pytest

    (tmp_path / "0066_dynamic_role_grant.py").write_text(
        '''
revision = "0066_dynamic_role_grant"
sql = """
FOR role_name IN EXECUTE
    'SELECT r.rolname FROM pg_roles r '
    'WHERE r.rolcanlogin AND r.rolbypassrls'
LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
END LOOP;
"""
''',
        encoding="utf-8",
    )
    with pytest.raises(
        AssertionError,
        match="without excluding atlas_audit_reader",
    ):
        _assert_bypassrls_grant_loops_exclude_audit_reader(tmp_path)


def test_bypassrls_guard_accepts_execute_dynamic_query_excluding_audit_reader(tmp_path):
    (tmp_path / "0066_safe_dynamic_role_grant.py").write_text(
        '''
revision = "0066_safe_dynamic_role_grant"
sql = """
FOR role_name IN EXECUTE
    'SELECT r.rolname FROM pg_roles r '
    'WHERE r.rolcanlogin AND r.rolbypassrls '
    'AND r.rolname NOT IN (''atlas_audit_reader'')'
LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
END LOOP;
"""
''',
        encoding="utf-8",
    )
    _assert_bypassrls_grant_loops_exclude_audit_reader(tmp_path)


def test_bypassrls_guard_fails_closed_for_uninspectable_dynamic_grant_query(tmp_path):
    import pytest

    (tmp_path / "0066_opaque_dynamic_role_grant.py").write_text(
        '''
revision = "0066_opaque_dynamic_role_grant"
sql = """
FOR role_name IN EXECUTE role_query
LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', role_name);
END LOOP;
"""
''',
        encoding="utf-8",
    )
    with pytest.raises(
        AssertionError,
        match="role query cannot be statically verified",
    ):
        _assert_bypassrls_grant_loops_exclude_audit_reader(tmp_path)

def test_production_metrics_docs_and_body_limits_have_explicit_source_guards():
    src = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert 'if self.environment == "production" and not self.metrics_require_admin:' in src
    assert 'if self.environment == "production" and self.docs_enabled:' in src
    assert 'if self.max_request_body_bytes < 0:' in src
    assert 'if self.environment in {"staging", "production"} and self.max_request_body_bytes == 0:' in src


def test_research_trigger_functions_are_acl_isolated_from_runtime_and_api_roles():
    archive = (
        ROOT / "alembic" / "versions" / "0051_research_trial_archive.py"
    ).read_text(encoding="utf-8")
    integrity = (
        ROOT / "alembic" / "versions" / "0065_ledger_trigger_owner_isolation.py"
    ).read_text(encoding="utf-8")

    assert "REVOKE EXECUTE ON FUNCTION public.atlas_research_trial_archive_immutable() FROM PUBLIC" in archive
    assert "'atlas_api_runtime', 'atlas_audit_reader'" in archive

    for function_name in (
        "atlas_block_ledger_mutation()",
        "atlas_ledger_journal_deferred_check()",
        "atlas_validate_ledger_journal(integer)",
        "atlas_research_trial_archive_immutable()",
        "atlas_research_holdout_registry_immutable()",
    ):
        assert f"public.{function_name}" in integrity
    assert "atlas_ledger_trigger_owner" in integrity
    assert "NOLOGIN NOINHERIT NOBYPASSRLS" in integrity
    assert "CREATE POLICY atlas_ledger_trigger_owner_select" in integrity
    assert "AND NOT rolbypassrls" in integrity
    assert "SECURITY DEFINER" in integrity
    assert "SET search_path = pg_catalog, public, pg_temp" in integrity
    assert "GRANT EXECUTE ON FUNCTION public.atlas_validate_ledger_journal(integer) TO atlas_ledger_trigger_owner" in integrity
    assert "has_table_privilege(role_name, 'public.ledger_journals', 'INSERT')" in integrity
    assert "has_table_privilege(role_name, 'public.ledger_journals', 'UPDATE')" in integrity
    assert "has_schema_privilege(role_name, 'public', 'CREATE')" in integrity
    assert "atlas_api_runtime" in integrity and "atlas_audit_reader" in integrity
    assert "GRANT EXECUTE ON FUNCTION public.atlas_validate_ledger_journal(integer) TO atlas_api_runtime" not in integrity
    assert "GRANT EXECUTE ON FUNCTION public.atlas_validate_ledger_journal(integer) TO atlas_audit_reader" not in integrity


def test_customer_profile_provision_edge_function_keeps_platform_jwt_verification_enabled():
    config_text = (ROOT / "supabase" / "config.toml").read_text(encoding="utf-8")
    assert _customer_profile_provision_jwt_verification_enabled(config_text)


def test_customer_profile_provision_jwt_guard_does_not_read_another_function_setting():
    unsafe_configs = (
        """
[functions.customer-profile-provision]
verify_jwt = false

[functions.unrelated-public-function]
verify_jwt = true
""",
        """
[functions.unrelated-public-function]
verify_jwt = true
""",
        """
[functions.customer-profile-provision]
verify_jwt = \"true\"

[functions.unrelated-public-function]
verify_jwt = true
""",
    )
    for config_text in unsafe_configs:
        assert not _customer_profile_provision_jwt_verification_enabled(config_text)

