from app.forex_oanda import OandaBroker, OandaConfig


def test_oanda_practice_url_and_live_refusal():
    import pytest
    assert OandaConfig("acct", "token", True).base_url == "https://api-fxpractice.oanda.com"
    with pytest.raises(Exception, match="practice/demo-only"):
        OandaConfig("acct", "token", False)


def test_oanda_market_order_payload(monkeypatch):
    broker = OandaBroker(OandaConfig("acct", "token", True))
    captured = {}
    def fake(method, path, **kwargs):
        captured.update(kwargs)
        return {
            "lastTransactionID": "2",
            "orderCreateTransaction": {"id": "1"},
            "orderFillTransaction": {"units": "1000", "price": "1.10000"},
        }
    monkeypatch.setattr(broker, "_request", fake)
    monkeypatch.setattr(broker, "market_info", lambda instrument: {"tradeUnitsPrecision": 0, "displayPrecision": 5, "minimumTradeSize": 1, "maximumOrderUnits": 1000000})
    out = broker.market_order("EUR_USD", "buy", 1000, "cid-1", 1.09, 1.12)
    order = captured["json"]["order"]
    assert order["units"] == "1000"
    assert order["clientExtensions"]["id"] == "cid-1"
    assert order["stopLossOnFill"]["price"].startswith("1.09")
    assert order["takeProfitOnFill"]["price"].startswith("1.12")
    assert out["status"] == "closed"
    broker.close()



def test_oanda_order_normalization(monkeypatch):
    from app.forex_oanda import OandaBroker, OandaConfig
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    b._request = lambda method, path, **kwargs: {"order": {"id":"42","state":"FILLED","clientExtensions":{"id":"cid-1"}}, "orderFillTransaction":{"units":"10","price":"1.2345"}}
    result = b.order("42")
    assert result["id"] == "42"
    assert result["status"] == "closed"
    assert result["filled"] == 10
    assert result["_atlas_filled_quantity_reported"] is True
    assert result["clientOrderId"] == "cid-1"


def test_oanda_quote_age_and_practice_stream_url():
    from datetime import datetime, timezone, timedelta
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    fresh = (datetime.now(timezone.utc) - timedelta(seconds=0.2)).isoformat().replace("+00:00", "Z")
    assert b.quote_age_seconds(fresh) < 2
    assert b.pricing_stream_url() == "https://stream-fxpractice.oanda.com/v3/accounts/acct/pricing/stream"


def test_oanda_practice_quote_validation(monkeypatch):
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    def fake(method, path, **kwargs):
        if path.endswith("/pricing"):
            return {"prices": [{"instrument": "EUR_USD", "tradeable": True, "time": ts,
                                 "bids": [{"price": "1.10000", "liquidity": 100000}],
                                 "asks": [{"price": "1.10002", "liquidity": 100000}]}]}
        return {"instruments": [{"name":"EUR_USD", "tradeUnitsPrecision":0, "minimumTradeSize":"1", "maximumOrderUnits":"1000000"}]}
    b._request = fake
    out = b.validate_practice_quote("EUR_USD", 3)
    assert out["tradeable"] is True
    assert out["ask"] == 1.10002
    assert out["spread"] > 0


def test_oanda_practice_quote_rejects_stale(monkeypatch):
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    from datetime import datetime, timezone, timedelta
    ts = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    b._request = lambda method, path, **kwargs: ({"prices": [{"instrument":"EUR_USD","tradeable":True,"time":ts,"bids":[{"price":"1.1"}],"asks":[{"price":"1.1001"}]}]} if path.endswith("/pricing") else {"instruments":[{"name":"EUR_USD"}]})
    import pytest
    with pytest.raises(Exception, match="stale"):
        b.validate_practice_quote("EUR_USD", 3)


def test_oanda_direct_client_order_lookup(monkeypatch):
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    calls = []
    def fake(method, path, **kwargs):
        calls.append(path)
        if path.endswith("/orders/@cid-7"):
            return {"order": {"id": "77"}}
        return {"order": {"id": "77", "state": "FILLED", "clientExtensions": {"id": "cid-7"}},
                "orderFillTransaction": {"units": "100", "price": "1.2"}}
    b._request = fake
    out = b.find_order_by_client_id("cid-7")
    assert out["id"] == "77"
    assert calls[0].endswith("/orders/@cid-7")


