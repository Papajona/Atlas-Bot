"""Open customer-paper orders must retain their persisted type and limit price."""
import asyncio
from decimal import Decimal

from app import customer_paper_lifecycle as lifecycle


def test_open_order_recovery_returns_limit_order_type_and_price(monkeypatch):
    row = {
        "order_id": "e5aa6c04-df89-44f3-9c06-dc08cf79e3a9",
        "client_order_id": "customer-limit-1",
        "venue": "binance",
        "market_type": "spot",
        "symbol": "BTC/USDT",
        "side": "BUY",
        "order_type": "LIMIT",
        "limit_price": Decimal("65000"),
        "quantity": Decimal("0.01"),
        "metadata_json": {"timeframe": "1h"},
        "filled_quantity": Decimal("0"),
        "status": "SUBMITTED",
    }

    class _Result:
        def mappings(self):
            return self

        def all(self):
            return [row]

    class _Connection:
        def __init__(self):
            self.statements = []

        async def execute(self, statement, _params=None):
            sql = str(statement)
            self.statements.append(sql)
            return _Result()

    connection = _Connection()

    class _Context:
        async def __aenter__(self):
            return connection

        async def __aexit__(self, *_args):
            return False

    class _Engine:
        def begin(self):
            return _Context()

        async def dispose(self):
            return None

    async def ready():
        return None

    monkeypatch.setattr(lifecycle, "_assert_customer_paper_ready", ready)
    monkeypatch.setattr(lifecycle, "_paper_engine", _Engine)

    orders = asyncio.run(lifecycle.list_open_customer_paper_orders(customer_id=314))

    assert len(orders) == 1
    assert orders[0]["order_type"] == "LIMIT"
    assert orders[0]["limit_price"] == "65000.000000000000000000"
    assert "o.order_type" in connection.statements[-1]
    assert "o.limit_price" in connection.statements[-1]
