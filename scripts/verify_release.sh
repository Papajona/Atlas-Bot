#!/usr/bin/env bash
set -euo pipefail

: "${DATABASE_URL:=postgresql+asyncpg://trader:${POSTGRES_PASSWORD:-trader_test}@127.0.0.1:5432/trading}"
export DATABASE_URL
# Never run Alembic or database-mutating tests against an operator-supplied remote target.
python scripts/verify_release_database_guard.py
# This script targets only its disposable verification database, which may use a Compose service hostname.
export ENVIRONMENT=test
export PAPER_TRADING=true
export LIVE_TRADING_ENABLED=false
export BROKER_SANDBOX=true
export BACKGROUND_RECONCILIATION_ENABLED=false

python scripts/check_no_secrets.py
python -m pytest -q tests/test_execution_control_plane_3_10_43.py tests/test_live_money_static_3_10_38.py tests/test_adaptive_strategy_router_3_10_41.py tests/test_trade_learning_3_10_42.py tests/test_research_validation.py
python -m alembic upgrade head
python -m alembic check

if [[ "${DATABASE_URL}" == postgresql* ]]; then
  export ATLAS_POSTGRES_URL="${DATABASE_URL}"
  python -m pytest -q tests/test_postgres_concurrency_3_10_39.py
fi
python -m bandit -r app -ll -f json -o bandit-report.json
python -m pip_audit --no-deps --disable-pip -r requirements.lock --strict --ignore-vuln PYSEC-2026-1325 -f json -o pip-audit-report.json
python -m scripts.check_native_ai
