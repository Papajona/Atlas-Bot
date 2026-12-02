"""Customer-scoped spot paper order flow over the isolated append-only ledger.

This module never calls broker adapters or the real-money ledger. It accepts only
server-fetched, completed CCXT spot candles plus a fresh server quote. Market fills
are booked at the fresh ask/bid with explicitly labelled, uncalibrated paper cost
assumptions. This is a paper simulator, not venue-calibrated execution evidence.
"""
from __future__ import annotations

import hashlib
import json
import logging
import traceback
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, localcontext

from .config import settings
from .paper_execution_model import (
    PaperExecutionModelError,
    configured_paper_execution_settings,
    estimate_paper_fill,
)
from .customer_paper_ledger import (
    CustomerPaperLedgerBlocked,
    CustomerPaperLedgerInvariantError,
    get_customer_paper_balances,
    post_customer_paper_journal,
)
from .customer_paper_lifecycle import (
    CustomerPaperCashShortfall,
    CustomerPaperMarkVerificationError,
    CustomerPaperOrderConflict,
    get_customer_paper_fill_for_bar,
    get_customer_paper_order,
    get_customer_paper_positions,
    list_open_customer_paper_orders,
    record_customer_paper_fill,
    expire_customer_paper_order,
    reject_customer_paper_order,
    register_customer_paper_market_bar,
    submit_customer_paper_order,
)


_TIMEFRAME_SECONDS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400,
}


class CustomerPaperFlowBlocked(RuntimeError):
    """The customer paper flow cannot safely execute or recover this request."""


def _log_paper_failure(event: str, action: str, exc: Exception) -> None:
    """Log bounded diagnostics without exception text, SQL parameters, or customer data."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    safe_frames = " > ".join(
        f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
        for frame in frames[-8:]
    )
    logging.getLogger(__name__).error(
        "%s action=%s error_type=%s frames=%s",
        event,
        action,
        type(exc).__name__,
        safe_frames or "unavailable",
    )


def _finite_decimal(value: object, name: str, *, non_negative: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise CustomerPaperFlowBlocked(f"{name} is not a valid decimal") from exc
    if not result.is_finite() or (non_negative and result < 0):
        raise CustomerPaperFlowBlocked(f"{name} must be finite and non-negative")
    return result


async def _paper_call(awaitable, action: str):
    """Convert ledger failures to safe client errors while retaining safe diagnostics."""
    try:
        return await awaitable
    except CustomerPaperFlowBlocked:
        raise
    except CustomerPaperMarkVerificationError as exc:
        _log_paper_failure("customer_paper_mark_verification_failed", action, exc)
        raise CustomerPaperFlowBlocked(
            "Current paper correlation-group marks could not be verified"
        ) from exc
    except CustomerPaperOrderConflict as exc:
        _log_paper_failure("customer_paper_order_conflict", action, exc)
        if "overdraw" in str(exc).lower():
            raise CustomerPaperFlowBlocked(
                "paper fill would overdraw the customer's paper cash"
            ) from exc
        raise CustomerPaperFlowBlocked(
            f"{action} failed; customer paper ledger operation could not be completed"
        ) from exc
    except Exception as exc:
        _log_paper_failure("customer_paper_ledger_operation_failed", action, exc)
        raise CustomerPaperFlowBlocked(
            f"{action} failed; customer paper ledger operation could not be completed"
        ) from exc


def _quote_currency(symbol: str) -> str:
    parts = str(symbol or "").strip().upper().split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise CustomerPaperFlowBlocked("Customer paper supports BASE/QUOTE spot symbols only")
    return parts[1]


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


_BAR_QUANTUM = Decimal("0.000000000000000001")


def _bar_decimal_text(value: object, name: str, *, non_negative: bool = False) -> str:
    parsed = _finite_decimal(value, name, non_negative=non_negative)
    if (not non_negative and parsed <= 0) or (non_negative and parsed < 0):
        raise CustomerPaperFlowBlocked(f"{name} has an invalid sign")
    with localcontext() as context:
        context.prec = 80
        normalized = parsed.quantize(_BAR_QUANTUM, rounding=ROUND_HALF_EVEN)
    return format(normalized, "f")


def _stable_completed_bar_digest(req, df, bar_timestamp: str) -> tuple[str, Decimal]:
    """Build the same immutable OHLCV identity used by the manual paper API."""
    names = ("open", "high", "low", "close", "volume")
    values = {
        name: Decimal(_bar_decimal_text(df[name].iloc[-1], f"completed-bar {name}", non_negative=name == "volume"))
        for name in names
    }
    if (
        values["high"] < max(values["open"], values["close"], values["low"])
        or values["low"] > min(values["open"], values["close"], values["high"])
    ):
        raise CustomerPaperFlowBlocked("Completed bar has inconsistent OHLC values")
    stable_bar = {
        "venue": str(req.exchange).strip().lower(),
        "market_type": "spot",
        "volume_unit": "base_asset",
        "symbol": str(req.symbol),
        "timeframe": str(req.timeframe),
        "bar_at": bar_timestamp,
        **{name: format(values[name], "f") for name in names},
    }
    digest = hashlib.sha256(
        json.dumps(stable_bar, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return digest, values["volume"]


def _json_mapping(value: object) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def validate_customer_paper_market(req, df, market_context: Mapping) -> dict:
    """Fail closed unless both data provenance and a fresh active-spot quote agree."""
    if not bool(settings.customer_paper_ledger_enabled):
        raise CustomerPaperFlowBlocked("CUSTOMER_PAPER_LEDGER_ENABLED is false")
    if str(getattr(req, "asset", "")).lower() != "crypto":
        raise CustomerPaperFlowBlocked("Customer paper lifecycle currently supports crypto spot only")
    if df is None or getattr(df, "empty", True):
        raise CustomerPaperFlowBlocked("Completed market candles are unavailable")
    provenance = _json_mapping(getattr(df, "attrs", {}).get("data_provenance"))
    expected = {
        "source": "ccxt_ohlcv",
        "symbol": str(req.symbol),
        "exchange": str(req.exchange).lower(),
        "timeframe": str(req.timeframe),
        "asset_class": "crypto",
        "market_type": "spot",
        "volume_unit": "base_asset",
        "volume_unit_verified": True,
    }
    for key, want in expected.items():
        got = provenance.get(key)
        if (str(got).lower() if isinstance(want, str) else got) != (str(want).lower() if isinstance(want, str) else want):
            raise CustomerPaperFlowBlocked(f"Market data provenance mismatch: {key}")
    digest = str(provenance.get("sha256") or "").lower()
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise CustomerPaperFlowBlocked("Market data provenance SHA-256 is missing or malformed")
    if int(provenance.get("row_count") or 0) != len(df):
        raise CustomerPaperFlowBlocked("Market data row count does not match its provenance")
    if not getattr(df.index, "is_monotonic_increasing", False) or getattr(df.index, "has_duplicates", True):
        raise CustomerPaperFlowBlocked("Market data timestamps must be strictly increasing and unique")
    required_columns = {"open", "high", "low", "close", "volume"}
    if not required_columns.issubset(set(df.columns)) or len(df) < 21:
        raise CustomerPaperFlowBlocked("At least 21 completed OHLCV spot bars are required")
    quote_currency = _quote_currency(req.symbol)
    configured_currency = str(settings.customer_paper_initial_currency or "").strip().upper()
    if not configured_currency or quote_currency != configured_currency:
        raise CustomerPaperFlowBlocked(
            f"Customer paper uses one virtual quote currency ({configured_currency or 'unset'}); "
            "the market quote currency must match"
        )

    context = dict(market_context)
    if (
        str(context.get("market_type") or "").lower() != "spot"
        or str(context.get("exchange") or "").lower() != str(req.exchange).lower()
        or str(context.get("symbol") or "") != str(req.symbol)
        or str(context.get("ohlcv_sha256") or "").lower() != digest
        or str(context.get("context_source") or "") != "server_ccxt_closed_spot_ohlcv_and_ticker"
    ):
        raise CustomerPaperFlowBlocked("Fresh server market context does not match the verified spot candles")
    bid = _finite_decimal(context.get("bid"), "bid")
    ask = _finite_decimal(context.get("ask"), "ask")
    if bid <= 0 or ask < bid:
        raise CustomerPaperFlowBlocked("Fresh server bid/ask is invalid")
    quote_age = _finite_decimal(context.get("quote_age_seconds"), "quote_age_seconds")
    if quote_age > Decimal("5"):
        raise CustomerPaperFlowBlocked("Fresh server quote is older than five seconds")
    quote_timestamp = str(context.get("quote_timestamp_utc") or "")
    try:
        quote_dt = datetime.fromisoformat(quote_timestamp.replace("Z", "+00:00"))
        bar_dt = datetime.fromisoformat(str(df.index[-1].isoformat()).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise CustomerPaperFlowBlocked("Quote or completed-bar timestamp is invalid") from exc
    timeframe_seconds = _TIMEFRAME_SECONDS.get(str(req.timeframe))
    if timeframe_seconds is None:
        raise CustomerPaperFlowBlocked("Customer paper timeframe is unsupported")
    if quote_dt.tzinfo is None or bar_dt.tzinfo is None or quote_dt <= bar_dt:
        raise CustomerPaperFlowBlocked("Fresh quote must follow the latest completed signal bar")
    if quote_dt.astimezone(timezone.utc) <= bar_dt.astimezone(timezone.utc) + timedelta(seconds=timeframe_seconds):
        raise CustomerPaperFlowBlocked("Fresh quote must post-date the completed candle close")
    bar_timestamp = bar_dt.astimezone(timezone.utc).isoformat()
    bar_data_sha256, base_volume = _stable_completed_bar_digest(req, df, bar_timestamp)
    return {
        "currency": quote_currency,
        "data_sha256": digest,
        "bar_timestamp": bar_timestamp,
        "bar_data_sha256": bar_data_sha256,
        "base_volume": base_volume,
        "quote_timestamp": quote_dt.astimezone(timezone.utc).isoformat(),
        "bid": bid,
        "ask": ask,
        "spread_bps": _finite_decimal(context.get("spread_bps"), "spread_bps", non_negative=True),
        "provenance": provenance,
        "market_context": context,
    }


async def ensure_customer_paper_account(customer_id: int, currency: str) -> dict:
    """Create one idempotent virtual seed only when the customer's paper ledger is empty."""
    if isinstance(customer_id, bool) or not isinstance(customer_id, int) or customer_id <= 0:
        raise CustomerPaperFlowBlocked("Customer identity is invalid")
    currency = str(currency or "").strip().upper()
    configured_currency = str(settings.customer_paper_initial_currency or "").strip().upper()
    if not currency or currency != configured_currency:
        raise CustomerPaperFlowBlocked("Paper seed currency does not match the configured virtual quote currency")
    initial = _finite_decimal(settings.customer_paper_initial_balance, "customer_paper_initial_balance")
    if initial <= 0 or initial.adjusted() + 1 > 20:
        raise CustomerPaperFlowBlocked("Configured virtual paper starting balance must be positive and numeric(38,18)-safe")
    try:
        balances = await _paper_call(
            get_customer_paper_balances(customer_id=customer_id), "read paper balances"
        )
        if not balances:
            await _paper_call(post_customer_paper_journal(
                customer_id=customer_id,
                idempotency_key="initial-customer-paper-seed-v1",
                event_type="PAPER_SEED",
                currency=currency,
                lines=[
                    {"account_code": "PAPER_CASH", "signed_amount": str(initial)},
                    {"account_code": "PAPER_EQUITY", "signed_amount": str(-initial)},
                ],
                reference="configured-virtual-paper-starting-balance",
                metadata={
                    "seed_source": "CUSTOMER_PAPER_INITIAL_BALANCE",
                    "real_customer_funds_used": False,
                    "configuration_currency": currency,
                },
            ), "seed virtual paper account")
            balances = await _paper_call(
                get_customer_paper_balances(customer_id=customer_id), "verify paper seed"
            )
    except CustomerPaperFlowBlocked:
        raise
    except Exception as exc:
        _log_paper_failure(
            "customer_paper_account_initialization_failed",
            "initialize customer paper account",
            exc,
        )
        raise CustomerPaperFlowBlocked(
            "Paper account initialization failed; ledger state could not be verified"
        ) from exc
    currencies = {str(row.get("currency") or "").upper() for row in balances}
    by_code = {
        str(row.get("account_code") or ""): Decimal(str(row.get("balance") or "0"))
        for row in balances
        if str(row.get("currency") or "").upper() == currency
    }
    if currencies != {currency} or not {"PAPER_CASH", "PAPER_EQUITY"}.issubset(by_code):
        raise CustomerPaperFlowBlocked("Paper ledger has an unexpected currency or incomplete seed accounts")
    cash = by_code["PAPER_CASH"]
    if cash < 0:
        raise CustomerPaperFlowBlocked("Paper cash is negative; new orders are blocked")
    return {
        "status": "PASS",
        "currency": currency,
        "paper_cash": format(cash, "f"),
        "initial_balance": format(initial, "f"),
        "real_funds_used": False,
        "balances": balances,
    }


