#!/usr/bin/env python3
"""Read-only Deriv demo-account authentication and balance preflight.

This script sends only authorize and balance requests. It never submits a proposal,
buy, sell, contract, payment, or account mutation. The public application ID is
read from DERIV_APP_ID; the account token is read from DERIV_API_TOKEN. Neither
value is printed.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
from typing import Any

EXPECTED_LOGINID = "DOT93442996"
DERIV_WS_ENDPOINT = "wss://ws.derivws.com/websockets/v3"
RESPONSE_TIMEOUT_SECONDS = 15


def _scopes_from_authorize(value: Any) -> set[str]:
    raw = value.get("scopes", value.get("scope", [])) if isinstance(value, dict) else []
    if isinstance(raw, str):
        values = raw.replace(",", " ").split()
    elif isinstance(raw, (list, tuple, set)):
        values = raw
    else:
        values = []
    return {str(item).strip().lower() for item in values if str(item).strip()}


def _is_virtual(value: Any) -> bool:
    return value is True or (not isinstance(value, bool) and str(value).strip() == "1")


async def _receive_request(ws: Any, request_id: int) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RESPONSE_TIMEOUT_SECONDS
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for the correlated Deriv response")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        response = json.loads(raw)
        if not isinstance(response, dict):
            continue
        echoed_id = response.get("req_id")
        if echoed_id is None:
            echo_request = response.get("echo_req")
            if isinstance(echo_request, dict):
                echoed_id = echo_request.get("req_id")
        if echoed_id == request_id:
            return response


async def verify(app_id: str, token: str) -> int:
    import websockets

    url = f"{DERIV_WS_ENDPOINT}?app_id={app_id}"
    try:
        async with websockets.connect(
            url,
            open_timeout=15,
            close_timeout=5,
            ping_interval=20,
            ping_timeout=10,
            max_size=1_000_000,
        ) as ws:
            await asyncio.wait_for(
                ws.send(json.dumps({"authorize": token, "req_id": 1})),
                timeout=10,
            )
            auth_response = await _receive_request(ws, 1)
            if auth_response.get("error"):
                code = str((auth_response.get("error") or {}).get("code") or "provider_error")
                print(f"Deriv demo preflight: FAIL (authorization rejected: {code})")
                return 1

            auth = auth_response.get("authorize")
            if not isinstance(auth, dict):
                print("Deriv demo preflight: FAIL (authorization identity missing)")
                return 1

            loginid = str(auth.get("loginid") or "").strip()
            if loginid != EXPECTED_LOGINID:
                print("Deriv demo preflight: FAIL (authorized account does not match expected demo account)")
                return 1
            if not _is_virtual(auth.get("is_virtual")):
                print("Deriv demo preflight: FAIL (Deriv did not confirm this is a virtual account)")
                return 1

            scopes = _scopes_from_authorize(auth)
            if scopes != {"read"}:
                print("Deriv demo preflight: FAIL (token scopes are not exactly read-only)")
                return 1

            await asyncio.wait_for(
                ws.send(json.dumps({"balance": 1, "req_id": 2})),
                timeout=10,
            )
            balance_response = await _receive_request(ws, 2)
            if balance_response.get("error"):
                code = str((balance_response.get("error") or {}).get("code") or "provider_error")
                print(f"Deriv demo preflight: FAIL (balance request rejected: {code})")
                return 1

            balance_data = balance_response.get("balance")
            if not isinstance(balance_data, dict):
                print("Deriv demo preflight: FAIL (balance response missing)")
                return 1
            raw_amount = balance_data.get("balance")
            if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float)):
                print("Deriv demo preflight: FAIL (balance value invalid)")
                return 1
            amount = float(raw_amount)
            if not math.isfinite(amount) or amount < 0:
                print("Deriv demo preflight: FAIL (balance value invalid)")
                return 1

            currency = str(balance_data.get("currency") or auth.get("currency") or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", currency):
                print("Deriv demo preflight: FAIL (balance currency missing or invalid)")
                return 1

            print(
                "Deriv demo preflight: PASS "
                f"(account={EXPECTED_LOGINID}, virtual=true, scopes=read-only, "
                f"balance={amount:.2f} {currency}; no trade or payment request sent)"
            )
            return 0
    except Exception as exc:
        # Exception details can include provider/session data; emit only the type.
        print(f"Deriv demo preflight: FAIL ({type(exc).__name__}; details suppressed)")
        return 1


def main() -> int:
    raw_app_id = os.environ.get("DERIV_APP_ID", "").strip()
    token = os.environ.get("DERIV_API_TOKEN", "").strip()

    missing = []
    if not raw_app_id:
        missing.append("repository Actions variable DERIV_APP_ID")
    if not token:
        missing.append("repository Actions secret DERIV_API_TOKEN")
    if missing:
        print("Deriv demo preflight: NOT VERIFIED (missing " + ", ".join(missing) + ")")
        return 2

    try:
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", raw_app_id):
            raise ValueError
        app_id = raw_app_id
    except ValueError:
        print("Deriv demo preflight: FAIL (DERIV_APP_ID must contain 1-64 letters or digits)")
        return 1

    if os.environ.get("DERIV_LIVE_ENABLED", "false").strip().lower() != "false":
        print("Deriv demo preflight: FAIL (DERIV_LIVE_ENABLED must remain false)")
        return 1

    return asyncio.run(verify(app_id, token))


if __name__ == "__main__":
    sys.exit(main())
