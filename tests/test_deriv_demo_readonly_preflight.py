import re
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

from scripts import check_deriv_demo_readonly as preflight


ROOT = Path(__file__).resolve().parents[1]
_SECRET_REFERENCE_RE = re.compile(r"\bsecrets\b", re.IGNORECASE)
_TOKEN_REFERENCE_RE = re.compile(r"\bDERIV_API_TOKEN\b", re.IGNORECASE)


def _sensitive_workflow_reference_paths(node):
    """Find any workflow key/value that can expose the Deriv token."""
    locations = set()

    def visit(value, path="workflow"):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}"
                if isinstance(key, str) and (
                    _SECRET_REFERENCE_RE.search(key)
                    or _TOKEN_REFERENCE_RE.search(key)
                ):
                    locations.add(child_path)
                visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")
        elif isinstance(value, str) and (
            _SECRET_REFERENCE_RE.search(value)
            or _TOKEN_REFERENCE_RE.search(value)
        ):
            locations.add(path)

    visit(node)
    return locations



def test_deriv_public_app_id_uses_actions_variable_and_token_uses_secret():
    workflow_text = (
        ROOT / ".github" / "workflows" / "deriv-demo-readonly-preflight.yml"
    ).read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    triggers = workflow[True]
    assert "requirements.lock" in triggers["push"]["paths"]
    assert "scripts/extract_locked_requirement.py" in triggers["push"]["paths"]
    assert triggers["push"]["branches"] == ["main"]
    assert "workflow_dispatch" in triggers

    job = workflow["jobs"]["deriv-demo-readonly"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    steps = job["steps"]
    token_expression = "$" + "{{ secrets.DERIV_API_TOKEN }}"
    app_id_expression = "$" + "{{ vars.DERIV_APP_ID }}"

    # Step display names are presentation text, not stable identifiers.
    # Deliberately reword them to prove the checks select steps by behavior.
    for index, step in enumerate(steps):
        step["name"] = f"Harmlessly reworded step {index}"

    auth_candidates = [
        (index, step)
        for index, step in enumerate(steps)
        if isinstance(step.get("env"), dict)
        and step["env"].get("DERIV_APP_ID") == app_id_expression
        and step["env"].get("DERIV_API_TOKEN") == token_expression
    ]
    assert len(auth_candidates) == 1
    auth_index, auth_step = auth_candidates[0]
    assert auth_step["env"]["DERIV_APP_ID"] == app_id_expression
    assert auth_step["env"]["DERIV_API_TOKEN"] == token_expression
    assert "scripts/check_deriv_demo_readonly.py" in auth_step.get("run", "")

    # Scan every parsed key/value for the token name itself, not just a
    # hand-picked set of shell expansion syntaxes. This covers indirect and
    # platform-specific expansions as well as GitHub secret expressions.
    token_reference_locations = _sensitive_workflow_reference_paths(workflow)

    expected_token_path = (
        f"workflow.jobs.deriv-demo-readonly.steps[{auth_index}].env.DERIV_API_TOKEN"
    )
    assert token_reference_locations == {expected_token_path}

    install_candidates = [
        step
        for step in steps
        if isinstance(step.get("run"), str)
        and "scripts.extract_locked_requirement" in step["run"]
        and "--require-hashes" in step["run"]
        and "--only-binary=:all:" in step["run"]
        and "--no-deps" in step["run"]
    ]
    assert len(install_candidates) == 1
    install_step = install_candidates[0]
    install_command = install_step["run"]
    assert "--only-binary=:all:" in install_command
    assert "--require-hashes" in install_command
    assert "--no-deps" in install_command
    assert "--version" not in install_command
    assert "DERIV_API_TOKEN" not in install_step.get("env", {})


def test_missing_deriv_app_id_is_reported_as_public_variable_not_secret(
    monkeypatch, capsys
):
    monkeypatch.delenv("DERIV_APP_ID", raising=False)
    monkeypatch.setenv("DERIV_API_TOKEN", "fake-token")
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    assert preflight.main() == 2
    output = capsys.readouterr().out
    assert "repository Actions variable DERIV_APP_ID" in output
    assert "repository Actions secret DERIV_API_TOKEN" not in output
    assert "fake-token" not in output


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
    monkeypatch.setenv("DERIV_API_TOKEN", "fake-token")
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    async def unexpected_verify(*_args, **_kwargs):
        raise AssertionError("verify must not run for an invalid App ID")

    monkeypatch.setattr(preflight, "verify", unexpected_verify)

    assert preflight.main() == 1
    output = capsys.readouterr().out
    assert "DERIV_APP_ID must contain 1-64 letters or digits" in output
    assert "fake-token" not in output


def test_deriv_alphanumeric_app_id_is_passed_through_and_redacted(
    monkeypatch, capsys
):
    expected_app_id = "35bPC1eOhNbn9XuJGlldR"
    fake_token = "fake-token"
    monkeypatch.setenv("DERIV_APP_ID", expected_app_id)
    monkeypatch.setenv("DERIV_API_TOKEN", fake_token)
    monkeypatch.setenv("DERIV_LIVE_ENABLED", "false")

    observed = {"url": None, "requests": []}

    class FakeWebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, payload):
            request = json.loads(payload)
            observed["requests"].append(request)

        async def recv(self):
            request = observed["requests"][-1]
            if "authorize" in request:
                response = {
                    "req_id": request["req_id"],
                    "authorize": {
                        "loginid": "DOT93442996",
                        "is_virtual": 1,
                        "scopes": ["read"],
                        "currency": "USD",
                    },
                }
            elif "balance" in request:
                response = {
                    "req_id": request["req_id"],
                    "balance": {"balance": 1234.5, "currency": "USD"},
                }
            else:
                raise AssertionError("unexpected Deriv request")
            return json.dumps(response)

    def fake_connect(url, **_kwargs):
        observed["url"] = url
        return FakeWebSocket()

    monkeypatch.setitem(
        sys.modules,
        "websockets",
        SimpleNamespace(connect=fake_connect),
    )

    assert preflight.main() == 0
    output = capsys.readouterr().out

    assert observed["url"] == (
        f"{preflight.DERIV_WS_ENDPOINT}?app_id={expected_app_id}"
    )
    assert [set(request) for request in observed["requests"]] == [
        {"authorize", "req_id"},
        {"balance", "req_id"},
    ]
    assert observed["requests"][0]["authorize"] == fake_token
    assert "Deriv demo preflight: PASS" in output
    assert "balance=1234.50 USD" in output
    assert expected_app_id not in output
    assert fake_token not in output


