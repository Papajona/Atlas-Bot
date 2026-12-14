from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_release_dependency_and_multidict_runtime_guard_are_declared():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "defusedxml==" in req
    assert "ccxt==4.5.88" in req
    assert "multidict==6.9.1" in req
    for lock_name in ("requirements.lock", "requirements-dev.lock"):
        lock = (ROOT / lock_name).read_text(encoding="utf-8")
        assert "multidict==6.9.1" in lock
        assert "0f06e60fa190aa7abd0914c2a766736fdc8e9f34878c4346338534b73d1b20e2" in lock
        assert "multidict==6.7.1" not in lock
        assert "orjson==" not in lock
    assert "multidict==6.7.1" not in req
    ccxt_policy = (ROOT / "scripts" / "ccxt_optional_json_policy.py").read_text(encoding="utf-8")
    assert 'CCXT_VERSION = "4.5.88"' in ccxt_policy
    assert "json_parser = json" in ccxt_policy
    assert "patch_installed_ccxt_metadata" in ccxt_policy
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    guards = (ROOT / "app" / "startup_guards.py").read_text(encoding="utf-8")
    assert "assert_multidict_safe_backend" in main
    assert 'os.environ.get("MULTIDICT_NO_EXTENSIONS") != "1"' in guards
    assert 'multidict.CIMultiDict.__module__' in guards


def test_repository_has_one_authoritative_android_source_tree():
    assert not (ROOT / "android").exists()
    assert (ROOT / "app" / "src" / "main" / "java").exists()
    assert (ROOT / "app" / "src" / "main" / "java" / "com" / "atlas" / "trading" / "MainActivity.kt").exists()


def test_no_root_level_github_actions_workflow_copy():
    assert not (ROOT / "workflows").exists()
    assert (ROOT / ".github" / "workflows" / "ci.yml").exists()


def test_replay_regime_transition_zip_does_not_raise_on_adjacent_slices():
    source = (ROOT / "app" / "trade_learning.py").read_text(encoding="utf-8")
    assert "for a, b in zip(regime_path[:-1], regime_path[1:]):" in source
    assert "zip(regime_path[:-1], regime_path[1:], strict=True)" not in source
    regression_test = (
        ROOT / "tests" / "test_trade_learning_replay_regime_transitions.py"
    ).read_text(encoding="utf-8")
    assert "test_replay_counts_adjacent_regime_transitions_without_strict_zip_failure" in regression_test


def test_startup_guards_are_not_duplicated_in_main():
    main = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "def _assert_multidict_safe_backend" not in main
    assert "async def _assert_database_migrations_current" not in main
    assert "from .startup_guards import" in main



def test_final_fixes_script_requires_explicit_patch_path(tmp_path):
    script = ROOT / "scripts" / "apply_final_fixes.sh"
    result = subprocess.run(
        ["bash", str(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "pass the patch file explicitly" in result.stderr


def test_final_fixes_script_checks_a_distinct_legacy_android_tree():
    script = (ROOT / "scripts" / "apply_final_fixes.sh").read_text(encoding="utf-8")
    assert 'if [[ -d android ]]; then' in script
    assert 'diff -r app/src/main/java android/app/src/main/java' in script
    assert 'diff -r app/src/main/java app/src/main/java' not in script


def test_pip_audit_reads_complete_hash_lock_without_invoking_pip_resolver():

    for workflow_name in ("ci.yml", "production-verification.yml"):
        workflow = (ROOT / ".github" / "workflows" / workflow_name).read_text(
            encoding="utf-8"
        )
        audit_lines = [
            line for line in workflow.splitlines()
            if "pip_audit" in line
        ]
        assert len(audit_lines) == 1
        assert "--no-deps" in audit_lines[0]
        assert "--disable-pip" in audit_lines[0]
    release_script = (ROOT / "scripts" / "verify_release.sh").read_text(encoding="utf-8")
    live_money_script = (ROOT / "deploy" / "verify-live-money-runtime.sh").read_text(encoding="utf-8")
    assert "pip_audit --no-deps --disable-pip -r requirements.lock" in release_script
    assert "pip_audit --no-deps --disable-pip -r requirements.lock" in live_money_script
