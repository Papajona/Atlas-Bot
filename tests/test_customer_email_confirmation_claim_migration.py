from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261201000000_atlas_email_confirmation_claim.sql"


@pytest.mark.postgres
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("ATLAS_POSTGRES_URL"),
    reason="requires the disposable PostgreSQL CI database",
)
async def test_auth_confirmation_claim_tracks_only_auth_users_confirmation_state():
    """The JWT app_metadata flag must be derived from Auth, never user metadata."""
    migration = MIGRATION.read_text(encoding="utf-8")
    assert "NEW.email_confirmed_at IS NOT NULL" in migration
    assert "NEW.raw_app_meta_data" in migration
    assert "raw_user_meta_data" not in migration

    engine = create_async_engine(
        os.environ["ATLAS_POSTGRES_URL"],
        pool_size=1,
        max_overflow=0,
        connect_args={"statement_cache_size": 0},
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                auth_schema_exists = await connection.scalar(
                    text("SELECT to_regnamespace('auth') IS NOT NULL")
                )
                if auth_schema_exists:
                    pytest.skip(
                        "refusing to replace an existing Supabase Auth schema in this database"
                    )

                await connection.exec_driver_sql("CREATE SCHEMA auth")
                await connection.exec_driver_sql(
                    """
                    CREATE TABLE auth.users (
                        id uuid PRIMARY KEY,
                        email_confirmed_at timestamptz NULL,
                        raw_app_meta_data jsonb NOT NULL DEFAULT '{}'::jsonb,
                        raw_user_meta_data jsonb NOT NULL DEFAULT '{}'::jsonb
                    )
                    """
                )

                # Simulate a user created before this migration. The JSON string
                # "true" must be repaired to a JSON boolean by the migration
                # backfill, while unrelated server metadata remains untouched.
                await connection.execute(
                    text(
                        """
                        INSERT INTO auth.users
                            (id, email_confirmed_at, raw_app_meta_data, raw_user_meta_data)
                        VALUES
                            (
                                :id,
                                TIMESTAMPTZ '2026-12-01 00:00:00+00',
                                CAST(:app_meta AS jsonb),
                                CAST(:user_meta AS jsonb)
                            )
                        """
                    ),
                    {
                        "id": "0b4b5290-614e-47e5-95e9-b6a197f1d003",
                        "app_meta": json.dumps(
                            {
                                "atlas_email_confirmed": "true",
                                "preserved_server_field": "keep-me",
                            }
                        ),
                        "user_meta": json.dumps({}),
                    },
                )

                # asyncpg's prepared-statement protocol rejects a multi-command
                # migration script. Execute it on the same driver connection so
                # SQLAlchemy's enclosing transaction retains the rollback boundary.
                raw_connection = await connection.get_raw_connection()
                await raw_connection.driver_connection.execute(migration)

                legacy_claim_type = await connection.scalar(
                    text(
                        """
                        SELECT jsonb_typeof(raw_app_meta_data -> 'atlas_email_confirmed')
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d003'
                        """
                    )
                )
                legacy_claim = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data -> 'atlas_email_confirmed' = 'true'::jsonb
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d003'
                        """
                    )
                )
                preserved_metadata = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data ->> 'preserved_server_field'
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d003'
                        """
                    )
                )
                assert legacy_claim_type == "boolean"
                assert legacy_claim is True
                assert preserved_metadata == "keep-me"

                await connection.execute(
                    text(
                        """
                        INSERT INTO auth.users
                            (id, email_confirmed_at, raw_app_meta_data, raw_user_meta_data)
                        VALUES
                            (:id, NULL, CAST(:app_meta AS jsonb), CAST(:user_meta AS jsonb))
                        """
                    ),
                    {
                        "id": "0b4b5290-614e-47e5-95e9-b6a197f1d001",
                        "app_meta": json.dumps({}),
                        "user_meta": json.dumps({"atlas_email_confirmed": True}),
                    },
                )
                unconfirmed_claim = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data ->> 'atlas_email_confirmed'
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d001'
                        """
                    )
                )
                assert unconfirmed_claim == "false"

                await connection.execute(
                    text(
                        """
                        INSERT INTO auth.users
                            (id, email_confirmed_at, raw_app_meta_data, raw_user_meta_data)
                        VALUES
                            (
                                :id,
                                TIMESTAMPTZ '2026-12-01 00:00:00+00',
                                CAST(:app_meta AS jsonb),
                                CAST(:user_meta AS jsonb)
                            )
                        """
                    ),
                    {
                        "id": "0b4b5290-614e-47e5-95e9-b6a197f1d002",
                        "app_meta": json.dumps({}),
                        "user_meta": json.dumps({"atlas_email_confirmed": False}),
                    },
                )
                confirmed_claim = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data ->> 'atlas_email_confirmed'
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d002'
                        """
                    )
                )
                assert confirmed_claim == "true"

                # A service metadata update cannot manufacture confirmation for
                # an account whose authoritative Auth timestamp is still NULL.
                await connection.execute(
                    text(
                        """
                        UPDATE auth.users
                        SET raw_app_meta_data = CAST(:spoofed_app_meta AS jsonb)
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d001'
                        """
                    ),
                    { "spoofed_app_meta": json.dumps({"atlas_email_confirmed": True}) },
                )
                after_spoof_claim = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data ->> 'atlas_email_confirmed'
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d001'
                        """
                    )
                )
                assert after_spoof_claim == "false"

                await connection.execute(
                    text(
                        """
                        UPDATE auth.users
                        SET email_confirmed_at = NULL
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d002'
                        """
                    )
                )
                revoked_claim = await connection.scalar(
                    text(
                        """
                        SELECT raw_app_meta_data ->> 'atlas_email_confirmed'
                        FROM auth.users
                        WHERE id = '0b4b5290-614e-47e5-95e9-b6a197f1d002'
                        """
                    )
                )
                assert revoked_claim == "false"
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
