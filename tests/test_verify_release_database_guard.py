"""Compatibility and safety tests for the disposable release-verification database guard."""
import pytest

from scripts.normalize_asyncpg_database_url import normalize_asyncpg_database_url
from scripts.verify_release_database_guard import is_approved_verification_database_url


@pytest.mark.parametrize(
    "database_url",
    [
        "sqlite+aiosqlite:///./data/verify.db",
        "postgresql+asyncpg://atlas:test@localhost:5432/verify",
        "postgresql+asyncpg://atlas:test@127.0.0.1:5432/verify",
        "postgresql+asyncpg://atlas:test@[::1]:5432/verify",
    ],
)
def test_release_guard_accepts_sqlite_and_loopback_databases(database_url):
    assert is_approved_verification_database_url(database_url)


def test_release_guard_accepts_only_declared_compose_postgres_inside_container():
    url = "postgresql+asyncpg://atlas:test@postgres:5432/verify"
    assert is_approved_verification_database_url(
        url, compose_service_host="postgres", in_container=True
    )
    assert not is_approved_verification_database_url(
        url, compose_service_host="", in_container=True
    )
    assert not is_approved_verification_database_url(
        url, compose_service_host="postgres", in_container=False
    )


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://atlas:test@db.example.com:5432/verify",
        "postgresql+asyncpg://atlas:test@203.0.113.10:5432/verify",
        "postgresql+asyncpg://atlas:test@postgres.example.com:5432/verify",
        "mysql+pymysql://atlas:test@localhost:3306/verify",
        "",
    ],
)
def test_release_guard_rejects_remote_or_unapproved_databases(database_url):
    assert not is_approved_verification_database_url(
        database_url, compose_service_host="postgres", in_container=True
    )


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://atlas:test@localhost:5432/verify?host=db.example.com",
        "postgresql+asyncpg://atlas:test@127.0.0.1:5432/verify?hostaddr=203.0.113.10",
        "postgresql+asyncpg://atlas:test@postgres:5432/verify?host=remote.example.com",
        "sqlite:///./verify.db?host=remote.example.com",
    ],
)
def test_release_guard_rejects_driver_level_host_overrides(database_url):
    assert not is_approved_verification_database_url(
        database_url, compose_service_host="postgres", in_container=True
    )


def test_release_guard_does_not_allow_remote_host_in_multi_host_override():
    url = (
        "postgresql+asyncpg://atlas:test@localhost:5432/verify"
        "?host=localhost:5432&host=db.example.com:5432"
    )
    assert not is_approved_verification_database_url(url)


def test_release_script_enforces_database_guard_before_mutating_database():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "verify_release.sh").read_text(encoding="utf-8")
    guard = script.index("python scripts/verify_release_database_guard.py")
    migration = script.index("python -m alembic upgrade head")
    postgres_tests = script.index("tests/test_postgres_concurrency_3_10_39.py")
    assert guard < migration < postgres_tests


def test_compose_verification_declares_the_exact_postgres_service_alias():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    compose = (root / "docker-compose.verify.yml").read_text(encoding="utf-8")
    assert "ATLAS_VERIFY_COMPOSE_POSTGRES_SERVICE: postgres" in compose


def test_live_money_runtime_verifier_requires_loopback_proxy_before_alembic():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy" / "verify-live-money-runtime.sh").read_text(encoding="utf-8")
    normalize = script.index("printf '%s' " + '"$DATABASE_URL"' + " | env -u DATABASE_URL python scripts/normalize_asyncpg_database_url.py")
    assert 'python scripts/normalize_asyncpg_database_url.py "$DATABASE_URL"' not in script
    assert "env -u DATABASE_URL python scripts/normalize_asyncpg_database_url.py" in script
    export_url = script.index("export DATABASE_URL")
    guard = script.index("python scripts/verify_release_database_guard.py")
    migration = script.index("python -m alembic upgrade head")
    assert "unset ATLAS_VERIFY_COMPOSE_POSTGRES_SERVICE" in script
    assert "loopback-bound Cloud SQL Auth Proxy/tunnel" in script
    assert normalize < export_url < guard < migration


def test_live_money_runtime_verifier_normalizes_legacy_postgres_urls_for_async_alembic():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy" / "verify-live-money-runtime.sh").read_text(encoding="utf-8")
    docs = (root / "deploy" / "DEPLOY_WORKFLOW.md").read_text(encoding="utf-8")

    normalize = script.index("printf '%s' " + '"$DATABASE_URL"' + " | env -u DATABASE_URL python scripts/normalize_asyncpg_database_url.py")
    assert 'python scripts/normalize_asyncpg_database_url.py "$DATABASE_URL"' not in script
    export_url = script.index("export DATABASE_URL")
    guard = script.index("python scripts/verify_release_database_guard.py")
    migration = script.index("python -m alembic upgrade head")

    assert normalize < export_url < guard < migration
    assert "DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@127.0.0.1:5432/DB" in docs
    assert "DATABASE_URL=postgresql://" not in docs