def test_oanda_transactions_since_and_stream_urls():
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    captured = {}
    b._request = lambda method, path, **kwargs: captured.update(path=path, params=kwargs.get("params")) or {"lastTransactionID":"9","transactions":[]}
    out = b.transactions_since("8")
    assert out["lastTransactionID"] == "9"
    assert captured["params"] == {"id":"8"}
    assert b.transaction_stream_url().endswith("/v3/accounts/acct/transactions/stream")


def test_oanda_stream_line_parser():
    from app.forex_oanda import OandaBroker
    assert OandaBroker.parse_stream_line('{"type":"HEARTBEAT","lastTransactionID":"10"}')["type"] == "HEARTBEAT"
    assert OandaBroker.parse_stream_line("not-json") is None


def test_oanda_account_changes_uses_cursor():
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    captured = {}
    b._request = lambda method, path, **kwargs: captured.update(path=path, params=kwargs.get("params")) or {
        "lastTransactionID": "12", "changes": {"ordersCreated": []}, "state": {}
    }
    out = b.account_changes("10")
    assert out["lastTransactionID"] == "12"
    assert captured["path"].endswith("/accounts/acct/changes")
    assert captured["params"] == {"sinceTransactionID": "10"}


def test_oanda_resolve_unknown_is_read_only(monkeypatch):
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    calls = []
    b.find_order_by_client_id = lambda cid: calls.append(("lookup", cid)) or {
        "id": "77", "status": "closed", "filled": 100, "average": 1.2, "price": 1.2, "clientOrderId": cid
    }
    def fail(*args, **kwargs):
        raise AssertionError("resolve_unknown_order must not resubmit an order")
    b.market_order = fail
    out = b.resolve_unknown_order("cid-timeout", "8")
    assert out["id"] == "77"
    assert calls == [("lookup", "cid-timeout")]


def test_oanda_resolve_unknown_uses_transaction_fallback():
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    b.find_order_by_client_id = lambda cid: None
    b.transactions_since = lambda tx: {"transactions": [{"id": "90", "orderID": "77",
        "clientExtensions": {"id": "cid-late"}}], "lastTransactionID": "90"}
    b.order = lambda oid: {"id": oid, "status": "closed", "filled": 100, "average": 1.2, "price": 1.2, "clientOrderId": "cid-late"}
    out = b.resolve_unknown_order("cid-late", "89")
    assert out["id"] == "77"
    assert out["status"] == "closed"


def test_oanda_resolve_unknown_without_cursor_does_not_guess():
    b = OandaBroker.__new__(OandaBroker)
    b.config = OandaConfig("acct", "token", True)
    b.find_order_by_client_id = lambda cid: None
    out = b.resolve_unknown_order("cid-missing")
    assert out is None


def test_oanda_remote_protocol_failure_is_unknown_not_safe_to_retry(monkeypatch):
    import httpx
    import pytest
    from app.forex_oanda import OandaUnknown

    broker = OandaBroker(OandaConfig("acct", "token", True))

    def fail_after_transport_drop(*args, **kwargs):
        raise httpx.RemoteProtocolError("connection closed before response was received")

    monkeypatch.setattr(broker.client, "request", fail_after_transport_drop)
    try:
        with pytest.raises(OandaUnknown, match="connection closed"):
            broker._request("POST", "/v3/accounts/acct/orders")
    finally:
        broker.close()



def test_oanda_server_error_on_order_submit_is_unknown_not_safe_to_retry(monkeypatch):
    import httpx
    import pytest
    from app.forex_oanda import OandaBroker, OandaConfig, OandaUnknown

    broker = OandaBroker(OandaConfig("acct", "token", True))
    monkeypatch.setattr(broker, "validate_order_units", lambda instrument, units: units)
    request = httpx.Request("POST", "https://api-fxpractice.oanda.com/v3/accounts/acct/orders")
    response = httpx.Response(500, json={"errorMessage": "temporary server failure"}, request=request)
    monkeypatch.setattr(broker.client, "request", lambda *args, **kwargs: response)
    try:
        with pytest.raises(OandaUnknown, match="HTTP 500"):
            broker.market_order("EUR_USD", "buy", 1, "cid-500")
    finally:
        broker.close()


def test_oanda_unknown_direct_lookup_is_not_hidden_by_history_fallback():
    import pytest
    from app.forex_oanda import OandaBroker, OandaConfig, OandaUnknown

    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("acct", "token", True)
    calls = []

    def unavailable(method, path, **kwargs):
        calls.append(path)
        raise OandaUnknown("temporary lookup transport failure")

    broker._request = unavailable
    with pytest.raises(OandaUnknown, match="temporary lookup transport failure"):
        broker.find_order_by_client_id("cid-unknown")
    assert len(calls) == 1
    assert calls[0].endswith("/orders/@cid-unknown")

