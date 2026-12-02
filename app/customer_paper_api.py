"""Customer-authenticated, isolated spot paper-order API.

This router never calls a broker, never writes the public trading ledger, and never
accepts a caller-supplied fill price. All fills come from validated completed CCXT spot
bars and are committed with the customer-paper journal. The feature is disabled until
the database/schema preflight and independent paper-only safety gates pass.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from typing import Any, Awaitable, Callable, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError

from .config import settings
from .execution_costs import market_impact_bps
from .db import AppState, SessionLocal
from .customer_paper_ledger import (
    CustomerPaperIdempotencyConflict,
    CustomerPaperLedgerBlocked,
    CustomerPaperLedgerUnavailable,
    CustomerPaperLedgerInvariantError,
    is_transient_database_error,
    get_customer_paper_balances,
)
from .customer_paper_lifecycle import (
    CustomerPaperMarkVerificationError,
    CustomerPaperOrderConflict,
    cancel_customer_paper_order,
    expire_customer_paper_order,
    get_customer_paper_fill_for_bar,
    get_customer_paper_order,
    get_customer_paper_positions,
    list_open_customer_paper_orders,
    list_customer_paper_order_history,
    record_customer_paper_fill,
    register_customer_paper_market_bar,
    verify_customer_paper_market_bar_provenance,
    submit_customer_paper_order,
)
from .trading_core import PROFILES
from .distributed import allow_rate_limit


_TIMEFRAME_SECONDS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
}
_PAPER_MARKET_IMPACT_RETURN_LOOKBACK = 20


def _manual_customer_paper_fee_bps() -> Decimal:
    """Use the shared customer spot-paper fee for affordability and fill accounting."""
    from .customer_paper_flow import _cost_inputs

    fee_bps, _slippage_bps, _status = _cost_inputs()
    return max(Decimal("0"), fee_bps)




def _paper_market_bar_key(*, venue: str, symbol: str, timeframe: str, bar_at: datetime) -> str:
    """Reproduce the durable market-bar key without registering its shared budget."""
    stamp = bar_at.astimezone(timezone.utc)
    material = (
        f"paper-market-bar-v1|{str(venue or '').strip().lower()}|spot|"
        f"{str(symbol or '').strip().upper()}|{str(timeframe or '').strip().lower()}|{stamp.isoformat()}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _paper_preflight_completed_bar(
    order: dict[str, Any],
    bar: dict[str, Any],
    df: Any,
    *,
    timeframe: str,
) -> tuple[Decimal | None, float | None]:
    """Validate all fill-price history before the durable shared budget is registered."""
    values = bar["values"]
    limit = Decimal(order["limit_price"]) if order.get("limit_price") is not None else None
    side = str(order.get("side") or "").upper()
    reference_price: Decimal | None = None
    if str(order.get("order_type") or "").upper() == "MARKET":
        reference_price = values["open"]
    elif side == "BUY" and limit is not None and values["low"] <= limit:
        reference_price = min(values["open"], limit)
    elif side == "SELL" and limit is not None and values["high"] >= limit:
        reference_price = max(values["open"], limit)

    if reference_price is None:
        return None, None

    bar_position = int(df.index.get_loc(bar["timestamp"]))
    volatility = _paper_market_impact_volatility(
        df, bar_position=bar_position, timeframe=timeframe
    )
    return reference_price, volatility


async def _market_bar_contexts_off_loop(df: Any, *, symbol: str, timeframe: str) -> list[dict[str, Any]]:
    """Build per-candle contexts away from the event loop for large anchored replays."""
    return await asyncio.to_thread(
        _market_bar_contexts,
        df,
        symbol=symbol,
        timeframe=timeframe,
    )


def _paper_market_impact_volatility(df: Any, *, bar_position: int, timeframe: str) -> float:
    """Require the complete contiguous return window used to price a paper fill."""
    timeframe_seconds = _TIMEFRAME_SECONDS.get(str(timeframe))
    if timeframe_seconds is None:
        raise HTTPException(409, "Paper market-impact volatility timeframe is unsupported")
    lookback = _PAPER_MARKET_IMPACT_RETURN_LOOKBACK
    start_position = int(bar_position) - lookback
    if start_position < 0:
        raise HTTPException(
            409,
            "Insufficient contiguous completed-candle history for the full paper market-impact volatility window; reconcile the order before advancing",
        )
    history = df.iloc[start_position:int(bar_position) + 1]
    if len(history) != lookback + 1 or "close" not in history.columns:
        raise HTTPException(
            409,
            "Incomplete completed-candle history for paper market-impact volatility; reconcile the order before advancing",
        )
    timestamps = [_timestamp(value, "volatility history bar") for value in history.index]
    expected_interval = float(timeframe_seconds)
    if any(
        (later - earlier).total_seconds() != expected_interval
        for earlier, later in zip(timestamps, timestamps[1:])
    ):
        raise HTTPException(
            409,
            "Non-contiguous completed-candle history for paper market-impact volatility; reconcile the order before advancing",
        )
    returns = (
        history["close"]
        .astype(float)
        .pct_change(fill_method=None)
        .replace([float("inf"), float("-inf")], float("nan"))
        .dropna()
    )
    if len(returns) != lookback:
        raise HTTPException(
            409,
            "Incomplete return history for paper market-impact volatility; reconcile the order before advancing",
        )
    volatility = float(returns.std(ddof=0))
    if not math.isfinite(volatility) or volatility < 0:
        raise HTTPException(409, "Market volatility estimate is invalid")
    return volatility


# Share a very fresh, verified OHLCV snapshot across customer requests for the
# same market. The per-key lock collapses concurrent cache misses without
# serializing unrelated symbols/timeframes behind an exchange round trip.
_PAPER_MARKET_SNAPSHOT_TTL_SECONDS = 3.0
_PAPER_MARKET_SNAPSHOT_MAX_ENTRIES = 64
_PAPER_MARKET_RATE_LIMIT_PER_MINUTE = 12
_PAPER_MARKET_SNAPSHOTS: OrderedDict[
    tuple[int, str, str, int, int], tuple[float, Any, Callable[..., Any]]
] = OrderedDict()
_PAPER_MARKET_SNAPSHOT_LOCKS: OrderedDict[
    tuple[int, str, str, int, int], asyncio.Lock
] = OrderedDict()
_PAPER_MARKET_SNAPSHOT_CACHE_LOCK = asyncio.Lock()


async def _fetch_verified_market_snapshot(
    *,
    customer_id: int,
    symbol: str,
    timeframe: str,
    market_data: Callable[..., Any],
    market_request_type: type,
    earliest_required_at: datetime | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Throttle and cache verified bars, extending replay history to the order's submission."""
    allowed, _remaining = await allow_rate_limit(
        f"customer-paper-market:{int(customer_id)}",
        limit=_PAPER_MARKET_RATE_LIMIT_PER_MINUTE,
        window_seconds=60,
    )
    if not allowed:
        raise HTTPException(429, "Customer paper market-data request rate limit exceeded")

    timeframe_seconds = _TIMEFRAME_SECONDS.get(str(timeframe))
    if not timeframe_seconds:
        raise HTTPException(422, "Unsupported paper-order timeframe")
    required_bars = max(
        25,
        max(1, int(settings.paper_order_ttl_bars))
        + max(1, int(settings.paper_fill_latency_bars))
        + 1,
    )
    # N candles span N-1 timeframe intervals. Counting N full intervals
    # overstates the fetch window by one entire candle (notably for daily bars).
    required_history_seconds = max(0, required_bars - 1) * timeframe_seconds
    days = max(1, (required_history_seconds + 86_399) // 86_400)
    if earliest_required_at is not None:
        earliest = earliest_required_at
        if earliest.tzinfo is None or earliest.utcoffset() is None:
            raise HTTPException(409, "Persisted paper-order submission timestamp must be timezone-aware")
        now_utc = datetime.now(timezone.utc)
        earliest_utc = earliest.astimezone(timezone.utc)
        fill_latency_bars = max(1, int(settings.paper_fill_latency_bars))
        prefill_context_bars = max(
            0, _PAPER_MARKET_IMPACT_RETURN_LOOKBACK - fill_latency_bars
        )
        # The earliest candle needed for the first eligible fill is 20 returns
        # before submission + fill latency, not 20 returns before the end of TTL.
        # Keep the submission candle in the request when latency exceeds the
        # volatility lookback.
        required_start = min(
            earliest_utc,
            earliest_utc - timedelta(seconds=prefill_context_bars * timeframe_seconds),
        )
        # Daily orders can remain pending for 24 bars while fill pricing still
        # requires 19 completed returns before the first eligible candle. Support
        # that full replay span rather than stranding valid orders after ~11 days.
        maximum_replay_days = 60
        supported_start = now_utc - timedelta(days=maximum_replay_days)
        if required_start < supported_start:
            raise HTTPException(
                409,
                "Paper-order replay requires pre-fill volatility history older than the supported 60-day candle window; reconcile the order before advancing",
            )
        anchored_seconds = max(0.0, (now_utc - required_start).total_seconds())
        anchored_days = max(1, int(math.ceil(anchored_seconds / 86_400)))
        days = min(maximum_replay_days, max(days, anchored_days))
    else:
        # Initial, unanchored submissions retain the endpoint's historical
        # 30-day cap. TTL/latency settings can calculate 31 bars for daily
        # candles; an N-bar window spans only N-1 complete intervals.
        days = min(days, 30)
    # Cache only within the same expected completed-candle generation. A
    # three-second cache alone can otherwise serve yesterday's bar after the
    # caller clock or market advances during a fast test/recovery cycle.
    expected_closed_bar_generation = (
        int(datetime.now(timezone.utc).timestamp()) // timeframe_seconds
    )
    # Scope cached frames to the adapter instance as well as the market identity.
    # Retaining the callable in the value prevents its object ID being reused.
    key = (
        id(market_data),
        str(symbol).strip().upper(),
        str(timeframe),
        expected_closed_bar_generation,
        days,
    )
    request = market_request_type(
        asset="crypto",
        symbol=symbol,
        exchange="binance",
        timeframe=timeframe,
        days=days,
    )

    async with _PAPER_MARKET_SNAPSHOT_CACHE_LOCK:
        now = time.monotonic()
        cached = _PAPER_MARKET_SNAPSHOTS.get(key)
        if (
            cached is not None
            and cached[2] is market_data
            and now - cached[0] < _PAPER_MARKET_SNAPSHOT_TTL_SECONDS
        ):
            _PAPER_MARKET_SNAPSHOTS.move_to_end(key)
            frame = cached[1]
            return frame, _market_bar_context(frame, symbol=symbol, timeframe=timeframe)

        key_lock = _PAPER_MARKET_SNAPSHOT_LOCKS.get(key)
        if key_lock is None:
            key_lock = asyncio.Lock()
            _PAPER_MARKET_SNAPSHOT_LOCKS[key] = key_lock
        _PAPER_MARKET_SNAPSHOT_LOCKS.move_to_end(key)
        while len(_PAPER_MARKET_SNAPSHOT_LOCKS) > _PAPER_MARKET_SNAPSHOT_MAX_ENTRIES * 2:
            old_key, old_lock = next(iter(_PAPER_MARKET_SNAPSHOT_LOCKS.items()))
            if old_lock.locked():
                _PAPER_MARKET_SNAPSHOT_LOCKS.move_to_end(old_key)
                if all(lock.locked() for lock in _PAPER_MARKET_SNAPSHOT_LOCKS.values()):
                    break
            else:
                _PAPER_MARKET_SNAPSHOT_LOCKS.pop(old_key, None)

    async with key_lock:
        async with _PAPER_MARKET_SNAPSHOT_CACHE_LOCK:
            now = time.monotonic()
            cached = _PAPER_MARKET_SNAPSHOTS.get(key)
            if (
            cached is not None
            and cached[2] is market_data
            and now - cached[0] < _PAPER_MARKET_SNAPSHOT_TTL_SECONDS
        ):
                _PAPER_MARKET_SNAPSHOTS.move_to_end(key)
                frame = cached[1]
                return frame, _market_bar_context(frame, symbol=symbol, timeframe=timeframe)

        frame = await asyncio.to_thread(market_data, request)
        # Validate before caching. A malformed, stale, or wrong-venue response
        # must never become a shared snapshot for later customers.
        context = _market_bar_context(frame, symbol=symbol, timeframe=timeframe)
        async with _PAPER_MARKET_SNAPSHOT_CACHE_LOCK:
            _PAPER_MARKET_SNAPSHOTS[key] = (time.monotonic(), frame, market_data)
            _PAPER_MARKET_SNAPSHOTS.move_to_end(key)
            while len(_PAPER_MARKET_SNAPSHOTS) > _PAPER_MARKET_SNAPSHOT_MAX_ENTRIES:
                _PAPER_MARKET_SNAPSHOTS.popitem(last=False)
        return frame, context

_VIRTUAL_STARTING_CASH = Decimal("10000")
_DECIMAL_QUANTUM = Decimal("0.000000000000000001")


class CustomerPaperOrderRequest(BaseModel):
    client_order_id: str = Field(min_length=1, max_length=180)
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,15}/USDT$")
    side: Literal["BUY", "SELL"]
    quantity: Decimal = Field(gt=0, max_digits=38, decimal_places=18)
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    limit_price: Decimal | None = Field(default=None, gt=0, max_digits=38, decimal_places=18)
    timeframe: Literal["1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"] = "1h"

    @model_validator(mode="after")
    def validate_order_type(self):
        if self.order_type == "LIMIT" and self.limit_price is None:
            raise ValueError("limit_price is required for LIMIT orders")
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise ValueError("limit_price must be omitted for MARKET orders")
        return self