def _cost_inputs() -> tuple[Decimal, Decimal, str]:
    """Return visible configured assumptions; they are not proof of venue calibration."""
    fee_bps = _finite_decimal(settings.customer_paper_spot_taker_bps, "customer_paper_spot_taker_bps", non_negative=True)
    slippage_bps = _finite_decimal(settings.research_slippage_bps, "research_slippage_bps", non_negative=True)
    return fee_bps, slippage_bps, "UNVERIFIED_DEFAULT_ASSUMPTIONS"


def _rounded_paper_fill_notional_and_fee(
    quantity: Decimal, price: Decimal, fee_bps: Decimal
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ledger-scale quantity, notional, and fee using the exact fill rounding."""
    with localcontext() as context:
        context.prec = 80
        rounded_quantity = quantity.quantize(_BAR_QUANTUM, rounding=ROUND_DOWN)
        if rounded_quantity <= 0:
            raise CustomerPaperFlowBlocked("Simulated fill quantity is below supported precision")
        notional = (rounded_quantity * price).quantize(
            _BAR_QUANTUM, rounding=ROUND_HALF_EVEN
        )
        fee = (notional * fee_bps / Decimal("10000")).quantize(
            _BAR_QUANTUM, rounding=ROUND_UP
        )
    return rounded_quantity, notional, fee


def _max_affordable_paper_buy_quantity(
    cash: Decimal, max_quantity: Decimal, price: Decimal, fee_bps: Decimal
) -> Decimal:
    """Find the largest 18-decimal BUY quantity whose rounded debit fits available cash."""
    with localcontext() as context:
        context.prec = 80
        cash = _finite_decimal(cash, "paper cash", non_negative=True)
        price = _finite_decimal(price, "paper fill price")
        fee_bps = _finite_decimal(fee_bps, "paper fee basis points", non_negative=True)
        quantity_cap = max_quantity.quantize(_BAR_QUANTUM, rounding=ROUND_DOWN)
        if cash <= 0 or price <= 0 or quantity_cap <= 0:
            return Decimal("0")

        # Search integer ledger quanta using the same notional/fee rounding used by
        # _fill_price_and_fee. Dividing by unrounded unit cost can overdraw by one
        # NUMERIC(38,18) quantum when fee rounding is applied after notional rounding.
        low = 0
        high = int(quantity_cap / _BAR_QUANTUM)
        while low < high:
            ticks = (low + high + 1) // 2
            candidate = Decimal(ticks) * _BAR_QUANTUM
            _, notional, fee = _rounded_paper_fill_notional_and_fee(
                candidate, price, fee_bps
            )
            if notional + fee <= cash:
                low = ticks
            else:
                high = ticks - 1
        return Decimal(low) * _BAR_QUANTUM


def _fill_price_and_fee(side: str, quantity: Decimal, market: dict) -> tuple[str, str, dict]:
    fee_bps, slippage_bps, cost_status = _cost_inputs()
    side = str(side).upper()
    top_of_book = market["ask"] if side == "BUY" else market["bid"]
    with localcontext() as context:
        context.prec = 80
        slip_fraction = slippage_bps / Decimal("10000")
        raw_price = top_of_book * (
            Decimal("1") + slip_fraction if side == "BUY" else Decimal("1") - slip_fraction
        )
        if raw_price <= 0:
            raise CustomerPaperFlowBlocked("Slippage assumption produces an invalid fill price")
        price_rounding = ROUND_UP if side == "BUY" else ROUND_DOWN
        price = raw_price.quantize(_BAR_QUANTUM, rounding=price_rounding)
        if price <= 0:
            raise CustomerPaperFlowBlocked("Rounded simulated fill price is invalid")
        _, notional, fee = _rounded_paper_fill_notional_and_fee(
            quantity, price, fee_bps
        )
    cost_details = {
        "cost_model_status": cost_status,
        "fee_bps_assumption": format(fee_bps, "f"),
        "slippage_bps_assumption": format(slippage_bps, "f"),
        "observed_spread_bps_at_simulated_fill": format(market["spread_bps"], "f"),
        "top_of_book_price": format(top_of_book, "f"),
        "quote_timestamp_utc": market["quote_timestamp"],
        "data_sha256": market["data_sha256"],
    }
    return format(price, "f"), format(fee, "f"), cost_details


def _estimate_calibrated_customer_paper_fill(
    side: str,
    quantity: Decimal,
    market: Mapping,
    *,
    order_key: str,
    available_capacity: Decimal,
    calibration: Mapping,
    allow_simulated_rejection: bool = True,
) -> tuple[Decimal, str, str, dict, dict]:
    """Apply the shared SHA-pinned estimator to a server-verified customer spot bar."""
    supplied = market.get("market_context")
    if not isinstance(supplied, Mapping):
        raise PaperExecutionModelError("server customer-paper market context is unavailable")
    timeframe_ms = _finite_decimal(supplied.get("bar_duration_ms"), "bar_duration_ms")
    if timeframe_ms <= 0:
        raise PaperExecutionModelError("market context lacks a positive bar duration")
    bid = _finite_decimal(market.get("bid"), "bid")
    ask = _finite_decimal(market.get("ask"), "ask")
    if bid <= 0 or ask < bid:
        raise PaperExecutionModelError("market context bid/ask is invalid")
    context = {
        "exchange": str(supplied.get("exchange") or "").lower(),
        "symbol": str(supplied.get("symbol") or ""),
        "market_type": "spot",
        "tradable_volume_units": str(market.get("base_volume")),
        "spread_bps": str(market.get("spread_bps")),
        "recent_volatility_bps": supplied.get("recent_volatility_bps"),
        "bar_duration_ms": str(timeframe_ms),
    }
    midpoint = (bid + ask) / Decimal("2")
    estimated = estimate_paper_fill(
        order_key=order_key,
        side=str(side).lower(),
        requested_quantity=str(quantity),
        reference_price=str(midpoint),
        market_context=context,
        available_capacity_units=str(available_capacity),
        allow_simulated_rejection=allow_simulated_rejection,
        **dict(calibration),
    )
    if estimated.get("simulated_rejection"):
        return Decimal("0"), "", "", {
            "cost_model_status": "CALIBRATED_ASSUMPTIONS",
            "execution_model": estimated,
        }, estimated
    fee_bps, _legacy_slippage, _legacy_status = _cost_inputs()
    raw_price = _finite_decimal(estimated.get("fill_price"), "calibrated fill price")
    rounding = ROUND_UP if str(side).upper() == "BUY" else ROUND_DOWN
    price = raw_price.quantize(_BAR_QUANTUM, rounding=rounding)
    if price <= 0:
        raise PaperExecutionModelError("calibrated fill price is not representable")
    fill_quantity = _finite_decimal(estimated.get("filled_quantity"), "calibrated fill quantity")
    rounded_quantity, _notional, fee = _rounded_paper_fill_notional_and_fee(
        fill_quantity, price, fee_bps
    )
    execution_record = {
        key: value for key, value in estimated.items()
        if key not in {"reference_price", "requested_quantity"}
    }
    costs = {
        "cost_model_status": "CALIBRATED_ASSUMPTIONS",
        "fee_bps_assumption": format(fee_bps, "f"),
        "slippage_bps_assumption": str(estimated.get("total_slippage_bps")),
        "observed_spread_bps_at_simulated_fill": format(_finite_decimal(market.get("spread_bps"), "spread_bps", non_negative=True), "f"),
        "top_of_book_price": format(ask if str(side).upper() == "BUY" else bid, "f"),
        "quote_timestamp_utc": str(market.get("quote_timestamp") or ""),
        "data_sha256": str(market.get("data_sha256") or ""),
        "execution_model": execution_record,
    }
    return rounded_quantity, format(price, "f"), format(fee, "f"), costs, estimated


def conservative_customer_paper_buy_price(market_context: Mapping) -> Decimal:
    """Price a BUY with the exact ask/slippage/rounding model used by paper fills.

    Used only for pre-submission sizing. The database fill transaction independently
    rechecks the actual eventual fill price against remaining correlation-group headroom.
    """
    context = dict(market_context)
    market = {
        "ask": _finite_decimal(context.get("ask"), "ask"),
        "bid": _finite_decimal(context.get("bid"), "bid"),
        "spread_bps": _finite_decimal(context.get("spread_bps"), "spread_bps", non_negative=True),
        "quote_timestamp": str(context.get("quote_timestamp_utc") or ""),
        "data_sha256": str(context.get("ohlcv_sha256") or ""),
    }
    if market["ask"] <= 0 or market["bid"] <= 0:
        raise CustomerPaperFlowBlocked("Fresh BUY sizing quote requires a positive bid and ask")
    price, _fee, _costs = _fill_price_and_fee("BUY", Decimal("1"), market)
    return Decimal(price)


async def _expire_open_order_if_ttl(
    customer_id: int, client_id: str, *, elapsed_bars: int, ttl_bars: int,
    is_protective_exit: bool, bar_identity: str,
) -> bool:
    """Expire an open remainder at the TTL boundary; protective exits never expire."""
    if is_protective_exit or elapsed_bars < ttl_bars:
        return False
    current = await _paper_call(
        get_customer_paper_order(customer_id=customer_id, client_order_id=client_id),
        "recheck autonomous paper order before TTL expiry",
    )
    if not current or current.get("status") not in {"SUBMITTED", "PARTIALLY_FILLED"}:
        return False
    await _paper_call(
        expire_customer_paper_order(
            customer_id=customer_id,
            client_order_id=client_id,
            idempotency_key="paper-ttl-" + _sha(f"{client_id}|{bar_identity}")[:48],
        ),
        "expire autonomous paper order remainder at TTL",
    )
    return True


async def _fill_open_order(
    customer_id: int, order: dict, market: dict, df, *,
    group_mark_prices: Mapping[tuple[str, str, str], object] | None = None,
    group_mark_price_loader: Callable[[int, object, Mapping], object] | None = None,
    request: object | None = None,
) -> dict:
    client_id = str(order.get("client_order_id") or "")
    if not client_id:
        raise CustomerPaperFlowBlocked("Pending paper order is missing its client identifier")
    state = await _paper_call(
        get_customer_paper_order(customer_id=customer_id, client_order_id=client_id),
        "read pending paper order",
    )
    if state is None:
        raise CustomerPaperFlowBlocked("Pending order disappeared during recovery")
    if state.get("status") not in {"SUBMITTED", "PARTIALLY_FILLED"}:
        last_event = state.get("last_event_metadata") or {}
        rejected = state.get("status") == "REJECTED"
        return {
            "status": "SIMULATED_VENUE_REJECTION_REPLAYED" if rejected else "NOT_OPEN",
            "client_order_id": client_id,
            "order_status": state.get("status"),
            "execution_model": last_event.get("execution_model") if isinstance(last_event, Mapping) else None,
            "rejection_evidence": last_event if rejected else None,
        }
    meta = _json_mapping(order.get("metadata"))
    signal_bar = str(meta.get("signal_bar_timestamp") or "")
    submission_bar = str(meta.get("submission_bar_at") or signal_bar)
    if not signal_bar or not submission_bar:
        raise CustomerPaperFlowBlocked("Pending paper order lacks its signal/submission bar timestamp")
    try:
        signal_dt = datetime.fromisoformat(signal_bar.replace("Z", "+00:00"))
        submission_dt = datetime.fromisoformat(submission_bar.replace("Z", "+00:00"))
        current_bar_dt = datetime.fromisoformat(str(market["bar_timestamp"]).replace("Z", "+00:00"))
        quote_dt = datetime.fromisoformat(str(market["quote_timestamp"]).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise CustomerPaperFlowBlocked("Pending order signal, bar, or quote timestamp is invalid") from exc
    if any(dt.tzinfo is None or dt.utcoffset() is None for dt in (signal_dt, submission_dt, current_bar_dt, quote_dt)):
        raise CustomerPaperFlowBlocked("Pending order signal, submission, and market timestamps must be timezone-aware")
    signal_dt = signal_dt.astimezone(timezone.utc)
    submission_dt = submission_dt.astimezone(timezone.utc)
    current_bar_dt = current_bar_dt.astimezone(timezone.utc)
    quote_dt = quote_dt.astimezone(timezone.utc)
    if quote_dt <= signal_dt:
        raise CustomerPaperFlowBlocked("Fill quote must post-date the order's completed signal bar")
    # Never fill from the same completed bar that generated the signal/order. A
    # later completed bar must supply the fill liquidity and shared capacity.
    if current_bar_dt <= submission_dt:
        return {
            "status": "WAITING_FOR_NEXT_COMPLETED_BAR",
            "client_order_id": client_id,
            "order_id": str(state["order_id"]),
            "submission_bar_at": submission_dt.isoformat(),
            "current_bar_at": current_bar_dt.isoformat(),
            "recovered_pending_order": True,
        }

    timeframe = str(meta.get("timeframe") or "")
    timeframe_seconds = _TIMEFRAME_SECONDS.get(timeframe)
    if not timeframe_seconds:
        raise CustomerPaperFlowBlocked("Pending paper order has an unsupported timeframe")
    elapsed_seconds = (current_bar_dt - submission_dt).total_seconds()
    if elapsed_seconds < 0 or elapsed_seconds % timeframe_seconds != 0:
        raise CustomerPaperFlowBlocked("Pending paper order bars are not aligned to its timeframe")
    elapsed_bars = int(elapsed_seconds // timeframe_seconds)
    is_protective_exit = str(meta.get("order_role") or "").upper() == "PROTECTIVE_EXIT"
    ttl_bars = max(1, int(settings.paper_order_ttl_bars))
    try:
        calibrated_settings = configured_paper_execution_settings(settings)
    except PaperExecutionModelError as exc:
        raise CustomerPaperFlowBlocked(
            "Paper execution calibration configuration is incomplete"
        ) from exc
    participation_rate = (
        calibrated_settings["max_participation_rate"]
        if calibrated_settings is not None
        else settings.paper_max_bar_volume_participation
    )
    if not is_protective_exit and elapsed_bars > ttl_bars:
        await _paper_call(
            expire_customer_paper_order(
                customer_id=customer_id,
                client_order_id=client_id,
                idempotency_key="paper-ttl-" + _sha(f"{client_id}|{submission_dt.isoformat()}")[:48],
            ),
            "expire stale autonomous paper order",
        )
        return {
            "status": "EXPIRED_TTL", "client_order_id": client_id,
            "order_id": str(state["order_id"]), "elapsed_bars": elapsed_bars,
            "fill": {"status": "EXPIRED"}, "recovered_pending_order": True,
        }
    if not is_protective_exit and elapsed_bars < max(1, int(settings.paper_fill_latency_bars)):
        ttl_expired = await _expire_open_order_if_ttl(
            customer_id, client_id, elapsed_bars=elapsed_bars, ttl_bars=ttl_bars,
            is_protective_exit=False, bar_identity=current_bar_dt.isoformat(),
        )
        if ttl_expired:
            return {
                "status": "EXPIRED_TTL", "client_order_id": client_id,
                "order_id": str(state["order_id"]), "elapsed_bars": elapsed_bars,
                "fill": {"status": "EXPIRED"}, "recovered_pending_order": True,
            }
        return {
            "status": "WAITING_FOR_FILL_LATENCY", "client_order_id": client_id,
            "order_id": str(state["order_id"]), "elapsed_bars": elapsed_bars,
            "required_latency_bars": max(1, int(settings.paper_fill_latency_bars)),
            "recovered_pending_order": True,
        }

    remaining = Decimal(str(state["remaining_quantity"]))
    if remaining <= 0:
        raise CustomerPaperFlowBlocked("Pending order has no positive remaining quantity")
    side = str(state.get("side") or "").upper()
    if side not in {"BUY", "SELL"}:
        raise CustomerPaperFlowBlocked("Pending order side is invalid")
    position_matches = [
        p for p in await _paper_call(
            get_customer_paper_positions(customer_id=customer_id), "read paper position for fill"
        )
        if str(p.get("venue") or "").lower() == str(state.get("venue") or "").lower()
        and str(p.get("symbol") or "").strip().upper() == str(state.get("symbol") or "").strip().upper()
    ]
    if side == "SELL":
        held = Decimal(str(position_matches[0]["quantity"])) if position_matches else Decimal("0")
        if held <= 0:
            await _paper_call(
                expire_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="paper-no-position-" + _sha(client_id)[:48],
                ),
                "expire stale paper sell with no open position",
            )
            return {
                "status": "EXPIRED_NO_OPEN_POSITION",
                "client_order_id": client_id,
                "order_id": state["order_id"],
                "fill": {"status": "EXPIRED"},
                "recovered_pending_order": True,
            }
        # Another paper cycle can reduce the position between submitting and
        # recovering a pending SELL. Bound each attempt to currently held spot
        # quantity; any excess stays open only until later bars reduce it further,
        # then the no-position path above expires the stale remainder.
        remaining = min(remaining, held)

    try:
        budget = await _paper_call(register_customer_paper_market_bar(
            venue=str(state["venue"]).lower(),
            symbol=str(state["symbol"]).upper(),
            timeframe=str(meta.get("timeframe") or ""),
            bar_at=market["bar_timestamp"],
            bar_data_sha256=str(market["bar_data_sha256"]),
            base_volume=market["base_volume"],
            participation_rate=str(participation_rate),
        ), "register paper market-bar budget")
    except CustomerPaperLedgerInvariantError:
        raise
    except (CustomerPaperLedgerBlocked, CustomerPaperOrderConflict, ValueError) as exc:
        raise CustomerPaperFlowBlocked(f"Shared paper market-bar budget is unavailable: {exc}") from exc

    bar_key = str(budget["bar_key"])
    # A completed bar may receive at most one fill attempt for an order. On retry,
    # replay its immutable fill instead of recalculating payload from a newer quote.
    prior_fill = await _paper_call(
        get_customer_paper_fill_for_bar(
            customer_id=customer_id, client_order_id=client_id, bar_key=bar_key
        ),
        "read same-bar paper fill",
    )
    if prior_fill is not None:
        prior_execution_model = prior_fill.get("execution_model")
        prior_cancelled = (
            Decimal(str(prior_execution_model.get("cancelled_quantity") or "0"))
            if isinstance(prior_execution_model, Mapping) else Decimal("0")
        )
        if prior_cancelled > 0 and not is_protective_exit:
            await _paper_call(
                expire_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="paper-model-remainder-cancel-" + _sha(f"{client_id}|{bar_key}")[:40],
                ),
                "recover calibrated paper remainder cancellation",
            )
        ttl_expired = await _expire_open_order_if_ttl(
            customer_id, client_id, elapsed_bars=elapsed_bars, ttl_bars=ttl_bars,
            is_protective_exit=is_protective_exit, bar_identity=bar_key,
        )
        current = await _paper_call(
            get_customer_paper_order(customer_id=customer_id, client_order_id=client_id),
            "recheck replayed autonomous paper order",
        ) if ttl_expired else state
        return {
            "status": "REPLAYED",
            "client_order_id": client_id,
            "order_id": state["order_id"],
            "bar_key": bar_key,
            "bar_at": budget.get("bar_at"),
            "bar_capacity": budget.get("capacity"),
            "fill": prior_fill,
            "order_status_after_ttl": current.get("status") if ttl_expired else None,
            "cost_model": {
                "cost_model_status": "REPLAYED_FROM_IMMUTABLE_LEDGER",
                "execution_model": prior_execution_model,
            },
            "execution_model": prior_execution_model,
            "recovered_pending_order": True,
        }

    calibrated_fill_quantity = Decimal("0")
    calibrated_cancelled_quantity = Decimal("0")
    execution_model_record = None
    available_capacity = Decimal(str(budget.get("available") or "0"))
    if calibrated_settings is not None:
        if available_capacity <= 0:
            ttl_expired = await _expire_open_order_if_ttl(
                customer_id, client_id, elapsed_bars=elapsed_bars, ttl_bars=ttl_bars,
                is_protective_exit=is_protective_exit, bar_identity=bar_key,
            )
            return {
                "status": "EXPIRED_TTL" if ttl_expired else "WAITING_FOR_SHARED_BAR_CAPACITY",
                "client_order_id": client_id,
                "order_id": state["order_id"],
                "bar_key": bar_key,
                "fill": {"status": "EXPIRED" if ttl_expired else "NOT_FILLED"},
                "recovered_pending_order": True,
            }
        order_remaining = remaining
        try:
            (
                calibrated_fill_quantity,
                fill_price,
                fee,
                costs,
                calibrated_estimate,
            ) = _estimate_calibrated_customer_paper_fill(
                side,
                remaining,
                market,
                order_key=f"{client_id}|{bar_key}",
                available_capacity=available_capacity,
                calibration=calibrated_settings,
                allow_simulated_rejection=not is_protective_exit,
            )
        except (PaperExecutionModelError, TypeError, ValueError, OverflowError) as exc:
            raise CustomerPaperFlowBlocked(
                "SHA-pinned calibrated paper execution model rejected the market or evidence context"
            ) from exc
        if calibrated_estimate.get("simulated_rejection"):
            rejection_metadata = {
                "reason": "SHA-pinned calibrated paper model simulated venue rejection",
                "bar_key": bar_key,
                "execution_model": calibrated_estimate,
            }
            rejection_result = await _paper_call(
                reject_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="paper-model-reject-" + _sha(f"{client_id}|{bar_key}")[:40],
                    metadata=rejection_metadata,
                ),
                "persist calibrated simulated venue rejection",
            )
            persisted_rejection_metadata = (
                rejection_result.get("metadata")
                if isinstance(rejection_result, Mapping) else None
            )
            persisted_execution_model = (
                persisted_rejection_metadata.get("execution_model")
                if isinstance(persisted_rejection_metadata, Mapping) else None
            )
            if not isinstance(persisted_execution_model, Mapping):
                raise CustomerPaperFlowBlocked(
                    "Persisted calibrated rejection evidence is unavailable for replay"
                )
            costs["execution_model"] = dict(persisted_execution_model)
            return {
                "status": (
                    "SIMULATED_VENUE_REJECTION_REPLAYED"
                    if rejection_result.get("status") == "REPLAYED"
                    else "SIMULATED_VENUE_REJECTION"
                ),
                "client_order_id": client_id,
                "order_id": state["order_id"],
                "bar_key": bar_key,
                "fill": {"status": "REJECTED"},
                "cost_model": costs,
                "execution_model": dict(persisted_execution_model),
                "recovered_pending_order": True,
            }
        if calibrated_fill_quantity <= 0:
            raise CustomerPaperFlowBlocked("Calibrated paper model produced no positive fill quantity")
        remaining = min(order_remaining, calibrated_fill_quantity)
        estimated_deferred_quantity = max(Decimal("0"), order_remaining - remaining)
        execution_model_record = dict(costs.get("execution_model") or {})
        if is_protective_exit:
            calibrated_cancelled_quantity = Decimal("0")
            execution_model_record["deferred_quantity"] = str(estimated_deferred_quantity)
            execution_model_record["cancelled_quantity"] = "0"
            execution_model_record["full_fill"] = estimated_deferred_quantity == 0
            execution_model_record["rejection_applied"] = False
        else:
            calibrated_cancelled_quantity = estimated_deferred_quantity
            execution_model_record["cancelled_quantity"] = str(calibrated_cancelled_quantity)
            execution_model_record["full_fill"] = calibrated_cancelled_quantity == 0
        costs["execution_model"] = execution_model_record
    else:
        try:
            fill_price, fee, costs = _fill_price_and_fee(side, remaining, market)
        except CustomerPaperFlowBlocked as exc:
            if side == "SELL" and "Rounded simulated fill price is invalid" in str(exc):
                ttl_expired = await _expire_open_order_if_ttl(
                    customer_id, client_id, elapsed_bars=elapsed_bars, ttl_bars=ttl_bars,
                    is_protective_exit=is_protective_exit, bar_identity=bar_key,
                )
                return {
                    "status": "EXPIRED_TTL" if ttl_expired else "WAITING_FOR_PRICE_PRECISION",
                    "client_order_id": client_id,
                    "order_id": state["order_id"],
                    "bar_key": bar_key,
                    "fill": {"status": "EXPIRED" if ttl_expired else "NOT_FILLED"},
                    "reason": "Positive SELL quote rounds to zero at numeric(38,18) precision",
                    "recovered_pending_order": True,
                }
            raise
    if side == "BUY":
        balances = await _paper_call(
            get_customer_paper_balances(customer_id=customer_id), "read paper cash for fill"
        )
        cash = sum(
            (
                Decimal(str(row.get("balance") or "0"))
                for row in balances
                if str(row.get("account_code") or "") == "PAPER_CASH"
                and str(row.get("currency") or "").upper() == str(state.get("currency") or "").upper()
            ),
            Decimal("0"),
        )
        fee_bps = Decimal(str(costs["fee_bps_assumption"]))
        affordable = _max_affordable_paper_buy_quantity(
            cash, remaining, Decimal(fill_price), fee_bps
        )
        remaining = min(remaining, affordable)
        if remaining <= 0:
            await _paper_call(
                expire_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="paper-unaffordable-" + _sha(client_id)[:48],
                ),
                "expire unaffordable pending paper order",
            )
            return {
                "status": "EXPIRED_INSUFFICIENT_PAPER_CASH",
                "client_order_id": client_id,
                "order_id": state["order_id"],
                "bar_key": bar_key,
                "fill": {"status": "EXPIRED"},
                "recovered_pending_order": True,
                "cost_model": costs,
            }
        if calibrated_settings is None:
            fill_price, fee, costs = _fill_price_and_fee(side, remaining, market)
        else:
            rounded, _notional, recalculated_fee = _rounded_paper_fill_notional_and_fee(
                remaining, Decimal(fill_price), fee_bps
            )
            remaining = rounded
            fee = format(recalculated_fee, "f")
            calibrated_cancelled_quantity = max(
                Decimal("0"),
                Decimal(str(state["remaining_quantity"])) - remaining,
            )
            if execution_model_record is not None:
                execution_model_record["filled_quantity"] = str(remaining)
                execution_model_record["cancelled_quantity"] = str(calibrated_cancelled_quantity)
                execution_model_record["full_fill"] = calibrated_cancelled_quantity == 0
                costs["execution_model"] = execution_model_record

    group_mark_prices_loader = None
    if side == "BUY" and group_mark_prices is None and group_mark_price_loader is not None:
        if request is None:
            raise CustomerPaperFlowBlocked("Paper BUY group-mark request context is unavailable")

        async def load_group_marks_after_preflight():
            try:
                # The candidate context was fetched before ledger readiness and
                # can be older than the five-second mark limit by recovery time.
                # Passing None forces a fresh server quote for every open holding.
                return await group_mark_price_loader(
                    customer_id, request, None
                )
            except CustomerPaperFlowBlocked:
                raise
            except Exception as exc:
                raise CustomerPaperFlowBlocked(
                    f"Current correlation-group marks could not be verified ({type(exc).__name__})"
                ) from exc

        group_mark_prices_loader = load_group_marks_after_preflight

    try:
        result = await _paper_call(record_customer_paper_fill(
            customer_id=customer_id,
            client_order_id=client_id,
            idempotency_key="paperfill-" + _sha(f"{state['order_id']}|{bar_key}")[:48],
            bar_key=bar_key,
            quantity=format(remaining, "f"),
            price=fill_price,
            fee_amount=fee,
            execution_model=(
                {
                    **execution_model_record,
                    "filled_quantity": str(remaining),
                    "cancelled_quantity": str(calibrated_cancelled_quantity),
                    "full_fill": bool(execution_model_record.get("full_fill")),
                }
                if execution_model_record is not None else None
            ),
            enforce_market_bar_budget=True,
            group_mark_prices=group_mark_prices,
            group_mark_prices_loader=group_mark_prices_loader,
        ), "append isolated paper fill")
    except CustomerPaperFlowBlocked as exc:
        # The paper-cash advisory lock can reveal a concurrent spend after the
        # pre-read. Do not leave an unaffordable BUY permanently blocking recovery.
        if side == "BUY" and isinstance(exc.__cause__, CustomerPaperCashShortfall):
            await _paper_call(
                expire_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=client_id,
                    idempotency_key="paper-cash-race-" + _sha(f"{client_id}|{bar_key}")[:48],
                ),
                "expire paper order after concurrent cash consumption",
            )
            return {
                "status": "EXPIRED_INSUFFICIENT_PAPER_CASH",
                "client_order_id": client_id,
                "order_id": state["order_id"],
                "bar_key": bar_key,
                "fill": {"status": "EXPIRED"},
                "recovered_pending_order": True,
                "cost_model": costs,
            }
        raise
    if (
        calibrated_cancelled_quantity > 0
        and not is_protective_exit
        and str(result.get("status") or "").upper() in {"APPENDED", "REPLAYED"}
    ):
        await _paper_call(
            expire_customer_paper_order(
                customer_id=customer_id,
                client_order_id=client_id,
                idempotency_key="paper-model-remainder-cancel-" + _sha(f"{client_id}|{bar_key}")[:40],
            ),
            "cancel calibrated paper fill remainder",
        )
    ttl_expired = await _expire_open_order_if_ttl(
        customer_id, client_id, elapsed_bars=elapsed_bars, ttl_bars=ttl_bars,
        is_protective_exit=is_protective_exit, bar_identity=bar_key,
    )
    current_after_ttl = await _paper_call(
        get_customer_paper_order(customer_id=customer_id, client_order_id=client_id),
        "read autonomous order after TTL expiry",
    ) if ttl_expired else None
    if ttl_expired and str(result.get("status") or "").upper() in {
        "NO_LIQUIDITY", "NO_CORRELATION_GROUP_HEADROOM"
    }:
        return {
            "status": "EXPIRED_TTL",
            "client_order_id": client_id,
            "order_id": state["order_id"],
            "bar_key": bar_key,
            "fill": {"status": "EXPIRED"},
            "order_status_after_ttl": (current_after_ttl or {}).get("status"),
            "recovered_pending_order": True,
            "cost_model": costs,
        }
    return {
        "status": result.get("status"),
        "order_status_after_ttl": (current_after_ttl or {}).get("status") if ttl_expired else None,
        "client_order_id": client_id,
        "order_id": state["order_id"],
        "bar_key": bar_key,
        "bar_at": budget.get("bar_at"),
        "bar_capacity": budget.get("capacity"),
        "bar_available_before_fill": budget.get("available"),
        "fill": result,
        "cost_model": costs,
        "execution_model": execution_model_record,
        "recovered_pending_order": True,
    }


async def process_customer_paper_orders(
    customer_id: int, req, df, market_context: Mapping, *,
    history_loader: Callable[[datetime, datetime], object] | None = None,
    group_mark_price_loader: Callable[[int, object, Mapping], object] | None = None,
) -> dict | None:
    """Recover autonomous orders only and protect existing positions before pending BUY refills."""
    market = validate_customer_paper_market(req, df, market_context)
    pending = await _paper_call(
        list_open_customer_paper_orders(customer_id=customer_id), "list pending paper orders"
    )
    matching = [
        order for order in pending
        if str(order.get("venue") or "").lower() == str(req.exchange).lower()
        and str(order.get("symbol") or "").strip().upper() == str(req.symbol).strip().upper()
    ]
    if not matching:
        return None
    if len(matching) > 1:
        raise CustomerPaperFlowBlocked("Multiple open customer paper orders exist for this market; reconcile before proceeding")
    order = matching[0]
    meta = _json_mapping(order.get("metadata"))
    order_side = str(order.get("side") or "").upper()

    # Order schema version does not prove who owns an order. Legacy version-1 rows
    # without an explicit owner are not safe to fill autonomously or through the
    # manual advance API (they lack the manual execution model). Expire them
    # idempotently so they cannot permanently block this market.
    if (
        not str(meta.get("execution_owner") or "").strip()
        and str(meta.get("paper_flow_version") or "") == "1"
    ):
        client_id = str(order.get("client_order_id") or "").strip()
        if not client_id:
            raise CustomerPaperFlowBlocked(
                "Ownerless legacy paper order has no client identity; operator reconciliation is required"
            )
        await _paper_call(
            expire_customer_paper_order(
                customer_id=customer_id,
                client_order_id=client_id,
                idempotency_key="paper-legacy-ownerless-expired-" + _sha(client_id)[:40],
            ),
            "expire ownerless legacy customer paper order",
        )
        legacy_order_id = str(order.get("order_id") or "")
        legacy_quantity = str(order.get("quantity") or "")
        legacy_bar_at = str(
            meta.get("submission_bar_at")
            or meta.get("signal_bar_timestamp")
            or ""
        )
        return {
            "status": "EXPIRED_LEGACY_OWNERLESS",
            "client_order_id": client_id,
            "order_id": legacy_order_id,
            "fill": {"status": "EXPIRED"},
            "order_intent": {
                "client_order_id": client_id,
                "order_id": legacy_order_id,
                "side": order_side,
                "quantity": legacy_quantity,
                "bar_timestamp": legacy_bar_at,
                "submission_status": "SUBMITTED",
                "execution_status": "EXPIRED",
                "order_role": str(meta.get("order_role") or "LEGACY_MANUAL_RECONCILIATION").upper(),
                "newly_submitted": False,
            },
            "recovered_pending_order": True,
        }

    # Orders with an explicit manual owner remain outside autonomous recovery.
    if str(meta.get("execution_owner") or "manual_customer_api") != "autonomous_customer_bot":
        if order_side == "BUY":
            protective = await _protective_exit(customer_id, req, df, market, history_loader=history_loader)
            if protective is not None:
                await _paper_call(
                    expire_customer_paper_order(
                        customer_id=customer_id,
                        client_order_id=str(order.get("client_order_id") or ""),
                        idempotency_key="paper-manual-buy-expired-for-stop-" + _sha(
                            f"{order.get('client_order_id')}|{market['bar_timestamp']}"
                        )[:40],
                    ),
                    "expire manual pending BUY before protective exit",
                )
                return protective
        manual_timeframe = str(meta.get("timeframe") or "unknown")
        raise CustomerPaperFlowBlocked(
            "A manual paper order is open for this market "
            f"({order.get('client_order_id')}, timeframe {manual_timeframe}). "
            "Cancel or advance it through the manual paper-order API before running "
            "the autonomous bot on this market; the autonomous flow will not take "
            "ownership of or advance a manual order."
        )

    # A partially filled autonomous BUY can leave a protected position while the
    # remainder is pending. Check all subsequent candles before another fill can move
    # the position-event cursor past a stop/target breach.
    if order_side == "BUY":
        protective = await _protective_exit(customer_id, req, df, market, history_loader=history_loader)
        if protective is not None:
            await _paper_call(
                expire_customer_paper_order(
                    customer_id=customer_id,
                    client_order_id=str(order.get("client_order_id") or ""),
                    idempotency_key="paper-entry-remainder-expired-for-stop-" + _sha(
                        f"{order.get('client_order_id')}|{market['bar_timestamp']}"
                    )[:40],
                ),
                "expire pending autonomous BUY remainder after protective exit",
            )
            return protective

    if str(meta.get("timeframe") or "") != str(req.timeframe):
        raise CustomerPaperFlowBlocked("Open paper order timeframe differs from the current request; reconcile before execution")
    recovered = await _fill_open_order(
        customer_id, order, market, df,
        group_mark_price_loader=group_mark_price_loader,
        request=req,
    )
    # Preserve the persisted submission identity even when this recovery poll
    # fills or expires the order. The audit stage must be able to repair a lost
    # submission event after terminal execution, not only while still pending.
    recovered["order_intent"] = {
        "client_order_id": str(order.get("client_order_id") or ""),
        "order_id": recovered.get("order_id") or order.get("order_id"),
        "side": str(order.get("side") or "").upper(),
        "quantity": str(order.get("quantity") or ""),
        "bar_timestamp": str(
            meta.get("submission_bar_at") or meta.get("signal_bar_timestamp") or ""
        ),
        "submission_status": str(order.get("status") or "SUBMITTED").upper(),
        "execution_status": str(recovered.get("status") or "").upper(),
        "order_role": str(meta.get("order_role") or "STRATEGY").upper(),
        "newly_submitted": False,
    }
    return recovered


async def _protective_exit(
    customer_id: int, req, df, market: dict, *,
    history_loader: Callable[[datetime, datetime], object] | None = None,
) -> dict | None:
    positions = [
        p for p in await _paper_call(
            get_customer_paper_positions(customer_id=customer_id), "read paper positions"
        )
        if str(p.get("venue") or "").lower() == str(req.exchange).lower()
        and str(p.get("symbol") or "").strip().upper() == str(req.symbol).strip().upper()
        # Missing/legacy ownership is manual. Only positions explicitly persisted by
        # the autonomous paper flow may receive bot-generated protective exits.
        and str(p.get("execution_owner") or "manual_customer_api") == "autonomous_customer_bot"
        and Decimal(str(p.get("quantity") or "0")) > 0
    ]
    if not positions:
        return None
    if len(positions) != 1:
        raise CustomerPaperFlowBlocked("Multiple open position records exist for the same paper market")
    position = positions[0]
    if str(position.get("timeframe") or "") != str(req.timeframe):
        raise CustomerPaperFlowBlocked("Open paper position timeframe differs from the current request; reconcile before execution")
    try:
        latest_position_bar = datetime.fromisoformat(str(position.get("last_event_bar_key") or "").replace("Z", "+00:00"))
        current_bar = datetime.fromisoformat(market["bar_timestamp"].replace("Z", "+00:00"))
    except ValueError:
        raise CustomerPaperFlowBlocked("Position event lacks a valid completed-bar identity")
    if latest_position_bar.tzinfo is None or latest_position_bar.utcoffset() is None:
        raise CustomerPaperFlowBlocked("Position event timestamp must be timezone-aware")
    if current_bar.tzinfo is None or current_bar.utcoffset() is None:
        raise CustomerPaperFlowBlocked("Current paper bar timestamp must be timezone-aware")
    latest_position_bar = latest_position_bar.astimezone(timezone.utc)
    current_bar = current_bar.astimezone(timezone.utc)
    if current_bar <= latest_position_bar:
        return None
    timeframe_seconds = _TIMEFRAME_SECONDS.get(str(req.timeframe))
    if not timeframe_seconds:
        raise CustomerPaperFlowBlocked("Protective-exit timeframe is unsupported")
    span_seconds = (current_bar - latest_position_bar).total_seconds()
    if span_seconds % timeframe_seconds != 0:
        raise CustomerPaperFlowBlocked("Protective-exit history does not align to the position timeframe")
    bars_to_cover = int(span_seconds // timeframe_seconds)

    def observed_completed_bars(frame) -> set[datetime]:
        observed = set()
        for raw_bar_at in frame.index:
            try:
                bar_dt = datetime.fromisoformat(
                    str(getattr(raw_bar_at, "isoformat", lambda: raw_bar_at)()).replace("Z", "+00:00")
                )
            except (TypeError, ValueError) as exc:
                raise CustomerPaperFlowBlocked(
                    "Protective-exit candle history contains an invalid timestamp"
                ) from exc
            if bar_dt.tzinfo is None or bar_dt.utcoffset() is None:
                raise CustomerPaperFlowBlocked(
                    "Protective-exit candle history contains a naive timestamp"
                )
            observed.add(bar_dt.astimezone(timezone.utc))
        return observed

    expected_bars = [
        latest_position_bar + timedelta(seconds=bar_number * timeframe_seconds)
        for bar_number in range(1, bars_to_cover + 1)
    ]
    observed_bars = observed_completed_bars(df)
    if any(expected_bar not in observed_bars for expected_bar in expected_bars):
        if history_loader is None:
            raise CustomerPaperFlowBlocked(
                "Protective-exit candle history is incomplete; fetch missing bars before proceeding"
            )
        try:
            historical_df = await history_loader(latest_position_bar, current_bar)
        except CustomerPaperFlowBlocked:
            raise
        except Exception as exc:
            raise CustomerPaperFlowBlocked(
                f"Protective-exit historical candle fetch failed ({type(exc).__name__})"
            ) from exc
        provenance = _json_mapping(getattr(historical_df, "attrs", {}).get("data_provenance"))
        if (
            provenance.get("source") != "ccxt_ohlcv"
            or str(provenance.get("symbol") or "").strip().upper() != str(req.symbol).strip().upper()
            or str(provenance.get("exchange") or "").lower() != str(req.exchange).lower()
            or str(provenance.get("timeframe") or "") != str(req.timeframe)
            or str(provenance.get("asset_class") or "").lower() != "crypto"
            or str(provenance.get("market_type") or "").lower() != "spot"
            or str(provenance.get("volume_unit") or "").lower() != "base_asset"
            or provenance.get("volume_unit_verified") is not True
            or int(provenance.get("row_count") or 0) != len(historical_df)
        ):
            raise CustomerPaperFlowBlocked(
                "Protective-exit historical candles lack matching verified spot provenance"
            )
        digest = str(provenance.get("sha256") or "").lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise CustomerPaperFlowBlocked("Protective-exit historical candle digest is invalid")
        if (
            not getattr(historical_df.index, "is_monotonic_increasing", False)
            or getattr(historical_df.index, "has_duplicates", True)
            or not {"open", "high", "low", "close", "volume"}.issubset(set(historical_df.columns))
        ):
            raise CustomerPaperFlowBlocked("Protective-exit historical candles are not a valid completed series")
        # A fetch can finish after a newer candle closes. Evaluate only through this
        # request's validated current bar, not any later bar fetched in the meantime.
        df = historical_df.loc[historical_df.index <= current_bar]
        observed_bars = observed_completed_bars(df)
        if any(expected_bar not in observed_bars for expected_bar in expected_bars):
            raise CustomerPaperFlowBlocked(
                "Protective-exit candle history remains incomplete after historical fetch"
            )
    stop = _finite_decimal(position.get("stop_loss_price"), "position stop loss") if position.get("stop_loss_price") else Decimal("0")
    target = _finite_decimal(position.get("take_profit_price"), "position take profit") if position.get("take_profit_price") else Decimal("0")
    reason = None
    breach_bar = None
    # Evaluate every completed candle after the last persisted position event.
    # This preserves stop/target protection across worker downtime and missed cycles.
    for bar_at, bar in df.iterrows():
        try:
            bar_dt = datetime.fromisoformat(
                str(getattr(bar_at, "isoformat", lambda: bar_at)()).replace("Z", "+00:00")
            )
            if bar_dt.tzinfo is None or bar_dt.utcoffset() is None:
                raise ValueError("naive bar timestamp")
            bar_dt = bar_dt.astimezone(timezone.utc)
            if bar_dt <= latest_position_bar.astimezone(timezone.utc) or bar_dt > current_bar.astimezone(timezone.utc):
                continue
            low = _finite_decimal(bar["low"], "completed-bar low")
            high = _finite_decimal(bar["high"], "completed-bar high")
        except (KeyError, TypeError, ValueError) as exc:
            raise CustomerPaperFlowBlocked("A completed candle after the position event has invalid time or OHLC prices") from exc
        # If stop and target are crossed in one candle, choose the adverse stop first.
        if stop > 0 and low <= stop:
            reason, breach_bar = "STOP_LOSS", bar_dt
            break
        if target > 0 and high >= target:
            reason, breach_bar = "TAKE_PROFIT", bar_dt
            break
    if not reason or breach_bar is None:
        return None
    quantity = Decimal(str(position["quantity"]))
    breach_bar_at = breach_bar.isoformat()
    submission_bar_at = current_bar.astimezone(timezone.utc).isoformat()
    position_client_id = "cpx-" + _sha(
        f"{customer_id}|{req.exchange}|{req.symbol}|{req.timeframe}|{breach_bar_at}|{reason}"
    )[:48]
    submitted = await _paper_call(submit_customer_paper_order(
        customer_id=customer_id,
        client_order_id=position_client_id,
        venue=str(req.exchange).lower(),
        market_type="spot",
        symbol=str(req.symbol).upper(),
        side="SELL",
        quantity=format(quantity, "f"),
        currency=market["currency"],
        order_type="MARKET",
        metadata={
            "paper_flow_version": 1,
            "execution_owner": "autonomous_customer_bot",
            "exchange": str(req.exchange).lower(),
            "market_type": "spot",
            "order_role": "PROTECTIVE_EXIT",
            "timeframe": str(req.timeframe),
            "exit_reason": reason,
            "signal_bar_timestamp": breach_bar_at,
            "submission_bar_at": submission_bar_at,
            "data_sha256": market["data_sha256"],
            "stop_loss_price": None,
            "take_profit_price": None,
            "cost_model_status": "UNVERIFIED_DEFAULT_ASSUMPTIONS",
        },
    ), "submit protective paper exit")
    pending = await _paper_call(
        list_open_customer_paper_orders(customer_id=customer_id), "list pending protective exits"
    )
    match = [
        order for order in pending
        if order.get("client_order_id") == position_client_id
    ]
    if len(match) > 1:
        raise CustomerPaperFlowBlocked("Protective exit intent matched multiple open orders")
    if len(match) == 1:
        execution = await _fill_open_order(customer_id, match[0], market, df)
    else:
        # Another worker may terminalize the order after submit commits but before
        # the open-order listing. Recover the immutable row by client identity so
        # the terminal result still carries the order intent into the audit stage.
        persisted = await _paper_call(
            get_customer_paper_order(
                customer_id=customer_id,
                client_order_id=position_client_id,
            ),
            "read protective exit after concurrent terminalization",
        )
        if not isinstance(persisted, dict):
            raise CustomerPaperFlowBlocked(
                "Protective exit disappeared from both the open-order list and durable order store"
            )
        persisted_metadata = persisted.get("metadata")
        if not isinstance(persisted_metadata, Mapping):
            persisted_metadata = {}
        persisted_status = str(persisted.get("status") or "").strip().upper()
        expected_order_id = str(submitted.get("order_id") or "").strip()
        persisted_order_id = str(persisted.get("order_id") or "").strip()
        if (
            str(persisted.get("client_order_id") or "").strip() != position_client_id
            or not persisted_order_id
            or (expected_order_id and persisted_order_id != expected_order_id)
            or str(persisted.get("venue") or "").strip().lower() != str(req.exchange).strip().lower()
            or str(persisted.get("market_type") or "").strip().lower() != "spot"
            or str(persisted.get("symbol") or "").strip().upper() != str(req.symbol).strip().upper()
            or str(persisted.get("side") or "").strip().upper() != "SELL"
            or str(persisted.get("quantity") or "").strip() != format(quantity, "f")
            or str(persisted_metadata.get("timeframe") or "").strip() != str(req.timeframe)
            or str(persisted_metadata.get("execution_owner") or "") != "autonomous_customer_bot"
            or str(persisted_metadata.get("order_role") or "") != "PROTECTIVE_EXIT"
        ):
            raise CustomerPaperFlowBlocked(
                "Durable protective exit identity does not match the submitted order"
            )
        if persisted_status == "FILLED":
            result_status = "REPLAYED"
        elif persisted_status in {"SUBMITTED", "PARTIALLY_FILLED"}:
            result_status = "WAITING_FOR_NEXT_COMPLETED_BAR"
        elif persisted_status in {"EXPIRED", "CANCELLED", "REJECTED"}:
            result_status = "TERMINAL"
        else:
            raise CustomerPaperFlowBlocked(
                "Durable protective exit has an unsupported terminal or unknown state"
            )
        execution = {
            "status": result_status,
            "order_id": persisted_order_id,
            "persisted_order_status": persisted_status,
        }

    # Preserve intent identity for pending and terminal fills alike. If audit storage
    # was unavailable at submission time, a same-cycle terminal result still needs
    # a durable key so the audit stage can repair the event idempotently.
    execution["order_intent"] = {
        "client_order_id": position_client_id,
        "order_id": execution.get("order_id") or submitted.get("order_id"),
        "side": "SELL",
        "quantity": format(quantity, "f"),
        "bar_timestamp": submission_bar_at,
        "submission_status": "SUBMITTED",
        "execution_status": (
            "WAITING_FOR_NEXT_COMPLETED_BAR"
            if str(execution.get("persisted_order_status") or "").upper()
            in {"SUBMITTED", "PARTIALLY_FILLED"}
            else str(
                execution.get("persisted_order_status") or execution.get("status") or ""
            ).upper()
        ),
        "order_role": "PROTECTIVE_EXIT",
        "newly_submitted": str(submitted.get("status") or "").upper() != "REPLAYED",
    }
    return execution


async def recover_customer_paper_spot_flow(
    *, customer_id: int, req, df, market_context: Mapping,
    history_loader: Callable[[datetime, datetime], object] | None = None,
    group_mark_price_loader: Callable[[int, object, Mapping], object] | None = None,
) -> dict | None:
    """Recover a durable pending order or trigger a protective exit before new signals."""
    market = validate_customer_paper_market(req, df, market_context)
    account = await ensure_customer_paper_account(customer_id, market["currency"])
    recovered = await process_customer_paper_orders(
        customer_id, req, df, market_context,
        history_loader=history_loader, group_mark_price_loader=group_mark_price_loader,
    )
    if recovered is not None:
        fill_status = (recovered.get("fill") or {}).get("status") or recovered.get("status")
        executed = fill_status in {"APPENDED", "REPLAYED"}
        return {
            "mode": "CUSTOMER_PAPER",
            "status": "RECOVERY_PROCESSED" if executed else str(recovered.get("status") or "WAITING_FOR_NEXT_COMPLETED_BAR"),
            "decision": "TRADE" if executed else "NO_TRADE",
            "execution": recovered,
            "order_intent": recovered.get("order_intent"),
            "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
        }
    protective = await _protective_exit(customer_id, req, df, market, history_loader=history_loader)
    if protective is not None:
        executed = protective.get("status") in {"APPENDED", "REPLAYED"}
        return {
            "mode": "CUSTOMER_PAPER",
            "status": (
                "PROTECTIVE_EXIT" if executed
                else "PROTECTIVE_EXIT_TERMINAL"
                if protective.get("persisted_order_status") in {"EXPIRED", "CANCELLED", "REJECTED"}
                else "PROTECTIVE_EXIT_PENDING"
            ),
            "decision": "TRADE" if executed else "NO_TRADE",
            "execution": protective,
            "order_intent": protective.get("order_intent"),
            "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
        }
    return None


async def execute_customer_paper_spot_signal(
    *,
    customer_id: int,
    req,
    df,
    market_context: Mapping,
    side: str,
    quantity: str | int | Decimal,
    stop_loss_price: str | int | Decimal | None,
    take_profit_price: str | int | Decimal | None,
    strategy: str,
    signal_metadata: Mapping | None = None,
    history_loader: Callable[[datetime, datetime], object] | None = None,
    group_mark_price_loader: Callable[[int, object, Mapping], object] | None = None,
) -> dict:
    """Seed virtual cash, recover pending intents, honor long-only exits, then submit/fill.

    The signal is generated from completed candles; execution uses only a newer fresh
    server bid/ask. It never invokes app.execution.execute_signal or the primary money ledger.
    """
    market = validate_customer_paper_market(req, df, market_context)
    account = await ensure_customer_paper_account(customer_id, market["currency"])

    recovered = await process_customer_paper_orders(
        customer_id, req, df, market_context,
        history_loader=history_loader, group_mark_price_loader=group_mark_price_loader,
    )
    if recovered is not None:
        return {
            "mode": "CUSTOMER_PAPER",
            "status": "RECOVERY_PROCESSED",
            "decision": "TRADE" if str(recovered.get("fill", {}).get("status") or "").upper() in {"APPENDED", "REPLAYED"} else "NO_TRADE",
            "execution": recovered,
            "order_intent": recovered.get("order_intent"),
            "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
        }

    protective = await _protective_exit(customer_id, req, df, market, history_loader=history_loader)
    if protective is not None:
        protective_fill_status = str(
            (protective.get("fill") or {}).get("status") or protective.get("status") or ""
        ).upper()
        protective_executed = protective_fill_status in {"APPENDED", "REPLAYED"}
        return {
            "mode": "CUSTOMER_PAPER",
            "status": (
                "PROTECTIVE_EXIT" if protective_executed
                else "PROTECTIVE_EXIT_TERMINAL"
                if protective.get("persisted_order_status") in {"EXPIRED", "CANCELLED", "REJECTED"}
                else "PROTECTIVE_EXIT_PENDING"
            ),
            "decision": "TRADE" if protective_executed else "NO_TRADE",
            "execution": protective,
            "order_intent": protective.get("order_intent"),
            "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
        }

    normalized_side = str(side or "").strip().upper()
    if normalized_side not in {"BUY", "SELL"}:
        raise CustomerPaperFlowBlocked("Customer paper signal side must be BUY or SELL")
    positions = [
        p for p in await _paper_call(
            get_customer_paper_positions(customer_id=customer_id), "read paper positions"
        )
        if str(p.get("venue") or "").lower() == str(req.exchange).lower()
        and str(p.get("symbol") or "").strip().upper() == str(req.symbol).strip().upper()
        and Decimal(str(p.get("quantity") or "0")) > 0
    ]
    manual_positions = [
        p for p in positions
        if str(p.get("execution_owner") or "manual_customer_api").strip().lower()
        != "autonomous_customer_bot"
    ]
    if manual_positions:
        # Manual holdings remain exclusively under the manual API flow. Do not let a
        # strategy BUY stack on them or a strategy SELL reach the ledger owner guard.
        return {
            "mode": "CUSTOMER_PAPER",
            "status": "NO_TRADE",
            "decision": "NO_TRADE",
            "reason": "manual_position_requires_manual_execution",
        }
    autonomous_positions = [
        p for p in positions
        if str(p.get("execution_owner") or "manual_customer_api").strip().lower()
        == "autonomous_customer_bot"
    ]
    if normalized_side == "BUY" and autonomous_positions:
        return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "long_spot_position_already_open"}
    if normalized_side == "SELL" and not autonomous_positions:
        return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "short_entries_are_not_supported"}

    fee_bps, slippage_bps, cost_status = _cost_inputs()
    available_cash = Decimal(account["paper_cash"])
    raw_quantity = _finite_decimal(quantity, "proposed paper quantity")
    with localcontext() as context:
        context.prec = 50
        slip_fraction = slippage_bps / Decimal("10000")
        effective_buy_price = market["ask"] * (Decimal("1") + slip_fraction)
        if raw_quantity <= 0:
            return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "non_positive_quantity"}
        if normalized_side == "BUY":
            fee_fraction = fee_bps / Decimal("10000")
            affordable = available_cash / (effective_buy_price * (Decimal("1") + fee_fraction))
            raw_quantity = min(raw_quantity, affordable)
            if raw_quantity <= 0:
                return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "insufficient_paper_cash"}
        else:
            raw_quantity = min(raw_quantity, Decimal(str(autonomous_positions[0]["quantity"])))
            if raw_quantity <= 0:
                return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "no_long_position_to_close"}
        raw_quantity = raw_quantity.quantize(_BAR_QUANTUM, rounding=ROUND_DOWN)
    if raw_quantity <= 0:
        return {"mode": "CUSTOMER_PAPER", "status": "NO_TRADE", "decision": "NO_TRADE", "reason": "quantity_below_supported_precision"}

    role = "ENTRY" if normalized_side == "BUY" else "STRATEGY_EXIT"
    exit_reason = "STRATEGY_SELL" if normalized_side == "SELL" else None
    client_id = "cp-" + _sha(
        f"{customer_id}|{req.exchange}|{req.symbol}|{req.timeframe}|{market['bar_timestamp']}|{role}|{exit_reason or ''}"
    )[:48]
    # Do not put per-request quote values or random decision IDs in immutable order
    # metadata; identical retries within the same bar must have an identical payload.
    meta = {
        "paper_flow_version": 1,
        "execution_owner": "autonomous_customer_bot",
        "exchange": str(req.exchange).lower(),
        "market_type": "spot",
        "order_role": role,
        "timeframe": str(req.timeframe),
        "signal_bar_timestamp": market["bar_timestamp"],
        "submission_bar_at": market["bar_timestamp"],
        "data_sha256": market["data_sha256"],
        "strategy": str(strategy or "unknown")[:120],
        "stop_loss_price": str(stop_loss_price) if normalized_side == "BUY" and stop_loss_price is not None else None,
        "take_profit_price": str(take_profit_price) if normalized_side == "BUY" and take_profit_price is not None else None,
        "fee_bps_assumption": format(fee_bps, "f"),
        "slippage_bps_assumption": format(slippage_bps, "f"),
        "cost_model_status": cost_status,
        "decision_metadata": _json_mapping(signal_metadata),
    }
    submitted = await _paper_call(submit_customer_paper_order(
        customer_id=customer_id,
        client_order_id=client_id,
        venue=str(req.exchange).lower(),
        market_type="spot",
        symbol=str(req.symbol).upper(),
        side=normalized_side,
        quantity=format(raw_quantity, "f"),
        currency=market["currency"],
        order_type="MARKET",
        limit_price=None,
        metadata=meta,
    ), "submit strategy paper order")
    # Idempotent retries must not emit a second submission audit event.
    newly_submitted = str(submitted.get("status") or "").upper() != "REPLAYED"
    if submitted.get("status") == "REPLAYED":
        prior = await _paper_call(
            get_customer_paper_order(customer_id=customer_id, client_order_id=client_id),
            "read replayed strategy paper order",
        )
        if prior is None:
            raise CustomerPaperFlowBlocked("Idempotent order replay has no durable order row")
        if prior.get("status") in {"FILLED", "CANCELLED", "EXPIRED", "REJECTED"}:
            return {
                "mode": "CUSTOMER_PAPER", "status": "REPLAYED",
                "decision": "NO_TRADE" if prior.get("status") != "FILLED" else "TRADE",
                "execution": {"status": "REPLAYED", "order": prior},
                "order_intent": {
                    "client_order_id": client_id,
                    "order_id": prior.get("order_id"),
                    "side": normalized_side,
                    "quantity": str(prior.get("quantity") or format(raw_quantity, "f")),
                    "bar_timestamp": str(
                        _json_mapping(prior.get("metadata")).get("submission_bar_at")
                        or _json_mapping(prior.get("metadata")).get("signal_bar_timestamp")
                        or market["bar_timestamp"]
                    ),
                    "submission_status": "SUBMITTED",
                    "execution_status": str(prior.get("status") or "").upper(),
                    "order_role": str(_json_mapping(prior.get("metadata")).get("order_role") or role).upper(),
                    "newly_submitted": False,
                },
                "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
                "cost_model_status": cost_status,
                "real_money_ledger_written": False,
            }
    pending = await _paper_call(
        list_open_customer_paper_orders(customer_id=customer_id), "list submitted paper orders"
    )
    match = [
        order for order in pending
        if order.get("client_order_id") == client_id
    ]
    if len(match) != 1:
        raise CustomerPaperFlowBlocked("Submitted paper order was not visible to the recovery query")
    execution = await _fill_open_order(customer_id, match[0], market, df)
    return {
        "mode": "CUSTOMER_PAPER",
        "status": execution.get("status", "UNKNOWN"),
        "decision": "TRADE" if execution.get("status") in {"APPENDED", "REPLAYED"} else "NO_TRADE",
        "execution": execution,
        "order_intent": {
            "client_order_id": client_id,
            "order_id": execution.get("order_id"),
            "side": normalized_side,
            "quantity": format(raw_quantity, "f"),
            "bar_timestamp": market["bar_timestamp"],
            "submission_status": str(match[0].get("status") or "SUBMITTED").upper(),
            "execution_status": str(execution.get("status") or "").upper(),
            "order_role": role,
            "newly_submitted": newly_submitted,
        },
        "paper_account": {k: account[k] for k in ("currency", "paper_cash", "real_funds_used")},
        "cost_model_status": cost_status,
        "real_money_ledger_written": False,
    }