def test_live_money_runtime_normalizer_wiring_passes_secret_only_over_stdin():
    import os
    import subprocess
    import tempfile
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    verifier = root / "deploy" / "verify-live-money-runtime.sh"

    with tempfile.TemporaryDirectory() as temporary:
        temp = Path(temporary)
        bin_dir = temp / "bin"
        bin_dir.mkdir()
        argv_log = temp / "argv.log"
        stdin_capture = temp / "stdin.txt"
        env_invocations = temp / "env-invocations.log"
        fake_env = bin_dir / "env"
        fake_env.write_text(
            "#!/bin/sh\\n"
            'printf "%s\\n" "$*" >> "$ATLAS_TEST_ENV_ARGV_LOG"\\n'
            'if [ "${DATABASE_URL+x}" = "x" ]; then printf "DATABASE_URL leaked to env launcher\\n" >> "$ATLAS_TEST_ARGV_LOG"; fi\\n'
            'if [ "$1" != "-u" ] || [ "$2" != "DATABASE_URL" ]; then exit 3; fi\\n'
            "shift 2\\n"
            'exec "$@"\\n',
            encoding="utf-8",
        )
        fake_env.chmod(0o755)
        fake_python = bin_dir / "python"
        fake_python.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$ATLAS_TEST_ARGV_LOG"\n'
            'if [ "$#" -eq 1 ] && [ "$1" = "scripts/normalize_asyncpg_database_url.py" ]; then\n'
            '  if [ "${DATABASE_URL+x}" = "x" ]; then printf "DATABASE_URL leaked to normalizer\\n" >> "$ATLAS_TEST_ARGV_LOG"; fi\n'
            '  cat > "$ATLAS_TEST_STDIN"\n'
            '  printf "%s\\n" "$ATLAS_TEST_NORMALIZED_URL"\n'
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_python.chmod(0o755)

        secret_url = "POSTGRESQL://atlas:top-secret@127.0.0.1:5432/verify?sslmode=require"
        normalized_url = "postgresql+asyncpg://atlas:top-secret@127.0.0.1:5432/verify?ssl=require"
        env = os.environ.copy()
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
                "DATABASE_URL": secret_url,
                "ATLAS_TEST_ARGV_LOG": str(argv_log),
                "ATLAS_TEST_ENV_ARGV_LOG": str(env_invocations),
                "ATLAS_TEST_STDIN": str(stdin_capture),
                "ATLAS_TEST_NORMALIZED_URL": normalized_url,
            }
        )

        result = subprocess.run(
            ["bash", str(verifier)],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 0, result.stdout + "\\n" + result.stderr
        invocations = argv_log.read_text(encoding="utf-8").splitlines()
        env_calls = env_invocations.read_text(encoding="utf-8").splitlines()
        assert env_calls[0] == "-u DATABASE_URL python scripts/normalize_asyncpg_database_url.py"
        assert invocations[0] == "scripts/normalize_asyncpg_database_url.py"
        assert not any("top-secret" in invocation for invocation in invocations + env_calls)
        assert "DATABASE_URL leaked to env launcher" not in argv_log.read_text(encoding="utf-8")
        assert "DATABASE_URL leaked to normalizer" not in argv_log.read_text(encoding="utf-8")
        assert stdin_capture.read_text(encoding="utf-8") == secret_url


@pytest.mark.parametrize(
    ("database_url", "expected"),
    [
        (
            "postgresql://atlas:secret@127.0.0.1:5432/verify?sslmode=require",
            "postgresql+asyncpg://atlas:secret@127.0.0.1:5432/verify?ssl=require",
        ),
        (
            "postgres://atlas:secret@localhost:5432/verify?sslmode=verify-full&application_name=atlas",
            "postgresql+asyncpg://atlas:secret@localhost:5432/verify?ssl=verify-full&application_name=atlas",
        ),
        (
            "POSTGRESQL://atlas:secret@127.0.0.1:5432/verify?sslmode=require",
            "postgresql+asyncpg://atlas:secret@127.0.0.1:5432/verify?ssl=require",
        ),
        (
            "POSTGRESQL+ASYNCPG://atlas:secret@localhost:5432/verify?ssl=prefer",
            "postgresql+asyncpg://atlas:secret@localhost:5432/verify?ssl=prefer",
        ),
        (
            "postgresql+asyncpg://atlas:secret@localhost:5432/verify?ssl=prefer",
            "postgresql+asyncpg://atlas:secret@localhost:5432/verify?ssl=prefer",
        ),
    ],
)
def test_asyncpg_database_url_normalizer_preserves_ssl_mode(database_url, expected):
    assert normalize_asyncpg_database_url(database_url) == expected


@pytest.mark.parametrize("sslmode", ["disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
def test_asyncpg_database_url_normalizer_maps_all_libpq_ssl_modes(sslmode):
    normalized = normalize_asyncpg_database_url(
        f"postgresql://atlas:secret@localhost/verify?sslmode={sslmode}"
    )
    assert normalized.endswith(f"?ssl={sslmode}")


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql://atlas:secret@localhost/verify?sslmode=require&ssl=disable",
        "postgresql://atlas:secret@localhost/verify?sslmode=require&sslmode=disable",
        "postgresql://atlas:secret@localhost/verify?sslmode=invalid",
        "mysql://atlas:secret@localhost/verify?sslmode=require",
    ],
)
def test_asyncpg_database_url_normalizer_rejects_ambiguous_or_unsupported_ssl(database_url):
    with pytest.raises(ValueError):
        normalize_asyncpg_database_url(database_url)


def test_sslmode_normalization_keeps_loopback_database_guard_approval():
    url = normalize_asyncpg_database_url(
        "postgresql://atlas:secret@127.0.0.1:5432/verify?sslmode=require"
    )
    assert url.endswith("?ssl=require")
    assert is_approved_verification_database_url(url)

def test_asyncpg_database_url_normalizer_cli_reads_secret_from_stdin():
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "normalize_asyncpg_database_url.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        input="POSTGRESQL://atlas:secret@127.0.0.1:5432/verify?sslmode=require",
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == (
        "postgresql+asyncpg://atlas:secret@127.0.0.1:5432/verify?ssl=require"
    )