class CustomerPaperCancelRequest(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=150)


def _decimal_text(value: Decimal | str | int | float) -> str:
    with localcontext() as context:
        context.prec = 50
        number = Decimal(str(value)).quantize(_DECIMAL_QUANTUM, rounding=ROUND_HALF_EVEN)
    if not number.is_finite():
        raise ValueError("decimal value must be finite")
    return format(number, "f")


def _timestamp(value: Any, name: str) -> datetime:
    try:
        if isinstance(value, datetime):
            result = value
        elif hasattr(value, "to_pydatetime"):
            result = value.to_pydatetime()
        else:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(409, f"Verified market data has an invalid {name} timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise HTTPException(409, f"Verified market data {name} timestamp must be timezone-aware")
    return result.astimezone(timezone.utc)


def _market_bar_context(df: Any, *, symbol: str, timeframe: str) -> dict[str, Any]:
    """Fail closed unless the latest candle is fresh, complete, and verified Binance spot OHLCV."""
    required = {"open", "high", "low", "close", "volume"}
    if df is None or len(df) < 22 or not required.issubset(set(getattr(df, "columns", ()))):
        raise HTTPException(409, "Not enough OHLCV history to verify a customer paper order")
    provenance = dict(getattr(df, "attrs", {}).get("data_provenance") or {})
    digest = str(provenance.get("sha256") or "").lower()
    source = str(provenance.get("source") or "")
    if (
        source != "ccxt_ohlcv"
        or str(provenance.get("asset_class") or "").lower() != "crypto"
        or str(provenance.get("exchange") or "").lower() != "binance"
        or str(provenance.get("symbol") or "").upper() != symbol
        or str(provenance.get("timeframe") or "") != timeframe
        or str(provenance.get("market_type") or "").lower() != "spot"
        or str(provenance.get("volume_unit") or "").lower() != "base_asset"
        or provenance.get("volume_unit_verified") is not True
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise HTTPException(409, "Customer paper fills require verified CCXT spot base-asset volume provenance")
    try:
        row_count = int(provenance.get("row_count") or 0)
        fetched_at = _timestamp(provenance.get("fetched_at_utc"), "fetch")
    except (TypeError, ValueError) as exc:
        raise HTTPException(409, "Market-data provenance is invalid") from exc
    if row_count != len(df):
        raise HTTPException(409, "Market-data row count does not match its provenance manifest")
    now = datetime.now(timezone.utc)
    stale_seconds = max(60, int(getattr(settings, "stale_data_minutes", 15)) * 60)
    if (now - fetched_at).total_seconds() < -30 or (now - fetched_at).total_seconds() > stale_seconds:
        raise HTTPException(409, "Customer paper execution refused stale market-data provenance")
    bar_at = _timestamp(df.index[-1], "bar")
    bar_seconds = _TIMEFRAME_SECONDS[timeframe]
    bar_close_at = bar_at + timedelta(seconds=bar_seconds)
    if bar_at > now or bar_close_at > now:
        raise HTTPException(409, "Customer paper orders advance only on completed market bars")
    if (now - bar_close_at).total_seconds() > max(60, bar_seconds * 2):
        raise HTTPException(409, "Customer paper execution refused a stale completed bar")

    values: dict[str, Decimal] = {}
    for name in ("open", "high", "low", "close", "volume"):
        try:
            value = Decimal(str(df[name].iloc[-1]))
        except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(409, f"Market bar has an invalid {name}") from exc
        if not value.is_finite() or (value <= 0 if name != "volume" else value < 0):
            raise HTTPException(409, f"Market bar has an invalid {name}")
        values[name] = value
    if (
        values["high"] < max(values["open"], values["close"], values["low"])
        or values["low"] > min(values["open"], values["close"], values["high"])
    ):
        raise HTTPException(409, "Market bar OHLC values are inconsistent")
    stable_bar = {
        "venue": "binance",
        "market_type": "spot",
        "volume_unit": "base_asset",
        "symbol": symbol,
        "timeframe": timeframe,
        "bar_at": bar_at.isoformat(),
        **{name: _decimal_text(values[name]) for name in ("open", "high", "low", "close", "volume")},
    }
    bar_digest = hashlib.sha256(
        json.dumps(stable_bar, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return {
        **stable_bar,
        "timestamp": bar_at,
        "bar_seconds": bar_seconds,
        "values": values,
        "dataset_sha256": digest,
        "source": source,
        "fetched_at_utc": fetched_at.isoformat(),
        "bar_data_sha256": bar_digest,
    }


def _market_bar_contexts(df: Any, *, symbol: str, timeframe: str) -> list[dict[str, Any]]:
    """Return verified per-candle contexts from one fresh, provenance-checked dataset.

    Only the latest candle is checked for freshness against wall clock. Earlier rows
    belong to the same freshly fetched, immutable OHLCV manifest and are replayed in
    timestamp order; each candle receives its own deterministic digest.
    """
    latest = _market_bar_context(df, symbol=symbol, timeframe=timeframe)
    index = df.index
    if not getattr(index, "is_monotonic_increasing", False) or not getattr(index, "is_unique", False):
        raise HTTPException(409, "Paper execution history must have unique, increasing candle timestamps")

    contexts = []
    for position in range(len(df)):
        bar_at = _timestamp(index[position], "bar")
        values: dict[str, Decimal] = {}
        for name in ("open", "high", "low", "close", "volume"):
            try:
                value = Decimal(str(df[name].iloc[position]))
            except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
                raise HTTPException(409, f"Historical market bar has an invalid {name}") from exc
            if not value.is_finite() or (value <= 0 if name != "volume" else value < 0):
                raise HTTPException(409, f"Historical market bar has an invalid {name}")
            values[name] = value
        if (
            values["high"] < max(values["open"], values["close"], values["low"])
            or values["low"] > min(values["open"], values["close"], values["high"])
        ):
            raise HTTPException(409, "Historical market bar OHLC values are inconsistent")
        stable_bar = {
            "venue": "binance",
            "market_type": "spot",
            "volume_unit": "base_asset",
            "symbol": symbol,
            "timeframe": timeframe,
            "bar_at": bar_at.isoformat(),
            **{name: _decimal_text(values[name]) for name in ("open", "high", "low", "close", "volume")},
        }
        bar_digest = hashlib.sha256(
            json.dumps(stable_bar, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        contexts.append({
            **stable_bar,
            "timestamp": bar_at,
            "bar_seconds": latest["bar_seconds"],
            "values": values,
            "dataset_sha256": latest["dataset_sha256"],
            "source": latest["source"],
            "fetched_at_utc": latest["fetched_at_utc"],
            "bar_data_sha256": bar_digest,
        })
    return contexts


def _stable_draw(*parts: str) -> float:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return int(digest[:13], 16) / float(16**13)


def _paper_order_draw(customer_id: int, order_id: str, bar_key: str, outcome: str) -> float:
    """Use server-persisted order identity, never client-chosen idempotency input."""
    server_order_id = str(order_id or "").strip()
    if not server_order_id:
        raise ValueError("paper order is missing its server-generated order identity")
    return _stable_draw(str(int(customer_id)), server_order_id, str(bar_key), str(outcome))


def _paper_ttl_idempotency_key(customer_id: int, client_order_id: str, bar_identity: str) -> str:
    """Make a TTL close event unique to one customer, order and completed bar."""
    material = f"{int(customer_id)}|{str(client_order_id)}|{str(bar_identity)}"
    return "paper-ttl:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _paper_feature_flags() -> None:
    """No paper API may run under any live-money, custody, or payout configuration."""
    if (
        not settings.paper_trading
        or settings.live_trading_enabled
        or getattr(settings, "customer_live_trading_enabled", False)
        or settings.payout_live_enabled
        or not settings.broker_sandbox
        or getattr(settings, "deriv_live_enabled", False)
        or getattr(settings, "usdt_tron_enabled", False)
        or not settings.customer_paper_ledger_enabled
        or not settings.customer_paper_shared_database_enabled
        or not settings.customer_paper_database_url
    ):
        raise HTTPException(409, "Customer paper ledger is disabled by an independent safety or provisioning gate")


def _handle_paper_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (CustomerPaperOrderConflict, CustomerPaperIdempotencyConflict)):
        return HTTPException(409, str(exc))
    if isinstance(exc, CustomerPaperLedgerUnavailable):
        return HTTPException(503, "Customer paper ledger is temporarily unavailable")
    if isinstance(exc, SQLAlchemyError):
        if is_transient_database_error(exc):
            return HTTPException(503, "Customer paper database is temporarily unavailable")
        return HTTPException(500, "Customer paper database operation failed")
    if isinstance(exc, CustomerPaperLedgerInvariantError):
        return HTTPException(500, "Customer paper ledger consistency check failed")
    if isinstance(exc, CustomerPaperLedgerBlocked):
        return HTTPException(500, "Customer paper ledger operation failed its safety checks")
    if isinstance(exc, (ValueError, InvalidOperation)):
        return HTTPException(422, str(exc))
    return HTTPException(500, "Customer paper ledger operation failed")


def build_customer_paper_router(
    *,
    get_customer: Callable[..., Awaitable[Any]],
    market_data: Callable[..., Any],
    market_request_type: type,
    state_guard: Callable[[], Awaitable[None]] | None = None,
    group_mark_price_loader: Callable[..., Awaitable[Any]] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/customer/paper", tags=["customer-paper"])

    async def _profile(authorization: str | None) -> Any:
        if not authorization:
            raise HTTPException(401, "Customer authentication is required")
        async with SessionLocal() as db:
            profile, _claims = await get_customer(authorization, db, require_aal2=True)
            # Persist a newly flushed profile before this short-lived session closes.
            await db.commit()
        if not getattr(profile, "id", None):
            raise HTTPException(401, "Customer authentication is invalid")
        return profile

    async def _guard() -> None:
        _paper_feature_flags()
        if state_guard is None:
            async with SessionLocal() as db:
                state = await db.get(AppState, 1)
                if not state or state.kill_switch:
                    raise HTTPException(409, "Customer paper trading is halted by platform risk state")
        else:
            await state_guard()

    async def _fetch_bar(
        customer_id: int,
        symbol: str,
        timeframe: str,
        *,
        earliest_required_at: datetime | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        return await _fetch_verified_market_snapshot(
            customer_id=customer_id,
            symbol=symbol,
            timeframe=timeframe,
            market_data=market_data,
            market_request_type=market_request_type,
            earliest_required_at=earliest_required_at,
        )

    async def _order_detail(customer_id: int, client_order_id: str) -> dict[str, Any]:
        order = await get_customer_paper_order(customer_id=customer_id, client_order_id=client_order_id)
        if order is None:
            raise HTTPException(404, "Customer paper order not found")
        return order

    @router.post("/account/initialize")
    async def initialize_paper_account(authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            # Use the autonomous controller's exact seed key, configured amount and
            # currency. Concurrent API/controller initialization must be one event.
            from .customer_paper_flow import ensure_customer_paper_account

            before = await get_customer_paper_balances(customer_id=profile.id)
            already_initialized = any(
                str(row.get("account_code") or "") == "PAPER_CASH"
                for row in before
            )
            currency = str(settings.customer_paper_initial_currency or "").strip().upper()
            account = await ensure_customer_paper_account(
                customer_id=profile.id, currency=currency
            )
            balances = await get_customer_paper_balances(customer_id=profile.id)
            return {
                "status": "ALREADY_INITIALIZED" if already_initialized else "INITIALIZED",
                "virtual_only": True,
                "currency": currency,
                "starting_cash": account["initial_balance"],
                "balances": balances,
                "real_funds_used": False,
                "note": "This is a simulated paper allocation, not a deposit or withdrawable balance.",
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.get("/balances")
    async def customer_paper_balances(authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            return {"virtual_only": True, "balances": await get_customer_paper_balances(customer_id=profile.id)}
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.get("/positions")
    async def customer_paper_positions(authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            return {"virtual_only": True, "positions": await get_customer_paper_positions(customer_id=profile.id)}
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.get("/orders")
    async def customer_paper_open_orders(authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            return {"virtual_only": True, "orders": await list_open_customer_paper_orders(customer_id=profile.id)}
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.get("/history")
    async def customer_paper_order_history(
        limit: int = 50,
        authorization: str | None = Header(default=None),
    ):
        profile = await _profile(authorization)
        await _guard()
        if limit < 1 or limit > 100:
            raise HTTPException(422, "Order history limit must be between 1 and 100")
        try:
            return {
                "virtual_only": True,
                "orders": await list_customer_paper_order_history(
                    customer_id=profile.id,
                    limit=limit,
                ),
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.post("/orders")
    async def submit_paper_order(
        req: CustomerPaperOrderRequest,
        authorization: str | None = Header(default=None),
    ):
        profile = await _profile(authorization)
        await _guard()
        try:
            existing = await get_customer_paper_order(
                customer_id=profile.id, client_order_id=req.client_order_id
            )
            if existing is not None:
                expected = (
                    existing["venue"] == "binance"
                    and existing["market_type"] == "spot"
                    and existing["symbol"] == req.symbol
                    and existing["side"] == req.side
                    and existing["quantity"] == _decimal_text(req.quantity)
                    and existing["currency"] == "USDT"
                    and existing["order_type"] == req.order_type
                    and existing["limit_price"] == (_decimal_text(req.limit_price) if req.limit_price is not None else None)
                    and existing.get("metadata", {}).get("timeframe") == req.timeframe
                )
                if not expected:
                    raise HTTPException(409, "client_order_id is already bound to a different immutable paper order")
                return {"status": "REPLAYED", "virtual_only": True, "order": existing}

            balances = await get_customer_paper_balances(customer_id=profile.id)
            if not any(row["account_code"] == "PAPER_CASH" for row in balances):
                raise HTTPException(409, "Initialize the virtual paper account before submitting orders")
            _df, bar = await _fetch_bar(profile.id, req.symbol, req.timeframe)
            result = await submit_customer_paper_order(
                customer_id=profile.id,
                client_order_id=req.client_order_id,
                venue="binance",
                market_type="spot",
                symbol=req.symbol,
                side=req.side,
                quantity=_decimal_text(req.quantity),
                currency="USDT",
                order_type=req.order_type,
                limit_price=_decimal_text(req.limit_price) if req.limit_price is not None else None,
                metadata={
                    "exchange": "binance",
                    "timeframe": req.timeframe,
                    "submission_bar_at": bar["timestamp"].isoformat(),
                    "submission_bar_sha256": bar["bar_data_sha256"],
                    "dataset_sha256": bar["dataset_sha256"],
                    "data_source": bar["source"],
                    "volume_unit": "base_asset",
                    "market_type": "spot",
                    "execution_model": "completed_bar_volume_capped_heuristic_v1",
                    "execution_owner": "manual_customer_api",
                    "execution_cost_evidence": "UNVALIDATED_HEURISTIC",
                },
            )
            return {
                **result,
                "virtual_only": True,
                "fill_note": "Orders are not filled on the submission bar; advance only against a later verified completed bar.",
                "order": await _order_detail(profile.id, req.client_order_id),
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.get("/orders/{client_order_id}")
    async def get_paper_order(client_order_id: str, authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            return {"virtual_only": True, "order": await _order_detail(profile.id, client_order_id)}
        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.post("/orders/{client_order_id}/advance")
    async def advance_paper_order(client_order_id: str, authorization: str | None = Header(default=None)):
        profile = await _profile(authorization)
        await _guard()
        try:
            order = await _order_detail(profile.id, client_order_id)
            if order["status"] not in {"SUBMITTED", "PARTIALLY_FILLED"}:
                return {"status": "TERMINAL", "virtual_only": True, "order": order}
            order_identity = str(order.get("order_id") or "").strip()
            if not order_identity:
                raise HTTPException(409, "Persisted paper order is missing its server-generated identity")
            order_venue = str(order.get("venue") or "").strip().lower()
            if order_venue != "binance" or str(order.get("market_type") or "").strip().lower() != "spot":
                raise HTTPException(409, "Manual paper-order advancement supports Binance spot orders only")
            metadata = order.get("metadata") or {}
            timeframe = str(metadata.get("timeframe") or "")
            if timeframe not in _TIMEFRAME_SECONDS or metadata.get("execution_model") != "completed_bar_volume_capped_heuristic_v1":
                raise HTTPException(409, "Persisted paper order lacks a supported execution context")
            submitted_at = _timestamp(metadata.get("submission_bar_at"), "submission bar")
            df, latest_bar = await _fetch_bar(
                profile.id,
                order["symbol"],
                timeframe,
                earliest_required_at=submitted_at,
            )
            bar_seconds = _TIMEFRAME_SECONDS[timeframe]
            ttl_bars = max(1, int(settings.paper_order_ttl_bars))
            fill_latency_bars = max(1, int(settings.paper_fill_latency_bars))
            ttl_at = submitted_at + timedelta(seconds=ttl_bars * bar_seconds)
            first_eligible_at = submitted_at + timedelta(seconds=fill_latency_bars * bar_seconds)
            latest_at = latest_bar["timestamp"]

            if latest_at <= submitted_at:
                return {
                    "status": "WAITING_FOR_NEXT_COMPLETED_BAR",
                    "virtual_only": True,
                    "bar_at": latest_at.isoformat(),
                    "order": order,
                }

            bars = await _market_bar_contexts_off_loop(
                df, symbol=order["symbol"], timeframe=timeframe
            )
            by_timestamp = {bar["timestamp"]: bar for bar in bars}

            # Never replay an order against revised or substituted submission history.
            # The immutable order intent records the exact completed candle hash seen
            # when the customer submitted it. Missing history is a reconciliation
            # condition, not permission to infer a new market context.
            submission_bar = by_timestamp.get(submitted_at)
            expected_submission_sha = str(metadata.get("submission_bar_sha256") or "").strip()
            actual_submission_sha = (
                str(submission_bar.get("bar_data_sha256") or "").strip()
                if isinstance(submission_bar, dict) else ""
            )
            if (
                not expected_submission_sha
                or not actual_submission_sha
                or actual_submission_sha != expected_submission_sha
            ):
                raise HTTPException(
                    409,
                    "Persisted submission candle no longer matches the immutable order context; reconcile the order before advancing",
                )

            evaluation_end = min(latest_at, ttl_at)

            # Never select only the latest candle. Every eligible candle from the
            # first latency-qualified bar through the current/TTL boundary must be
            # present and contiguous, or the request fails closed without a fill.
            if first_eligible_at <= evaluation_end:
                expected_at = first_eligible_at
                while expected_at <= evaluation_end:
                    if expected_at not in by_timestamp:
                        raise HTTPException(
                            409,
                            "Historical paper execution candles are incomplete; reconcile the order before advancing",
                        )
                    expected_at += timedelta(seconds=bar_seconds)

            if first_eligible_at > ttl_at:
                if latest_at < ttl_at:
                    return {
                        "status": "WAITING_FOR_FILL_LATENCY",
                        "virtual_only": True,
                        "elapsed_bars": int((latest_at - submitted_at).total_seconds() // bar_seconds),
                        "order": order,
                    }
                ttl_bar = by_timestamp.get(ttl_at)
                if ttl_bar is None:
                    raise HTTPException(
                        409,
                        "The paper-order TTL candle is missing; reconcile the order before advancing",
                    )
                await expire_customer_paper_order(
                    customer_id=profile.id,
                    client_order_id=client_order_id,
                    idempotency_key=_paper_ttl_idempotency_key(
                        profile.id, client_order_id, ttl_bar["timestamp"].isoformat()
                    ),
                )
                expired_order = await _order_detail(profile.id, client_order_id)
                return {
                    "status": "EXPIRED_TTL",
                    "virtual_only": True,
                    "elapsed_bars": ttl_bars,
                    "order": expired_order,
                }

            async def _process_completed_bar(bar, elapsed_bars, current_order):
                order = current_order
                bar_key = _paper_market_bar_key(
                    venue=order_venue,
                    symbol=order["symbol"],
                    timeframe=timeframe,
                    bar_at=bar["timestamp"],
                )

                async def _replay_existing_fill(prior_fill):
                    # Existing fills are immutable. Return them before revalidating
                    # the source candle or creating any new shared-bar budget.
                    replay_order = await _order_detail(profile.id, client_order_id)
                    if (
                        elapsed_bars >= max(1, int(settings.paper_order_ttl_bars))
                        and replay_order["status"] in {"SUBMITTED", "PARTIALLY_FILLED"}
                    ):
                        try:
                            await expire_customer_paper_order(
                                customer_id=profile.id,
                                client_order_id=client_order_id,
                                idempotency_key=_paper_ttl_idempotency_key(
                                    profile.id, client_order_id, bar_key
                                ),
                            )
                        except CustomerPaperOrderConflict:
                            replay_order = await _order_detail(profile.id, client_order_id)
                            if replay_order["status"] in {"SUBMITTED", "PARTIALLY_FILLED"}:
                                raise
                        else:
                            replay_order = await _order_detail(profile.id, client_order_id)
                    return {
                        "status": "REPLAYED",
                        "virtual_only": True,
                        "bar_at": bar["timestamp"].isoformat(),
                        "bar_key": bar_key,
                        "fill": prior_fill,
                        "order": replay_order,
                    }

                prior_fill = await get_customer_paper_fill_for_bar(
                    customer_id=profile.id,
                    client_order_id=client_order_id,
                    bar_key=bar_key,
                )
                if prior_fill is not None:
                    # A fill idempotency key alone does not authenticate the candle.
                    # Validate its immutable digest and volume before replaying it;
                    # do not recalculate capacity from today's participation setting.
                    await verify_customer_paper_market_bar_provenance(
                        venue=order_venue,
                        symbol=order["symbol"],
                        timeframe=timeframe,
                        bar_at=bar["timestamp"],
                        bar_data_sha256=bar["bar_data_sha256"],
                        base_volume=_decimal_text(bar["values"]["volume"]),
                    )
                    return await _replay_existing_fill(prior_fill)

                # A candidate fill must pass the entire pre-fill volatility window
                # before its immutable, shared bar budget can be committed. A failed
                # history check may then be retried with corrected source candles.
                reference_price, volatility = _paper_preflight_completed_bar(
                    order, bar, df, timeframe=timeframe
                )
                budget = await register_customer_paper_market_bar(
                    venue=order_venue,
                    symbol=order["symbol"],
                    timeframe=timeframe,
                    bar_at=bar["timestamp"],
                    bar_data_sha256=bar["bar_data_sha256"],
                    base_volume=_decimal_text(bar["values"]["volume"]),
                    participation_rate=_decimal_text(Decimal(str(settings.paper_max_bar_volume_participation))),
                )
                # Close the race with another request that may have filled after
                # the pre-registration lookup but before the budget transaction.
                prior_fill = await get_customer_paper_fill_for_bar(
                    customer_id=profile.id,
                    client_order_id=client_order_id,
                    bar_key=budget["bar_key"],
                )
                if prior_fill is not None:
                    return await _replay_existing_fill(prior_fill)
                values = bar["values"]
                side = order["side"]

                if reference_price is None:
                    attempt = "LIMIT_NOT_TRIGGERED"
                elif Decimal(budget["available"]) <= 0:
                    attempt = "WAITING_FOR_BAR_CAPACITY"
                elif _paper_order_draw(profile.id, order_identity, budget["bar_key"], "rejection") < min(1.0, max(0.0, float(settings.paper_rejection_probability))):
                    attempt = "DETERMINISTIC_BAR_REJECTION"
                elif _paper_order_draw(profile.id, order_identity, budget["bar_key"], "queue") > min(1.0, max(0.0, float(settings.paper_queue_fill_probability))):
                    attempt = "DETERMINISTIC_QUEUE_MISS"
                else:
                    execution_profile = PROFILES.get("crypto")
                    if execution_profile is None:
                        raise HTTPException(503, "Crypto paper execution profile is not configured")

                    group_mark_prices = None
                    group_mark_prices_loader = None
                    if str(side or "").upper() == "BUY" and group_mark_price_loader is not None:
                        timeframe_seconds = _TIMEFRAME_SECONDS.get(str(timeframe))
                        if not timeframe_seconds:
                            raise HTTPException(422, "Unsupported paper-order timeframe")
                        mark_days = max(1, (25 * timeframe_seconds + 86_399) // 86_400)
                        mark_req = market_request_type(
                            asset="crypto",
                            symbol=str(order["symbol"]),
                            exchange=order_venue,
                            timeframe=timeframe,
                            days=mark_days,
                        )

                        async def load_group_marks_after_preflight():
                            try:
                                # record_customer_paper_fill runs its isolated-ledger readiness
                                # preflight before invoking this loader, keeping the quote fresh
                                # when the transaction evaluates the correlation-group cap.
                                return await group_mark_price_loader(
                                    profile.id, mark_req, None
                                )
                            except Exception as mark_exc:
                                raise CustomerPaperMarkVerificationError(
                                    "Current paper correlation-group marks could not be verified"
                                ) from mark_exc

                        group_mark_prices_loader = load_group_marks_after_preflight

                    remaining_quantity = Decimal(str(order.get("remaining_quantity") or order["quantity"]))
                    fill_quantity = min(remaining_quantity, max(Decimal("0"), Decimal(str(budget["available"]))))
                    if side == "SELL":
                        positions = await get_customer_paper_positions(customer_id=profile.id)
                        held = sum(
                            (
                                Decimal(str(position.get("quantity") or "0"))
                                for position in positions
                                if str(position.get("venue") or "").lower() == str(order.get("venue") or "").lower()
                                and str(position.get("symbol") or "").upper() == str(order["symbol"]).upper()
                                and Decimal(str(position.get("quantity") or "0")) > 0
                            ),
                            Decimal("0"),
                        )
                        if held <= 0:
                            await expire_customer_paper_order(
                                customer_id=profile.id,
                                client_order_id=client_order_id,
                                idempotency_key="paper-no-position-api:" + hashlib.sha256(client_order_id.encode("utf-8")).hexdigest()[:40],
                            )
                            return {
                                "status": "EXPIRED_NO_OPEN_POSITION",
                                "virtual_only": True,
                                "bar_at": bar["timestamp"].isoformat(),
                                "bar_key": budget["bar_key"],
                                "fill": {"status": "EXPIRED"},
                                "order": await _order_detail(profile.id, client_order_id),
                            }
                        fill_quantity = min(fill_quantity, held)

                    # Volatility was validated before immutable budget registration.
                    if volatility is None:
                        raise HTTPException(409, "Paper fill volatility preflight is incomplete")
                    participation_for_impact = min(
                        1.0,
                        max(
                            0.0,
                            float(fill_quantity / max(values["volume"], Decimal("1e-18"))),
                        ),
                    )
                    try:
                        impact = market_impact_bps(
                            volatility_bps=volatility * 10000.0,
                            participation_rate=participation_for_impact,
                            impact_coefficient=settings.paper_market_impact_coefficient,
                            max_market_impact_bps=settings.paper_max_market_impact_bps,
                        )
                    except ValueError as exc:
                        raise HTTPException(409, "Paper execution impact inputs are invalid") from exc
                    slippage_bps = max(0.0, float(execution_profile.slippage_bps) + impact)
                    # A limit fill cannot be priced worse than its limit; market orders absorb adverse slippage.
                    final_price = reference_price
                    if order["order_type"] == "MARKET":
                        multiplier = Decimal("1") + Decimal(str(slippage_bps)) / Decimal("10000")
                        if side == "SELL":
                            multiplier = Decimal("1") - Decimal(str(slippage_bps)) / Decimal("10000")
                        final_price = reference_price * multiplier
                    if final_price <= 0:
                        raise HTTPException(409, "Paper cost model produced a non-positive fill price")

                    price_text = _decimal_text(final_price)
                    fee_bps = _manual_customer_paper_fee_bps()
                    if side == "BUY":
                        balances = await get_customer_paper_balances(customer_id=profile.id)
                        cash = sum(
                            (
                                Decimal(str(row.get("balance") or "0"))
                                for row in balances
                                if str(row.get("account_code") or "") == "PAPER_CASH"
                                and str(row.get("currency") or "").upper() == "USDT"
                            ),
                            Decimal("0"),
                        )
                        unit_cost = Decimal(price_text) * (Decimal("1") + fee_bps / Decimal("10000"))
                        with localcontext() as context:
                            context.prec = 50
                            affordable = max(Decimal("0"), cash / unit_cost).quantize(
                                _DECIMAL_QUANTUM, rounding=ROUND_DOWN
                            )
                        fill_quantity = min(fill_quantity, affordable)
                        if fill_quantity <= 0:
                            await expire_customer_paper_order(
                                customer_id=profile.id,
                                client_order_id=client_order_id,
                                idempotency_key="paper-unaffordable-api:" + hashlib.sha256(client_order_id.encode("utf-8")).hexdigest()[:40],
                            )
                            return {
                                "status": "EXPIRED_INSUFFICIENT_PAPER_CASH",
                                "virtual_only": True,
                                "bar_at": bar["timestamp"].isoformat(),
                                "bar_key": budget["bar_key"],
                                "fill": {"status": "EXPIRED"},
                                "order": await _order_detail(profile.id, client_order_id),
                            }
                    if fill_quantity <= 0:
                        attempt = "WAITING_FOR_BAR_CAPACITY"
                    else:
                        fee = fill_quantity * Decimal(price_text) * fee_bps / Decimal("10000")
                        fill_key = "bar-fill:" + hashlib.sha256(f"{client_order_id}|{budget['bar_key']}".encode("utf-8")).hexdigest()
                        try:
                            fill = await record_customer_paper_fill(
                                customer_id=profile.id,
                                client_order_id=client_order_id,
                                idempotency_key=fill_key,
                                bar_key=budget["bar_key"],
                                quantity=_decimal_text(fill_quantity),
                                price=price_text,
                                fee_amount=_decimal_text(fee),
                                enforce_market_bar_budget=True,
                                group_mark_prices=group_mark_prices,
                                group_mark_prices_loader=group_mark_prices_loader,
                            )
                        except CustomerPaperOrderConflict as exc:
                            # A concurrent fill can invalidate the earlier cash pre-read.
                            # Re-read virtual cash and retry once at the affordable size.
                            if side == "BUY" and "overdraw" in str(exc).lower():
                                fresh_balances = await get_customer_paper_balances(customer_id=profile.id)
                                fresh_cash = sum(
                                    (
                                        Decimal(str(row.get("balance") or "0"))
                                        for row in fresh_balances
                                        if str(row.get("account_code") or "") == "PAPER_CASH"
                                        and str(row.get("currency") or "").upper()
                                        == str(order.get("currency") or "USDT").upper()
                                    ),
                                    Decimal("0"),
                                )
                                unit_cost = Decimal(price_text) * (Decimal("1") + fee_bps / Decimal("10000"))
                                with localcontext() as context:
                                    context.prec = 50
                                    retry_affordable = max(Decimal("0"), fresh_cash / unit_cost).quantize(
                                        _DECIMAL_QUANTUM, rounding=ROUND_DOWN
                                    )
                                retry_quantity = min(fill_quantity, retry_affordable)
                                if retry_quantity <= 0:
                                    await expire_customer_paper_order(
                                        customer_id=profile.id,
                                        client_order_id=client_order_id,
                                        idempotency_key="paper-cash-race-empty-api:" + hashlib.sha256(
                                            f"{client_order_id}|{budget['bar_key']}".encode("utf-8")
                                        ).hexdigest()[:40],
                                    )
                                    return {
                                        "status": "EXPIRED_INSUFFICIENT_PAPER_CASH",
                                        "virtual_only": True,
                                        "bar_at": bar["timestamp"].isoformat(),
                                        "bar_key": budget["bar_key"],
                                        "fill": {"status": "EXPIRED"},
                                        "order": await _order_detail(profile.id, client_order_id),
                                    }
                                retry_fee = retry_quantity * Decimal(price_text) * fee_bps / Decimal("10000")
                                try:
                                    fill = await record_customer_paper_fill(
                                        customer_id=profile.id,
                                        client_order_id=client_order_id,
                                        idempotency_key=fill_key,
                                        bar_key=budget["bar_key"],
                                        quantity=_decimal_text(retry_quantity),
                                        price=price_text,
                                        fee_amount=_decimal_text(retry_fee),
                                        enforce_market_bar_budget=True,
                                        group_mark_prices=group_mark_prices,
                                        group_mark_prices_loader=group_mark_prices_loader,
                                    )
                                    fill_quantity = retry_quantity
                                except CustomerPaperOrderConflict as retry_exc:
                                    if "overdraw" in str(retry_exc).lower():
                                        ttl_reached = elapsed_bars >= max(
                                            1, int(settings.paper_order_ttl_bars)
                                        )
                                        retry_order = await _order_detail(profile.id, client_order_id)
                                        if ttl_reached and retry_order["status"] in {
                                            "SUBMITTED", "PARTIALLY_FILLED"
                                        }:
                                            await expire_customer_paper_order(
                                                customer_id=profile.id,
                                                client_order_id=client_order_id,
                                                idempotency_key=_paper_ttl_idempotency_key(profile.id, client_order_id, budget["bar_key"]),
                                            )
                                            retry_order = await _order_detail(profile.id, client_order_id)
                                            return {
                                                "status": "EXPIRED_TTL",
                                                "virtual_only": True,
                                                "bar_at": bar["timestamp"].isoformat(),
                                                "bar_key": budget["bar_key"],
                                                "fill": {"status": "EXPIRED"},
                                                "order": retry_order,
                                            }
                                        return {
                                            "status": "WAITING_FOR_PAPER_CASH",
                                            "virtual_only": True,
                                            "bar_at": bar["timestamp"].isoformat(),
                                            "bar_key": budget["bar_key"],
                                            "fill": {"status": "NOT_FILLED"},
                                            "order": retry_order,
                                        }
                                    raise
                            else:
                                raise
                        fresh_order = await _order_detail(profile.id, client_order_id)
                        if (
                            elapsed_bars >= max(1, int(settings.paper_order_ttl_bars))
                            and fresh_order["status"] in {"SUBMITTED", "PARTIALLY_FILLED"}
                        ):
                            await expire_customer_paper_order(
                                customer_id=profile.id,
                                client_order_id=client_order_id,
                                idempotency_key=_paper_ttl_idempotency_key(profile.id, client_order_id, budget["bar_key"]),
                            )
                            fresh_order = await _order_detail(profile.id, client_order_id)
                        return {
                            "status": fill["status"],
                            "virtual_only": True,
                            "bar_at": bar["timestamp"].isoformat(),
                            "bar_key": budget["bar_key"],
                            "fill": fill,
                            "order": fresh_order,
                            "execution_cost_evidence": "UNVALIDATED_HEURISTIC",
                        }

                if elapsed_bars >= max(1, int(settings.paper_order_ttl_bars)):
                    await expire_customer_paper_order(
                        customer_id=profile.id,
                        client_order_id=client_order_id,
                        idempotency_key=_paper_ttl_idempotency_key(profile.id, client_order_id, budget["bar_key"]),
                    )
                    order = await _order_detail(profile.id, client_order_id)
                    return {"status": "EXPIRED", "attempt": attempt, "virtual_only": True, "order": order}
                return {
                    "status": attempt,
                    "virtual_only": True,
                    "bar_at": bar["timestamp"].isoformat(),
                    "bar_key": budget["bar_key"],
                    "bar_capacity": budget["capacity"],
                    "bar_available": budget["available"],
                    "execution_cost_evidence": "UNVALIDATED_HEURISTIC",
                    "order": order,
                }
            current_order = order
            last_result = None
            processed_bars = []
            for candle in bars:
                candle_at = candle["timestamp"]
                if candle_at < first_eligible_at or candle_at > ttl_at:
                    continue
                elapsed_seconds = (candle_at - submitted_at).total_seconds()
                if elapsed_seconds <= 0 or elapsed_seconds % bar_seconds:
                    raise HTTPException(
                        409,
                        "Historical paper candle does not align with the order's submission timeframe",
                    )
                elapsed_bars = int(elapsed_seconds // bar_seconds)
                if elapsed_bars < fill_latency_bars:
                    continue
                result = await _process_completed_bar(candle, elapsed_bars, current_order)
                last_result = result
                processed_bars.append({
                    "bar_at": candle_at.isoformat(),
                    "status": result.get("status"),
                    "bar_key": result.get("bar_key"),
                })
                current_order = result.get("order") or await _order_detail(profile.id, client_order_id)
                if current_order["status"] not in {"SUBMITTED", "PARTIALLY_FILLED"}:
                    result["bars_processed"] = processed_bars
                    return result

            if last_result is None:
                return {
                    "status": "WAITING_FOR_FILL_LATENCY",
                    "virtual_only": True,
                    "bar_at": latest_at.isoformat(),
                    "order": current_order,
                }
            last_result["bars_processed"] = processed_bars
            return last_result

        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    @router.post("/orders/{client_order_id}/cancel")
    async def cancel_paper_order(
        client_order_id: str,
        req: CustomerPaperCancelRequest,
        authorization: str | None = Header(default=None),
    ):
        profile = await _profile(authorization)
        await _guard()
        try:
            result = await cancel_customer_paper_order(
                customer_id=profile.id,
                client_order_id=client_order_id,
                idempotency_key=req.idempotency_key,
            )
            return {"virtual_only": True, **result, "order": await _order_detail(profile.id, client_order_id)}
        except HTTPException:
            raise
        except Exception as exc:
            raise _handle_paper_error(exc) from exc

    return router
