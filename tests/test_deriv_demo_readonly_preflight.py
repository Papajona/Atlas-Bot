from pathlib import Path

from scripts import check_deriv_demo_readonly as preflight


ROOT = Path(__file__).resolve().parents[1]


def test_deriv_public_app_id_uses_actions_variable_and_token_uses_secret():
    workflow = (
        ROOT / ".github" / "workflows" / "deriv-demo-readonly-preflight.yml"
    ).read_text(encoding="utf-8")

    assert "DERIV_APP_ID: ${{ vars.DERIV_APP_ID }}" in workflow
    assert "DERIV_API_TOKEN: ${{ secrets.DERIV_API_TOKEN }}" in workflow
    assert "DERIV_APP_ID: ${{ secrets.DERIV_APP_ID }}" not in workflow
    assert "if: github.ref == 'refs/heads/main'" in workflow


def test_missing_deriv_app_id_is_reported_as_public_variable_not_secret(
    monkeypatch, capsys
):
    monkeypatch.delenv("DERIV_APP_ID", raising=False)
    monkeypatch.setenv("DERIV_API_TOKEN", "TEST_TOKEN_MUST_NOT_BE_PRINTED")
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    assert preflight.main() == 2
    output = capsys.readouterr().out
    assert "repository Actions variable DERIV_APP_ID" in output
    assert "repository Actions secret DERIV_API_TOKEN" not in output
    assert "TEST_TOKEN_MUST_NOT_BE_PRINTED" not in output


def test_missing_deriv_token_is_reported_as_secret(monkeypatch, capsys):
    monkeypatch.setenv("DERIV_APP_ID", "12345")
    monkeypatch.delenv("DERIV_API_TOKEN", raising=False)
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    assert preflight.main() == 2
    output = capsys.readouterr().out
    assert "repository Actions secret DERIV_API_TOKEN" in output
    assert "12345" not in output


def test_deriv_app_id_with_query_syntax_fails_before_network(
    monkeypatch, capsys
):
    monkeypatch.setenv("DERIV_APP_ID", "abc?app_id=999")
    monkeypatch.setenv("DERIV_API_TOKEN", "TEST_TOKEN_MUST_NOT_BE_PRINTED")
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    assert preflight.main() == 1
    output = capsys.readouterr().out
    assert "DERIV_APP_ID must contain 1-64 letters or digits" in output
    assert "TEST_TOKEN_MUST_NOT_BE_PRINTED" not in output



def test_deriv_alphanumeric_app_id_is_passed_through_unchanged(monkeypatch, capsys):
    expected_app_id = "35bPC1eOhNbn9XuJGlldR"
    monkeypatch.setenv("DERIV_APP_ID", expected_app_id)
    monkeypatch.setenv("DERIV_API_TOKEN", "TEST_TOKEN_MUST_NOT_BE_PRINTED")
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")
    received = {}

    async def fake_verify(app_id, token):
        received["app_id"] = app_id
        received["token"] = token
        return 0

    monkeypatch.setattr(preflight, "verify", fake_verify)

    assert preflight.main() == 0
    assert received == {
        "app_id": expected_app_id,
        "token": "TEST_TOKEN_MUST_NOT_BE_PRINTED",
    }
    output = capsys.readouterr().out
    assert expected_app_id not in output
    assert "TEST_TOKEN_MUST_NOT_BE_PRINTED" not in output


def test_read_only_scope_parser_and_virtual_account_guard():
    assert preflight._scopes_from_authorize({"scopes": ["read"]}) == {"read"}
    assert preflight._scopes_from_authorize({"scope": "read trade"}) == {
        "read",
        "trade",
    }
    assert preflight._is_virtual(True)
    assert preflight._is_virtual("1")
    assert not preflight._is_virtual(False)
    assert not preflight._is_virtual("true")