def test_oanda_saturated_order_history_does_not_claim_order_absent():
    import pytest
    from app.forex_oanda import OandaBroker, OandaConfig, OandaError, OandaUnknown

    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("acct", "token", True)

    def fake(method, path, **kwargs):
        if "/orders/@" in path:
            raise OandaError("client order lookup returned not found")
        assert kwargs["params"] == {"count": 3}
        return {"orders": [{"id": str(i), "clientExtensions": {"id": f"other-{i}"}} for i in range(3)]}

    broker._request = fake
    with pytest.raises(OandaUnknown, match="reached its 3-record limit"):
        broker.find_order_by_client_id("cid-missing", count=3)


def test_oanda_short_order_history_can_prove_no_matching_order_in_returned_page():
    from app.forex_oanda import OandaBroker, OandaConfig, OandaError

    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("acct", "token", True)

    def fake(method, path, **kwargs):
        if "/orders/@" in path:
            raise OandaError("client order lookup returned not found")
        return {"orders": [{"id": "1", "clientExtensions": {"id": "other"}}]}

    broker._request = fake
    assert broker.find_order_by_client_id("cid-missing", count=3) is None




def test_oanda_fee_history_requires_exact_filled_order_transaction_and_account_currency():
    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("practice-account", "practice-token", True)
    calls = []

    def fake(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path.endswith("/orders/77"):
            return {"order": {
                "id": "77", "state": "FILLED", "instrument": "EUR_USD",
                "fillingTransactionID": "91",
            }}
        if path.endswith("/transactions/91"):
            return {"transaction": {
                "id": "91", "type": "ORDER_FILL", "orderID": "77",
                "instrument": "EUR_USD", "units": "100", "price": "1.1000",
                "commission": "0.25",
            }}
        if path.endswith("/accounts/practice-account"):
            return {"account": {"currency": "USD"}}
        raise AssertionError(f"unexpected OANDA request: {path}")

    broker._request = fake
    history = broker.fetch_order_fee_history("77", "EUR_USD", "100")
    assert history == [{
        "id": "91", "order": "77", "amount": "100", "price": "1.1",
        "fee": {"cost": "0.25", "currency": "USD"},
    }]
    assert [path.rsplit("/", 1)[-1] for _method, path, _kwargs in calls] == [
        "77", "91", "practice-account"
    ]


def test_oanda_fee_history_rejects_wrong_transaction_order_or_partial_quantity():
    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("practice-account", "practice-token", True)

    def fake(method, path, **kwargs):
        if path.endswith("/orders/77"):
            return {"order": {
                "id": "77", "state": "FILLED", "fillingTransactionID": "91"
            }}
        if path.endswith("/transactions/91"):
            return {"transaction": {
                "id": "91", "type": "ORDER_FILL", "orderID": "other-order",
                "instrument": "EUR_USD", "units": "100", "price": "1.1",
                "commission": "0.25",
            }}
        if path.endswith("/accounts/practice-account"):
            return {"account": {"currency": "USD"}}
        raise AssertionError(path)

    broker._request = fake
    assert broker.fetch_order_fee_history("77", "EUR_USD", "100") is None


def test_oanda_pending_fee_reconciliation_uses_verified_transaction_history():
    from pathlib import Path

    source = Path("app/execution.py").read_text(encoding="utf-8")
    assert "if fee_pending:" in source
    assert "broker.fetch_order_fee_history" in source
    assert "expected_order_id=expected_fee_order_id" in source
    assert "symbol=trade_symbol" in source



def test_oanda_order_without_embedded_fill_marks_quantity_as_unreported():
    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("acct", "token", True)
    broker._request = lambda method, path, **kwargs: {
        "order": {
            "id": "77",
            "state": "FILLED",
            "fillingTransactionID": "91",
            "clientExtensions": {"id": "cid-77"},
        }
    }
    order = broker.order("77")
    assert order["status"] == "closed"
    assert order["filled"] == 0
    assert order["_atlas_filled_quantity_reported"] is False


def test_oanda_fee_history_transport_failure_does_not_raise_out_of_reconcile():
    import asyncio
    from app import execution

    class FailingBroker:
        def fetch_order_fee_history(self, *args, **kwargs):
            raise TimeoutError("transaction history is temporarily unavailable")

    history = asyncio.run(
        execution._fetch_oanda_order_fee_history_or_none(
            FailingBroker(),
            "77",
            "EUR_USD",
            "100",
            trade_id=912,
        )
    )
    assert history is None

    # The reconciliation caller can still apply the unchanged order snapshot;
    # only fee certification is skipped by this helper.
    order = {"id": "77", "status": "closed", "filled": 0, "remaining": 100}
    assert order["status"] == "closed"
    assert order["filled"] == 0
    assert "_atlas_fee_history_complete" not in order



def test_oanda_cross_currency_practice_fee_uses_transaction_time_quote_conversion():
    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("practice-account", "practice-token", True)

    def fake(method, path, **kwargs):
        if path.endswith("/orders/77"):
            return {"order": {
                "id": "77", "state": "FILLED", "instrument": "EUR_GBP",
                "fillingTransactionID": "91",
            }}
        if path.endswith("/transactions/91"):
            return {"transaction": {
                "id": "91", "type": "ORDER_FILL", "orderID": "77",
                "instrument": "EUR_GBP", "units": "100", "price": "0.8500",
                "commission": "0.25",
                "homeConversionFactors": {
                    "gainQuoteHome": "1.24",
                    "lossQuoteHome": "1.25",
                    "gainBaseHome": "1.10",
                    "lossBaseHome": "1.11",
                },
            }}
        if path.endswith("/accounts/practice-account"):
            return {"account": {"currency": "USD"}}
        raise AssertionError(path)

    broker._request = fake
    history = broker.fetch_order_fee_history("77", "EUR_GBP", "100")

    assert history == [{
        "id": "91",
        "order": "77",
        "amount": "100",
        "price": "0.85",
        "fee": {"cost": "0.2", "currency": "GBP"},
    }]


def test_oanda_cross_currency_practice_fee_fails_closed_without_valid_conversion():
    for conversion_factors in (
        None,
        {},
        {"lossQuoteHome": "0"},
        {"lossQuoteHome": "-1"},
        {"lossQuoteHome": "NaN"},
        {"lossQuoteHome": "Infinity"},
        {"lossQuoteHome": "1e-9999999"},
        {"lossQuoteHome": "1e9999999"},
    ):
        broker = OandaBroker.__new__(OandaBroker)
        broker.config = OandaConfig("practice-account", "practice-token", True)

        def fake(method, path, **kwargs):
            if path.endswith("/orders/77"):
                return {"order": {
                    "id": "77", "state": "FILLED", "instrument": "EUR_GBP",
                    "fillingTransactionID": "91",
                }}
            if path.endswith("/transactions/91"):
                transaction = {
                    "id": "91", "type": "ORDER_FILL", "orderID": "77",
                    "instrument": "EUR_GBP", "units": "100", "price": "0.8500",
                    "commission": "0.25",
                }
                if conversion_factors is not None:
                    transaction["homeConversionFactors"] = conversion_factors
                return {"transaction": transaction}
            if path.endswith("/accounts/practice-account"):
                return {"account": {"currency": "USD"}}
            raise AssertionError(path)

        broker._request = fake
        assert broker.fetch_order_fee_history("77", "EUR_GBP", "100") is None

def test_oanda_cross_currency_fee_history_reaches_verified_quote_fee_reconciliation():
    from app import execution

    broker = OandaBroker.__new__(OandaBroker)
    broker.config = OandaConfig("practice-account", "practice-token", True)

    def fake(method, path, **kwargs):
        if path.endswith("/orders/77"):
            return {"order": {
                "id": "77", "state": "FILLED", "instrument": "EUR_GBP",
                "fillingTransactionID": "91",
            }}
        if path.endswith("/transactions/91"):
            return {"transaction": {
                "id": "91", "type": "ORDER_FILL", "orderID": "77",
                "instrument": "EUR_GBP", "units": "100", "price": "0.8500",
                "commission": "0.25",
                "homeConversionFactors": {"lossQuoteHome": "1.25"},
            }}
        if path.endswith("/accounts/practice-account"):
            return {"account": {"currency": "USD"}}
        raise AssertionError(path)

    broker._request = fake
    history = broker.fetch_order_fee_history("77", "EUR_GBP", "100")
    order = {
        "id": "77",
        "status": "closed",
        "filled": 0,
        "_atlas_filled_quantity_reported": False,
    }

    verified = execution._merge_verified_oanda_fee_history(
        order,
        history,
        expected_order_id="77",
        stored_filled_quantity="100",
        symbol="EUR_GBP",
    )

    assert verified is not None
    assert verified["fees"] == [{"cost": "0.2", "currency": "GBP"}]
    assert verified["_atlas_fee_history_complete"] is True