def test_deriv_authorization_rejects_any_scope_beyond_read(monkeypatch, capsys):
    observed = {"requests": []}

    class FakeWebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, payload):
            observed["requests"].append(json.loads(payload))

        async def recv(self):
            request = observed["requests"][-1]
            return json.dumps({
                "req_id": request["req_id"],
                "authorize": {
                    "loginid": "DOT93442996",
                    "is_virtual": True,
                    "scopes": ["read", "trading_information"],
                },
            })

    monkeypatch.setitem(
        sys.modules,
        "websockets",
        SimpleNamespace(connect=lambda *_args, **_kwargs: FakeWebSocket()),
    )

    assert asyncio.run(preflight.verify("app123", "fake-token")) == 1
    assert [request for request in observed["requests"]] == [
        {"authorize": "fake-token", "req_id": 1}
    ]
    assert "token scopes are not exactly read-only" in capsys.readouterr().out


def test_deriv_balance_rejects_boolean_values(monkeypatch, capsys):
    observed = {"requests": []}

    class FakeWebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, payload):
            observed["requests"].append(json.loads(payload))

        async def recv(self):
            request = observed["requests"][-1]
            if "authorize" in request:
                response = {
                    "req_id": request["req_id"],
                    "authorize": {
                        "loginid": "DOT93442996",
                        "is_virtual": True,
                        "scopes": ["read"],
                        "currency": "USD",
                    },
                }
            else:
                response = {
                    "req_id": request["req_id"],
                    "balance": {"balance": True, "currency": "USD"},
                }
            return json.dumps(response)

    monkeypatch.setitem(
        sys.modules,
        "websockets",
        SimpleNamespace(connect=lambda *_args, **_kwargs: FakeWebSocket()),
    )

    assert asyncio.run(preflight.verify("app123", "fake-token")) == 1
    assert [set(request) for request in observed["requests"]] == [
        {"authorize", "req_id"},
        {"balance", "req_id"},
    ]
    assert "balance value invalid" in capsys.readouterr().out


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


def test_deriv_correlated_response_has_one_bounded_deadline(monkeypatch):
    class UnrelatedMessageWebSocket:
        async def recv(self):
            await asyncio.sleep(0.002)
            return json.dumps({"req_id": 999, "ping": "unrelated"})

    monkeypatch.setattr(preflight, "RESPONSE_TIMEOUT_SECONDS", 0.01)

    async def check_timeout():
        try:
            await preflight._receive_request(UnrelatedMessageWebSocket(), 1)
        except TimeoutError:
            return
        raise AssertionError("unrelated messages must not extend the response deadline")

    asyncio.run(check_timeout())

def test_workflow_guard_detects_shell_and_indirect_token_expansions():
    shell_references = (
        'printf "%s" "$DERIV_API_TOKEN"',
        'printf "%s" "${DERIV_API_TOKEN}"',
        'printf "%s" "${DERIV_API_TOKEN:-}"',
        'printf "%s" "${!DERIV_API_TOKEN}"',
        "printenv DERIV_API_TOKEN",
        "printf %s %DERIV_API_TOKEN%",
        "echo $env:DERIV_API_TOKEN",
        "echo ${{ env.DERIV_API_TOKEN }}",
        "echo ${{ toJSON(secrets) }}",
        "echo ${{ secrets['DERIV_API_TOKEN'] }}",
        "echo ${{ secrets.DERIV_API_TOKEN }}",
    )
    expected_path = "workflow.jobs.untrusted.steps[0].run"
    for reference in shell_references:
        workflow = {
            "jobs": {
                "untrusted": {
                    "steps": [{"run": reference}],
                }
            }
        }
        assert _sensitive_workflow_reference_paths(workflow) == {expected_path}
