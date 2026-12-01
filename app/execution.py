from __future__ import annotations
import logging
import asyncio
import hashlib
import json
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Any

from sqlalchemy import select, func, or_
from sqlalchemy.exc import IntegrityError

from .broker import Broker, BrokerConfig
from .customer_binance_execution import build_customer_binance_broker, CustomerBinanceExecutionError
from .risk_governor import bounded_risk_tolerance, evaluate_trade
from .forex_oanda import OandaBroker, OandaConfig
from .config import settings
from .execution_costs import market_impact_bps
from .paper_execution_model import (
    PaperExecutionModelError,
    configured_paper_execution_settings,
    estimate_paper_fill,
)
from .db import (SessionLocal, OandaReconciliationState, AppState, TradingAccount, Trade, Position, CustomerBinanceAccount, StrategyOutcome, TradeLearningEpisode, OrderCommand, Incident,
                  PaperOrderState, PaperBarState, PaperFillEvent, LiveExecutionLease, utcnow)
from .trading_core import PROFILES
from .customer_funds import get_or_create_ledger, reserve_trading, release_trading, sync_wallet_from_ledger, settle_realized_pnl, settle_trading_fee, customer_balance
from .live_execution import assert_live_system_enabled, LiveExecutionBlocked
from .incidents import open_incident
from .research_validation import edge_decay_check
from .ids import make_signal_id, client_order_id
from .audit_chain import record_audit
from .live_fees import extract_order_fee_quote_decimal, fee_quality_is_verified, split_symbol, UNVERIFIED
from .customer_funds import record_ledger_incident
from .distributed import acquire_lock, release_lock


TERMINAL_STATUSES = {"FILLED", "CANCELED", "REJECTED", "FAILED", "SIMULATED"}


def customer_paper_execution_blocked(customer_id: int | None, force_paper: bool) -> bool:
    """Return whether this request would route customer funds through the unsupported paper ledger."""
    return customer_id is not None and bool(force_paper)



async def audit(event: str, detail: dict, actor_id: str = "system") -> None:
    """Best-effort audit write in its own session; must never break order handling."""
    try:
        await record_audit(event, detail, actor_id=actor_id)
    except Exception:  # noqa: BLE001 - audit sink failure must not turn a fill into an ambiguous error
        import logging
        logging.getLogger(__name__).warning("audit_write_failed event=%s", event, exc_info=True)


def _aggregate_completed_strategy_outcomes(outcomes):
    """Collapse partial closing fills into one complete, weighted trade outcome."""
    rows = sorted(list(outcomes), key=lambda item: (int(item.sequence or 0), int(item.id or 0)))
    if not rows:
        return None

    final = rows[-1]
    # Keep the final source fill values before this row is replaced by the
    # lifecycle aggregate below. Fee reconciliation later relies on this
    # exact per-fill quantity/notional for conservation and proration.
    final_fill_closing_quantity = Decimal(
        str(getattr(final, "closing_quantity", 0) or 0)
    )
    final_fill_closing_notional = Decimal(
        str(getattr(final, "closing_notional", 0) or 0)
    )
    total_notional = sum(
        (Decimal(str(row.closing_notional or 0)) for row in rows),
        Decimal("0"),
    )
    total_quantity = sum(
        (Decimal(str(getattr(row, "closing_quantity", 0) or 0)) for row in rows),
        Decimal("0"),
    )
    total_net_pnl = sum(
        (Decimal(str(row.net_pnl or 0)) for row in rows),
        Decimal("0"),
    )
    total_realized_pnl = sum(
        (Decimal(str(row.realized_pnl or 0)) for row in rows),
        Decimal("0"),
    )
    total_fee = sum(
        (Decimal(str(row.fee or 0)) for row in rows),
        Decimal("0"),
    )
    # A missing fill notional makes the total return unknowable. Keep the
    # completed trade for audit, but exclude it from return-ratio samples.
    notional_complete = all(
        Decimal(str(row.closing_notional or 0)) > 0
        and Decimal(str(getattr(row, "closing_quantity", 0) or 0)) > 0
        for row in rows
    )
    fee_basis_complete = all(
        bool(getattr(row, "fee_basis_complete", False)) for row in rows
    )
    if notional_complete and total_notional > 0 and total_quantity > 0:
        final.closing_quantity = total_quantity
        final.closing_notional = total_notional
        final.net_return_bps = (
            float(total_net_pnl / total_notional * Decimal("10000"))
            if fee_basis_complete else None
        )
        final.return_bps = float(total_realized_pnl / total_notional * Decimal("10000"))
    else:
        final.closing_quantity = Decimal("0")
        final.closing_notional = Decimal("0")
        # A missing notional is not a zero-percent return. Keep it unavailable.
        final.net_return_bps = None
        final.return_bps = 0.0
    # Do not expose a partial sum as a completed net result when even one fill's
    # fee denomination/basis is unverified. Gross P&L and fees remain auditable.
    final.net_pnl = total_net_pnl if fee_basis_complete else None
    final.realized_pnl = total_realized_pnl
    final.fee = total_fee
    final.fee_basis_complete = fee_basis_complete
    for row in rows[:-1]:
        row.lifecycle_status = "PARTIAL_CLOSED"
    final.lifecycle_status = "CLOSED"
    try:
        metadata = json.loads(final.metadata_json or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if isinstance(metadata, dict):
        metadata["aggregate_fill_count"] = len(rows)
        # Preserve the final fill's own slice before closing_quantity/notional
        # are replaced with the lifecycle aggregate. Fee true-ups need source
        # quantities, not the already-aggregated total, for correct allocation.
        metadata["final_fill_closing_quantity"] = str(
            final_fill_closing_quantity
        )
        metadata["final_fill_closing_notional"] = str(
            final_fill_closing_notional
        )
        metadata["total_closing_notional"] = str(final.closing_notional)
        metadata["net_pnl"] = str(final.net_pnl) if final.net_pnl is not None else None
        metadata["aggregate_fee_basis_complete"] = bool(final.fee_basis_complete)
        final.metadata_json = json.dumps(metadata, default=str)
    return final


class RiskBlocked(RuntimeError):
    pass


_EXECUTION_LOCK = asyncio.Lock()

_EXECUTION_OWNER = os.getenv("K_REVISION", "local") + ":" + uuid.uuid4().hex[:16]
LIVE_SUBMISSION_LOCK_KEY = "live-broker-submission"


_QTY_QUANTUM = Decimal("0.000001")


def _qty_ref(quantity: float | Decimal | int | None) -> str:
    """Canonical fixed-point quantity matching the ledger's Numeric(38,6) precision.

    Decimal(str(...)) avoids binary floating-point artifacts. Canonicalising at the
    same precision used by the ledger is important: otherwise two fill quantities
    that become the same stored ledger amount could still receive different
    idempotency keys and be posted twice.
    """
    value = Decimal("0") if quantity is None else Decimal(str(quantity))
    canonical = value.quantize(_QTY_QUANTUM, rounding=ROUND_HALF_EVEN)
    if canonical == 0:
        canonical = Decimal("0")
    return format(canonical, ".6f")


def _money_ref(amount: float | Decimal | int | None) -> str:
    """Canonical exact decimal for an idempotency reference, without quantity-scale rounding.

    Ledger amounts quantize to six decimals, but fee deltas are cumulative across fills.
    Rounding the cumulative fee to six decimals can collapse two separately chargeable
    deltas to the same idempotency key. Preserve the finite Decimal value in the key.
    """
    value = Decimal("0") if amount is None else Decimal(str(amount))
    if not value.is_finite():
        raise ValueError("money idempotency references must be finite")
    if value == 0:
        value = Decimal("0")
    return format(value.normalize(), "f")


def _exact_reserved_cash(price: Any, quantity: Any, max_slippage_bps: Any) -> Decimal:
    """Calculate the customer cash reserve, including its slippage buffer, in Decimal."""
    price_d = Decimal(str(price))
    quantity_d = Decimal(str(quantity))
    slippage_d = Decimal(str(max_slippage_bps or 0))
    if not price_d.is_finite() or not quantity_d.is_finite() or not slippage_d.is_finite():
        raise ValueError("reserve inputs must be finite")
    if price_d <= 0 or quantity_d <= 0 or slippage_d < 0:
        raise ValueError("reserve price and quantity must be positive; slippage bps must be non-negative")
    return price_d * quantity_d * (Decimal("1") + slippage_d / Decimal("10000"))


def _exact_realized_pnl(closing_quantity: Any, fill_price: Any, average_entry_price: Any, direction: int) -> Decimal:
    """Calculate a fill's realized P&L using Decimal before ledger posting."""
    if direction not in {-1, 1}:
        raise ValueError("realized P&L direction must be -1 or 1")
    quantity_d = Decimal(str(closing_quantity))
    fill_d = Decimal(str(fill_price))
    entry_d = Decimal(str(average_entry_price))
    if not quantity_d.is_finite() or not fill_d.is_finite() or not entry_d.is_finite():
        raise ValueError("realized P&L inputs must be finite")
    if quantity_d < 0 or fill_d <= 0 or entry_d <= 0:
        raise ValueError("realized P&L inputs must have non-negative quantity and positive prices")
    with localcontext() as context:
        context.prec = 50
        return quantity_d * (fill_d - entry_d) * Decimal(direction)


def _verify_exchange_clock(broker: Any, *, local_time_ms: int | None = None, max_drift_ms: int = 1000) -> int:
    """Fail closed if the venue clock cannot be checked or differs by more than 1 second."""
    try:
        server_time = broker.server_time()
    except Exception as exc:
        raise RiskBlocked("Exchange clock verification failed; live order submission blocked") from exc
    if server_time is None or isinstance(server_time, bool):
        raise RiskBlocked("Exchange does not provide an authoritative server clock; live order submission blocked")
    try:
        server_ms = int(server_time)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RiskBlocked("Exchange server clock returned an invalid timestamp; live order submission blocked") from exc
    if server_ms <= 0:
        raise RiskBlocked("Exchange server clock returned a non-positive timestamp; live order submission blocked")
    local_ms = local_time_ms if local_time_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    drift_ms = abs(server_ms - int(local_ms))
    if drift_ms > max_drift_ms:
        raise RiskBlocked(
            f"Exchange clock drift exceeds safety limit ({drift_ms} ms > {max_drift_ms} ms); live order submission blocked"
        )
    return drift_ms


def _live_submission_lock_ttl_seconds() -> int:
    return max(60, int(settings.exchange_timeout_ms / 1000) + 30)


async def _wait_for_live_submission_barrier(timeout_seconds: float) -> bool:
    """Wait until no worker can be inside the external live-order submission section."""
    deadline = asyncio.get_running_loop().time() + max(1.0, float(timeout_seconds))
    while asyncio.get_running_loop().time() < deadline:
        if await acquire_lock(LIVE_SUBMISSION_LOCK_KEY, ttl_seconds=_live_submission_lock_ttl_seconds()):
            await release_lock(LIVE_SUBMISSION_LOCK_KEY)
            return True
        await asyncio.sleep(0.25)
    return False


async def _acquire_live_execution_lease(ttl_seconds: int = 30) -> tuple[str, int]:
    now = utcnow()
    async with SessionLocal() as db:
        row = (await db.execute(select(LiveExecutionLease).where(LiveExecutionLease.id == 1).with_for_update())).scalar_one_or_none()
        if row is None:
            row = LiveExecutionLease(id=1, owner_id="", fencing_token=0, expires_at=now)
            db.add(row)
            await db.flush()
        if row.expires_at and row.expires_at > now and row.owner_id and row.owner_id != _EXECUTION_OWNER:
            raise RiskBlocked("Another live execution worker currently holds the submit lease")
        row.owner_id = _EXECUTION_OWNER
        row.fencing_token = int(row.fencing_token or 0) + 1
        row.expires_at = now + timedelta(seconds=max(5, int(ttl_seconds)))
        row.updated_at = now
        token = int(row.fencing_token)
        await db.commit()
        return _EXECUTION_OWNER, token


async def _release_live_execution_lease(token: int | None) -> None:
    if token is None:
        return
    now = utcnow()
    async with SessionLocal() as db:
        row = (await db.execute(select(LiveExecutionLease).where(LiveExecutionLease.id == 1).with_for_update())).scalar_one_or_none()
        if row and row.owner_id == _EXECUTION_OWNER and int(row.fencing_token or 0) == int(token):
            row.owner_id = ""
            row.expires_at = now
            row.updated_at = now
            await db.commit()


async def _verify_live_lease(token: int) -> None:
    now = utcnow()
    async with SessionLocal() as db:
        row = await db.get(LiveExecutionLease, 1)
        if not row or row.owner_id != _EXECUTION_OWNER or int(row.fencing_token or 0) != int(token) or row.expires_at <= now:
            raise RiskBlocked("Live execution lease is no longer valid; order submission aborted")


async def _ensure_order_command_in_session(db, trade_id: int, *, customer_id: int | None, exchange: str, symbol: str, side: str, quantity: float, price: float, stop_loss_price: float, take_profit_price: float, client_order_id: str) -> OrderCommand:
    row = (await db.execute(select(OrderCommand).where(OrderCommand.trade_id == trade_id).with_for_update())).scalar_one_or_none()
    if row:
        return row
    row = OrderCommand(
        trade_id=trade_id, customer_id=customer_id, exchange=exchange, symbol=symbol, side=side,
        requested_quantity=quantity, reference_price=price, stop_loss_price=stop_loss_price or 0.0,
        take_profit_price=take_profit_price or 0.0, client_order_id=client_order_id,
        idempotency_key=f"live-trade:{trade_id}:{client_order_id}", status="READY",
    )
    db.add(row)
    await db.flush()
    return row


async def _ensure_order_command(trade_id: int, *, customer_id: int | None, exchange: str, symbol: str, side: str, quantity: float, price: float, stop_loss_price: float, take_profit_price: float, client_order_id: str) -> OrderCommand:
    async with SessionLocal() as db:
        row = await _ensure_order_command_in_session(
            db, trade_id, customer_id=customer_id, exchange=exchange, symbol=symbol, side=side,
            quantity=quantity, price=price, stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price, client_order_id=client_order_id,
        )
        await db.commit()
        await db.refresh(row)
        return row

async def _mark_order_command(command_id: int, *, status: str, token: int | None = None, attempts_increment: bool = False, broker_order_id: str = "", error: str = "") -> None:
    async with SessionLocal() as db:
        row = await db.get(OrderCommand, command_id, with_for_update=True)
        if not row:
            return
        row.status = status
        if token is not None:
            row.fencing_token = int(token)
        if attempts_increment:
            row.attempts = int(row.attempts or 0) + 1
        if broker_order_id:
            row.broker_order_id = broker_order_id[:120]
            row.submitted_at = utcnow()
        row.error = error[:2000]
        row.updated_at = utcnow()
        await db.commit()


async def symbol_lock(symbol: str) -> asyncio.Lock:
    # Risk is portfolio-wide, so execution is intentionally serialized across symbols.
    return _EXECUTION_LOCK


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


async def _execution_health_block(db, customer_id: int | None) -> str | None:
    """Return a deterministic execution-health circuit-breaker reason, if any.

    The checks use persisted execution/research records only. No broker state is
    inferred and no threshold is silently substituted.
    """
    window = max(1, int(settings.execution_health_window_orders))
    outcomes_q = (
        select(StrategyOutcome.net_return_bps)
        .where(
            StrategyOutcome.lifecycle_status == "CLOSED",
            StrategyOutcome.closing_notional > 0,
            StrategyOutcome.fee_basis_complete.is_(True),
        )
        .order_by(StrategyOutcome.created_at.desc())
        .limit(int(settings.max_consecutive_losses))
    )
    if customer_id is not None:
        outcomes_q = outcomes_q.where(StrategyOutcome.customer_id == customer_id)
    else:
        outcomes_q = outcomes_q.where(StrategyOutcome.customer_id.is_(None))
    returns = [float(v) for v in (await db.execute(outcomes_q)).scalars().all() if v is not None]
    losses = 0
    for value in returns:
        if value < 0:
            losses += 1
        else:
            break
    if int(settings.max_consecutive_losses) > 0 and losses >= int(settings.max_consecutive_losses):
        return "consecutive-loss threshold reached"

    recent_q = (
        select(OrderCommand)
        .where(OrderCommand.updated_at >= datetime.now(timezone.utc) - timedelta(minutes=5))
        .order_by(OrderCommand.updated_at.desc())
        .limit(window)
    )
    if customer_id is not None:
        recent_q = recent_q.where(OrderCommand.customer_id == customer_id)
    else:
        recent_q = recent_q.where(OrderCommand.customer_id.is_(None))
    commands = (await db.execute(recent_q)).scalars().all()
    if commands:
        errors = sum(1 for row in commands if str(row.error or "").strip() or str(row.status).upper() in {"ERROR", "FAILED", "REJECTED"})
        error_rate = errors / len(commands)
        if float(settings.max_order_error_rate_5m) > 0 and error_rate > float(settings.max_order_error_rate_5m):
            return f"order error rate {error_rate:.3f} exceeded threshold"

        latencies = []
        for row in commands:
            if row.submitted_at is not None and row.created_at is not None:
                created = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
                submitted = row.submitted_at.replace(tzinfo=timezone.utc) if row.submitted_at.tzinfo is None else row.submitted_at
                latency_ms = max(0.0, (submitted - created).total_seconds() * 1000.0)
                latencies.append(latency_ms)
        if latencies and int(settings.max_order_latency_ms_p95) > 0:
            latencies.sort()
            index = min(len(latencies) - 1, max(0, int((len(latencies) - 1) * 0.95 + 0.999999)))
            if latencies[index] > float(settings.max_order_latency_ms_p95):
                return f"order p95 latency {latencies[index]:.1f}ms exceeded threshold"
    return None



async def _ensure_daily_boundary(db, state: AppState):
    today = _today_utc()
    if state.daily_start_date != today:
        state.daily_start_date = today
        state.daily_start_equity = state.equity
        state.updated_at = utcnow()


async def _projected_exposure(db, symbol: str, price: float, quantity: float, side: str, customer_id: int | None = None) -> float:
    q = select(Position)
    if customer_id is not None:
        q = q.where(Position.customer_id == customer_id)
    else:
        q = q.where(Position.customer_id.is_(None))
    positions = (await db.execute(q)).scalars().all()
    signed_order = quantity if side == "buy" else -quantity
    total = 0.0
    found = False
    for p in positions:
        if p.symbol == symbol:
            found = True
            post_qty = p.quantity + signed_order
            total += abs(post_qty * price)
        elif p.mark_price > 0:
            total += abs(p.quantity * p.mark_price)
    if not found:
        total += abs(quantity * price)
    return float(total)


async def _has_unresolved_live_orders(
    db,
    *,
    customer_id: int | None,
    signal_id: str | None = None,
) -> bool:
    """Detect outstanding broker commands not yet finalized by authoritative reconciliation."""
    statuses = ("PENDING", "OPEN", "PARTIAL", "UNKNOWN")
    query = select(Trade.id).where(
        Trade.mode == "LIVE",
        Trade.status.in_(statuses),
    )
    if customer_id is None:
        query = query.where(Trade.customer_id.is_(None))
    else:
        query = query.where(Trade.customer_id == customer_id)
    # A retry of the same idempotent signal must reach duplicate-order handling
    # rather than being rejected by its own still-open trade row.
    if signal_id:
        query = query.where(or_(Trade.signal_id != signal_id, Trade.signal_id.is_(None)))
    return (await db.execute(query.limit(1))).scalar_one_or_none() is not None


async def risk_gate(symbol: str, price: float, quantity: float, live: bool = False,
                    signal_timestamp: str | None = None, side: str = "buy",
                    customer_id: int | None = None,
                    stop_loss_price: float | None = None, take_profit_price: float | None = None,
                    signal: dict | None = None, signal_id: str | None = None):
    if price <= 0 or quantity <= 0:
        raise RiskBlocked("Invalid price or quantity")
    async with SessionLocal() as db:
        platform = await db.execute(select(AppState).where(AppState.id == 1).with_for_update())
        s = platform.scalar_one_or_none()
        if not s:
            raise RiskBlocked("Risk state unavailable")
        await _ensure_daily_boundary(db, s)
        if s.kill_switch:
            raise RiskBlocked("Kill switch is active")

        account = None
        account_reduce_only = False
        ledger = None
        if customer_id is not None:
            if settings.customer_cash_only_trading:
                # Canonical customer-cash lock order is ledger -> wallet -> trading account.
                # Withdrawals and funding take the ledger lock before the wallet; customer
                # trading-account setup takes ledger -> wallet -> account.
                ledger = await get_or_create_ledger(db, customer_id, "USDT")
            account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer_id).with_for_update())).scalar_one_or_none()
            if not account:
                raise RiskBlocked("Customer trading account is not active")
            # Determine -- before the account-status gate -- whether this specific order
            # can only reduce/close existing exposure on this symbol (i.e. its quantity
            # does not exceed the opposing position, so it cannot flip into a larger new
            # position). A HALTED account (drawdown/daily-loss circuit breaker) must still
            # allow this kind of order through: otherwise the discipline system, whose
            # purpose is to protect the customer, instead traps them in the exact losing
            # position it was designed to get them out of, with no way to exit via the API.
            qpos_symbol = select(Position).where(Position.customer_id == customer_id, Position.symbol == symbol, Position.quantity != 0)
            positions_for_symbol = (await db.execute(qpos_symbol)).scalars().all()
            signed = quantity if side == "buy" else -quantity
            opposing_qty = sum(abs(p.quantity) for p in positions_for_symbol if (p.quantity > 0 > signed) or (p.quantity < 0 < signed))
            account_reduce_only = opposing_qty > 0 and quantity <= opposing_qty + 1e-9
            if account.status != "ACTIVE" and not (account.status == "HALTED" and account_reduce_only):
                raise RiskBlocked("Customer trading account is not active")
            if settings.customer_cash_only_trading:
                # Loose (direction-only, not magnitude-capped) reducing check: only used to
                # decide whether new cash needs to be reserved for this order, matching the
                # existing behavior. account_reduce_only above is the stricter, magnitude-capped
                # check used only to decide whether a HALTED account may still place this order.
                # An order larger than the opposing position flips into new exposure, so it is NOT exempt
                # from the cash requirement (same strict test as account_reduce_only above).
                reducing = account_reduce_only
                required_cash = (
                    Decimal("0") if reducing
                    else Decimal(str(price)) * Decimal(str(quantity))
                )
                if Decimal(str(ledger.available)) + Decimal("0.00000001") < required_cash:
                    raise RiskBlocked("Order exceeds the customer's available funded USDT balance")
            today = _today_utc()
            if account.daily_start_date != today:
                account.daily_start_date = today
                account.daily_start_equity = account.equity
            equity = max(0.0, account.equity)
            peak = account.peak_equity or equity
            daily_start = account.daily_start_equity or equity
        else:
            equity = max(0.0, s.equity)
            peak = s.peak_equity or equity
            daily_start = s.daily_start_equity or equity

        # Determine whether this order increases exposure. Discipline controls should
        # not block an order that only reduces an existing position.
        qpos = select(Position).where(Position.symbol == symbol, Position.quantity != 0)
        if customer_id is not None:
            qpos = qpos.where(Position.customer_id == customer_id)
        else:
            qpos = qpos.where(Position.customer_id.is_(None))
        existing_positions = (await db.execute(qpos)).scalars().all()
        signed = quantity if side == "buy" else -quantity
        # Magnitude-capped: only an order no larger than the opposing position is a pure reduce. A larger order
        # flips into new exposure and must pass every new-entry control (limits, breakers, protective stop).
        opposing_total = sum(abs(p.quantity) for p in existing_positions if (p.quantity > 0 > signed) or (p.quantity < 0 < signed))
        reducing = opposing_total > 0 and quantity <= opposing_total + 1e-9

        # Do not authorize another entry while the same account has an unresolved
        # broker order whose exposure is not yet represented by authoritative fills.
        # RiskGate is serialized by the AppState/customer row locks, so this check also
        # prevents concurrent workers from stacking new exposure during an UNKNOWN timeout.
        if live and not reducing and await _has_unresolved_live_orders(
            db, customer_id=customer_id, signal_id=signal_id
        ):
            raise RiskBlocked(
                "An unresolved live order exists for this account; reconcile it before adding exposure"
            )

        if settings.discipline_enabled and not reducing:
            now = datetime.now(timezone.utc)
            day_start_utc = datetime.combine(now.date(), datetime.min.time(), tzinfo=timezone.utc)
            active_statuses = {"PENDING", "NEW", "SUBMITTED", "OPEN", "PARTIAL", "FILLED", "SIMULATED"}
            qtrades = select(Trade).where(Trade.created_at >= day_start_utc, Trade.status.in_(active_statuses))
            if customer_id is not None:
                qtrades = qtrades.where(Trade.customer_id == customer_id)
            else:
                qtrades = qtrades.where(Trade.customer_id.is_(None))
            todays_entries = (await db.execute(select(func.count()).select_from(qtrades.subquery()))).scalar_one()
            if int(todays_entries) >= settings.discipline_max_entries_per_day:
                raise RiskBlocked("Trading-discipline daily entry limit reached")

            qlast = select(Trade.created_at).where(Trade.created_at >= day_start_utc, Trade.status.in_(active_statuses)).order_by(Trade.created_at.desc()).limit(1)
            if customer_id is not None:
                qlast = qlast.where(Trade.customer_id == customer_id)
            else:
                qlast = qlast.where(Trade.customer_id.is_(None))
            last_entry = (await db.execute(qlast)).scalar_one_or_none()
            if last_entry is not None:
                if last_entry.tzinfo is None:
                    last_entry = last_entry.replace(tzinfo=timezone.utc)
                elapsed = (now - last_entry).total_seconds()
                if elapsed < settings.discipline_entry_cooldown_seconds:
                    raise RiskBlocked("Trading-discipline entry cooldown is active")

        if settings.max_consecutive_losses > 0 or settings.max_order_latency_ms_p95 > 0 or settings.max_order_error_rate_5m > 0:
            health_block = await _execution_health_block(db, customer_id)
            if health_block and not reducing:
                await open_incident(
                    key=f"EXECUTION_HEALTH:{customer_id or 'platform'}",
                    severity="CRITICAL",
                    category="EXECUTION_PROTECTION",
                    summary="Execution-health circuit breaker halted new entries",
                    detail={"customer_id": customer_id, "reason": health_block},
                    customer_id=customer_id,
                )
                raise RiskBlocked(f"Execution-health halt: {health_block}")

        if settings.edge_decay_halt_enabled and not reducing:
            # Stop NEW entries when realized net returns are statistically negative (z <= -edge_decay_z_halt vs a zero-edge null).
            # Reducing/closing orders always pass. Resumes automatically once the rolling window recovers; a human decides about live.
            qout = (
                select(StrategyOutcome.net_return_bps)
                .where(
                    StrategyOutcome.lifecycle_status == "CLOSED",
                    StrategyOutcome.closing_notional > 0,
                    StrategyOutcome.fee_basis_complete.is_(True),
                )
                .order_by(StrategyOutcome.created_at.desc())
                .limit(int(settings.edge_decay_window_trades))
            )
            qout = qout.where(StrategyOutcome.customer_id == customer_id) if customer_id is not None else qout.where(StrategyOutcome.customer_id.is_(None))
            realized = [float(v) / 10_000.0 for v in (await db.execute(qout)).scalars().all() if v is not None]
            decay = edge_decay_check(realized, expected_mean=0.0, min_obs=int(settings.edge_decay_min_trades), z_halt=float(settings.edge_decay_z_halt))
            if decay["status"] == "HALT_NEW_ENTRIES":
                await open_incident(key=f"EDGE_DECAY:{customer_id or 'platform'}", severity="HIGH", category="STRATEGY_EDGE",
                                    summary="Realized net returns are statistically negative; new entries halted",
                                    detail={"customer_id": customer_id, "z": decay["z"], "realized_mean": decay["realized_mean"],
                                            "observations": decay["observations"]}, customer_id=customer_id)
                raise RiskBlocked("Edge-decay halt: recent realized net returns are statistically negative")

        dd = 1 - (equity / peak) if peak else 0.0
        daily_loss = 1 - (equity / daily_start) if daily_start else 0.0
        if dd >= settings.max_drawdown or daily_loss >= settings.daily_loss_limit:
            already_halted_exit = account is not None and account.status == "HALTED" and account_reduce_only
            if account is not None:
                account.status = "HALTED"
            else:
                s.kill_switch = True
                s.live_enabled = False
                s.mode = "HALTED"
            if not already_halted_exit:
                await db.commit()
                raise RiskBlocked("Customer/account risk loss limit reached" if account is not None else "Maximum drawdown or daily loss limit reached")
            # already_halted_exit: this order only closes/reduces an existing position on an
            # account already marked HALTED by a prior breach -- let it through so the customer
            # can exit, rather than re-raising and trapping them in the position again.

        notional = price * quantity
        pilot_max_notional = None
        pilot_max_exposure = None
        pilot_max_positions = None
        pilot_max_leverage = None
        pilot_daily_loss = None
        if live and customer_id is not None:
            if str(account.pilot_status or "NONE").upper() != "APPROVED":
                raise RiskBlocked("Customer is not approved for the live pilot")
            if not account.pilot_requested_by or not account.pilot_approved_by or account.pilot_requested_by == account.pilot_approved_by:
                raise RiskBlocked("Customer pilot approval is not valid")
            pilot_expires_at = account.pilot_expires_at
            if pilot_expires_at is None:
                raise RiskBlocked("Customer pilot expiry is not configured")
            if pilot_expires_at.tzinfo is None:
                pilot_expires_at = pilot_expires_at.replace(tzinfo=timezone.utc)
            if pilot_expires_at <= datetime.now(timezone.utc):
                account.pilot_status = "EXPIRED"
                await db.commit()
                raise RiskBlocked("Customer live pilot has expired")
            pilot_max_notional = float(account.pilot_max_position_notional_usd or 0)
            pilot_max_exposure = float(account.pilot_max_total_exposure_usd or 0)
            pilot_max_positions = int(account.pilot_max_open_positions or 0)
            pilot_max_leverage = float(account.pilot_max_leverage or 0)
            pilot_daily_loss = float(account.pilot_daily_loss_limit or 0)
            if min(pilot_max_notional, pilot_max_exposure, pilot_max_leverage, pilot_daily_loss) <= 0 or pilot_max_positions <= 0:
                raise RiskBlocked("Customer pilot risk caps are not configured")
            if not reducing:
                pilot_daily_loss_actual = 1 - (equity / daily_start) if daily_start else 0.0
                if pilot_daily_loss_actual >= pilot_daily_loss:
                    account.status = "HALTED"
                    await db.commit()
                    raise RiskBlocked("Customer pilot daily loss limit reached")

        if settings.discipline_enabled and settings.discipline_enforce_risk_per_trade and not reducing:
            if stop_loss_price is None or stop_loss_price <= 0:
                raise RiskBlocked("Trading discipline requires a protective stop for new exposure")
            risk_cash = abs(price - float(stop_loss_price)) * quantity
            allowed_risk = equity * settings.risk_per_trade * (1.0 + bounded_risk_tolerance(settings.discipline_risk_tolerance))
            if not (risk_cash <= allowed_risk + 1e-9):
                raise RiskBlocked("Per-trade risk exceeds the configured discipline limit")
        max_leverage = min(settings.max_leverage, pilot_max_leverage) if pilot_max_leverage is not None else settings.max_leverage
        max_account_notional = equity * max_leverage
        max_notional_limit = min(settings.max_notional_usd, settings.max_position_notional_usd, max_account_notional)
        if pilot_max_notional is not None:
            max_notional_limit = min(max_notional_limit, pilot_max_notional)
        if notional > max_notional_limit:
            raise RiskBlocked("Order notional exceeds configured account/position limit")
        projected_exposure = await _projected_exposure(db, symbol, price, quantity, side, customer_id)
        max_exposure_limit = min(settings.max_total_exposure_usd, max_account_notional)
        if pilot_max_exposure is not None:
            max_exposure_limit = min(max_exposure_limit, pilot_max_exposure)
        if projected_exposure > max_exposure_limit:
            raise RiskBlocked("Total portfolio exposure limit exceeded")
        q = select(Position).where(Position.quantity != 0)
        if customer_id is not None:
            q = q.where(Position.customer_id == customer_id)
        else:
            q = q.where(Position.customer_id.is_(None))
        open_positions = (await db.execute(q)).scalars().all()
        max_open_position_limit = min(settings.max_open_positions, pilot_max_positions) if pilot_max_positions is not None else settings.max_open_positions
        if symbol not in {p.symbol for p in open_positions} and len(open_positions) >= max_open_position_limit:
            raise RiskBlocked("Maximum open position count reached")
        if live and not signal_timestamp:
            raise RiskBlocked("Live signal timestamp is required")
        if live:
            try:
                ts = datetime.fromisoformat(signal_timestamp.replace("Z", "+00:00"))
                # A naive timestamp has no trustworthy timezone; fail closed rather than guess.
                if ts.tzinfo is None or ts.utcoffset() is None:
                    raise RiskBlocked("Signal timestamp must include a timezone")
                age = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
                if age > settings.max_signal_age_seconds:
                    raise RiskBlocked("Signal is stale")
                if age < -60:
                    raise RiskBlocked("Signal timestamp is too far in the future")
            except ValueError:
                raise RiskBlocked("Invalid signal timestamp")
        await db.commit()


async def _get_state_locked(db) -> AppState:
    result = await db.execute(select(AppState).where(AppState.id == 1).with_for_update())
    s = result.scalar_one_or_none()
    if not s:
        raise RiskBlocked("Risk state unavailable")
    await _ensure_daily_boundary(db, s)
    return s


async def _create_trade(symbol: str, timeframe: str, side: str, quantity: float, price: float,
                        exchange: str, mode: str, signal: dict[str, Any], signal_id: str,
                        cid: str, stop_loss_price: float = 0.0, take_profit_price: float = 0.0,
                        customer_id: int | None = None, trading_account_id: int | None = None):
    async with SessionLocal() as db:
        try:
            trade = Trade(
                customer_id=customer_id, trading_account_id=trading_account_id,
                signal_id=signal_id, client_order_id=cid, symbol=symbol, timeframe=timeframe,
                exchange=exchange, side=side, quantity=quantity, requested_quantity=quantity,
                remaining_quantity=quantity, requested_price=price, mode=mode, status="PENDING",
                reason=json.dumps(signal, default=str), stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
            )
            db.add(trade)
            await db.flush()
            try:
                strategy = str(signal.get("strategy") or "unknown")
                regime = str(signal.get("regime") or "UNKNOWN")
                bot_id = int(signal.get("bot_id")) if str(signal.get("bot_id", "")).isdigit() else None
                db.add(TradeLearningEpisode(
                    entry_trade_id=trade.id, customer_id=customer_id, bot_id=bot_id,
                    asset=str(signal.get("asset") or "crypto"), exchange=exchange, symbol=symbol,
                    timeframe=timeframe, side=side, strategy=strategy, regime=regime,
                    model_version=str(signal.get("model_version") or ""),
                    decision_snapshot_json=json.dumps(signal, default=str),
                ))
            except Exception:
                # Learning telemetry is non-authoritative for execution, but record
                # the failure rather than silently hiding it.
                logging.getLogger(__name__).warning(
                    "trade_learning_episode_insert_failed trade_id=%s", trade.id, exc_info=True
                )
            await db.commit()
            await db.refresh(trade)
            return trade.id, True
        except IntegrityError:
            await db.rollback()
            result = await db.execute(select(Trade).where(Trade.client_order_id == cid))
            existing = result.scalar_one()
            return existing.id, False




def _is_derivatives_market(broker) -> bool:
    """reduceOnly only exists on derivatives venues; sending it to a spot market is rejected."""
    return str(getattr(getattr(broker, "config", None), "market_type", "") or "").lower() in {"swap", "future", "futures", "linear", "inverse"}


def _prepare_live_fee(trade: Trade, order: dict[str, Any], filled: float, fill_price: float, taker_bps: float | None = None):
    """Set cumulative broker fees with Decimal and return the exact delta to settle.

    A previously withheld fee remains pending until a complete broker trade-history
    page set accounts for every executed unit. A later order snapshot is not proof
    that earlier unknown-currency fee components have been included.
    """
    prev = Decimal(str(trade.fee or 0)).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_EVEN
    )
    bps = Decimal(str(taker_bps if taker_bps is not None else PROFILES["crypto"].taker_bps))
    order = order or {}
    observed_cumulative, quality, note = extract_order_fee_quote_decimal(
        order, trade.symbol, fill_price, filled, fallback_taker_bps=bps
    )
    pending_fee = bool(getattr(trade, "fee_reconciliation_pending", False))
    history_complete = bool(order.get("_atlas_fee_history_complete"))
    try:
        provenance = json.loads(
            getattr(trade, "fee_reconciliation_provenance_json", "{}") or "{}"
        )
    except (TypeError, ValueError):
        provenance = {}
    if not isinstance(provenance, dict):
        provenance = {}
    observations = provenance.get("unresolved_observations", [])
    if not isinstance(observations, list):
        observations = []

    raw_entries = order.get("fees")
    if not isinstance(raw_entries, list):
        raw_fee = order.get("fee")
        raw_entries = [raw_fee] if isinstance(raw_fee, dict) else []
    safe_fee_entries = [
        {
            "currency": str(item.get("currency") or "").strip().upper()[:16],
            "cost": str(item.get("cost") if item.get("cost") is not None else "")[:64],
        }
        for item in raw_entries
        if isinstance(item, dict)
    ]

    def _record_pending_observation(observation_quality: str, observation_note: str) -> None:
        observations.append({
            "observed_at": utcnow().isoformat(),
            "quality": observation_quality,
            "note": str(observation_note or "")[:300],
            "filled_quantity": str(filled),
            "order_id": str(order.get("id") or "")[:120],
            "fee_entries": safe_fee_entries,
        })
        provenance["unresolved_observations"] = observations[-20:]
        provenance["status"] = "PENDING"
        provenance["last_observed_at"] = observations[-1]["observed_at"]
        trade.fee_reconciliation_provenance_json = json.dumps(
            provenance, sort_keys=True, separators=(",", ":"), default=str
        )

    if float(filled or 0) <= 0 and pending_fee:
        quality = UNVERIFIED
        note = "zero-filled snapshot cannot reconcile a previously withheld live fee"

    if pending_fee and fee_quality_is_verified(quality) and not history_complete:
        quality = UNVERIFIED
        note = (
            "verified order snapshot cannot clear a previously withheld fee; "
            "complete broker trade history is required"
        )

    if not fee_quality_is_verified(quality):
        # Keep the original observation and the fact it remains unresolved. Do not
        # let a later partial order snapshot silently replace missing fee history.
        trade.fee_reconciliation_pending = True
        _record_pending_observation(quality, note)
        return Decimal("0"), prev, quality, note

    if pending_fee:
        provenance["status"] = "RESOLVED"
        provenance["resolved_at"] = utcnow().isoformat()
        provenance["resolution"] = {
            "source": "complete_broker_trade_history",
            "filled_quantity": str(filled),
            "fee_total_quote": str(observed_cumulative),
            "fee_entries": safe_fee_entries,
        }
        provenance["unresolved_observations"] = observations[-20:]
        trade.fee_reconciliation_provenance_json = json.dumps(
            provenance, sort_keys=True, separators=(",", ":"), default=str
        )

    # A pending record is cleared only after the full broker history helper has
    # verified that every executed unit is represented by fee-denominated fills.
    trade.fee_reconciliation_pending = False
    cum = max(observed_cumulative, prev).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_EVEN
    )
    cum = max(cum, prev)
    trade.fee = cum
    return max(Decimal("0"), cum - prev), cum, quality, note


async def _post_live_fee(db, trade: Trade, delta: Decimal, cumulative: Decimal, quality: str, note: str) -> None:
    """Settle only exchange-reported or deterministically converted fee amounts."""
    if trade.customer_id is None:
        return
    if not fee_quality_is_verified(quality):
        withheld = quality == UNVERIFIED
        incident_key = "LIVE_FEE_UNVERIFIED" if withheld else "LIVE_FEE_ESTIMATED"
        summary = (
            "Live fee denomination is unknown; customer settlement is withheld pending broker reconciliation"
            if withheld
            else "Live fill fee was estimated, not reported by the exchange; no estimated amount was debited"
        )
        await record_ledger_incident(
            db,
            key=f"{incident_key}:{trade.id}",
            severity="HIGH",
            summary=summary,
            detail={
                "trade_id": trade.id,
                "customer_id": trade.customer_id,
                "cumulative_fee": cumulative,
                "fee_quality": quality,
                "note": note,
            },
            customer_id=trade.customer_id,
        )
        return
    if delta > 0:
        await settle_trading_fee(
            db,
            customer_id=trade.customer_id,
            fee=delta,
            reference_id=f"trade:{trade.id}:fee:{_money_ref(cumulative)}",
            strict=False,
        )
    # The broker's authoritative denomination is now known and the fee delta
    # has been settled successfully (or was already settled by idempotency).
    # Resolve the matching incident in this same database transaction.
    incidents = (await db.execute(
        select(Incident).where(
            Incident.incident_key.in_([
                f"LIVE_FEE_UNVERIFIED:{trade.id}",
                f"LIVE_FEE_ESTIMATED:{trade.id}",
            ])
        ).with_for_update()
    )).scalars().all()
    for incident in incidents:
        if str(incident.status or "").upper() not in {"RESOLVED", "CLOSED"}:
            incident.status = "RESOLVED"
            incident.resolved_at = utcnow()
            incident.resolved_by = "system:broker-fee-reconciliation"
            incident.updated_at = utcnow()


async def _refresh_live_customer_equity(db, customer_id: int) -> None:
    """Refresh customer live risk equity from ledger balances plus open-position MTM."""
    account = (await db.execute(select(TradingAccount).where(
        TradingAccount.customer_id == customer_id
    ).with_for_update())).scalar_one_or_none()
    if not account:
        return
    balance = await customer_balance(db, customer_id, "USDT")
    positions = (await db.execute(select(Position).where(
        Position.customer_id == customer_id,
        Position.entry_trade_id.in_(select(Trade.id).where(Trade.mode == "LIVE")),
    ))).scalars().all()
    unrealized = sum(float(p.unrealized_pnl or 0.0) for p in positions)
    realized = sum(float(p.realized_pnl or 0.0) for p in positions)
    account.cash_equity = max(0.0, balance["available"] + balance["trading_reserved"])
    account.realized_pnl = realized
    account.unrealized_pnl = unrealized
    # Realized P&L is already reflected in the ledger balance; adding it again would
    # double-count it. This is the authoritative value used by live drawdown gates.
    account.equity = max(0.0, account.cash_equity + unrealized)
    account.peak_equity = max(float(account.peak_equity or 0.0), account.equity)
    today = _today_utc()
    if account.daily_start_date != today:
        account.daily_start_date = today
        account.daily_start_equity = account.equity


async def _apply_reconciled_live_fee_basis(
    db, trade: Trade, fee_delta: Decimal | float, *,
    include_verified_components: bool = False,
) -> None:
    """Apply an authoritative fee correction to every affected fill and aggregate.

    A completed StrategyOutcome's final row stores the aggregate quantity/notional
    for the whole lifecycle, while its metadata retains that row's own fill-level
    fee allocation. Reconciliation must use the underlying fill quantities once,
    update the component rows, and then refresh the aggregate row without counting
    the aggregate a second time.
    """
    delta_fee = Decimal(str(fee_delta or 0))
    if not delta_fee.is_finite() or delta_fee < 0:
        raise ValueError("reconciled fee delta must be a finite non-negative amount")
    rows = (await db.execute(
        select(StrategyOutcome)
        .where(or_(
            StrategyOutcome.trade_id == trade.id,
            StrategyOutcome.closing_trade_id == trade.id,
        ))
        .order_by(StrategyOutcome.trade_id, StrategyOutcome.sequence, StrategyOutcome.id)
        .with_for_update()
    )).scalars().all()
    entry_rows = [row for row in rows if int(row.trade_id) == int(trade.id)]
    closing_rows = [
        row for row in rows
        if row.closing_trade_id is not None
        and int(row.closing_trade_id) == int(trade.id)
    ]

    compatible_customer_scope = (
        Trade.customer_id.is_(None)
        if trade.customer_id is None
        else Trade.customer_id == trade.customer_id
    )
    compatible_entry_ids = select(Trade.id).where(
        Trade.mode == trade.mode,
        compatible_customer_scope,
    )
    position_customer_scope = (
        Position.customer_id.is_(None)
        if trade.customer_id is None
        else Position.customer_id == trade.customer_id
    )
    positions = (await db.execute(
        select(Position).where(
            Position.symbol == trade.symbol,
            Position.exchange == trade.exchange,
            position_customer_scope,
            Position.entry_trade_id.in_(compatible_entry_ids),
        ).with_for_update()
    )).scalars().all()
    position = positions[0] if positions else None

    def _qty(row) -> Decimal:
        qty = Decimal(str(row.closing_quantity or 0))
        if not qty.is_finite() or qty <= 0:
            raise ValueError(
                f"cannot allocate recovered fee: outcome {row.id} has no verified closing quantity"
            )
        return qty

    def _metadata(row) -> dict[str, Any]:
        try:
            value = json.loads(row.metadata_json or "{}")
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"cannot allocate recovered fee: outcome {row.id} metadata is unreadable"
            ) from exc
        if not isinstance(value, dict):
            raise ValueError(
                f"cannot allocate recovered fee: outcome {row.id} metadata is not an object"
            )
        return value

    def _unresolved_component_rows(
        group: list[StrategyOutcome], verification_key: str
    ) -> list[StrategyOutcome]:
        unresolved = []
        for row in group:
            metadata = _metadata(row)
            if verification_key not in metadata:
                if bool(row.fee_basis_complete):
                    # Older fully-verified rows are immutable fee evidence.
                    continue
                raise ValueError(
                    f"cannot allocate recovered fee: outcome {row.id} lacks "
                    f"per-fill {verification_key} provenance"
                )
            if not bool(metadata[verification_key]):
                unresolved.append(row)
        return unresolved

    def _source_fill_quantities(group: list[StrategyOutcome]) -> dict[int, Decimal]:
        """Recover per-fill quantities when the final row stores a lifecycle aggregate."""
        ordered = sorted(group, key=lambda row: (int(row.sequence or 0), int(row.id or 0)))
        if not ordered:
            return {}
        quantities = {int(row.id): _qty(row) for row in ordered}
        final = ordered[-1]
        final_meta = _metadata(final)
        aggregate_count = final_meta.get("aggregate_fill_count")
        try:
            aggregate_count = int(aggregate_count) if aggregate_count is not None else 0
        except (TypeError, ValueError):
            aggregate_count = 0
        if aggregate_count > 1:
            aggregate_quantity = quantities[int(final.id)]
            prior_quantity = sum(
                (quantities[int(row.id)] for row in ordered[:-1]),
                Decimal("0"),
            )
            # New writes preserve the original final-fill quantity. For existing
            # aggregates, derive it from the aggregate total less the prior rows.
            raw_final_quantity = final_meta.get("final_fill_closing_quantity")
            final_quantity = (
                Decimal(str(raw_final_quantity))
                if raw_final_quantity is not None
                else aggregate_quantity - prior_quantity
            )
            if (
                not final_quantity.is_finite()
                or final_quantity <= 0
                or abs((prior_quantity + final_quantity) - aggregate_quantity)
                    > Decimal("0.000001")
            ):
                raise ValueError(
                    f"cannot safely allocate recovered fee: aggregate outcome {final.id} "
                    "does not reconcile to its source fills"
                )
            quantities[int(final.id)] = final_quantity
        return quantities

    lifecycle_end_cache: dict[int, dict[int, int | None]] = {}
    pending_fee_order_cache: dict[tuple[int, int | None], bool] = {}

    async def _lifecycle_end_trade_id(
        entry_trade: Trade | None, outcome_row_id: int
    ) -> int | None:
        """Return this outcome's terminal close ID, or None for the active lifecycle.

        A missing terminal boundary is not treated as an unlimited history window:
        only a row group anchored to the currently open Position can be considered
        active. This prevents a later independent position from poisoning old returns.
        """
        if entry_trade is None:
            return -1
        entry_id = int(entry_trade.id)
        if entry_id not in lifecycle_end_cache:
            lifecycle_rows = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == entry_id
                ).order_by(StrategyOutcome.sequence, StrategyOutcome.id)
            )).scalars().all()
            row_ends: dict[int, int | None] = {}
            group: list[StrategyOutcome] = []
            for lifecycle_row in lifecycle_rows:
                group.append(lifecycle_row)
                if str(lifecycle_row.lifecycle_status or "").upper() == "CLOSED":
                    close_ids = [
                        int(item.closing_trade_id)
                        for item in group
                        if item.closing_trade_id is not None
                    ]
                    end_id = max(close_ids) if close_ids else -1
                    for item in group:
                        row_ends[int(item.id)] = end_id
                    group = []

            if group:
                position_is_active = bool(
                    position is not None
                    and int(position.entry_trade_id or 0) == entry_id
                    and abs(float(position.quantity or 0.0)) > 1e-12
                )
                end_id = None if position_is_active else -1
                for item in group:
                    row_ends[int(item.id)] = end_id
            lifecycle_end_cache[entry_id] = row_ends
        return lifecycle_end_cache[entry_id].get(int(outcome_row_id), -1)

    async def _has_pending_fee_order(
        entry_trade: Trade | None,
        lifecycle_end_trade_id: int | None,
    ) -> bool:
        """Check unresolved opening/add-on fees only within this position lifecycle."""
        if entry_trade is None or lifecycle_end_trade_id == -1:
            return True
        entry_id = int(entry_trade.id)
        cache_key = (entry_id, lifecycle_end_trade_id)
        if cache_key not in pending_fee_order_cache:
            # Trade IDs describe order creation, not the order in which their
            # fills joined a position. A same-side order can therefore be a
            # legitimate add-on even when it was created after the close order.
            # _apply_fill_to_position persists the exact position-entry anchor
            # on each filled order so reconciliation does not infer fill order
            # from unrelated auto-increment IDs.
            candidates = (await db.execute(
                select(Trade.id, Trade.reason, Trade.filled_quantity).where(
                    Trade.id != trade.id,
                    Trade.customer_id == entry_trade.customer_id,
                    Trade.mode == entry_trade.mode,
                    Trade.exchange == entry_trade.exchange,
                    Trade.symbol == entry_trade.symbol,
                    Trade.side == entry_trade.side,
                    Trade.fee_reconciliation_pending.is_(True),
                )
            )).all()
            pending = False
            for candidate_id, reason, candidate_filled_quantity in candidates:
                try:
                    candidate_context = json.loads(reason or "{}")
                except (TypeError, ValueError):
                    candidate_context = {}
                if not isinstance(candidate_context, dict):
                    candidate_context = {}
                lifecycle_ids = candidate_context.get(
                    "fee_basis_lifecycle_entry_trade_ids", []
                )
                if not isinstance(lifecycle_ids, (list, tuple, set)):
                    lifecycle_ids = []
                parsed_lifecycle_ids: set[int] = set()
                for lifecycle_id in lifecycle_ids:
                    try:
                        parsed_id = int(lifecycle_id)
                        if parsed_id > 0:
                            parsed_lifecycle_ids.add(parsed_id)
                    except (TypeError, ValueError, OverflowError):
                        continue
                associated = entry_id in parsed_lifecycle_ids
                # An explicit anchor is authoritative even when it names a
                # different lifecycle. Never let an ID-range guess override it:
                # a newer position can be filled after this lifecycle's close
                # even if its order was created between the entry and close.
                # The legacy boundary is only for pre-anchor orders.
                try:
                    legacy_filled_quantity = Decimal(str(candidate_filled_quantity or 0))
                except (TypeError, ValueError, ArithmeticError):
                    legacy_filled_quantity = Decimal("0")
                legacy_in_lifecycle = (
                    not parsed_lifecycle_ids
                    and legacy_filled_quantity.is_finite()
                    and legacy_filled_quantity > 0
                    and int(candidate_id) > entry_id
                    and (
                        lifecycle_end_trade_id is None
                        or int(candidate_id) <= int(lifecycle_end_trade_id)
                    )
                )
                if associated or legacy_in_lifecycle:
                    pending = True
                    break
            pending_fee_order_cache[cache_key] = pending
        return pending_fee_order_cache[cache_key]

    entry_fill_quantities = _source_fill_quantities(entry_rows)
    closing_fill_quantities = _source_fill_quantities(closing_rows)
    entry_fee_by_row: dict[int, Decimal] = {}
    closing_fee_by_row: dict[int, Decimal] = {}
    position_entry_fee_delta = Decimal("0")
    reversal_episode = (await db.execute(
        select(TradeLearningEpisode).where(
            TradeLearningEpisode.entry_trade_id == trade.id
        ).with_for_update()
    )).scalar_one_or_none()
    reversal_lifecycle_quantity = Decimal("0")
    if (
        reversal_episode is not None
        and str(reversal_episode.status or "").upper() in {"OPEN", "COMPLETED"}
    ):
        reversal_lifecycle_quantity = Decimal(
            str(reversal_episode.entry_quantity or 0)
        )
        if not reversal_lifecycle_quantity.is_finite() or reversal_lifecycle_quantity < 0:
            raise ValueError(
                f"cannot safely allocate recovered fee for trade {trade.id}: "
                "reversal lifecycle quantity is invalid"
            )

    trade_quantity = Decimal(str(trade.filled_quantity or 0))
    if not trade_quantity.is_finite() or trade_quantity <= 0:
        raise ValueError(
            f"cannot safely allocate recovered fee for trade {trade.id}: "
            "authoritative filled quantity is unavailable"
        )

    unresolved_entry_rows = _unresolved_component_rows(
        entry_rows, "entry_fee_order_verified"
    )
    unresolved_closing_rows = _unresolved_component_rows(
        closing_rows, "closing_fee_order_verified"
    )
    unresolved_entry_ids = {int(row.id) for row in unresolved_entry_rows}
    unresolved_closing_ids = {int(row.id) for row in unresolved_closing_rows}
    # Ordinary reconciliation allocates only to components whose provenance is
    # unresolved. A later authoritative cumulative-fee correction must also be
    # apportioned over components that were already verified.
    allocation_entry_ids = (
        set(entry_fill_quantities) if include_verified_components else unresolved_entry_ids
    )
    allocation_closing_ids = (
        set(closing_fill_quantities) if include_verified_components else unresolved_closing_ids
    )
    remaining_quantity = Decimal("0")
    has_entry_position = bool(
        position is not None and int(position.entry_trade_id or 0) == int(trade.id)
    )
    if has_entry_position:
        remaining_quantity = abs(Decimal(str(position.quantity or 0)))
        if not remaining_quantity.is_finite():
            raise ValueError(
                f"cannot allocate recovered fee for trade {trade.id}: "
                "remaining position quantity is invalid"
            )

    if entry_rows:
        # A reused partially-filled entry order can span several position
        # lifecycles. CLOSED groups are historical; only the trailing group and
        # current position belong to the current learning episode.
        closed_lifecycle_quantity = Decimal("0")
        current_lifecycle_rows: list[StrategyOutcome] = []
        for outcome in sorted(
            entry_rows, key=lambda row: (int(row.sequence or 0), int(row.id or 0))
        ):
            current_lifecycle_rows.append(outcome)
            if str(outcome.lifecycle_status or "").upper() == "CLOSED":
                lifecycle_fill_quantity = sum(
                    (
                        entry_fill_quantities[int(item.id)]
                        for item in current_lifecycle_rows
                    ),
                    Decimal("0"),
                )
                if not lifecycle_fill_quantity.is_finite() or lifecycle_fill_quantity <= 0:
                    raise ValueError(
                        f"cannot safely allocate recovered fee for trade {trade.id}: "
                        "a closed position lifecycle has invalid fill quantity"
                    )
                closed_lifecycle_quantity += lifecycle_fill_quantity
                current_lifecycle_rows = []

        current_lifecycle_closed_quantity = sum(
            (
                entry_fill_quantities[int(item.id)]
                for item in current_lifecycle_rows
            ),
            Decimal("0"),
        )
        if current_lifecycle_rows and not has_entry_position:
            raise ValueError(
                f"cannot safely allocate recovered fee for trade {trade.id}: "
                "an open outcome lifecycle has no matching position"
            )
        current_lifecycle_quantity = (
            current_lifecycle_closed_quantity + remaining_quantity
            if has_entry_position else Decimal("0")
        )
        if has_entry_position:
            expected_lifecycle_quantity = Decimal(str(
                reversal_episode.entry_quantity
                if reversal_episode is not None
                else trade_quantity - closed_lifecycle_quantity
            ))
            if (
                not expected_lifecycle_quantity.is_finite()
                or expected_lifecycle_quantity <= 0
                or abs(current_lifecycle_quantity - expected_lifecycle_quantity)
                    > Decimal("0.000001")
            ):
                raise ValueError(
                    f"cannot safely apportion recovered entry fee for trade {trade.id}: "
                    "current open lifecycle quantities do not reconcile"
                )

        accounted_quantity = closed_lifecycle_quantity + current_lifecycle_quantity
        expected_entry_side_quantity = trade_quantity - (
            sum(closing_fill_quantities.values(), Decimal("0"))
            if closing_rows else Decimal("0")
        )
        if (
            not expected_entry_side_quantity.is_finite()
            or expected_entry_side_quantity < 0
            or abs(accounted_quantity - expected_entry_side_quantity)
                > Decimal("0.000001")
        ):
            raise ValueError(
                f"cannot safely apportion recovered entry fee for trade {trade.id}: "
                "closed and open lifecycle quantities do not reconcile to the entry-side fills"
            )
        entry_side_lifecycle_quantity = accounted_quantity
    else:
        entry_side_lifecycle_quantity = None

    reversal_quantity = (
        entry_side_lifecycle_quantity
        if entry_side_lifecycle_quantity is not None
        else reversal_lifecycle_quantity
    )
    if closing_rows:
        closed_quantity = sum(closing_fill_quantities.values(), Decimal("0"))
        if (
            not reversal_quantity.is_finite()
            or abs((closed_quantity + reversal_quantity) - trade_quantity)
                > Decimal("0.000001")
        ):
            raise ValueError(
                f"cannot safely apportion recovered closing fee for trade {trade.id}: "
                "closing and reversal quantities do not reconcile"
            )
        if (
            not entry_rows
            and reversal_quantity > 0
            and position is not None
            and int(position.entry_trade_id or 0) == int(trade.id)
            and abs(remaining_quantity - reversal_quantity) > Decimal("0.000001")
        ):
            raise ValueError(
                f"cannot safely apportion recovered reversal fee for trade {trade.id}: "
                "remaining position does not match the reversal episode"
            )

    if entry_rows or closing_rows:
        allocation_entry_quantity = sum(
            (entry_fill_quantities[row_id] for row_id in allocation_entry_ids),
            Decimal("0"),
        )
        allocation_closing_quantity = sum(
            (closing_fill_quantities[row_id] for row_id in allocation_closing_ids),
            Decimal("0"),
        )
        allocation_open_quantity = (
            remaining_quantity if has_entry_position else Decimal("0")
        )
        allocation_total_quantity = (
            allocation_entry_quantity
            + allocation_closing_quantity
            + allocation_open_quantity
        )
        if allocation_total_quantity <= Decimal("0.000000000001"):
            raise ValueError(
                f"cannot safely allocate recovered fee for trade {trade.id}: "
                "no eligible fill quantity can be established"
            )
        if not allocation_total_quantity.is_finite():
            raise ValueError(
                f"cannot safely allocate recovered fee for trade {trade.id}: "
                "eligible fill quantity is invalid"
            )

        for row_id in allocation_entry_ids:
            quantity = entry_fill_quantities[row_id]
            entry_fee_by_row[row_id] = delta_fee * quantity / allocation_total_quantity
        for row_id in allocation_closing_ids:
            quantity = closing_fill_quantities[row_id]
            closing_fee_by_row[row_id] = delta_fee * quantity / allocation_total_quantity
        if allocation_open_quantity > 0:
            position_entry_fee_delta = (
                delta_fee * allocation_open_quantity / allocation_total_quantity
            )

    add_on_fee_only = False
    entry_fee_only = False
    if not entry_rows and not closing_rows:
        position_entry_id = int(position.entry_trade_id or 0) if position is not None else 0
        position_quantity = (
            Decimal(str(position.quantity or 0)) if position is not None
            else Decimal("0")
        )
        if position is not None and position_entry_id == int(trade.id):
            # The original entry can be reconciled before the first close has
            # produced any StrategyOutcome rows. Its authoritative fee belongs
            # to the still-open position; it is not an add-on order.
            if (
                not position_quantity.is_finite()
                or abs(position_quantity) <= Decimal("0.000000000001")
                or (str(trade.side).lower() == "buy") != (position_quantity > 0)
            ):
                raise ValueError(
                    f"cannot reconcile entry fee for trade {trade.id}: "
                    "the anchored open position is missing or has the wrong side"
                )
            position_entry_fee_delta = delta_fee
            entry_fee_only = True
        else:
            # An add-on order has no outcome rows of its own: its exact fee belongs
            # to the still-open aggregate position anchored to an earlier entry trade.
            # It is safe only before any close outcomes exist; once lots have closed,
            # the old schema cannot attribute that add-on fee across realized legs.
            position_entry_trade = (
                await db.get(Trade, position_entry_id) if position_entry_id > 0 else None
            )
            try:
                add_on_context = json.loads(trade.reason or "{}")
            except (TypeError, ValueError):
                add_on_context = {}
            if not isinstance(add_on_context, dict):
                add_on_context = {}
            raw_add_on_lifecycle_ids = add_on_context.get(
                "fee_basis_lifecycle_entry_trade_ids", []
            )
            if not isinstance(raw_add_on_lifecycle_ids, (list, tuple, set)):
                raw_add_on_lifecycle_ids = []
            add_on_lifecycle_ids: set[int] = set()
            for lifecycle_id in raw_add_on_lifecycle_ids:
                try:
                    parsed_id = int(lifecycle_id)
                    if parsed_id > 0:
                        add_on_lifecycle_ids.add(parsed_id)
                except (TypeError, ValueError, OverflowError):
                    continue
            add_on_is_anchored = (
                position_entry_id in add_on_lifecycle_ids
                if add_on_lifecycle_ids
                else int(trade.id) > position_entry_id
            )
            if (
                position is None
                or position_entry_trade is None
                or not add_on_is_anchored
                or str(trade.side).lower() != str(position_entry_trade.side).lower()
                or abs(float(position.quantity or 0.0)) <= 1e-12
                or (str(trade.side).lower() == "buy") != (float(position.quantity or 0.0) > 0)
            ):
                raise ValueError(
                    f"cannot associate recovered fee for trade {trade.id} with its own open position lifecycle"
                )
            prior_outcomes = int((await db.execute(
                select(func.count(StrategyOutcome.id)).where(
                    StrategyOutcome.trade_id == int(position.entry_trade_id)
                )
            )).scalar_one() or 0)
            if prior_outcomes:
                raise ValueError(
                    f"cannot safely allocate recovered add-on fee for trade {trade.id}: "
                    "position already has closed outcome rows"
                )
            position_entry_fee_delta = delta_fee
            add_on_fee_only = True

    if position_entry_fee_delta or entry_fee_only or add_on_fee_only:
        if position is None:
            raise ValueError(
                f"cannot attach recovered fee for trade {trade.id} to its position"
            )
        is_position_entry = int(position.entry_trade_id or 0) == int(trade.id)
        if not is_position_entry and not add_on_fee_only:
            raise ValueError(
                f"cannot attach recovered fee for trade {trade.id} to its position"
            )
        position.entry_fee = (
            Decimal(str(position.entry_fee or 0)) + position_entry_fee_delta
        )
        if is_position_entry or add_on_fee_only:
            # The aggregate basis includes the opening order and every add-on/close
            # order scoped to this position. Resolving one order must not clear an
            # outstanding fee reconciliation for another order.
            entry_trade = await db.get(Trade, position.entry_trade_id)
            position.entry_fee_basis_known = bool(
                entry_trade is not None
                and not bool(entry_trade.fee_reconciliation_pending)
                and not await _has_pending_fee_order(
                    entry_trade, lifecycle_end_trade_id=None
                )
            )

        if (add_on_fee_only or entry_fee_only) and bool(position.entry_fee_basis_known):
            entry_episode = (await db.execute(
                select(TradeLearningEpisode).where(
                    TradeLearningEpisode.entry_trade_id == position.entry_trade_id
                ).with_for_update()
            )).scalar_one_or_none()
            if entry_episode is not None:
                # The open position's entry_fee is the complete verified total,
                # including the original entry and all reconciled add-on fills.
                entry_episode.total_fees = Decimal(str(position.entry_fee or 0))
                entry_episode.net_pnl = (
                    Decimal(str(entry_episode.gross_pnl or 0))
                    - Decimal(str(entry_episode.total_fees))
                ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
                entry_notional = abs(
                    Decimal(str(entry_episode.entry_quantity or 0))
                    * Decimal(str(entry_episode.entry_price or 0))
                )
                entry_episode.return_bps = (
                    float(Decimal(str(entry_episode.net_pnl)) / entry_notional * Decimal("10000"))
                    if entry_notional > 0 else 0.0
                )
                entry_episode.updated_at = utcnow()

    # A closing-order fee is separate from the remaining position's entry-fee
    # basis. Once that close is reconciled, restore the open position's basis from
    # its own entry/add-on orders; never let another pending close poison it.
    if position is not None and abs(float(position.quantity or 0.0)) > 1e-12:
        for closing_row in closing_rows:
            if int(position.entry_trade_id or 0) != int(closing_row.trade_id):
                continue
            entry_trade = await db.get(Trade, closing_row.trade_id)
            lifecycle_end = await _lifecycle_end_trade_id(
                entry_trade, int(closing_row.id)
            )
            if lifecycle_end is not None:
                continue
            position.entry_fee_basis_known = bool(
                entry_trade is not None
                and not bool(entry_trade.fee_reconciliation_pending)
                and not await _has_pending_fee_order(
                    entry_trade, lifecycle_end_trade_id=None
                )
            )
            break

    changed_row_ids = set(entry_fee_by_row) | set(closing_fee_by_row)
    affected_entry_ids: set[int] = set()
    for row in rows:
        if int(row.id) not in changed_row_ids:
            continue
        entry_add = entry_fee_by_row.get(int(row.id), Decimal("0"))
        close_add = closing_fee_by_row.get(int(row.id), Decimal("0"))
        meta = _metadata(row)
        try:
            allocated = Decimal(str(meta.get("allocated_entry_fee", "0"))) + entry_add
            close_fee = Decimal(str(meta.get("closing_fee", "0"))) + close_add
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError(
                f"cannot allocate recovered fee: outcome {row.id} has invalid fee metadata"
            ) from exc
        if (
            not allocated.is_finite() or allocated < 0
            or not close_fee.is_finite() or close_fee < 0
        ):
            raise ValueError(
                f"cannot allocate recovered fee: outcome {row.id} has invalid fee amounts"
            )
        total_fee = allocated + close_fee
        entry_trade = (
            trade if int(row.trade_id) == int(trade.id)
            else await db.get(Trade, row.trade_id)
        )
        close_trade = (
            trade if int(row.closing_trade_id or 0) == int(trade.id)
            else await db.get(Trade, row.closing_trade_id)
        )
        lifecycle_end = await _lifecycle_end_trade_id(
            entry_trade, int(row.id)
        )
        has_pending_fee_order = await _has_pending_fee_order(
            entry_trade, lifecycle_end
        )
        basis_known = bool(
            entry_trade is not None
            and close_trade is not None
            and not bool(getattr(entry_trade, "fee_reconciliation_pending", False))
            and not bool(getattr(close_trade, "fee_reconciliation_pending", False))
            and not has_pending_fee_order
        )
        row.fee = total_fee
        row.fee_basis_complete = basis_known
        row.net_pnl = (
            Decimal(str(row.realized_pnl or 0)) - total_fee
            if basis_known else None
        )
        notional = Decimal(str(row.closing_notional or 0))
        row.net_return_bps = (
            float(row.net_pnl / notional * Decimal("10000"))
            if basis_known and notional > 0 else None
        )
        meta["allocated_entry_fee"] = str(allocated)
        meta["closing_fee"] = str(close_fee)
        if int(row.id) in entry_fee_by_row:
            # An authoritative zero cumulative fee is still proof that the
            # previously withheld entry component for this fill is exactly zero.
            meta["entry_fee_order_verified"] = True
        if int(row.id) in closing_fee_by_row:
            meta["closing_fee_order_verified"] = True
        meta["fee_basis_complete"] = basis_known
        meta["net_pnl"] = str(row.net_pnl) if basis_known else None
        row.metadata_json = json.dumps(meta, separators=(",", ":"), default=str)
        affected_entry_ids.add(int(row.trade_id))

    # The final CLOSED row stores an aggregate across its PARTIAL_CLOSED peers.
    # Rebuild its aggregate fee/net fields from per-fill metadata after correcting
    # every component. The final row's fee metadata itself remains fill-scoped.
    for entry_id in affected_entry_ids:
        all_rows = (await db.execute(
            select(StrategyOutcome).where(
                StrategyOutcome.trade_id == entry_id,
                StrategyOutcome.closing_trade_id.is_not(None),
            ).order_by(StrategyOutcome.sequence, StrategyOutcome.id).with_for_update()
        )).scalars().all()
        if not all_rows:
            continue
        final = all_rows[-1]
        final_meta = _metadata(final)
        aggregate_count = final_meta.get("aggregate_fill_count")
        try:
            aggregate_count = int(aggregate_count) if aggregate_count is not None else 0
        except (TypeError, ValueError):
            aggregate_count = 0
        if aggregate_count > 1:
            component_fees = []
            for row in all_rows:
                meta = _metadata(row)
                try:
                    component_fees.append(
                        Decimal(str(meta.get("allocated_entry_fee", "0")))
                        + Decimal(str(meta.get("closing_fee", "0")))
                    )
                except (TypeError, ValueError, ArithmeticError) as exc:
                    raise ValueError(
                        f"cannot rebuild aggregate fee for outcome {row.id}: invalid component fee"
                    ) from exc
            aggregate_fee = sum(component_fees, Decimal("0"))
            aggregate_basis_known = all(
                bool(row.fee_basis_complete) for row in all_rows
            )
            final.fee = aggregate_fee
            final.fee_basis_complete = aggregate_basis_known
            final.net_pnl = (
                Decimal(str(final.realized_pnl or 0)) - aggregate_fee
                if aggregate_basis_known else None
            )
            aggregate_notional = Decimal(str(final.closing_notional or 0))
            final.net_return_bps = (
                float(final.net_pnl / aggregate_notional * Decimal("10000"))
                if aggregate_basis_known and aggregate_notional > 0 else None
            )
            final_meta["aggregate_fee"] = str(aggregate_fee)
            final_meta["aggregate_fee_basis_complete"] = aggregate_basis_known
            final_meta["aggregate_net_pnl"] = (
                str(final.net_pnl) if aggregate_basis_known else None
            )
            final_meta["net_pnl"] = (
                str(final.net_pnl) if aggregate_basis_known else None
            )
            final.metadata_json = json.dumps(
                final_meta, separators=(",", ":"), default=str
            )

        episode = (await db.execute(
            select(TradeLearningEpisode).where(
                TradeLearningEpisode.entry_trade_id == entry_id
            ).with_for_update()
        )).scalar_one_or_none()
        if episode is None or not all(bool(row.fee_basis_complete) for row in all_rows):
            continue
        # Use per-fill metadata, never sum the final aggregate row's fee twice.
        total_fees = Decimal("0")
        for row in all_rows:
            meta = _metadata(row)
            try:
                total_fees += (
                    Decimal(str(meta.get("allocated_entry_fee", "0")))
                    + Decimal(str(meta.get("closing_fee", "0")))
                )
            except (TypeError, ValueError, ArithmeticError) as exc:
                raise ValueError(
                    f"cannot rebuild learning-episode fee total for outcome {row.id}"
                ) from exc
        if position is not None and int(position.entry_trade_id or 0) == entry_id:
            if not bool(position.entry_fee_basis_known):
                continue
            total_fees += Decimal(str(position.entry_fee or 0))
        episode.total_fees = total_fees
        episode.net_pnl = (
            Decimal(str(episode.gross_pnl or 0)) - total_fees
        ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
        episode_notional = abs(
            Decimal(str(episode.entry_quantity or 0))
            * Decimal(str(episode.entry_price or 0))
        )
        episode.return_bps = (
            float(Decimal(str(episode.net_pnl)) / episode_notional * Decimal("10000"))
            if episode_notional > 0 else 0.0
        )
        if any(
            str(row.lifecycle_status or "").upper() == "CLOSED"
            for row in all_rows
        ):
            # A completed lifecycle can enter replay only after every fill fee
            # has an authoritative, reconciled basis.
            episode.status = "COMPLETED"
            # Fee true-up can make a previously quarantined episode replayable.
            # Discard any replay calculated before the authoritative fee basis.
            episode.replay_status = "PENDING"
            episode.replay_version = ""
            episode.replay_error = ""
            episode.learning_memory_json = "{}"
        episode.updated_at = utcnow()

async def _position_has_pending_fee_order(
    db, entry_trade: Trade, *, exclude_trade_id: int
) -> bool:
    """Return True when another unresolved fee order belongs to this position lifecycle."""
    entry_id = int(entry_trade.id)
    candidates = (await db.execute(
        select(Trade).where(
            Trade.id != int(exclude_trade_id),
            Trade.customer_id == entry_trade.customer_id,
            Trade.mode == entry_trade.mode,
            Trade.exchange == entry_trade.exchange,
            Trade.symbol == entry_trade.symbol,
            Trade.side == entry_trade.side,
            Trade.fee_reconciliation_pending.is_(True),
        ).order_by(Trade.id)
    )).scalars().all()
    for candidate in candidates:
        try:
            context = json.loads(candidate.reason or "{}")
        except (TypeError, ValueError):
            context = {}
        if not isinstance(context, dict):
            context = {}
        raw_ids = context.get("fee_basis_lifecycle_entry_trade_ids", [])
        if not isinstance(raw_ids, (list, tuple, set)):
            raw_ids = []
        lifecycle_ids: set[int] = set()
        for value in raw_ids:
            try:
                parsed = int(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if parsed > 0:
                lifecycle_ids.add(parsed)
        if lifecycle_ids:
            if entry_id in lifecycle_ids:
                return True
        else:
            try:
                legacy_filled_quantity = Decimal(
                    str(candidate.filled_quantity or 0)
                )
            except (TypeError, ValueError, ArithmeticError):
                legacy_filled_quantity = Decimal("0")
            if (
                legacy_filled_quantity.is_finite()
                and legacy_filled_quantity > 0
                and int(candidate.id) > entry_id
            ):
                # Conservative compatibility for positively-filled legacy
                # add-ons created before explicit lifecycle anchors were stored.
                return True
    return False

async def _apply_fill_to_position(
    db, trade: Trade, new_filled: float, fill_price: float,
    *,
    current_fill_fee: Decimal | float | None = None,
    current_fill_fee_verified: bool = False,
):
    previous_filled_quantity = Decimal(str(trade.filled_quantity or 0))
    delta = max(0.0, new_filled - trade.filled_quantity)
    if delta <= 0 or fill_price <= 0:
        if current_fill_fee_verified:
            verified_fee = Decimal(str(current_fill_fee or 0))
            if not verified_fee.is_finite() or verified_fee < 0:
                raise ValueError("verified current fill fee must be finite and non-negative")
            # A verified zero-fee snapshot on an order with no fill has no
            # lifecycle quantity to allocate. Preserve zero-fee basis recovery
            # when this order already has filled quantity, but do not invoke the
            # allocator for a truly unfilled rejected/cancelled order.
            verified_quantity = max(
                Decimal(str(new_filled)), previous_filled_quantity
            )
            if verified_fee > 0 or verified_quantity > 0:
                await _apply_reconciled_live_fee_basis(
                    db, trade, verified_fee,
                    include_verified_components=(
                        Decimal(str(new_filled)) == previous_filled_quantity
                    ),
                )
        trade.filled_quantity = new_filled
        trade.remaining_quantity = max(0.0, trade.requested_quantity - new_filled)
        return 0.0
    signed = delta if trade.side == "buy" else -delta
    trade_context = {}
    try:
        trade_context = json.loads(trade.reason or "{}")
    except Exception:
        trade_context = {}
    if not isinstance(trade_context, dict):
        trade_context = {}
    # Position ownership is mode/account scoped. Paper orders must update their own
    # paper position rather than missing it because the entry trade is not LIVE.
    compatible_entry_ids = select(Trade.id).where(
        Trade.mode == trade.mode,
        Trade.customer_id == trade.customer_id,
    )
    position_query = select(Position).where(
        Position.symbol == trade.symbol,
        Position.exchange == trade.exchange,
        Position.customer_id == trade.customer_id,
        Position.entry_trade_id.in_(compatible_entry_ids),
    ).with_for_update()
    position = (await db.execute(position_query)).scalar_one_or_none()
    realized_decimal = Decimal("0")
    realized = 0.0
    realized_strategy = str(getattr(position, "strategy", "") or trade_context.get("strategy") or "unknown") if position else str(trade_context.get("strategy") or "unknown")
    realized_regime = str(getattr(position, "entry_regime", "UNKNOWN") or trade_context.get("regime") or "UNKNOWN") if position else str(trade_context.get("regime") or "UNKNOWN")
    entry_trade_id = getattr(position, "entry_trade_id", None) if position else trade.id
    # Capture the existing lifecycle before a close or reversal mutates Position.
    # This identity is persisted on the filled order below and is independent of
    # the order's auto-increment ID or submission time.
    position_lifecycle_entry_id = None
    closing_decimal = Decimal("0")
    old_qty = 0.0
    current_fee_decimal = Decimal(str(current_fill_fee or 0))
    position_flipped = False
    allocated_entry_fee_decimal = Decimal("0")
    closing_order_fee_decimal = Decimal("0")
    if not position:
        position = Position(customer_id=trade.customer_id, trading_account_id=trade.trading_account_id, exchange=trade.exchange, symbol=trade.symbol, quantity=signed,
                            average_entry_price=Decimal(str(fill_price)), mark_price=Decimal(str(fill_price)),
                            strategy=str(trade_context.get("strategy") or "unknown"),
                            entry_regime=str(trade_context.get("regime") or "UNKNOWN"),
                            entry_trade_id=trade.id,
                            reserved_capital=(
                                Decimal(str(delta)) * Decimal(str(fill_price))
                                if settings.customer_cash_only_trading and trade.customer_id is not None and trade.mode == "LIVE"
                                else Decimal("0")
                            ),
                            entry_fee=current_fee_decimal,
                            entry_fee_basis_known=current_fill_fee_verified,
                        )
        db.add(position)
        # The episode row is created with the order, but its timestamps and fill
        # facts must be populated from the first actual fill, not order submission.
        # Keep this bookkeeping best-effort: a learning-memory failure must not
        # prevent the already-received broker fill from being recorded.
        try:
            async with db.begin_nested():
                episode = (await db.execute(
                    select(TradeLearningEpisode)
                    .where(TradeLearningEpisode.entry_trade_id == trade.id)
                    .with_for_update()
                )).scalar_one_or_none()
                if episode is not None:
                    if episode.entry_at is None:
                        episode.entry_at = utcnow()
                    if episode.entry_price <= 0:
                        episode.entry_price = float(fill_price)
                    if episode.entry_quantity <= 0:
                        episode.entry_quantity = abs(float(delta))
                    episode.status = "OPEN"
                    episode.updated_at = utcnow()
        except Exception:
            logging.getLogger(__name__).warning(
                "trade_learning_entry_record_failed trade_id=%s", trade.id, exc_info=True
            )
    else:
        # Position.quantity is float-backed in the ORM, but newly-created or
        # unrefreshed identity-map objects can still contain a Decimal assigned
        # by a caller/test fixture. Normalize before mixing with the float fill
        # delta below; Decimal + float otherwise raises during an ordinary close.
        try:
            old_qty = float(position.quantity or 0.0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("stored position quantity is not numeric") from exc
        if not math.isfinite(old_qty):
            raise ValueError("stored position quantity is not finite")
        if abs(old_qty) > 1e-12 and position.entry_trade_id is not None:
            position_lifecycle_entry_id = int(position.entry_trade_id)
        if old_qty == 0 or (old_qty > 0 and signed > 0) or (old_qty < 0 and signed < 0):
            if old_qty == 0:
                # A flat Position row can remain after the previous lifecycle closes.
                # A fresh fill must establish a new entry identity, not reuse the old one.
                entry_trade_id = trade.id
                position.entry_trade_id = trade.id
                position.strategy = str(trade_context.get("strategy") or "unknown")
                position.entry_regime = str(trade_context.get("regime") or "UNKNOWN")
                position.entry_fee = current_fee_decimal
                position.entry_fee_basis_known = current_fill_fee_verified
            else:
                position.entry_fee = Decimal(str(position.entry_fee or 0)) + current_fee_decimal
                # A verified cumulative fee for this same entry order repairs
                # earlier unverified partial-fill fees. Add-on orders must not
                # certify the original entry order's fee basis.
                position_entry_trade = (
                    await db.get(Trade, int(position.entry_trade_id))
                    if position.entry_trade_id is not None else None
                )
                unresolved_lifecycle_fee_order = (
                    await _position_has_pending_fee_order(
                        db,
                        position_entry_trade,
                        exclude_trade_id=int(trade.id),
                    )
                    if position_entry_trade is not None else True
                )
                same_entry_order_fee_reconciled = (
                    current_fill_fee_verified
                    and not bool(trade.fee_reconciliation_pending)
                    and not unresolved_lifecycle_fee_order
                    and int(position.entry_trade_id or 0) == int(trade.id)
                    and Decimal(str(position.entry_fee or 0)).quantize(
                        Decimal("0.000001"), rounding=ROUND_HALF_EVEN
                    ) == Decimal(str(trade.fee or 0)).quantize(
                        Decimal("0.000001"), rounding=ROUND_HALF_EVEN
                    )
                )
                position.entry_fee_basis_known = bool(
                    same_entry_order_fee_reconciled
                    or (
                        position.entry_fee_basis_known
                        and current_fill_fee_verified
                        and not unresolved_lifecycle_fee_order
                    )
                )
            old_qty_d = Decimal(str(old_qty))
            signed_d = Decimal(str(signed))
            fill_price_d = Decimal(str(fill_price))
            total_abs_d = abs(old_qty_d) + abs(signed_d)
            if total_abs_d <= 0:
                raise ValueError("cannot calculate a weighted entry price from zero quantity")
            position.average_entry_price = (
                abs(old_qty_d) * Decimal(str(position.average_entry_price))
                + abs(signed_d) * fill_price_d
            ) / total_abs_d
            position.quantity = old_qty + signed
            if settings.customer_cash_only_trading and trade.customer_id is not None and trade.mode == "LIVE":
                position.reserved_capital = (
                    Decimal(str(position.reserved_capital or 0))
                    + Decimal(str(delta)) * Decimal(str(fill_price))
                )
        else:
            direction = 1 if old_qty > 0 else -1
            closing_decimal = min(abs(Decimal(str(old_qty))), abs(Decimal(str(signed))))
            realized_decimal = _exact_realized_pnl(
                closing_decimal, fill_price, position.average_entry_price, direction
            )
            if trade.customer_id is not None and str(trade.mode or "").upper() == "LIVE":
                # The custodial ledger posts to Numeric(38,6); quantize the realized
                # amount once, here, so reported customer position P&L matches the
                # exact amount that the ledger credits/debits for this fill.
                realized_decimal = realized_decimal.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
            realized = float(realized_decimal)
            old_entry_fee_decimal = Decimal(str(position.entry_fee or 0))
            old_qty_decimal = abs(Decimal(str(old_qty)))
            closing_order_fee_decimal = (
                current_fee_decimal * closing_decimal / abs(Decimal(str(signed)))
                if signed != 0 else Decimal("0")
            )
            entry_fee_basis_known = bool(position.entry_fee_basis_known)
            allocated_entry_fee_decimal = (
                old_entry_fee_decimal * closing_decimal / old_qty_decimal
                if old_qty_decimal > 0 and entry_fee_basis_known else Decimal("0")
            )
            position.quantity = old_qty + signed
            position_flipped = bool(position.quantity) and (old_qty * position.quantity < 0)
            if position_flipped:
                position.entry_fee = current_fee_decimal - closing_order_fee_decimal
                position.entry_fee_basis_known = current_fill_fee_verified
            elif abs(float(position.quantity or 0.0)) < 1e-12:
                position.entry_fee = Decimal("0")
            else:
                position.entry_fee = old_entry_fee_decimal - allocated_entry_fee_decimal
            if settings.customer_cash_only_trading and trade.customer_id is not None and trade.mode == "LIVE" and old_qty != 0:
                old_qty_decimal = abs(Decimal(str(old_qty)))
                full_allocation_release = closing_decimal >= old_qty_decimal
                reserved_capital_decimal = Decimal(str(position.reserved_capital or 0))
                released = (
                    reserved_capital_decimal * closing_decimal / old_qty_decimal
                    if old_qty_decimal > 0 else Decimal("0")
                )
                position.reserved_capital = max(Decimal("0"), reserved_capital_decimal - released)
                if released > 0:
                    await release_trading(
                        db, trade.customer_id, released,
                        reference_id=f"trade:{trade.id}:close:{_qty_ref(new_filled)}",
                        full_allocation=full_allocation_release,
                    )
                    account_locked = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == trade.customer_id).with_for_update())).scalar_one_or_none()
                    if account_locked:
                        account_locked.reserved_margin = max(
                            Decimal("0"), Decimal(str(account_locked.reserved_margin or 0)) - released
                        )
            if position.quantity != 0 and (old_qty * position.quantity < 0):
                position.strategy = str(trade_context.get("strategy") or "unknown")
                position.entry_regime = str(trade_context.get("regime") or "UNKNOWN")
                position.entry_trade_id = trade.id
                position.average_entry_price = fill_price
                if settings.customer_cash_only_trading and trade.customer_id is not None and trade.mode == "LIVE":
                    flip_cost = abs(Decimal(str(position.quantity))) * Decimal(str(fill_price))
                    try:
                        # The broker fill already happened: never let a reserve failure abort recording it.
                        # A savepoint keeps a failed reserve from leaving partial ledger state behind.
                        async with db.begin_nested():
                            await reserve_trading(db, trade.customer_id, flip_cost,
                                                  reference_id=f"trade:{trade.id}:flip:{_qty_ref(new_filled)}")
                        position.reserved_capital = Decimal(str(position.reserved_capital or 0)) + flip_cost
                        account_locked = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == trade.customer_id).with_for_update())).scalar_one_or_none()
                        if account_locked:
                            account_locked.reserved_margin = Decimal(str(account_locked.reserved_margin or 0)) + flip_cost
                    except ValueError as exc:
                        trade.error = (str(trade.error or "") + " | FLIP_RESERVE_DEFICIT: " + str(exc))[:4000]
                        await open_incident(
                            key=f"POSITION_FLIP_RESERVE_DEFICIT:{trade.id}", severity="CRITICAL", category="LEDGER_RECONCILIATION",
                            summary="Position flip filled at the broker but the customer cash reserve could not be taken",
                            detail={"trade_id": trade.id, "customer_id": trade.customer_id, "required_reserve": flip_cost, "error": str(exc)},
                            customer_id=trade.customer_id)
        # Maintain the trade-learning episode anchored to the position-opening trade.
        episode_trade_id = int(entry_trade_id or trade.id)
        episode = (await db.execute(
            select(TradeLearningEpisode).where(TradeLearningEpisode.entry_trade_id == episode_trade_id).with_for_update()
        )).scalar_one_or_none()
        # Preserve the old position episode before selecting the opposite leg.
        closing_episode = episode if position_flipped else None
        closing_episode_trade_id = episode_trade_id if position_flipped else None
        if position_flipped and episode is not None:
            # The previous position lifecycle has ended even though a new opposite
            # position was opened by the same order. Close the old episode before
            # initializing the new one below.
            episode.status = "COMPLETED"
            episode.closing_trade_id = trade.id
            # Finalize all partial-fill outcome rows together after this closing
            # fill has been persisted; individual rows are not completed trades.
            episode.exit_price = float(fill_price)
            episode.exit_at = utcnow()

        if position_flipped:
            # Never fall back to mutating the old closed episode as the new leg.
            episode = None
            new_episode = (await db.execute(
                select(TradeLearningEpisode).where(TradeLearningEpisode.entry_trade_id == trade.id).with_for_update()
            )).scalar_one_or_none()
            if new_episode is not None:
                episode = new_episode
                episode_trade_id = trade.id
                if episode.entry_price <= 0:
                    episode.entry_price = float(fill_price)
                # The shared accumulator below records the new-leg part of
                # this fill. Do not pre-add the residual position here: doing so
                # would count the same crossing fill twice on a single-fill flip.
                episode.entry_quantity = 0.0
                episode.status = "OPEN"
                episode.exit_price = 0.0
                episode.exit_at = None
                episode.closing_trade_id = None
                # Only the unclosed opposite leg's residual fee belongs here.
                episode.total_fees = Decimal(str(position.entry_fee or 0))
        if episode is not None:
            if old_qty == 0:
                # A single partially filled reversal order can first close the old
                # position, then open the opposite position on a later fill. Reuse
                # that order's learning row as a new entry episode, not its old
                # NOT_POSITION_ENTRY/COMPLETED close-side state.
                episode.status = "OPEN"
                episode.entry_at = utcnow()
                episode.entry_price = float(fill_price)
                episode.entry_quantity = 0.0
                episode.exit_price = 0.0
                episode.exit_at = None
                episode.closing_trade_id = None
                episode.gross_pnl = 0.0
                episode.net_pnl = 0.0
                episode.return_bps = 0.0
                episode.total_fees = Decimal("0")
                episode.strategy = str(trade_context.get("strategy") or "unknown")
                episode.regime = str(trade_context.get("regime") or "UNKNOWN")
            if episode.entry_at is None and signed * (1 if episode.side == "buy" else -1) > 0:
                episode.entry_at = utcnow()
            if episode.entry_price <= 0:
                episode.entry_price = float(fill_price)
            # For a position-opening fill, accumulate only the units that
            # belong to the new lifecycle. A fill that crosses through zero
            # contains both an old-position close and a new-position open leg.
            position_opening_quantity = (
                abs(float(position.quantity)) if position_flipped
                else abs(float(delta))
            )
            if (episode.status == "OPEN" or episode.entry_quantity <= 0) and signed * (1 if episode.side == "buy" else -1) > 0:
                prior_qty = float(episode.entry_quantity or 0.0)
                new_qty = prior_qty + position_opening_quantity
                if prior_qty > 0 and float(episode.entry_price) > 0:
                    episode.entry_price = ((prior_qty * float(episode.entry_price)) + (position_opening_quantity * float(fill_price))) / new_qty
                else:
                    episode.entry_price = float(fill_price)
                episode.entry_quantity = new_qty
            if abs(float(position.quantity or 0.0)) < 1e-12:
                episode.status = "COMPLETED"
                episode.exit_price = float(fill_price)
                episode.exit_at = utcnow()
            elif episode.entry_quantity > 0:
                episode.status = "OPEN"
            episode.updated_at = utcnow()

        # Attribute realized P&L to the lifecycle that was actually reduced.
        # On a flip, the active episode variable refers to the newly opened opposite leg.
        closing_episode_to_update = closing_episode if position_flipped else episode
        closing_episode_entry_id = (
            closing_episode_trade_id if position_flipped else episode_trade_id
        )
        if closing_decimal > 0 and closing_episode_to_update is not None:
            closing_episode_to_update.gross_pnl = (
                Decimal(str(closing_episode_to_update.gross_pnl or 0))
                + realized_decimal
            ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
            closing_episode_to_update.exit_price = float(fill_price)
            closing_episode_to_update.closing_trade_id = trade.id
            closing_episode_to_update.exit_at = utcnow()
            entry_trade = await db.get(Trade, closing_episode_entry_id)
            close_rows = (await db.execute(
                select(Trade).where(Trade.id.in_(
                    select(StrategyOutcome.closing_trade_id).where(
                        StrategyOutcome.trade_id == closing_episode_entry_id,
                        StrategyOutcome.lifecycle_status == "OPEN",
                        StrategyOutcome.closing_trade_id.is_not(None),
                    )
                ))
            )).scalars().all()
            total_fees = Decimal(str(entry_trade.fee or 0)) if entry_trade else Decimal("0")
            total_fees += sum(
                (Decimal(str(row.fee or 0)) for row in close_rows if row.id != trade.id),
                Decimal("0"),
            )
            total_fees += Decimal(str(trade.fee or 0))
            closing_episode_to_update.total_fees = total_fees
            closing_episode_to_update.net_pnl = (
                Decimal(str(closing_episode_to_update.gross_pnl or 0)) - total_fees
            ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
            notional = abs(
                Decimal(str(closing_episode_to_update.entry_quantity or 0))
                * Decimal(str(closing_episode_to_update.entry_price or 0))
            )
            closing_episode_to_update.return_bps = float(
                Decimal(str(closing_episode_to_update.net_pnl))
                / notional * Decimal("10000")
            ) if notional > 0 else 0.0
            closing_episode_to_update.updated_at = utcnow()


        # Orders that add to or close an existing position are not new position
        # lifecycles. Preserve their decision snapshot, but exclude their order-level
        # episode from the completed-position replay queue.
        if trade.id != int(entry_trade_id or trade.id) and not position_flipped:
            order_episode = (await db.execute(
                select(TradeLearningEpisode)
                .where(TradeLearningEpisode.entry_trade_id == trade.id)
                .with_for_update()
            )).scalar_one_or_none()
            if order_episode is not None and order_episode.status != "COMPLETED":
                order_episode.status = "NOT_POSITION_ENTRY"
                order_episode.updated_at = utcnow()

        position.mark_price = Decimal(str(fill_price))
        # Accumulate booked realized P&L in Decimal at the same six-decimal scale
        # used by the custodial ledger, preventing reporting from drifting away from
        # posted balances over repeated partial fills.
        position.realized_pnl = (
            Decimal(str(position.realized_pnl or 0)) + realized_decimal
        ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
        if realized_decimal != 0 and trade.customer_id is not None and str(trade.mode or "").upper() == "LIVE":
            # Keep the exact Decimal result through the custodial-ledger boundary;
            # do not round-trip the realized amount through a binary float first.
            await settle_realized_pnl(db, customer_id=trade.customer_id, amount=realized_decimal, reference_id=f"trade:{trade.id}:realized:{_qty_ref(new_filled)}", strict=False)
        if closing_decimal > 0:
            # Persist every closing fill, including zero-PnL fills, so weighted
            # per-trade returns use the full completed notional.
            # This avoids attributing a close to the strategy of the closing order.
            attribution_trade_id = int(entry_trade_id or trade.id)
            existing_count = await db.execute(select(func.count(StrategyOutcome.id)).where(StrategyOutcome.trade_id == attribution_trade_id))
            sequence = int(existing_count.scalar_one() or 0) + 1
            notional_decimal = abs(closing_decimal * Decimal(str(fill_price)))
            return_bps = float(
                realized_decimal / notional_decimal * Decimal("10000")
            ) if notional_decimal > 0 else 0.0
            # Use only this fill's fee delta, allocated to the quantity that
            # closed the old position (not the cumulative Trade.fee balance).
            closing_fee_decimal = closing_order_fee_decimal
            fee_for_completed_trade = closing_fee_decimal + allocated_entry_fee_decimal
            net_pnl_decimal = realized_decimal - fee_for_completed_trade
            net_return_bps = float(
                net_pnl_decimal / notional_decimal * Decimal("10000")
            ) if notional_decimal > 0 else 0.0
            source_entry_trade = (
                trade
                if int(attribution_trade_id) == int(trade.id)
                else await db.get(Trade, int(attribution_trade_id))
            )
            entry_fee_order_verified = bool(
                source_entry_trade is not None
                and not bool(source_entry_trade.fee_reconciliation_pending)
                and (
                    int(attribution_trade_id) != int(trade.id)
                    or current_fill_fee_verified
                )
            )
            closing_fee_order_verified = bool(current_fill_fee_verified)
            outcome_row = StrategyOutcome(
                trade_id=attribution_trade_id, closing_trade_id=trade.id, customer_id=trade.customer_id,
                bot_id=int(trade_context.get("bot_id")) if str(trade_context.get("bot_id", "")).isdigit() else None,
                strategy=realized_strategy, regime=realized_regime, asset=str(trade_context.get("asset") or "crypto"),
                symbol=trade.symbol, timeframe=trade.timeframe, side=trade.side,
                realized_pnl=realized_decimal, fee=fee_for_completed_trade, return_bps=return_bps,
                net_pnl=net_pnl_decimal, net_return_bps=net_return_bps,
                closing_quantity=closing_decimal,
                closing_notional=notional_decimal,
                fee_basis_complete=bool(entry_fee_basis_known and current_fill_fee_verified),
                lifecycle_status="CLOSED" if position_flipped or abs(float(position.quantity or 0.0)) < 1e-12 else "OPEN",
                mode=trade.mode, sequence=sequence, model_version=str(trade_context.get("model_version") or ""),
                metadata_json=json.dumps({
                    "entry_trade_id": attribution_trade_id, "closing_trade_id": trade.id,
                    "fill_price": str(fill_price),
                    "allocated_entry_fee": str(allocated_entry_fee_decimal),
                    "closing_fee": str(closing_fee_decimal),
                    "entry_fee_order_verified": entry_fee_order_verified,
                    "closing_fee_order_verified": closing_fee_order_verified,
                    "fee_basis_complete": bool(entry_fee_basis_known and current_fill_fee_verified),
                    "net_pnl": str(net_pnl_decimal),
                }, default=str),
            )
            db.add(outcome_row)
            if position_flipped or abs(float(position.quantity or 0.0)) < 1e-12:
                await db.flush()
                completed_outcomes = (await db.execute(
                    select(StrategyOutcome).where(
                        StrategyOutcome.trade_id == attribution_trade_id,
                        or_(
                            StrategyOutcome.lifecycle_status == "OPEN",
                            StrategyOutcome.id == outcome_row.id,
                        ),
                    ).with_for_update()
                )).scalars().all()
                _aggregate_completed_strategy_outcomes(completed_outcomes)
                await db.flush()

                # A final aggregate row's fee column includes its earlier peers,
                # but metadata retains one fee allocation per underlying fill.
                # Recompute the episode from those per-fill components so a
                # corrected add-on fee cannot be lost by trade-level fee totals.
                # Reuse the exact current-lifecycle rows selected for aggregation.
                # A partially filled entry order may be reused after a prior position
                # closes, so a trade_id-only query would pull old lifecycle fees back
                # into this episode's net return.
                fee_rows = [
                    row for row in completed_outcomes
                    if row.closing_trade_id is not None
                ]
                fee_components: list[Decimal] = []
                fee_basis_complete = bool(fee_rows)
                for fee_row in fee_rows:
                    try:
                        fee_metadata = json.loads(fee_row.metadata_json or "{}")
                        allocated_fee = Decimal(str(fee_metadata["allocated_entry_fee"]))
                        closing_fee = Decimal(str(fee_metadata["closing_fee"]))
                    except (KeyError, TypeError, ValueError, ArithmeticError):
                        fee_basis_complete = False
                        break
                    if (
                        not allocated_fee.is_finite() or allocated_fee < 0
                        or not closing_fee.is_finite() or closing_fee < 0
                    ):
                        fee_basis_complete = False
                        break
                    fee_components.append(allocated_fee + closing_fee)
                    fee_basis_complete = fee_basis_complete and bool(fee_row.fee_basis_complete)
                completed_episode = (await db.execute(
                    select(TradeLearningEpisode).where(
                        TradeLearningEpisode.entry_trade_id == attribution_trade_id
                    ).with_for_update()
                )).scalar_one_or_none()
                if completed_episode is not None:
                    if fee_basis_complete:
                        total_episode_fees = sum(fee_components, Decimal("0"))
                        completed_episode.total_fees = total_episode_fees
                        completed_episode.net_pnl = (
                            Decimal(str(completed_episode.gross_pnl or 0))
                            - total_episode_fees
                        ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
                        episode_notional = abs(
                            Decimal(str(completed_episode.entry_quantity or 0))
                            * Decimal(str(completed_episode.entry_price or 0))
                        )
                        completed_episode.return_bps = (
                            float(
                                Decimal(str(completed_episode.net_pnl))
                                / episode_notional * Decimal("10000")
                            )
                            if episode_notional > 0 else 0.0
                        )
                        completed_episode.status = "COMPLETED"
                        completed_episode.replay_status = "PENDING"
                        completed_episode.replay_version = ""
                        completed_episode.replay_error = ""
                        completed_episode.learning_memory_json = "{}"
                        completed_episode.updated_at = utcnow()
                    else:
                        # TradeLearningEpisode is the replay worker's input. Do
                        # not replay estimated/unknown net results as completed.
                        completed_episode.status = "FEE_PENDING"
                        completed_episode.updated_at = utcnow()
        if position.quantity:
            position.unrealized_pnl = (
                Decimal(str(position.quantity))
                * (Decimal(str(position.mark_price)) - Decimal(str(position.average_entry_price)))
            ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)
        else:
            position.unrealized_pnl = Decimal("0")
        position.updated_at = utcnow()
    # Persist every position lifecycle touched by this fill. The same order can
    # close one lifecycle and open the opposite side on a reversal, so retain all
    # anchors observed across its fills rather than treating Trade.id as time.
    lifecycle_ids = set()
    prior_lifecycle_ids = trade_context.get(
        "fee_basis_lifecycle_entry_trade_ids", []
    )
    if isinstance(prior_lifecycle_ids, (list, tuple, set)):
        for lifecycle_id in prior_lifecycle_ids:
            try:
                parsed_id = int(lifecycle_id)
                if parsed_id > 0:
                    lifecycle_ids.add(parsed_id)
            except (TypeError, ValueError, OverflowError):
                continue
    if position_lifecycle_entry_id is not None and position_lifecycle_entry_id > 0:
        lifecycle_ids.add(position_lifecycle_entry_id)
    if position_lifecycle_entry_id is None or position_flipped:
        lifecycle_ids.add(int(trade.id))
    if lifecycle_ids:
        trade_context["fee_basis_lifecycle_entry_trade_ids"] = sorted(lifecycle_ids)
        trade.reason = json.dumps(trade_context, default=str)
    trade.filled_quantity = new_filled
    trade.remaining_quantity = max(0.0, trade.requested_quantity - new_filled)
    trade.average_fill_price = Decimal(str(fill_price))
    trade.notional = Decimal(str(new_filled)) * Decimal(str(fill_price))
    return realized


async def _release_unneeded_order_reserve(db, trade: Trade) -> Decimal:
    """Release only capital no longer backing a terminal customer order.

    The amount originally reserved is persisted on the Trade. This avoids reconstructing
    reserve state from requested price and prevents partial fills from losing collateral.
    A small slippage buffer is reserved before submission; if a terminal fill still costs
    more than the stored reserve, the function attempts to top up the reserve from the
    customer's available balance and opens a critical incident if that cannot be done.
    """
    if trade.customer_id is None or not settings.customer_cash_only_trading:
        return Decimal("0")
    zero = Decimal("0")
    tolerance = Decimal("0.000000000001")
    reserved = max(zero, Decimal(str(trade.reserved_cash or 0)))
    if reserved <= zero:
        # Legacy rows did not persist the reserve; reconstruct only from the exact
        # decimal representation of the stored quantity and price fields.
        legacy = Decimal(str(trade.requested_quantity or 0)) * Decimal(str(trade.requested_price or 0))
        reserved = max(zero, legacy)
    filled_price = trade.average_fill_price or trade.requested_price or 0
    filled_cost = max(
        zero,
        Decimal(str(trade.filled_quantity or 0)) * Decimal(str(filled_price)),
    )
    if filled_cost > reserved + tolerance:
        deficit = filled_cost - reserved
        try:
            await reserve_trading(
                db, trade.customer_id, deficit,
                reference_id=f"trade:{trade.id}:reserve-deficit:{_qty_ref(trade.filled_quantity)}",
            )
            reserved += deficit
            trade.reserved_cash = reserved
            account_locked = (await db.execute(select(TradingAccount).where(
                TradingAccount.customer_id == trade.customer_id
            ).with_for_update())).scalar_one_or_none()
            if account_locked:
                account_locked.reserved_margin = max(
                    zero, Decimal(str(account_locked.reserved_margin or 0)) + deficit
                )
            await sync_wallet_from_ledger(db, trade.customer_id, "USDT")
        except ValueError as exc:
            trade.error = (str(trade.error or "") + " | RESERVE_DEFICIT: " + str(exc))[:4000]
            await open_incident(
                key=f"TRADE_RESERVE_DEFICIT:{trade.id}",
                severity="CRITICAL",
                category="LEDGER_RECONCILIATION",
                summary="Filled trade exceeded reserved customer cash",
                detail={
                    "trade_id": trade.id, "customer_id": trade.customer_id,
                    "reserved_cash": str(reserved), "filled_cost": str(filled_cost),
                    "deficit": str(deficit), "error": str(exc),
                },
                customer_id=trade.customer_id,
            )
            return Decimal("0")
    release = max(zero, reserved - filled_cost)
    if release <= zero:
        return Decimal("0")
    await release_trading(
        db, trade.customer_id, release,
        reference_id=f"trade:{trade.id}:order-reserve-release",
        full_allocation=(filled_cost == zero),
    )
    account_locked = (await db.execute(select(TradingAccount).where(
        TradingAccount.customer_id == trade.customer_id
    ).with_for_update())).scalar_one_or_none()
    if account_locked:
        account_locked.reserved_margin = max(
            zero, Decimal(str(account_locked.reserved_margin or 0)) - release
        )
    trade.reserved_cash = filled_cost
    await sync_wallet_from_ledger(db, trade.customer_id, "USDT")
    return release


async def mark_paper_equity(mark_prices: dict[str, float], customer_id: int | None = None):
    async with SessionLocal() as db:
        if customer_id is None:
            state = await _get_state_locked(db)
            q = select(Position).where(Position.customer_id.is_(None))
        else:
            account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer_id).with_for_update())).scalar_one_or_none()
            if not account:
                raise RiskBlocked("Customer trading account is unavailable")
            today = _today_utc()
            if account.daily_start_date != today:
                account.daily_start_date = today
                account.daily_start_equity = account.equity
            q = select(Position).where(Position.customer_id == customer_id)
        realized = 0.0
        unrealized = 0.0
        positions = (await db.execute(q)).scalars().all()
        for p in positions:
            if p.symbol in mark_prices and mark_prices[p.symbol] > 0:
                p.mark_price = mark_prices[p.symbol]
            p.unrealized_pnl = p.quantity * (p.mark_price - p.average_entry_price) if p.quantity and p.mark_price else 0.0
            realized += p.realized_pnl
            unrealized += p.unrealized_pnl
        if customer_id is None:
            state.realized_pnl = realized
            state.unrealized_pnl = unrealized
            state.equity = max(0.0, state.cash_equity + realized + unrealized)
            state.peak_equity = max(state.peak_equity, state.equity)
            await _ensure_daily_boundary(db, state)
            result = {"equity": state.equity, "realized_pnl": realized, "unrealized_pnl": unrealized,
                      "drawdown": (state.equity / state.peak_equity - 1 if state.peak_equity else 0.0)}
        else:
            account.realized_pnl = realized
            account.unrealized_pnl = unrealized
            account.equity = max(0.0, account.cash_equity + realized + unrealized)
            account.peak_equity = max(account.peak_equity, account.equity)
            result = {"equity": account.equity, "realized_pnl": realized, "unrealized_pnl": unrealized,
                      "drawdown": (account.equity / account.peak_equity - 1 if account.peak_equity else 0.0)}
        await db.commit()
        return result


def _paper_utc(value: Any) -> datetime:
    """Parse a persisted or provider bar timestamp as an aware UTC datetime."""
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("paper bar timestamp must be a datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _paper_hash_fraction(value: str) -> float:
    """Stable [0,1) draw used for reproducible, explicitly uncalibrated queue outcomes."""
    number = int(hashlib.sha256(value.encode("utf-8")).hexdigest()[:13], 16)
    return number / float(16 ** 13)


def _paper_timeframe_seconds(timeframe: str) -> int:
    values = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800,
              "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400}
    if timeframe not in values:
        raise RiskBlocked(f"Unsupported paper timeframe: {timeframe}")
    return values[timeframe]


async def advance_platform_paper_orders(
    df,
    *,
    exchange: str,
    symbol: str,
    timeframe: str,
    asset: str,
    market_context: dict[str, Any] | None = None,
) -> dict:
    """Advance platform paper orders once on a fresh completed bar, with persisted idempotency.

    Only explicitly verified CCXT spot base-asset volume contributes fill capacity. Other
    markets can age/cancel paper orders but cannot fill them using OTC or unknown volume.
    This model is a deterministic simulator, not an exchange matching engine.
    """
    calibrated_settings = configured_paper_execution_settings(settings)
    if df is None or len(df) < 2 or not {"open", "high", "low", "close", "volume"}.issubset(set(getattr(df, "columns", ()))):
        return {"status": "INSUFFICIENT_DATA", "orders_seen": 0, "fills": 0}
    try:
        bar_at = _paper_utc(df.index[-1])
        bar_seconds = _paper_timeframe_seconds(timeframe)
        now = utcnow()
        bar_close_at = bar_at + timedelta(seconds=bar_seconds)
        provenance = dict(getattr(df, "attrs", {}).get("data_provenance") or {})
        source = str(provenance.get("source") or "")
        # CCXT crypto timestamps are candle-open times and are checked against the
        # timeframe here. Yahoo/OANDA adapters already exclude incomplete candles in
        # their source-specific parsers, including OANDA's non-midnight daily sessions.
        if source == "ccxt_ohlcv" and bar_close_at > now:
            return {"status": "BAR_NOT_COMPLETE", "bar_at": bar_at.isoformat(), "orders_seen": 0, "fills": 0}
        if bar_at > now or (now - bar_close_at).total_seconds() > max(60, bar_seconds * 2):
            return {"status": "STALE_BAR", "bar_at": bar_at.isoformat(), "orders_seen": 0, "fills": 0}
        data_sha256 = str(provenance.get("sha256") or "")
        fetched_at = _paper_utc(provenance.get("fetched_at_utc"))
        if (
            len(data_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in data_sha256.lower())
            or int(provenance.get("row_count") or 0) != len(df)
            or source not in {"ccxt_ohlcv", "yfinance", "oanda_v20_mid"}
            or (now - fetched_at).total_seconds() < -30
            or (now - fetched_at).total_seconds() > max(60, int(settings.stale_data_minutes) * 60)
        ):
            return {"status": "DATA_PROVENANCE_INVALID", "orders_seen": 0, "fills": 0}
        open_price = float(df["open"].iloc[-1])
        high_price = float(df["high"].iloc[-1])
        low_price = float(df["low"].iloc[-1])
        close_price = float(df["close"].iloc[-1])
        bar_volume = float(df["volume"].iloc[-1])
        if (
            not all(math.isfinite(value) and value > 0 for value in (open_price, high_price, low_price, close_price))
            or high_price < max(open_price, close_price, low_price)
            or low_price > min(open_price, close_price, high_price)
        ):
            return {"status": "INVALID_BAR_PRICE", "orders_seen": 0, "fills": 0}
        if not math.isfinite(bar_volume) or bar_volume < 0:
            bar_volume = 0.0
        returns = df["close"].astype(float).pct_change().replace([float("inf"), float("-inf")], float("nan")).dropna().tail(20)
        volatility = float(returns.std(ddof=0)) if len(returns) >= 2 else 0.0
        if not math.isfinite(volatility) or volatility < 0:
            volatility = 0.0
    except RiskBlocked:
        raise
    except (TypeError, ValueError, OverflowError, KeyError, AttributeError) as exc:
        return {"status": "DATA_PROVENANCE_INVALID", "reason": str(exc)[:200], "orders_seen": 0, "fills": 0}

    calibrated_context_valid = True
    if calibrated_settings is not None:
        try:
            context = dict(market_context or {})
            bid = float(context.get("bid"))
            ask = float(context.get("ask"))
            reference_price = float(context.get("reference_price"))
            spread_bps = float(context.get("spread_bps"))
            volatility_bps = float(context.get("recent_volatility_bps"))
            duration_ms = float(context.get("bar_duration_ms"))
            reported_quote_age = float(context.get("quote_age_seconds"))
            quote_at = _paper_utc(context.get("quote_timestamp_utc"))
            context_bar_at = _paper_utc(context.get("last_completed_bar_timestamp_utc"))
            quote_age = (now - quote_at).total_seconds()
            context_valid = (
                str(context.get("context_source") or "") == "server_ccxt_closed_spot_ohlcv_and_ticker"
                and str(context.get("market_type") or "").lower() == "spot"
                and str(context.get("exchange") or "").lower() == str(exchange).lower()
                and str(context.get("symbol") or "") == str(symbol)
                and all(math.isfinite(value) for value in (
                    bid, ask, reference_price, spread_bps, volatility_bps,
                    duration_ms, reported_quote_age, quote_age,
                ))
                and bid > 0 and ask >= bid and reference_price > 0
                and spread_bps >= 0 and volatility_bps >= 0
                and duration_ms == bar_seconds * 1000
                and -1.0 <= reported_quote_age <= 5.0
                and -1.0 <= quote_age <= 5.0
                and abs(reference_price - ((bid + ask) / 2.0)) <= max(1e-12, reference_price * 1e-9)
                and abs(spread_bps - ((ask - bid) / ((ask + bid) / 2.0) * 10_000.0)) <= 1e-6
                and context_bar_at == bar_at
                and str(context.get("ohlcv_sha256") or "").lower() == data_sha256.lower()
            )
        except (TypeError, ValueError, OverflowError, KeyError, AttributeError):
            context_valid = False
        calibrated_context_valid = context_valid

    volume_unit = str(provenance.get("volume_unit") or "unknown")
    verified_liquidity = bool(
        str(asset).lower() == "crypto"
        and source == "ccxt_ohlcv"
        and provenance.get("asset_class") == "crypto"
        and provenance.get("market_type") == "spot"
        and volume_unit == "base_asset"
        and provenance.get("volume_unit_verified") is True
    )
    bar_identity = "|".join((exchange.lower(), symbol, timeframe, bar_at.isoformat()))
    bar_key = hashlib.sha256(bar_identity.encode("utf-8")).hexdigest()
    participation_setting = (
        calibrated_settings["max_participation_rate"]
        if calibrated_settings is not None
        else settings.paper_max_bar_volume_participation
    )
    participation = min(1.0, max(0.0, float(participation_setting)))
    capacity = bar_volume * participation if verified_liquidity else 0.0
    queue_probability = min(1.0, max(0.0, float(settings.paper_queue_fill_probability)))
    rejection_probability = min(1.0, max(0.0, float(settings.paper_rejection_probability)))
    min_latency = max(1, int(settings.paper_fill_latency_bars))
    ttl_bars = max(1, int(settings.paper_order_ttl_bars))
    max_impact_bps = max(0.0, float(settings.paper_max_market_impact_bps))
    # Preserve invalid runtime values so the shared kernel can reject them;
    # clamping NaN to zero would silently turn a bad cost context into a fill.
    impact_coefficient = float(settings.paper_market_impact_coefficient)

    counts = {"attempts": 0, "fills": 0, "partial_fills": 0, "queue_misses": 0,
              "rejected": 0, "expired": 0, "waiting_for_liquidity": 0,
              "stop_triggers": 0, "take_profit_triggers": 0,
              "ambiguous_stop_priority": 0, "protective_exit_orders_created": 0}
    audit_events: list[dict] = []
    async with SessionLocal() as db:
        # The application kill switch stops all new simulated fills too; do not advance
        # orders or consume a bar budget while an operator has halted execution.
        state = await db.get(AppState, 1)
        if state is None or state.kill_switch:
            return {
                "status": "HALTED_KILL_SWITCH",
                "bar_at": bar_at.isoformat(),
                "orders_seen": 0,
                "fills": 0,
                "liquidity_verified": verified_liquidity,
            }
        pairs = (await db.execute(
            select(Trade, PaperOrderState)
            .join(PaperOrderState, PaperOrderState.trade_id == Trade.id)
            .where(
                Trade.customer_id.is_(None),
                Trade.mode == "PAPER",
                Trade.exchange == exchange,
                Trade.symbol == symbol,
                Trade.timeframe == timeframe,
                Trade.status.in_(("OPEN", "PARTIAL")),
                PaperOrderState.status.in_(("OPEN", "PARTIAL")),
            )
            .order_by(Trade.created_at, Trade.id)
            .with_for_update()
        )).all()
        active_exit_entry_ids: set[int] = set()
        for pending_trade, _pending_state in pairs:
            try:
                pending_meta = json.loads(pending_trade.reason or "{}")
                pending_exit = pending_meta.get("paper_exit_trigger") if isinstance(pending_meta, dict) else None
                if isinstance(pending_exit, dict) and str(pending_exit.get("entry_trade_id", "")).isdigit():
                    active_exit_entry_ids.add(int(pending_exit["entry_trade_id"]))
            except (TypeError, ValueError):
                continue
        # Freeze the entry-fill barrier for this bar. A take-profit may expire below
        # so the stop scan can run, but that must not allow later ordinary entries to
        # fill on the same OHLC bar after its protective barrier was active.
        active_exit_entry_ids_for_fill = frozenset(active_exit_entry_ids)
        # Even when no entry orders are pending, existing platform positions must
        # be checked for stop-loss/take-profit triggers on each new completed bar.
        bar_state = (await db.execute(
            select(PaperBarState).where(PaperBarState.bar_key == bar_key).with_for_update()
        )).scalar_one_or_none()
        if bar_state is None:
            bar_state = PaperBarState(
                bar_key=bar_key,
                exchange=exchange,
                symbol=symbol,
                timeframe=timeframe,
                bar_at=bar_at,
                asset_class=str(asset).lower(),
                data_source=source[:50],
                data_sha256=data_sha256,
                volume_unit=volume_unit[:30],
                bar_volume=bar_volume,
                capacity=capacity,
                consumed=0.0,
                close_price=close_price,
                return_volatility=volatility,
            )
            db.add(bar_state)
            await db.flush()
        elif (
            bar_state.data_source != source[:50]
            or bar_state.data_sha256 != data_sha256
            or bar_state.volume_unit != volume_unit[:30]
            or abs(float(bar_state.bar_volume or 0.0) - bar_volume) > 1e-12
            or abs(float(bar_state.close_price or 0.0) - close_price) > 1e-12
        ):
            # Never mix volume capacity from one payload with prices from another
            # payload for the same logical market bar.
            return {
                "status": "BAR_PROVENANCE_CONFLICT",
                "bar_at": bar_at.isoformat(),
                "orders_seen": 0,
                "fills": 0,
                "liquidity_verified": verified_liquidity,
            }
        elif calibrated_settings is not None:
            # Lower a stored bar cap when participation is reduced; never grow it mid-bar.
            bar_state.capacity = min(
                max(0.0, float(bar_state.capacity or 0.0)),
                max(0.0, float(capacity)),
            )

        # Inspect positions as they existed before this bar's simulated fills.
        # If an existing stop/target was touched, do not also execute ordinary
        # entries at the same bar close: OHLC cannot establish their intrabar order.
        preexisting_positions = (await db.execute(
            select(Position, Trade)
            .join(Trade, Trade.id == Position.entry_trade_id)
            .where(
                Position.customer_id.is_(None),
                Position.exchange == exchange,
                Position.symbol == symbol,
                Position.quantity != 0,
                Trade.mode == "PAPER",
                Trade.customer_id.is_(None),
            )
            .order_by(Position.id)
            .with_for_update()
        )).all()
        preexisting_position_entry_ids = {entry.id for _, entry in preexisting_positions}
        preexisting_protective_trigger = False
        for existing_position, existing_entry_trade in preexisting_positions:
            if existing_entry_trade.id in active_exit_entry_ids:
                continue
            existing_is_long = float(existing_position.quantity) > 0
            existing_stop = float(existing_entry_trade.stop_loss_price or 0.0)
            existing_target = float(existing_entry_trade.take_profit_price or 0.0)
            existing_stop_hit = (
                existing_stop > 0 and low_price <= existing_stop
                if existing_is_long else existing_stop > 0 and high_price >= existing_stop
            )
            existing_target_hit = (
                existing_target > 0 and high_price >= existing_target
                if existing_is_long else existing_target > 0 and low_price <= existing_target
            )
            if existing_stop_hit or existing_target_hit:
                preexisting_protective_trigger = True
                break

        for trade, order_state in pairs:
            # Missing/stale quote context must not consume an order bar, trigger TTL,
            # or fill. The verified closed OHLC bar is still scanned below for exits.
            if not calibrated_context_valid:
                continue
            if trade.status not in {"OPEN", "PARTIAL"} or order_state.status not in {"OPEN", "PARTIAL"}:
                continue
            try:
                submitted_at = _paper_utc(order_state.submitted_bar_at)
                previous_at = _paper_utc(order_state.last_processed_bar_at) if order_state.last_processed_bar_at else None
            except (TypeError, ValueError, OverflowError):
                trade.status = "FAILED"
                trade.error = "Paper simulator state contains an invalid timestamp"
                order_state.status = "FAILED"
                continue
            # An order never fills on its signal/submission bar, and a consumed bar can
            # never be advanced twice, even if the endpoint or worker retries.
            if bar_at <= submitted_at or (previous_at is not None and bar_at <= previous_at):
                continue
            prior_event = (await db.execute(
                select(PaperFillEvent.id).where(
                    PaperFillEvent.trade_id == trade.id, PaperFillEvent.bar_key == bar_key
                )
            )).first()
            if prior_event:
                order_state.last_processed_bar_at = bar_at
                continue

            counts["attempts"] += 1
            order_state.bars_elapsed = int(order_state.bars_elapsed or 0) + 1
            order_state.last_processed_bar_at = bar_at
            order_state.updated_at = now
            requested_remaining = max(
                0.0,
                float(trade.remaining_quantity or 0.0)
                if trade.remaining_quantity is not None
                else float(trade.requested_quantity or 0.0) - float(trade.filled_quantity or 0.0),
            )
            try:
                trade_metadata = json.loads(trade.reason or "{}")
                if not isinstance(trade_metadata, dict):
                    trade_metadata = {}
            except (TypeError, ValueError):
                trade_metadata = {}
            exit_trigger = trade_metadata.get("paper_exit_trigger")
            is_triggered_exit = isinstance(exit_trigger, dict)
            is_protective_stop_exit = is_triggered_exit and exit_trigger.get("trigger_type") == "STOP_LOSS"
            outcome = "WAIT_LATENCY"
            reason = "minimum completed-bar latency has not elapsed"
            fill_quantity = Decimal("0")
            fill_price = Decimal("0")
            fee_decimal = Decimal("0")
            slippage_bps = 0.0
            execution_model_record = None

            if (
                preexisting_protective_trigger or active_exit_entry_ids_for_fill
            ) and not is_triggered_exit:
                outcome = "WAIT_PROTECTIVE_TRIGGER"
                reason = (
                    "protective exit is pending or an existing position barrier was touched; ordinary entry fills deferred"
                )
            elif order_state.bars_elapsed >= min_latency:
                if not verified_liquidity or float(bar_state.capacity or 0.0) <= 0:
                    outcome = "WAIT_UNVERIFIED_LIQUIDITY" if not verified_liquidity else "WAIT_NO_CAPACITY"
                    reason = "verified crypto spot base-asset volume is required for a fill"
                    counts["waiting_for_liquidity"] += 1
                elif calibrated_settings is None and not is_triggered_exit and _paper_hash_fraction(f"{trade.client_order_id}|{bar_key}|REJECT") < rejection_probability:
                    outcome = "REJECTED"
                    reason = "deterministic rejection heuristic; not venue-calibrated"
                    trade.status = "REJECTED"
                    trade.error = reason
                    trade.remaining_quantity = 0.0
                    order_state.status = "REJECTED"
                    counts["rejected"] += 1
                elif calibrated_settings is None and _paper_hash_fraction(f"{trade.client_order_id}|{bar_key}|QUEUE") >= queue_probability:
                    outcome = "QUEUE_MISS"
                    reason = "deterministic queue-miss heuristic; not venue-calibrated"
                    counts["queue_misses"] += 1
                else:
                    available = max(
                        Decimal("0"),
                        Decimal(str(bar_state.capacity or 0.0)) - Decimal(str(bar_state.consumed or 0.0)),
                    )
                    fill_quantity = min(Decimal(str(requested_remaining)), available)
                    if fill_quantity <= Decimal("0.000000000001"):
                        outcome = "WAIT_AGGREGATE_CAP"
                        reason = "aggregate completed-bar participation capacity is exhausted"
                        fill_quantity = Decimal("0")
                        counts["waiting_for_liquidity"] += 1
                    else:
                        profile = PROFILES.get(str(asset).lower(), PROFILES["crypto"])
                        reference_price = close_price
                        if is_triggered_exit:
                            try:
                                level = float(exit_trigger["trigger_level"])
                                trigger_type = str(exit_trigger.get("trigger_type") or "")
                                if not math.isfinite(level) or level <= 0:
                                    raise ValueError("invalid persisted protective trigger level")
                                if trigger_type == "STOP_LOSS":
                                    reference_price = min(level, open_price) if trade.side == "sell" else max(level, open_price)
                                elif trigger_type == "TAKE_PROFIT":
                                    reference_price = level
                                else:
                                    raise ValueError("unknown protective exit trigger type")
                            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                                outcome = "INVALID_EXIT_CONTEXT"
                                reason = str(exc)[:200]
                                fill_quantity = Decimal("0")
                                reference_price = close_price

                        execution_model_record = None
                        calibrated_result = None
                        if outcome != "INVALID_EXIT_CONTEXT" and calibrated_settings is not None:
                            try:
                                supplied_context = dict(market_context or {})
                                if (
                                    str(supplied_context.get("market_type") or "").lower() != "spot"
                                    or str(supplied_context.get("exchange") or "").lower() != str(exchange).lower()
                                    or str(supplied_context.get("symbol") or "") != str(symbol)
                                ):
                                    raise PaperExecutionModelError(
                                        "fresh server market context does not match the active spot market"
                                    )
                                model_context = {
                                    "exchange": str(exchange).lower(),
                                    "symbol": str(symbol),
                                    "market_type": "spot",
                                    "tradable_volume_units": bar_volume,
                                    "spread_bps": supplied_context.get("spread_bps"),
                                    "recent_volatility_bps": supplied_context.get("recent_volatility_bps"),
                                    "bar_duration_ms": supplied_context.get("bar_duration_ms"),
                                }
                                model_reference_price = (
                                    supplied_context.get("reference_price")
                                    if not is_triggered_exit
                                    else reference_price
                                )
                                calibrated_result = estimate_paper_fill(
                                    order_key=f"{trade.client_order_id}|{bar_key}",
                                    side=str(trade.side).lower(),
                                    requested_quantity=str(requested_remaining),
                                    reference_price=model_reference_price,
                                    market_context=model_context,
                                    available_capacity_units=str(available),
                                    allow_simulated_rejection=not is_triggered_exit,
                                    **calibrated_settings,
                                )
                            except (PaperExecutionModelError, TypeError, ValueError, OverflowError) as exc:
                                outcome = "INVALID_EXECUTION_COST_CONTEXT"
                                reason = str(exc)[:200]
                                fill_quantity = Decimal("0")
                            else:
                                execution_model_record = {
                                    key: calibrated_result.get(key)
                                    for key in (
                                        "model", "execution_cost_model_version", "evidence_source",
                                        "evidence_id", "order_key_sha256", "model_status",
                                        "simulated_latency_ms", "rejection_draw", "latency_quantile_draw",
                                        "market_impact_bps", "latency_impact_bps",
                                        "total_slippage_bps", "realized_participation_rate",
                                        "validation_grade", "filled_quantity", "cancelled_quantity",
                                        "full_fill", "simulated_rejection", "rejection_applied",
                                    )
                                    if key in calibrated_result
                                }
                                if is_triggered_exit:
                                    deferred_quantity = Decimal(str(calibrated_result.get("cancelled_quantity") or "0"))
                                    execution_model_record["deferred_quantity"] = str(deferred_quantity)
                                    execution_model_record["cancelled_quantity"] = "0"
                                    execution_model_record["full_fill"] = deferred_quantity == 0
                                    execution_model_record["rejection_applied"] = False
                                if calibrated_result.get("simulated_rejection"):
                                    outcome = "REJECTED"
                                    reason = "SHA-pinned calibrated paper model simulated venue rejection"
                                    trade.status = "REJECTED"
                                    trade.error = reason
                                    trade.remaining_quantity = 0.0
                                    order_state.status = "REJECTED"
                                    counts["rejected"] += 1
                                    fill_quantity = Decimal("0")
                                else:
                                    fill_quantity = Decimal(str(calibrated_result["filled_quantity"]))
                                    fill_price = Decimal(str(calibrated_result["fill_price"]))
                                    slippage_bps = float(calibrated_result["total_slippage_bps"])
                                    reason = "fill priced by SHA-pinned calibrated paper execution model"

                        if calibrated_settings is None and outcome != "INVALID_EXIT_CONTEXT":
                            participation_rate = min(
                                1.0,
                                max(0.0, float(fill_quantity) / max(bar_volume, 1e-18)),
                            )
                            try:
                                impact = market_impact_bps(
                                    volatility_bps=volatility * 10_000.0,
                                    participation_rate=participation_rate,
                                    impact_coefficient=impact_coefficient,
                                    max_market_impact_bps=max_impact_bps,
                                )
                            except ValueError as exc:
                                outcome = "INVALID_EXECUTION_COST_CONTEXT"
                                reason = str(exc)[:200]
                                fill_quantity = Decimal("0")
                                impact = 0.0
                            profile_slippage = max(0.0, float(profile.slippage_bps) + impact)
                            slippage_bps = profile_slippage
                        if outcome in {"INVALID_EXIT_CONTEXT", "INVALID_EXECUTION_COST_CONTEXT", "REJECTED"}:
                            fill_price = Decimal("0")
                            fill_quantity = Decimal("0")
                        elif calibrated_result is not None:
                            if fill_price <= 0:
                                outcome = "INVALID_FILL_PRICE"
                                reason = "calibrated paper model produced a non-positive fill price"
                                fill_quantity = Decimal("0")
                        else:
                            price_multiplier = (
                                1.0 + slippage_bps / 10_000.0
                                if trade.side == "buy" else 1.0 - slippage_bps / 10_000.0
                            )
                            fill_price = Decimal(str(reference_price * price_multiplier))
                            if fill_price <= 0:
                                outcome = "INVALID_FILL_PRICE"
                                reason = "adverse cost model produced a non-positive fill price"
                                fill_quantity = Decimal("0")

                        if fill_quantity > 0 and fill_price > 0:
                            old_filled = Decimal(str(trade.filled_quantity or 0.0))
                            old_average = Decimal(str(trade.average_fill_price or 0.0))
                            new_filled = old_filled + fill_quantity
                            fee_decimal = (
                                fill_quantity * fill_price * Decimal(str(profile.taker_bps))
                                / Decimal("10000")
                            )
                            await _apply_fill_to_position(
                                db, trade, float(new_filled), float(fill_price),
                                current_fill_fee=fee_decimal,
                                current_fill_fee_verified=True,
                            )
                            weighted_average = (
                                (old_filled * old_average + fill_quantity * fill_price) / new_filled
                                if new_filled > 0 else fill_price
                            )
                            trade.filled_quantity = float(new_filled)
                            trade.remaining_quantity = max(
                                0.0, float(Decimal(str(trade.requested_quantity or 0.0)) - new_filled)
                            )
                            trade.average_fill_price = float(weighted_average)
                            trade.notional = float(new_filled * weighted_average)
                            trade.fee = float(Decimal(str(trade.fee or 0.0)) + fee_decimal)
                            state = await _get_state_locked(db)
                            state.cash_equity = max(0.0, float(state.cash_equity or 0.0) - float(fee_decimal))
                            bar_state.consumed = float(Decimal(str(bar_state.consumed or 0.0)) + fill_quantity)
                            remaining_after = Decimal(str(trade.remaining_quantity or 0.0))
                            counts["fills"] += 1
                            cancelled_remainder = (
                                calibrated_result is not None
                                and not is_triggered_exit
                                and Decimal(str(calibrated_result.get("cancelled_quantity") or "0")) > 0
                            )
                            if remaining_after <= Decimal("0.000000000001"):
                                trade.remaining_quantity = 0.0
                                trade.status = "FILLED"
                                order_state.status = "FILLED"
                                outcome = "FILLED"
                                if calibrated_result is None:
                                    reason = "completed-bar fill; costs are unvalidated heuristics"
                                else:
                                    reason = "completed-bar fill using SHA-pinned calibrated paper model"
                            elif cancelled_remainder:
                                trade.remaining_quantity = 0.0
                                trade.status = "CANCELED"
                                order_state.status = "CANCELED"
                                outcome = "PARTIAL_FILL_REMAINDER_CANCELED"
                                reason = "calibrated model capped the fill and canceled the unfilled remainder"
                                counts["partial_fills"] += 1
                            else:
                                trade.status = "PARTIAL"
                                order_state.status = "PARTIAL"
                                outcome = "PARTIAL_FILL"
                                reason = "partial fill bounded by aggregate verified bar-volume participation"
                                counts["partial_fills"] += 1
                            audit_events.append({
                                "trade_id": trade.id, "symbol": trade.symbol, "exchange": trade.exchange,
                                "bar_at": bar_at.isoformat(), "quantity": str(fill_quantity),
                                "fill_price": str(fill_price), "fee": str(fee_decimal),
                                "slippage_bps": round(slippage_bps, 6), "outcome": outcome,
                                "execution_model": execution_model_record,
                            })

            # TTL counts only fresh completed bars after submission, including bars with
            # no trusted liquidity. Preserve a partial-fill record but cancel any remainder.
            if (
                trade.status in {"OPEN", "PARTIAL"}
                and order_state.bars_elapsed >= ttl_bars
                and not is_protective_stop_exit
            ):
                trade.status = "CANCELED"
                trade.remaining_quantity = 0.0
                order_state.status = "CANCELED"
                if outcome == "PARTIAL_FILL":
                    outcome = "PARTIAL_FILL_TTL_CANCELED"
                    reason += "; remaining quantity canceled at TTL"
                else:
                    outcome = "CANCELED_TTL"
                    reason = f"{reason}; order TTL exhausted"
                counts["expired"] += 1
                # A take-profit order that reaches TTL is no longer an active
                # position barrier. Let the same completed bar's protective scan
                # evaluate a stop-loss breach instead of suppressing it for one bar.
                if is_triggered_exit and not is_protective_stop_exit:
                    entry_trade_id = exit_trigger.get("entry_trade_id")
                    if isinstance(entry_trade_id, int) and not isinstance(entry_trade_id, bool):
                        active_exit_entry_ids.discard(entry_trade_id)
                    elif isinstance(entry_trade_id, str) and entry_trade_id.isdigit():
                        active_exit_entry_ids.discard(int(entry_trade_id))

            trade.updated_at = now
            event = PaperFillEvent(
                trade_id=trade.id,
                bar_key=bar_key,
                outcome=outcome,
                attempted_quantity=requested_remaining,
                filled_quantity=float(fill_quantity),
                fill_price=float(fill_price),
                fee=float(fee_decimal),
                slippage_bps=float(slippage_bps),
                reason=(
                    reason + (
                        "; execution_model=" + json.dumps(execution_model_record, sort_keys=True, separators=(",", ":"))
                        if "execution_model_record" in locals() and execution_model_record else ""
                    )
                )[:1000],
            )
            db.add(event)
            audit_events.append({
                "trade_id": trade.id, "symbol": trade.symbol, "bar_at": bar_at.isoformat(),
                "outcome": outcome, "filled_quantity": str(fill_quantity), "reason": reason[:200],
            })
        # Conservative protective-exit handling: stop-loss wins when a bar crosses
        # both stop and target. A triggered exit becomes a persisted order and cannot fill
        # on the bar that triggered it; verified liquidity is still required on later bars.
        # Protective stops must be evaluated for already-open positions even when
        # another order filled on this bar. Otherwise unrelated fills can suppress
        # a stop trigger. Any generated exit remains OPEN and can fill only on a later bar.
        positions = (await db.execute(
            select(Position, Trade)
            .join(Trade, Trade.id == Position.entry_trade_id)
            .where(
                Position.customer_id.is_(None),
                Position.exchange == exchange,
                Position.symbol == symbol,
                Position.quantity != 0,
                Trade.mode == "PAPER",
                Trade.customer_id.is_(None),
            )
            .order_by(Position.id)
            .with_for_update()
        )).all()
        for position, entry_trade in positions:
            # Do not use this candle's earlier high/low to trigger a position first filled at its close.
            if entry_trade.id not in preexisting_position_entry_ids:
                continue
            if entry_trade.id in active_exit_entry_ids:
                continue
            long_position = float(position.quantity) > 0
            stop_level = float(entry_trade.stop_loss_price or 0.0)
            target_level = float(entry_trade.take_profit_price or 0.0)
            stop_hit = (
                stop_level > 0 and low_price <= stop_level
                if long_position else stop_level > 0 and high_price >= stop_level
            )
            target_hit = (
                target_level > 0 and high_price >= target_level
                if long_position else target_level > 0 and low_price <= target_level
            )
            if not stop_hit and not target_hit:
                continue
            trigger_type = "STOP_LOSS" if stop_hit else "TAKE_PROFIT"
            trigger_level = stop_level if stop_hit else target_level
            ambiguous = bool(stop_hit and target_hit)
            exit_side = "sell" if long_position else "buy"
            exit_quantity = abs(float(position.quantity))
            signal_id = f"paper-exit-{entry_trade.id}-{bar_key}-{trigger_type.lower()}"
            client_id = "paper-exit-" + hashlib.sha256(signal_id.encode("utf-8")).hexdigest()[:40]
            existing_exit = (await db.execute(
                select(Trade.id).where(
                    (Trade.signal_id == signal_id) | (Trade.client_order_id == client_id)
                )
            )).first()
            if existing_exit:
                continue
            exit_meta = {
                "paper_exit_trigger": {
                    "entry_trade_id": entry_trade.id,
                    "trigger_type": trigger_type,
                    "trigger_level": trigger_level,
                    "triggered_bar_at": bar_at.isoformat(),
                    "ambiguous_bar": ambiguous,
                },
                "exit_reason": "protective_stop" if trigger_type == "STOP_LOSS" else "take_profit",
            }
            exit_trade = Trade(
                signal_id=signal_id,
                client_order_id=client_id,
                exchange=exchange,
                symbol=symbol,
                timeframe=timeframe,
                side=exit_side,
                quantity=exit_quantity,
                requested_quantity=exit_quantity,
                filled_quantity=0.0,
                remaining_quantity=exit_quantity,
                requested_price=trigger_level,
                average_fill_price=0.0,
                fee=0.0,
                notional=0.0,
                mode="PAPER",
                status="OPEN",
                reason=json.dumps(exit_meta, separators=(",", ":"), sort_keys=True),
                error="",
                stop_loss_price=0.0,
                take_profit_price=0.0,
            )
            db.add(exit_trade)
            await db.flush()
            db.add(PaperOrderState(
                trade_id=exit_trade.id,
                exchange=exchange,
                symbol=symbol,
                timeframe=timeframe,
                submitted_bar_at=bar_at,
                last_processed_bar_at=None,
                bars_elapsed=0,
                status="OPEN",
            ))
            reason = (
                "stop-loss triggered; stop takes precedence over target touched on same bar"
                if ambiguous and trigger_type == "STOP_LOSS"
                else ("protective stop-loss triggered" if trigger_type == "STOP_LOSS" else "take-profit target triggered")
            )
            db.add(PaperFillEvent(
                trade_id=exit_trade.id,
                bar_key=bar_key,
                outcome="STOP_TRIGGERED" if trigger_type == "STOP_LOSS" else "TAKE_PROFIT_TRIGGERED",
                attempted_quantity=exit_quantity,
                filled_quantity=0.0,
                fill_price=0.0,
                fee=0.0,
                slippage_bps=0.0,
                reason=(reason + "; eligible for fill on later completed bars only")[:1000],
            ))
            counts["stop_triggers" if trigger_type == "STOP_LOSS" else "take_profit_triggers"] += 1
            counts["ambiguous_stop_priority"] += int(ambiguous)
            counts["protective_exit_orders_created"] += 1
            audit_events.append({
                "trade_id": exit_trade.id,
                "entry_trade_id": entry_trade.id,
                "symbol": symbol,
                "bar_at": bar_at.isoformat(),
                "outcome": trigger_type + "_TRIGGERED",
                "trigger_level": trigger_level,
                "ambiguous_bar": ambiguous,
                "reason": reason,
            })
        await db.commit()

    # Mark cash/equity immediately after a committed fill so downstream signal errors
    # cannot leave the displayed portfolio stale after position mutations.
    equity_state = await mark_paper_equity({symbol: close_price}) if counts["fills"] else None
    for item in audit_events:
        await audit("PAPER_FILL_EVENT", item, actor_id="paper-simulator")
    return {
        "status": "PROCESSED" if calibrated_context_valid else "WAITING_FOR_EXECUTION_CONTEXT",
        "bar_at": bar_at.isoformat(),
        "bar_key": bar_key,
        "orders_seen": len(pairs),
        "attempts": counts["attempts"],
        "fills": counts["fills"],
        "partial_fills": counts["partial_fills"],
        "queue_misses": counts["queue_misses"],
        "rejected": counts["rejected"],
        "expired": counts["expired"],
        "waiting_for_liquidity": counts["waiting_for_liquidity"],
        "stop_triggers": counts["stop_triggers"],
        "take_profit_triggers": counts["take_profit_triggers"],
        "ambiguous_stop_priority": counts["ambiguous_stop_priority"],
        "protective_exit_orders_created": counts["protective_exit_orders_created"],
        "protective_exit_orders_pending": len(active_exit_entry_ids) + counts["protective_exit_orders_created"],
        "liquidity_verified": verified_liquidity,
        "calibration_status": "UNVALIDATED_HEURISTIC",
        "equity": equity_state,
    }


async def execute_signal(symbol: str, side: str, quantity: float, price: float, signal: dict[str, Any],
                         exchange: str, timeframe: str, signal_timestamp: str, force_paper: bool = False,
                         stop_loss_price: float | None = None, take_profit_price: float | None = None,
                         strategy: str = "lightgbm-wf-v1", asset: str = "crypto", demo_forex: bool = False,
                         customer_id: int | None = None):
    signal = dict(signal or {})
    signal.setdefault("strategy", strategy)
    signal.setdefault("asset", asset)
    if side not in {"buy", "sell"}:
        raise RiskBlocked("Invalid order side")
    lock = await symbol_lock(symbol)
    async with lock:
        async with SessionLocal() as db:
            s = await _get_state_locked(db)
            account = None
            if customer_id is not None:
                account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer_id).with_for_update())).scalar_one_or_none()
                # HALTED accounts are let through this early gate on purpose: risk_gate() (called
                # unconditionally below) is the authority that blocks every HALTED order except a
                # capped reduce-only exit, so a customer is never trapped in the position that
                # tripped the circuit breaker. Any other non-ACTIVE status is still rejected here.
                if not account or account.status not in {"ACTIVE", "HALTED"}:
                    raise RiskBlocked("Customer trading account is not active")
            if s.kill_switch:
                raise RiskBlocked("Kill switch is active")
            crypto_live = bool(s.live_enabled and settings.live_trading_enabled and not settings.paper_trading and not force_paper and asset == "crypto")
            forex_demo = bool(asset in {"forex", "commodity"} and demo_forex and s.forex_demo_enabled and settings.oanda_practice and not force_paper)
            # OANDA is permanently demo/practice-only in AtlasRisk. Never derive live authority
            # from a configuration flag, and never allow a customer OANDA credential to become
            # a live execution path.
            forex_live = False
            if asset in {"forex", "commodity"} and not forex_demo and not force_paper:
                raise RiskBlocked("OANDA is demo/backtesting-only in AtlasRisk; live Forex/commodity execution is disabled")
            live = crypto_live or forex_demo
            if customer_paper_execution_blocked(customer_id, force_paper or not live):
                raise RiskBlocked("Customer paper execution requires an isolated simulation ledger")
            if live and customer_id is not None:
                mixed_positions = (await db.execute(
                    select(Position, Trade.mode).outerjoin(Trade, Trade.id == Position.entry_trade_id).where(
                        Position.customer_id == customer_id,
                        Position.quantity != 0,
                    )
                )).all()
                if any(str(mode_value or "").upper() != "LIVE" for _, mode_value in mixed_positions):
                    raise RiskBlocked("Customer has non-live or legacy positions; reconcile them before live execution")
            if crypto_live and settings.broker_sandbox:
                raise RiskBlocked("Live crypto trading cannot run while broker sandbox mode is enabled")
            if asset in {"forex", "commodity"} and demo_forex and not forex_demo:
                raise RiskBlocked("Forex demo mode is not enabled or OANDA practice mode is not configured")
            if asset in {"forex", "commodity"} and forex_live and settings.oanda_practice:
                raise RiskBlocked("OANDA practice mode is enabled; live Forex is locked")
            mode = "FOREX_DEMO" if forex_demo else ("LIVE" if live else "PAPER")
            paper_submission_bar_at = None
            if mode == "PAPER":
                # Only the server-side /api/paper/step route can submit a platform paper order.
                # Direct calls without an identity-bound market-data context remain blocked.
                paper_context = signal.get("_paper_execution_context")
                if not isinstance(paper_context, dict):
                    raise RiskBlocked(
                        "Platform paper execution requires bar-driven paper simulator context; "
                        "immediate full-fill paper execution is disabled."
                    )
                provenance = paper_context.get("data_provenance")
                if not isinstance(provenance, dict):
                    raise RiskBlocked("Paper execution requires market-data provenance")
                data_sha = str(provenance.get("sha256") or "").lower()
                if str(asset).lower() != "crypto":
                    raise RiskBlocked(
                        "Platform paper order execution is currently limited to verified crypto spot data; "
                        "FX/commodity paper fills require a separate venue-specific execution model"
                    )
                if (
                    paper_context.get("symbol") != symbol
                    or paper_context.get("exchange") != exchange
                    or paper_context.get("timeframe") != timeframe
                    or str(paper_context.get("asset") or "").lower() != "crypto"
                    or str(provenance.get("source") or "") != "ccxt_ohlcv"
                    or provenance.get("symbol") != symbol
                    or provenance.get("exchange") != exchange
                    or provenance.get("timeframe") != timeframe
                    or provenance.get("asset_class") != "crypto"
                    or provenance.get("market_type") != "spot"
                    or provenance.get("volume_unit") != "base_asset"
                    or provenance.get("volume_unit_verified") is not True
                    or len(data_sha) != 64
                    or any(ch not in "0123456789abcdef" for ch in data_sha)
                    or int(provenance.get("row_count") or 0) < 2
                ):
                    raise RiskBlocked(
                        "Paper order requires matching provenance from a verified CCXT crypto spot market "
                        "with base-asset volume; derivative/unknown volume is not executable liquidity"
                    )
                try:
                    paper_submission_bar_at = _paper_utc(paper_context.get("bar_timestamp"))
                    provenance_fetched_at = _paper_utc(provenance.get("fetched_at_utc"))
                    bar_close_at = paper_submission_bar_at + timedelta(seconds=_paper_timeframe_seconds(timeframe))
                except (TypeError, ValueError, OverflowError, RiskBlocked) as exc:
                    raise RiskBlocked("Paper execution requires a valid completed bar timestamp") from exc
                now_utc = utcnow()
                if (
                    (str(provenance.get("source") or "") == "ccxt_ohlcv" and bar_close_at > now_utc)
                    or paper_submission_bar_at > now_utc
                    or (now_utc - bar_close_at).total_seconds() > max(60, _paper_timeframe_seconds(timeframe) * 2)
                    or (now_utc - provenance_fetched_at).total_seconds() < -30
                    or (now_utc - provenance_fetched_at).total_seconds() > max(60, int(settings.stale_data_minutes) * 60)
                ):
                    raise RiskBlocked("Paper execution market bar or provenance is stale/incomplete")
                conflicting_active_modes = (await db.execute(
                    select(Trade.mode).where(
                        Trade.customer_id.is_(None),
                        Trade.exchange == exchange,
                        Trade.symbol == symbol,
                        Trade.mode != "PAPER",
                        Trade.status.in_(("PENDING", "OPEN", "PARTIAL", "SUBMITTING")),
                    ).with_for_update()
                )).scalars().all()
                if conflicting_active_modes:
                    raise RiskBlocked(
                        "A non-paper order is active for this instrument; paper/live execution modes cannot overlap"
                    )
                active_timeframes = (await db.execute(
                    select(PaperOrderState.timeframe)
                    .join(Trade, Trade.id == PaperOrderState.trade_id)
                    .where(
                        Trade.customer_id.is_(None),
                        Trade.mode == "PAPER",
                        Trade.exchange == exchange,
                        Trade.symbol == symbol,
                        Trade.status.in_(("OPEN", "PARTIAL")),
                        PaperOrderState.status.in_(("OPEN", "PARTIAL")),
                    )
                    .with_for_update()
                )).scalars().all()
                if any(value != timeframe for value in active_timeframes):
                    raise RiskBlocked(
                        "Only one active paper timeframe per instrument is supported; "
                        "finish/cancel its existing orders before switching timeframes"
                    )
                conflicting_position_modes = (await db.execute(
                    select(Trade.mode)
                    .join(Position, Position.entry_trade_id == Trade.id)
                    .where(
                        Position.customer_id.is_(None),
                        Position.exchange == exchange,
                        Position.symbol == symbol,
                        Position.quantity != 0,
                        Trade.customer_id.is_(None),
                        Trade.mode != "PAPER",
                    )
                    .with_for_update()
                )).scalars().all()
                if conflicting_position_modes:
                    raise RiskBlocked(
                        "A non-paper position is open for this instrument; reconcile it before paper execution"
                    )
                position_timeframes = (await db.execute(
                    select(Trade.timeframe)
                    .join(Position, Position.entry_trade_id == Trade.id)
                    .where(
                        Position.customer_id.is_(None),
                        Position.exchange == exchange,
                        Position.symbol == symbol,
                        Position.quantity != 0,
                        Trade.customer_id.is_(None),
                        Trade.mode == "PAPER",
                    )
                    .with_for_update()
                )).scalars().all()
                if any(value != timeframe for value in position_timeframes):
                    raise RiskBlocked(
                        "Only one active paper timeframe per instrument is supported while a position is open"
                    )
            trading_account_id = account.id if account is not None else None
            risk_equity = float(account.equity if account is not None else s.equity)

        base_scope = f"{strategy}:customer:{customer_id if customer_id is not None else 'platform'}"
        execution_instance = str(signal.get("request_id") or signal.get("idempotency_key") or signal.get("bot_id") or signal.get("executor_id") or "").strip()
        signal_scope = f"{base_scope}:{execution_instance}" if execution_instance else base_scope
        signal_id = make_signal_id(exchange, symbol, timeframe, signal_timestamp, side, signal_scope)
        cid = client_order_id(signal_id)

        # In live mode, the exchange quote is authoritative. Never trust a client-supplied price for risk sizing.
        broker = None
        quote = price
        spread_bps = None
        if live:
            # Customer live trading requires a verified isolated exchange/subaccount adapter.
            # Customer crypto execution must resolve only the customer's verified venue mapping.
            # Never fall back to platform-wide exchange credentials for a customer order.
            if customer_id is not None and asset in {"forex", "commodity"}:
                # Never fall back to platform OANDA credentials for a customer order.
                # Customer Forex/commodity execution needs its own verified account mapping.
                raise RiskBlocked("Customer Forex/commodity execution requires a verified customer-specific OANDA account")
            elif asset in {"forex", "commodity"}:
                if not forex_demo:
                    raise RiskBlocked("OANDA live execution is disabled; use the demo/backtesting path")
                if not settings.oanda_account_id or not settings.oanda_api_token or not settings.oanda_practice:
                    raise RiskBlocked("OANDA practice credentials are not configured")
                broker = OandaBroker(OandaConfig(
                    settings.oanda_account_id, settings.oanda_api_token, True,
                    settings.oanda_timeout_seconds,
                ))
            elif customer_id is not None:
                if exchange.lower() != "binance":
                    raise RiskBlocked("Customer live crypto trading requires a verified isolated exchange/subaccount adapter")
                async with SessionLocal() as credential_db:
                    from .db import CustomerBinanceAccount
                    customer_binance = (await credential_db.execute(
                        select(CustomerBinanceAccount).where(
                            CustomerBinanceAccount.customer_id == customer_id
                        )
                    )).scalar_one_or_none()
                try:
                    broker = build_customer_binance_broker(
                        customer_binance,
                        timeout_ms=settings.exchange_timeout_ms,
                        sandbox=settings.broker_sandbox,
                    )
                except CustomerBinanceExecutionError as exc:
                    raise RiskBlocked(str(exc)) from exc
            else:
                broker = Broker.get(BrokerConfig(
                    exchange_id=exchange, api_key=settings.exchange_api_key,
                    api_secret=settings.exchange_api_secret, password=settings.exchange_password,
                    sandbox=settings.broker_sandbox, market_type=settings.default_market_type,
                    timeout_ms=settings.exchange_timeout_ms,
                ))
            try:
                ticker = await asyncio.to_thread(broker.ticker, symbol)
            except Exception as exc:
                consume_alert = getattr(broker, "consume_market_data_circuit_alert", None)
                if callable(consume_alert) and consume_alert():
                    try:
                        await open_incident(
                            key=f"MARKET_DATA_CIRCUIT_OPEN:{str(exchange).lower()}",
                            severity="HIGH",
                            category="MARKET_DATA",
                            summary="Repeated exchange quote failures opened the market-data circuit",
                            detail={
                                "exchange": str(exchange).lower(),
                                "symbol": symbol,
                                "error_type": type(exc).__name__,
                            },
                            customer_id=customer_id,
                        )
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "market_data_circuit_incident_write_failed exchange=%s symbol=%s",
                            exchange, symbol, exc_info=True,
                        )
                raise RiskBlocked("Live market data unavailable; order submission blocked") from exc
            bid = float(ticker.get("bid") or 0)
            ask = float(ticker.get("ask") or 0)
            quote = float(ask if side == "buy" and ask > 0 else
                          bid if side == "sell" and bid > 0 else ticker.get("last") or 0)
            if quote <= 0:
                raise RiskBlocked("Broker returned no usable market price")
            spread_bps = None
            if bid > 0 and ask > 0 and ask >= bid:
                mid = (ask + bid) / 2.0
                spread_bps = ((ask - bid) / mid) * 10_000 if mid > 0 else None
            elif live:
                raise RiskBlocked("Broker did not return a usable bid/ask spread for live execution")
            if (
                not math.isfinite(float(settings.max_slippage_bps))
                or float(settings.max_slippage_bps) < 0.0
            ):
                raise RiskBlocked("Live slippage limit configuration is invalid")
            if price > 0:
                slip = abs(quote / price - 1) * 10_000
                if not math.isfinite(slip) or slip > settings.max_slippage_bps:
                    raise RiskBlocked("Requested reference price is too far from live market")

        if live and settings.require_protective_stop_for_live:
            if not stop_loss_price:
                raise RiskBlocked("Live orders require an explicit protective stop price")
            stop_loss_price = float(stop_loss_price)
            if (side == "buy" and stop_loss_price >= quote) or (side == "sell" and stop_loss_price <= quote):
                raise RiskBlocked("Protective stop is on the wrong side of the market")
            if take_profit_price is not None:
                tp = float(take_profit_price)
                if (side == "buy" and tp <= quote) or (side == "sell" and tp >= quote):
                    raise RiskBlocked("Take-profit is on the wrong side of the market")
            if broker is not None and not await asyncio.to_thread(broker.supports_feature, symbol, "stopLoss"):
                raise RiskBlocked("Exchange does not support the required attached stopLoss feature for this symbol")
            if take_profit_price is not None and not await asyncio.to_thread(broker.supports_feature, symbol, "takeProfit"):
                raise RiskBlocked("Exchange does not support the requested attached takeProfit feature for this symbol")

        if live and asset in {"forex", "commodity"} and broker is not None:
            try:
                symbol = symbol.strip().upper().replace("/", "_").replace("-", "_")
                quantity = await asyncio.to_thread(broker.validate_order_units, symbol, quantity)
                info = await asyncio.to_thread(broker.market_info, symbol)
                if not bool(info.get("name")):
                    raise RiskBlocked("OANDA instrument is not tradeable for this account")
            except Exception as exc:
                raise RiskBlocked(str(exc)) from exc
        governor = evaluate_trade(side=side, price=quote, quantity=quantity, live=live, stop_loss_price=stop_loss_price, take_profit_price=take_profit_price, signal=signal or {}, spread_bps=spread_bps, max_spread_bps=settings.max_spread_bps, equity=risk_equity, risk_per_trade=settings.risk_per_trade, risk_tolerance=bounded_risk_tolerance(settings.discipline_risk_tolerance))
        if governor.action != "ALLOW":
            raise RiskBlocked("Risk Governor blocked order: " + ",".join(governor.reasons))
        await risk_gate(symbol, quote, quantity, live=live, signal_timestamp=signal_timestamp, side=side, customer_id=customer_id, stop_loss_price=stop_loss_price, take_profit_price=take_profit_price, signal=signal or {}, signal_id=signal_id)
        trade_id, created = await _create_trade(
            symbol, timeframe, side, quantity, quote, exchange, mode, signal, signal_id, cid,
            stop_loss_price or 0.0, take_profit_price or 0.0, customer_id=customer_id, trading_account_id=trading_account_id,
        )
        if not created:
            async with SessionLocal() as db:
                existing = await db.get(Trade, trade_id)
                if existing and existing.mode == "LIVE":
                    await _ensure_order_command(existing.id, customer_id=existing.customer_id, exchange=existing.exchange, symbol=existing.symbol, side=existing.side, quantity=float(existing.requested_quantity or 0), price=float(existing.requested_price or 0), stop_loss_price=float(existing.stop_loss_price or 0), take_profit_price=float(existing.take_profit_price or 0), client_order_id=existing.client_order_id)
                return {"duplicate": True, "trade_id": existing.id, "mode": existing.mode, "status": existing.status,
                        "broker_order_id": existing.broker_order_id, "client_order_id": existing.client_order_id,
                        "filled": float(existing.filled_quantity or 0.0),
                        "remaining_quantity": float(existing.remaining_quantity or 0.0),
                        "average_fill_price": float(existing.average_fill_price or 0.0)}
        reserved_cash = Decimal("0")
        command: OrderCommand | None = None
        if customer_id is not None and settings.customer_cash_only_trading and mode == "LIVE":
            async with SessionLocal() as db:
                qpos = select(Position).where(Position.customer_id == customer_id, Position.symbol == symbol, Position.quantity != 0).with_for_update()
                positions_now = (await db.execute(qpos)).scalars().all()
                signed_order = quantity if side == "buy" else -quantity
                # Only a fully capped opposing-position order is reduce-only.
                # An order larger than that position flips into new exposure and must reserve cash.
                opposing_qty = sum(
                    abs(p.quantity) for p in positions_now
                    if (p.quantity > 0 > signed_order) or (p.quantity < 0 < signed_order)
                )
                reducing = opposing_qty > 0 and quantity <= opposing_qty + 1e-9
                if not reducing:
                    reserved_cash = _exact_reserved_cash(
                        quote, quantity, settings.max_slippage_bps
                    )
                    try:
                        await reserve_trading(db, customer_id, reserved_cash,
                                              reference_id=f"trade:{trade_id}:open-reserve")
                        reserved_trade = await db.get(Trade, trade_id, with_for_update=True)
                        if reserved_trade:
                            reserved_trade.reserved_cash = reserved_cash
                        account_locked = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer_id).with_for_update())).scalar_one_or_none()
                        if account_locked:
                            account_locked.reserved_margin = (
                                Decimal(str(account_locked.reserved_margin or 0)) + reserved_cash
                            )
                            account_locked.cash_equity = max(0.0, account_locked.cash_equity)
                        await sync_wallet_from_ledger(db, customer_id, "USDT")
                        if mode == "LIVE":
                            command = await _ensure_order_command_in_session(
                                db, trade_id, customer_id=customer_id, exchange=exchange, symbol=symbol, side=side,
                                quantity=quantity, price=quote, stop_loss_price=float(stop_loss_price or 0),
                                take_profit_price=float(take_profit_price or 0), client_order_id=cid,
                            )
                        await db.commit()
                        if command is not None:
                            await db.refresh(command)
                    except ValueError as exc:
                        # The trade row was created before the ledger reservation so a
                        # successful risk pre-check cannot race into an orphaned PENDING
                        # trade when another order consumes the customer's balance first.
                        await db.rollback()
                        async with SessionLocal() as reject_db:
                            reject_trade = await reject_db.get(Trade, trade_id, with_for_update=True)
                            if reject_trade and reject_trade.status not in TERMINAL_STATUSES:
                                reject_trade.status = "REJECTED"
                                reject_trade.error = str(exc)[:2000]
                                reject_trade.updated_at = utcnow()
                                await reject_db.commit()
                        raise RiskBlocked(str(exc))
        if mode == "PAPER":
            if paper_submission_bar_at is None:
                raise RiskBlocked("Paper order has no validated submission-bar identity")
            async with SessionLocal() as db:
                t = await db.get(Trade, trade_id, with_for_update=True)
                if t is None:
                    raise RuntimeError("New paper order record disappeared before submission")
                existing_state = (await db.execute(
                    select(PaperOrderState).where(PaperOrderState.trade_id == trade_id).with_for_update()
                )).scalar_one_or_none()
                if existing_state is not None or t.status in TERMINAL_STATUSES:
                    return {
                        "duplicate": True,
                        "trade_id": t.id,
                        "mode": t.mode,
                        "status": t.status,
                        "filled_quantity": float(t.filled_quantity or 0.0),
                        "remaining_quantity": float(t.remaining_quantity or 0.0),
                    }
                t.status = "OPEN"
                t.filled_quantity = 0.0
                t.remaining_quantity = float(t.requested_quantity or quantity)
                t.average_fill_price = 0.0
                t.notional = 0.0
                t.fee = 0.0
                t.error = ""
                db.add(PaperOrderState(
                    trade_id=trade_id,
                    exchange=exchange,
                    symbol=symbol,
                    timeframe=timeframe,
                    submitted_bar_at=paper_submission_bar_at,
                    last_processed_bar_at=None,
                    bars_elapsed=0,
                    status="OPEN",
                ))
                await db.commit()
            await audit("PAPER_ORDER_SUBMITTED", {
                "trade_id": trade_id,
                "signal_id": signal_id,
                "client_order_id": cid,
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "submitted_bar_at": paper_submission_bar_at.isoformat(),
                "fill_policy": "LATER_COMPLETED_BARS_ONLY",
            })
            return {
                "duplicate": False,
                "trade_id": trade_id,
                "mode": "PAPER",
                "status": "OPEN",
                "filled_quantity": 0.0,
                "remaining_quantity": float(t.remaining_quantity or quantity),
                "submitted_bar_at": paper_submission_bar_at.isoformat(),
                "fill_policy": "LATER_COMPLETED_BARS_ONLY",
            }

        if broker is None:
            raise RuntimeError("Live broker was not initialized after execution preflight")
        try:
            amount = await asyncio.to_thread(broker.normalize_amount, symbol, quantity)
            if amount <= 0:
                raise RiskBlocked("Broker precision rounded quantity to zero")
            market = await asyncio.to_thread(broker.market_info, symbol)
        except Exception as exc:
            # The customer reserve was created before exchange-specific precision/limit
            # validation. If validation fails, close the local trade and release the
            # reserve atomically; otherwise capital can remain stranded indefinitely.
            async with SessionLocal() as db:
                t = await db.get(Trade, trade_id, with_for_update=True)
                if t and t.status not in TERMINAL_STATUSES:
                    t.status = "REJECTED"
                    t.error = str(exc)[:2000]
                    if customer_id is not None:
                        await _release_unneeded_order_reserve(db, t)
                    await db.commit()
            if isinstance(exc, RiskBlocked):
                raise
            raise RiskBlocked(f"Exchange order validation failed: {exc}") from exc
        if asset not in {"forex", "commodity"}:
            min_amount = ((market.get("limits") or {}).get("amount") or {}).get("min")
            max_amount = ((market.get("limits") or {}).get("amount") or {}).get("max")
            if min_amount is not None and amount < float(min_amount):
                raise RiskBlocked("Order quantity is below exchange minimum")
            if max_amount is not None and amount > float(max_amount):
                raise RiskBlocked("Order quantity exceeds exchange maximum")
            cost_limits = ((market.get("limits") or {}).get("cost") or {})
            min_cost = cost_limits.get("min")
            max_cost = cost_limits.get("max")
            order_cost = amount * quote
            if min_cost is not None and order_cost < float(min_cost):
                raise RiskBlocked("Order cost is below exchange minimum")
            if max_cost is not None and order_cost > float(max_cost):
                raise RiskBlocked("Order cost exceeds exchange maximum")

        if command is None:
            command = await _ensure_order_command(
                trade_id, customer_id=customer_id, exchange=exchange, symbol=symbol, side=side, quantity=amount,
                price=quote, stop_loss_price=float(stop_loss_price or 0),
                take_profit_price=float(take_profit_price or 0), client_order_id=cid,
            )
        lease_token: int | None = None
        try:
            reduce_only = False
            exchange_reduce_only = False
            if customer_id is not None:
                async with SessionLocal() as gate_db:
                    qpos = select(Position).where(Position.customer_id == customer_id, Position.symbol == symbol, Position.quantity != 0)
                    positions = (await gate_db.execute(qpos)).scalars().all()
                    signed = amount if side == "buy" else -amount
                    opposing_qty = sum(abs(float(p.quantity)) for p in positions if (p.quantity > 0 > signed) or (p.quantity < 0 < signed))
                    # Magnitude-capped: an order larger than the open position is a flip (new exposure), so it must not
                    # be waved through the live gate as "reduce only" (e.g. for a HALTED account).
                    reduce_only = bool(opposing_qty > 0 and amount <= opposing_qty + 1e-9)
                    # Spot venues reject the exchange-level reduceOnly parameter; it is only sent on derivatives markets.
                    exchange_reduce_only = reduce_only
                    await assert_live_system_enabled(gate_db, asset=asset, customer_id=customer_id, exchange=exchange, side=side, quantity=amount, reduce_only=reduce_only, practice_demo=(mode == "FOREX_DEMO"))
            else:
                async with SessionLocal() as gate_db:
                    await assert_live_system_enabled(gate_db, asset=asset, customer_id=None, exchange=exchange, side=side, quantity=amount, practice_demo=(mode == "FOREX_DEMO"))
            _, lease_token = await _acquire_live_execution_lease(ttl_seconds=max(15, int(settings.exchange_timeout_ms / 1000) + 10))
            await _verify_live_lease(lease_token)
            submission_lock_acquired = await acquire_lock(
                LIVE_SUBMISSION_LOCK_KEY,
                ttl_seconds=_live_submission_lock_ttl_seconds(),
            )
            if not submission_lock_acquired:
                raise RiskBlocked("Live broker submission barrier is unavailable; order submission aborted")
            try:
                # Re-read the authoritative risk state after acquiring the external
                # submission barrier. A worker may have passed the earlier gate while
                # an emergency halt was being requested; it must not submit after the
                # halt has fenced the broker submission section.
                async with SessionLocal() as final_gate_db:
                    await assert_live_system_enabled(
                        final_gate_db,
                        asset=asset,
                        customer_id=customer_id,
                        exchange=exchange,
                        side=side,
                        quantity=amount,
                        reduce_only=reduce_only,
                        practice_demo=(mode == "FOREX_DEMO"),
                    )
                await _verify_live_lease(lease_token)
                if mode == "LIVE" and asset not in {"forex", "commodity"}:
                    # The exchange timestamp is checked inside the fenced submit section,
                    # immediately before any order side effect. An unknown/unsupported
                    # clock is not permission to submit.
                    _verify_exchange_clock(broker)
                await _mark_order_command(command.id, status="SUBMITTING", token=lease_token, attempts_increment=True)
                if asset in {"forex", "commodity"}:
                    order = await asyncio.to_thread(
                        broker.market_order, symbol, side, amount, cid,
                        stop_loss_price, take_profit_price,
                    )
                else:
                    order = await asyncio.to_thread(
                        broker.market_order, symbol, side, amount, cid,
                        stop_loss_price, take_profit_price,
                        bool(exchange_reduce_only and _is_derivatives_market(broker)),
                    )
            finally:
                await release_lock(LIVE_SUBMISSION_LOCK_KEY)
        except (LiveExecutionBlocked, RiskBlocked) as exc:
            await _mark_order_command(command.id, status="BLOCKED", token=lease_token, error=str(exc))
            if customer_id is not None and reserved_cash > 0:
                async with SessionLocal() as db:
                    t = await db.get(Trade, trade_id, with_for_update=True)
                    if t and t.status not in TERMINAL_STATUSES:
                        t.status = "REJECTED"
                        t.error = str(exc)[:2000]
                        await _release_unneeded_order_reserve(db, t)
                        await db.commit()
            await _release_live_execution_lease(lease_token)
            raise
        except Exception as exc:
            # A network timeout is outcome-unknown. Keep the customer reserve locked
            # until broker reconciliation proves whether any quantity was filled.
            async with SessionLocal() as db:
                t = await db.get(Trade, trade_id)
                t.status = "UNKNOWN"
                t.error = str(exc)
                t.updated_at = utcnow()
                await db.commit()
            await _mark_order_command(command.id, status="UNKNOWN", token=lease_token, error=str(exc))
            await _release_live_execution_lease(lease_token)
            unknown_detail = {"trade_id": trade_id, "client_order_id": cid, "mode": mode, "error": str(exc)}
            if mode == "FOREX_DEMO":
                await audit("PRACTICE_ORDER_UNKNOWN", unknown_detail)
            else:
                await audit("LIVE_ORDER_UNKNOWN", unknown_detail)
            raise

        broker_id = str(order.get("id") or "")
        filled = float(order.get("filled") or 0.0)
        fill_price = float(order.get("average") or order.get("price") or quote)
        status = str(order.get("status") or "open").lower()
        protection_ok = True
        protection_reason = ""
        if live and settings.require_protective_stop_for_live and filled > 0 and asset == "crypto":
            try:
                open_orders = await asyncio.to_thread(broker.fetch_open_orders, symbol)
                expected_opposite = "sell" if side == "buy" else "buy"
                stop_types = {"stop", "stop_market", "stop-loss", "stop_loss", "stop_loss_limit"}
                def _stop_matches(o: dict[str, Any]) -> bool:
                    info = o.get("info") or {}
                    nested_stop = o.get("stopLoss") or o.get("stop_loss") or info.get("stopLoss") or info.get("stop_loss") or {}
                    otype = str(o.get("type") or o.get("orderType") or info.get("orderType") or "").lower()
                    oside = str(o.get("side") or info.get("side") or "").lower()
                    trigger = o.get("triggerPrice") or o.get("stopPrice") or info.get("stopPrice") or info.get("triggerPrice")
                    if trigger is None and isinstance(nested_stop, dict):
                        trigger = nested_stop.get("triggerPrice") or nested_stop.get("stopPrice") or nested_stop.get("price")
                    try:
                        trigger_f = float(trigger) if trigger is not None else 0.0
                    except Exception:
                        trigger_f = 0.0
                    attached_stop = bool(nested_stop)
                    if oside and oside != expected_opposite:
                        return False
                    if not attached_stop and otype not in stop_types:
                        return False
                    if trigger_f <= 0:
                        return False
                    target = float(stop_loss_price or 0.0)
                    return target > 0 and abs(trigger_f - target) <= max(abs(target) * 0.003, 1e-12)
                protection_ok = any(_stop_matches(o) for o in ([order] + (open_orders or [])))
                if not protection_ok:
                    protection_reason = "No matching protective stop was visible on the exchange after entry fill"
            except Exception as exc:
                protection_ok = False
                protection_reason = f"Protective stop verification failed: {exc}"

        async with SessionLocal() as db:
            t = await db.get(Trade, trade_id)
            t.broker_order_id = broker_id
            fee_delta, fee_cum, fee_quality, fee_note = _prepare_live_fee(t, order, filled, fill_price, PROFILES.get(asset, PROFILES["crypto"]).taker_bps)
            await _apply_fill_to_position(
                db, t, filled, fill_price,
                current_fill_fee=fee_delta,
                current_fill_fee_verified=fee_quality_is_verified(fee_quality),
            )
            await _post_live_fee(db, t, fee_delta, fee_cum, fee_quality, fee_note)
            if customer_id is not None and str(t.mode or "").upper() == "LIVE":
                await _refresh_live_customer_equity(db, customer_id)
            if status in {"closed", "filled"} and t.remaining_quantity <= 0:
                t.status = "FILLED"
            elif filled > 0:
                t.status = "PARTIAL"
            elif status in {"canceled", "cancelled"}:
                t.status = "CANCELED"
            elif status in {"rejected"}:
                t.status = "REJECTED"
            else:
                t.status = "OPEN"
            if t.status in {"FILLED", "CANCELED", "REJECTED"}:
                await _release_unneeded_order_reserve(db, t)
            t.error = protection_reason if not protection_ok else ""
            t.updated_at = utcnow()
            cmd = await db.get(OrderCommand, command.id, with_for_update=True)
            if cmd:
                cmd.status = "SUBMITTED" if protection_ok else "PROTECTION_MISSING"
                cmd.fencing_token = int(lease_token or 0)
                cmd.broker_order_id = broker_id[:120]
                cmd.submitted_at = utcnow()
                cmd.error = protection_reason[:2000] if protection_reason else ""
                cmd.updated_at = utcnow()
            if not protection_ok and filled > 0:
                s2 = await _get_state_locked(db)
                s2.kill_switch = True
                s2.live_enabled = False
                s2.mode = "HALTED"
            await db.commit()
        await _release_live_execution_lease(lease_token)
        if not protection_ok and filled > 0:
            await open_incident(key=f"PROTECTIVE_STOP_MISSING:{trade_id}", severity="CRITICAL", category="EXECUTION_PROTECTION", summary="Protective stop could not be verified after live entry", detail={"trade_id":trade_id,"broker_order_id":broker_id,"reason":protection_reason}, customer_id=customer_id)
            await audit("PROTECTIVE_STOP_MISSING", {"trade_id":trade_id,"broker_order_id":broker_id,"reason":protection_reason})
            return {"duplicate": False, "trade_id": trade_id, "mode": "LIVE", "status": "PROTECTION_MISSING",
                    "broker_order_id": broker_id, "client_order_id": cid, "price": fill_price, "filled": filled, "halted": True}
        submitted_detail = {"trade_id": trade_id, "broker_order_id": broker_id,
                            "client_order_id": cid, "mode": mode, "status": status, "filled": filled}
        if mode == "FOREX_DEMO":
            await audit("PRACTICE_ORDER_SUBMITTED", submitted_detail)
        else:
            await audit("LIVE_ORDER_SUBMITTED", submitted_detail)
        return {"duplicate": False, "trade_id": trade_id, "mode": mode, "status": status,
                "broker_order_id": broker_id, "client_order_id": cid, "price": fill_price, "filled": filled}


async def _report_snapshot_rejection(trade_id, customer_id, exc: Exception) -> None:
    """Make a rejected broker snapshot visible without mutating the trade state."""
    try:
        await open_incident(
            key=f"BROKER_SNAPSHOT_REJECTED:{trade_id}",
            severity="HIGH",
            category="EXECUTION_RECONCILIATION",
            summary="Broker order snapshot rejected by validation; trade state was not updated",
            detail={"trade_id": trade_id, "error": str(exc)[:500]},
            customer_id=customer_id,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "broker_snapshot_rejection_incident_write_failed trade=%s",
            trade_id,
            exc_info=True,
        )

def _merge_authoritative_trade_history_fee(
    order: dict[str, Any],
    history: list[dict[str, Any]],
    *,
    expected_order_id: str,
    stored_filled_quantity: Any = None,
    symbol: str = "",
) -> dict[str, Any] | None:
    """Build a quote-valued fee snapshot only from complete, order-matched exchange fills."""
    order_id = str(order.get("id") or expected_order_id or "").strip()
    if not order_id or not isinstance(history, list):
        return None
    base, quote = split_symbol(str(symbol or order.get("symbol") or ""))
    if not base or not quote:
        return None
    observed_quantities: list[Decimal] = []
    for raw_quantity in (order.get("filled"), stored_filled_quantity):
        if raw_quantity is None:
            continue
        try:
            quantity = Decimal(str(raw_quantity))
        except (TypeError, ValueError, ArithmeticError):
            return None
        if not quantity.is_finite() or quantity < 0:
            return None
        observed_quantities.append(quantity)
    if not observed_quantities:
        return None
    # The persisted row and this broker snapshot are both lower bounds on the
    # amount of execution the history must explain. A stale broker snapshot
    # must not make an already-recorded fill disappear from fee reconciliation.
    expected_filled = max(observed_quantities)
    if expected_filled <= 0:
        return None

    matched_quantity = Decimal("0")
    total_fee = Decimal("0")
    fee_currency = ""
    seen_fill_ids: set[str] = set()
    matched_fills = 0
    for fill in history:
        if not isinstance(fill, dict):
            continue
        info = fill.get("info") if isinstance(fill.get("info"), dict) else {}
        fill_order_id = str(
            fill.get("order")
            or fill.get("orderId")
            or info.get("orderId")
            or ""
        ).strip()
        if fill_order_id != order_id:
            continue
        fill_id = str(fill.get("id") or "").strip()
        # A matching trade without a stable ID cannot be deduplicated across
        # inclusive history pages. Do not certify an incomplete/ambiguous fee
        # history or clear a previously withheld customer fee from that data.
        if not fill_id:
            return None
        if fill_id in seen_fill_ids:
            continue
        seen_fill_ids.add(fill_id)
        try:
            raw_amount = fill.get("amount")
            if raw_amount is None:
                raw_amount = info.get("qty", info.get("executedQty", info.get("quantity")))
            amount = Decimal(str(raw_amount))
        except (TypeError, ValueError, ArithmeticError):
            return None
        if not amount.is_finite() or amount <= 0:
            return None

        fee_rows = fill.get("fees")
        if not isinstance(fee_rows, list) or not fee_rows:
            fee = fill.get("fee")
            fee_rows = [fee] if isinstance(fee, dict) else []
        if not fee_rows and info.get("commission") is not None:
            fee_rows = [{
                "cost": info.get("commission"),
                "currency": info.get("commissionAsset"),
            }]
        if not fee_rows:
            return None

        fill_fee = Decimal("0")
        fill_currency = ""
        for fee_row in fee_rows:
            if not isinstance(fee_row, dict):
                return None
            try:
                cost = Decimal(str(fee_row.get("cost")))
            except (TypeError, ValueError, ArithmeticError):
                return None
            currency = str(fee_row.get("currency") or "").strip().upper()
            if not cost.is_finite() or not currency:
                return None
            if fill_currency and fill_currency != currency:
                return None
            fill_currency = currency
            # Rebates are not customer charges; do not net them against commissions.
            if cost > 0:
                fill_fee += cost
        if fill_currency == quote:
            fill_quote_fee = fill_fee
        elif fill_currency == base:
            # Value base-denominated commissions at this fill's execution price;
            # the order average can materially misstate fees across varying fills.
            raw_fill_price = fill.get("price")
            if raw_fill_price is None:
                raw_fill_price = info.get("price")
            try:
                fill_price = Decimal(str(raw_fill_price))
            except (TypeError, ValueError, ArithmeticError):
                return None
            if not fill_price.is_finite() or fill_price <= 0:
                return None
            fill_quote_fee = fill_fee * fill_price
        else:
            # Third-asset commissions cannot be safely valued without a separately
            # verified conversion quote; keep the fee pending rather than guess.
            return None
        if fee_currency and fee_currency != quote:
            return None
        fee_currency = quote
        matched_quantity += amount
        total_fee += fill_quote_fee
        matched_fills += 1

    if matched_fills == 0 or not fee_currency:
        return None
    if abs(matched_quantity - expected_filled) > Decimal("0.000000001"):
        return None
    enriched = dict(order)
    # The fee parser prefers the list form; store the verified sum only once.
    enriched.pop("fee", None)
    enriched["fees"] = [{"cost": str(total_fee), "currency": fee_currency}]
    enriched["_atlas_fee_history_complete"] = True
    return enriched


async def _order_with_verified_trade_history_fee(
    broker,
    order: dict[str, Any],
    *,
    symbol: str,
    expected_order_id: str,
    stored_filled_quantity: Any = None,
    created_at: Any = None,
    page_limit: int = 100,
    max_pages: int = 10,
) -> dict[str, Any]:
    """Use bounded trade-history pages without skipping fills at a timestamp boundary."""
    if not order:
        return order
    fetch_my_trades = getattr(broker, "fetch_my_trades", None)
    if not callable(fetch_my_trades):
        return order

    raw_timestamp = order.get("timestamp")
    try:
        since = int(raw_timestamp) if raw_timestamp is not None else None
    except (TypeError, ValueError, OverflowError):
        since = None
    if since is None and created_at is not None:
        try:
            created = created_at
            if getattr(created, "tzinfo", None) is None:
                created = created.replace(tzinfo=timezone.utc)
            since = int(created.timestamp() * 1000)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            since = None
    if since is not None:
        since = max(0, since - 60_000)

    order_id = str(expected_order_id or order.get("id") or "").strip()
    exchange_id = str(
        getattr(getattr(broker, "cfg", None), "exchange_id", "")
        or getattr(getattr(broker, "config", None), "exchange_id", "")
        or ""
    ).lower()
    binance_id_pagination = exchange_id == "binance"
    binance_order_id_filter = binance_id_pagination and bool(order_id)
    page_limit = max(1, min(int(page_limit), 100))
    max_pages = max(1, min(int(max_pages), 10))
    collected: list[dict[str, Any]] = []
    seen_fill_ids: set[str] = set()
    cursor = since
    from_id_cursor: int | None = None

    for _page in range(max_pages):
        request_params: dict[str, Any] = {}
        request_since = cursor
        if binance_id_pagination and from_id_cursor is not None:
            if order_id:
                request_params["orderId"] = order_id
            request_params["fromId"] = str(from_id_cursor)
            request_since = None
        elif binance_order_id_filter:
            request_params["orderId"] = order_id
            request_since = None
        try:
            page = await asyncio.to_thread(
                fetch_my_trades, symbol, request_since, page_limit, request_params
            )
        except Exception:
            # Binance orderId filters can be unavailable in some adapters.
            # Retry from the time boundary without mixing since with orderId/fromId.
            if not binance_order_id_filter or from_id_cursor is not None:
                return order
            binance_order_id_filter = False
            binance_id_pagination = False
            cursor = since
            request_since = cursor
            request_params = {}
            try:
                page = await asyncio.to_thread(
                    fetch_my_trades, symbol, request_since, page_limit, request_params
                )
            except Exception:
                return order
        if not isinstance(page, list) or not page:
            break

        page_ids: set[str] = set()
        new_page_ids: set[str] = set()
        page_numeric_ids: list[int] = []
        page_has_missing_id = False
        for fill in page:
            if not isinstance(fill, dict):
                continue
            raw_id = fill.get("id")
            fill_id = str(raw_id).strip() if raw_id is not None else ""
            if not fill_id:
                page_has_missing_id = True
                continue
            page_ids.add(fill_id)
            if fill_id.isdigit():
                page_numeric_ids.append(int(fill_id))
            if fill_id not in seen_fill_ids:
                collected.append(fill)
                seen_fill_ids.add(fill_id)
                new_page_ids.add(fill_id)

        enriched = _merge_authoritative_trade_history_fee(
            order,
            collected,
            expected_order_id=order_id,
            stored_filled_quantity=stored_filled_quantity,
            symbol=symbol,
        )
        if enriched is not None:
            return enriched
        if len(page) < page_limit:
            break

        if binance_id_pagination:
            # Binance trade IDs are monotonically increasing and fetchMyTrades
            # supports fromId. ID-paginated requests deliberately omit since.
            if page_has_missing_id or len(page_numeric_ids) != len(page_ids):
                break
            next_from_id = max(page_numeric_ids) + 1 if page_numeric_ids else None
            if next_from_id is None or (
                from_id_cursor is not None and next_from_id <= from_id_cursor
            ):
                break
            from_id_cursor = next_from_id
            continue

        # Other adapters may page inclusively by timestamp. Keep the boundary,
        # deduplicate IDs, and stop safely if a full page repeats without progress.
        if page_has_missing_id or not page_ids or not new_page_ids:
            break
        timestamps = []
        for fill in page:
            if not isinstance(fill, dict):
                continue
            try:
                stamp = int(fill.get("timestamp"))
            except (TypeError, ValueError, OverflowError):
                continue
            if stamp >= 0:
                timestamps.append(stamp)
        if not timestamps:
            break
        next_cursor = max(timestamps)
        if cursor is not None and next_cursor < cursor:
            break
        cursor = next_cursor
    return order

async def _fetch_oanda_order_fee_history_or_none(
    broker,
    order_id: str,
    symbol: str,
    stored_filled_quantity: Any,
    *,
    trade_id: int | None = None,
) -> list[dict[str, Any]] | None:
    """Fetch authoritative OANDA fee evidence without blocking normal order updates."""
    try:
        history = await asyncio.to_thread(
            broker.fetch_order_fee_history,
            order_id,
            symbol,
            stored_filled_quantity,
        )
        return history if isinstance(history, list) else None
    except Exception:
        logging.getLogger(__name__).warning(
            "oanda_fee_history_lookup_failed trade_id=%s order_id=%s",
            trade_id,
            order_id,
            exc_info=True,
        )
        return None


def _merge_verified_oanda_fee_history(
    order: dict[str, Any],
    history: list[dict[str, Any]] | None,
    *,
    expected_order_id: str,
    stored_filled_quantity: Any,
    symbol: str,
) -> dict[str, Any] | None:
    """Apply exact OANDA fill quantity/price only when transaction evidence agrees."""
    if not isinstance(history, list) or not history:
        return None
    try:
        total_quantity = Decimal("0")
        total_notional = Decimal("0")
        for fill in history:
            amount = Decimal(str(fill.get("amount")))
            price = Decimal(str(fill.get("price")))
            if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
                return None
            total_quantity += amount
            total_notional += amount * price
        if total_quantity <= 0:
            return None
        weighted_price = total_notional / total_quantity
    except (AttributeError, TypeError, ValueError, ArithmeticError):
        return None

    # If order-detail explicitly included a quantity, the transaction must agree.
    # A fillingTransactionID must not silently override a conflicting quantity.
    if bool(order.get("_atlas_filled_quantity_reported")):
        try:
            reported_quantity = Decimal(str(order.get("filled")))
        except (TypeError, ValueError, ArithmeticError):
            return None
        if (
            not reported_quantity.is_finite()
            or abs(reported_quantity - total_quantity) > Decimal("0.000000001")
        ):
            return None

    enriched = _merge_authoritative_trade_history_fee(
        order,
        history,
        expected_order_id=expected_order_id,
        stored_filled_quantity=stored_filled_quantity,
        symbol=symbol,
    )
    if enriched is None:
        return None
    if not bool(order.get("_atlas_filled_quantity_reported")):
        enriched["filled"] = float(total_quantity)
        enriched["average"] = float(weighted_price)
        enriched["price"] = float(weighted_price)
    return enriched


async def _apply_broker_snapshot(
    db,
    trade: Trade,
    order: dict[str, Any],
    *,
    verified_trade_history_fee: bool = False,
):
    """Apply one broker snapshot without guessing an execution outcome.

    Broker state is authoritative, but malformed/incomplete snapshots fail closed.
    A closed/filled response with no completed fill is kept UNKNOWN so reserves
    cannot be released from an ambiguous broker response.
    """
    status = str(order.get("status") or "open").strip().lower()
    try:
        filled = float(order.get("filled") or 0.0)
        requested = float(trade.requested_quantity or trade.quantity or 0.0)
        reported_remaining = order.get("remaining")
        remaining = (
            float(reported_remaining)
            if reported_remaining is not None
            else max(0.0, requested - filled)
        )
        avg = float(
            order.get("average")
            or order.get("price")
            or trade.average_fill_price
            or trade.requested_price
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Malformed broker order snapshot for trade {trade.id}") from exc

    if not all(
        Decimal(str(value)).is_finite()
        for value in (filled, requested, remaining, avg)
    ):
        raise ValueError(f"Non-finite broker order snapshot for trade {trade.id}")
    if filled < 0 or remaining < 0 or requested < 0:
        raise ValueError(f"Negative broker quantity in snapshot for trade {trade.id}")
    if requested > 0 and filled > requested + 1e-9:
        raise ValueError(
            f"Broker filled quantity exceeds requested quantity for trade {trade.id}: "
            f"filled={filled} requested={requested}"
        )

    previous_filled_quantity = Decimal(str(trade.filled_quantity or 0))
    if not previous_filled_quantity.is_finite() or previous_filled_quantity < 0:
        raise ValueError(f"Invalid persisted fill quantity for trade {trade.id}")
    persisted_terminal_status = str(trade.status or "").strip().upper()
    terminal_snapshot_statuses = {
        "FILLED": {"closed", "filled"},
        "CANCELED": {"canceled", "cancelled", "expired"},
        "REJECTED": {"rejected"},
    }
    if persisted_terminal_status in terminal_snapshot_statuses:
        snapshot_filled = Decimal(str(filled))
        stale_status = status not in terminal_snapshot_statuses[persisted_terminal_status]
        quantity_regressed = (
            snapshot_filled + Decimal("0.000000001") < previous_filled_quantity
        )
        if quantity_regressed and not verified_trade_history_fee:
            # The broker lookup happened before this row was locked. Do not let
            # an older snapshot reduce a terminal fill or settle its stale fee.
            # Refresh the retry cursor so other pending terminal fees progress.
            trade.updated_at = utcnow()
            return 0.0
        if stale_status or quantity_regressed:
            # A stale status may still carry an authoritative cumulative fee
            # when it reports the same (or a greater) filled quantity. Preserve
            # the terminal status and its recorded remainder, but allow that
            # fee true-up to settle. If quantity regressed, only complete,
            # order-matched trade history may supply the missing fee basis.
            status = {
                "FILLED": "closed",
                "CANCELED": "canceled",
                "REJECTED": "rejected",
            }[persisted_terminal_status]
            if quantity_regressed:
                filled = float(previous_filled_quantity)
            if snapshot_filled <= previous_filled_quantity:
                stored_remaining = trade.remaining_quantity
                remaining = (
                    float(stored_remaining)
                    if stored_remaining is not None
                    else max(0.0, requested - filled)
                )
                avg = float(trade.average_fill_price or avg)
            if not all(
                Decimal(str(value)).is_finite()
                for value in (filled, requested, remaining, avg)
            ):
                raise ValueError(
                    f"Invalid persisted terminal quantities for trade {trade.id}"
                )
            if filled < 0 or remaining < 0 or (
                requested > 0 and abs((filled + remaining) - requested) > 1e-9
            ):
                raise ValueError(
                    f"Persisted terminal quantity conservation failed for trade {trade.id}"
                )

    # Some venues report a terminal order as "closed" with both filled=0 and
    # remaining=0 when the order never executed. That response is ambiguous:
    # keep the trade UNKNOWN and preserve the full requested remainder.
    if status in {"closed", "filled"} and requested > 0 and filled <= 0:
        if remaining > 1e-9:
            raise ValueError(
                f"Broker closed-without-fill has inconsistent remaining quantity for trade {trade.id}: "
                f"filled={filled} remaining={remaining} requested={requested}"
            )
        trade.status = "UNKNOWN"
        trade.remaining_quantity = requested
        trade.updated_at = utcnow()
        return 0.0

    if requested > 0 and abs((filled + remaining) - requested) > 1e-9:
        raise ValueError(
            f"Broker quantity conservation failed for trade {trade.id}: "
            f"filled={filled} remaining={remaining} requested={requested}"
        )

    fee_was_pending = bool(trade.fee_reconciliation_pending)
    fee_delta, fee_cum, fee_quality, fee_note = _prepare_live_fee(trade, order, filled, avg)
    fee_is_verified = fee_quality_is_verified(fee_quality)
    reconciled_prior_fee = (
        fee_was_pending
        and fee_is_verified
        and not bool(trade.fee_reconciliation_pending)
    )
    # The verified cumulative fee now covers earlier fills as well as this
    # snapshot. Let the lifecycle allocator distribute that prior basis after
    # the new fill quantity/outcomes have been recorded; otherwise the same
    # cumulative amount would be added twice to the open position.
    fill_fee = Decimal("0") if reconciled_prior_fee else fee_delta
    realized_delta = await _apply_fill_to_position(
        db, trade, filled, avg,
        current_fill_fee=fill_fee,
        current_fill_fee_verified=fee_is_verified and not reconciled_prior_fee,
    )
    if reconciled_prior_fee:
        await _apply_reconciled_live_fee_basis(
            db, trade, fee_delta,
            include_verified_components=(
                Decimal(str(filled)) == previous_filled_quantity
            ),
        )
    await _post_live_fee(db, trade, fee_delta, fee_cum, fee_quality, fee_note)

    if status in {"closed", "filled"} and remaining <= 0:
        trade.status = "FILLED"
    elif status in {"canceled", "cancelled", "expired"}:
        trade.status = "CANCELED"
    elif status == "rejected":
        trade.status = "REJECTED"
    elif filled > 0:
        trade.status = "PARTIAL"
    else:
        trade.status = "OPEN"

    if trade.status in {"FILLED", "CANCELED", "REJECTED"}:
        await _release_unneeded_order_reserve(db, trade)
    trade.updated_at = utcnow()
    return realized_delta

async def sync_live_account(exchange: str, symbols: list[str] | None = None) -> dict[str, Any]:
    cfg = BrokerConfig(exchange_id=exchange, api_key=settings.exchange_api_key, api_secret=settings.exchange_api_secret,
                       password=settings.exchange_password, sandbox=settings.broker_sandbox,
                       market_type=settings.default_market_type, timeout_ms=settings.exchange_timeout_ms)
    broker = Broker.get(cfg)
    balance = await asyncio.to_thread(broker.fetch_balance)
    total = balance.get("total") or {}
    equity = None
    for ccy in ("USDT", "USD", "USDC"):
        if ccy in total and total[ccy] is not None:
            equity = float(total[ccy])
            break
    if equity is None:
        raise RuntimeError("Could not determine quote-currency account equity from broker balance")
    positions_raw = await asyncio.to_thread(broker.fetch_positions, symbols)
    async with SessionLocal() as db:
        s = await _get_state_locked(db)
        s.equity = equity
        s.peak_equity = max(s.peak_equity, equity)
        positions_seen = set()
        for raw in positions_raw or []:
            if not isinstance(raw, dict):
                raise RuntimeError("Exchange position reconciliation received a malformed row")
            symbol = str(raw.get("symbol") or "").strip()
            contracts = raw.get("contracts")
            info = raw.get("info") if isinstance(raw.get("info"), dict) else {}
            if contracts is None:
                contracts = info.get("positionAmt")
            if not symbol:
                raise RuntimeError("Exchange position reconciliation received a row without a symbol")
            if contracts is None:
                raise RuntimeError(f"Exchange position {symbol} has no explicit quantity; refusing to report reconciliation success")
            try:
                qty = float(contracts)
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError(f"Exchange position {symbol} has an invalid quantity") from exc
            if not Decimal(str(qty)).is_finite():
                raise RuntimeError(f"Exchange position {symbol} has a non-finite quantity")
            if qty == 0:
                continue
            side = str(raw.get("side") or "").lower()
            signed_qty = abs(qty) if side == "long" else (-abs(qty) if side == "short" else qty)
            entry = float(raw.get("entryPrice") or 0.0)
            mark = float(raw.get("markPrice") or raw.get("lastPrice") or entry or 0.0)
            upnl = float(raw.get("unrealizedPnl") or 0.0)
            # This broker snapshot represents the platform account only. Customer
            # positions live on isolated Binance accounts and must never be selected
            # or overwritten by a platform reconciliation pass.
            pos = (await db.execute(
                select(Position).where(
                    Position.customer_id.is_(None),
                    Position.symbol == symbol,
                    or_(Position.exchange == exchange, Position.exchange == ""),
                ).with_for_update()
            )).scalars().first()
            if not pos:
                pos = Position(exchange=exchange, customer_id=None, symbol=symbol, quantity=signed_qty,
                               average_entry_price=entry, mark_price=mark, unrealized_pnl=upnl)
                db.add(pos)
            else:
                pos.exchange = exchange
                pos.quantity = signed_qty
                pos.average_entry_price = entry
                pos.mark_price = mark
                pos.unrealized_pnl = upnl
                pos.updated_at = utcnow()
            positions_seen.add(symbol)
        await _ensure_daily_boundary(db, s)
        await db.commit()
    return {"equity": equity, "positions_synced": len(positions_seen)}


async def reconcile_customer_live_orders(exchanges: list[str] | None = None) -> dict[str, Any]:
    """Reconcile customer-isolated live orders without requiring platform exchange credentials.

    Customer crypto execution is isolated to verified Binance subaccounts. The platform
    reconciliation loop may use a different default exchange, so customer UNKNOWN/OPEN/PARTIAL
    orders need a separate recovery pass that resolves them through their own credentials.
    """
    requested = {str(x).lower() for x in (exchanges or ["binance"]) if str(x).strip()}
    async with SessionLocal() as db:
        query = select(Trade).where(
            Trade.customer_id.is_not(None),
            or_(
                Trade.status.in_(["PENDING", "OPEN", "PARTIAL", "UNKNOWN"]),
                Trade.fee_reconciliation_pending.is_(True),
            ),
            Trade.exchange.in_(list(requested)),
        )
        trades = (await db.execute(query.order_by(Trade.updated_at).limit(200))).scalars().all()
        snapshots = [
            (
                t.id, t.customer_id, t.exchange, t.symbol, t.broker_order_id,
                t.client_order_id, bool(t.fee_reconciliation_pending),
                t.filled_quantity, t.created_at,
            )
            for t in trades
        ]
    results = []
    for trade_id, customer_id, exchange, symbol, broker_order_id, trade_client_order_id, fee_pending, stored_filled, trade_created_at in snapshots:
        try:
            if str(exchange).lower() != "binance":
                raise RuntimeError("Customer live reconciliation is only enabled for Binance isolation")
            async with SessionLocal() as credential_db:
                customer_binance = (await credential_db.execute(
                    select(CustomerBinanceAccount).where(CustomerBinanceAccount.customer_id == customer_id)
                )).scalar_one_or_none()
            broker = build_customer_binance_broker(
                customer_binance, timeout_ms=settings.exchange_timeout_ms, sandbox=settings.broker_sandbox
            )
            order = None
            if broker_order_id:
                order = await asyncio.to_thread(broker.fetch_order, broker_order_id, symbol)
            if order is None:
                opens = await asyncio.to_thread(broker.fetch_open_orders, symbol)
                order = next((o for o in opens if str(o.get("clientOrderId") or o.get("info", {}).get("clientOrderId") or "") == trade_client_order_id), None)
                if order is None:
                    history = await asyncio.to_thread(broker.fetch_orders, symbol)
                    order = next((o for o in history if str(o.get("clientOrderId") or o.get("info", {}).get("clientOrderId") or "") == trade_client_order_id), None)
            if order is None:
                async with SessionLocal() as incident_db:
                    unresolved_trade = await incident_db.get(Trade, trade_id)
                if unresolved_trade:
                    await open_incident(
                        key=f"CUSTOMER_ORDER_UNRESOLVED:{trade_id}",
                        severity="CRITICAL" if unresolved_trade.status == "UNKNOWN" else "HIGH",
                        category="RECONCILIATION",
                        summary="Customer exchange order could not be reconciled",
                        detail={"trade_id": trade_id, "customer_id": customer_id, "exchange": exchange, "symbol": symbol, "broker_order_id": broker_order_id, "client_order_id": trade_client_order_id, "status": unresolved_trade.status},
                        customer_id=customer_id,
                    )
                results.append({"trade_id": trade_id, "customer_id": customer_id, "resolved": False, "reason": "order_not_found"})
                continue
            verified_trade_history_fee = False
            if fee_pending:
                original_order = order
                order = await _order_with_verified_trade_history_fee(
                    broker,
                    order,
                    symbol=symbol,
                    expected_order_id=str(broker_order_id or order.get("id") or ""),
                    stored_filled_quantity=stored_filled,
                    created_at=trade_created_at,
                )
                verified_trade_history_fee = order is not original_order
            async with SessionLocal() as db:
                t = await db.get(Trade, trade_id, with_for_update=True)
                if not t:
                    results.append({"trade_id": trade_id, "customer_id": customer_id, "resolved": False, "reason": "trade_missing"})
                    continue
                await _apply_broker_snapshot(
                    db, t, order,
                    verified_trade_history_fee=verified_trade_history_fee,
                )
                command_row = (await db.execute(select(OrderCommand).where(OrderCommand.trade_id == t.id).with_for_update())).scalar_one_or_none()
                if command_row:
                    command_row.status = "RECONCILED"
                    if order.get("id"):
                        command_row.broker_order_id = str(order["id"])[:120]
                    command_row.error = ""
                    command_row.updated_at = utcnow()
                await db.commit()
                results.append({"trade_id": t.id, "customer_id": customer_id, "status": t.status, "resolved": True})
        except Exception as exc:
            if isinstance(exc, ValueError):
                await _report_snapshot_rejection(trade_id, customer_id, exc)
            results.append({"trade_id": trade_id, "customer_id": customer_id, "resolved": False, "error": str(exc)[:1000]})
    return {"results": results, "checked": len(snapshots)}


TERMINAL_FEE_RECONCILIATION_BATCH_SIZE = 25


async def reconcile(exchange: str, symbol: str | None = None) -> dict[str, Any]:
    is_oanda = exchange.lower() == "oanda"
    if is_oanda:
        if not settings.oanda_account_id or not settings.oanda_api_token:
            raise RuntimeError("OANDA credentials are not configured")
        broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, settings.oanda_practice, settings.oanda_timeout_seconds))
    else:
        cfg = BrokerConfig(exchange_id=exchange, api_key=settings.exchange_api_key, api_secret=settings.exchange_api_secret,
                           password=settings.exchange_password, sandbox=settings.broker_sandbox,
                           market_type=settings.default_market_type, timeout_ms=settings.exchange_timeout_ms)
        broker = Broker.get(cfg)
    active_statuses = ("PENDING", "OPEN", "PARTIAL", "UNKNOWN")
    async with SessionLocal() as db:
        # Active orders retain their ordinary every-cycle reconciliation path.
        # Terminal fee true-ups use a separate bounded FIFO batch so a growing
        # population of unresolved historical fees cannot monopolize this pass.
        reconciliation_mode = "FOREX_DEMO" if is_oanda else "LIVE"
        active_query = select(Trade).where(
            Trade.exchange == exchange,
            Trade.mode == reconciliation_mode,
            Trade.status.in_(active_statuses),
        )
        if symbol:
            active_query = active_query.where(Trade.symbol == symbol)
        active_trades = (await db.execute(
            active_query.order_by(Trade.updated_at.asc(), Trade.id.asc())
        )).scalars().all()

        terminal_fee_query = select(Trade).where(
            Trade.exchange == exchange,
            Trade.mode == reconciliation_mode,
            Trade.status.notin_(active_statuses),
            Trade.fee_reconciliation_pending.is_(True),
        )
        if symbol:
            terminal_fee_query = terminal_fee_query.where(Trade.symbol == symbol)
        terminal_fee_trades = (await db.execute(
            terminal_fee_query
            .order_by(Trade.updated_at.asc(), Trade.id.asc())
            .limit(TERMINAL_FEE_RECONCILIATION_BATCH_SIZE)
        )).scalars().all()
        terminal_fee_trade_ids = {trade.id for trade in terminal_fee_trades}
        trades = active_trades + terminal_fee_trades
        snapshots = [
            (
                t.id, t.broker_order_id, t.symbol, t.client_order_id,
                bool(t.fee_reconciliation_pending), t.filled_quantity, t.created_at,
            )
            for t in trades
        ]
    async def defer_terminal_fee_retry(trade_id: int) -> None:
        """Move an unresolved terminal fee to the back of the bounded retry queue."""
        try:
            async with SessionLocal() as retry_db:
                row = await retry_db.get(Trade, trade_id, with_for_update=True)
                if (
                    row
                    and row.fee_reconciliation_pending
                    and str(row.status or "").upper() not in active_statuses
                ):
                    # updated_at is the FIFO retry cursor: successful snapshots
                    # already refresh it; failed lookups must do the same so one
                    # unavailable broker order cannot starve the rest of the queue.
                    row.updated_at = utcnow()
                    await retry_db.commit()
        except Exception:
            logging.getLogger(__name__).warning(
                "terminal_fee_retry_schedule_update_failed trade_id=%s",
                trade_id,
                exc_info=True,
            )

    results = []
    oanda_changes = None
    oanda_previous_transaction_id = ""
    if is_oanda:
        async with SessionLocal() as db:
            cursor = (await db.execute(select(OandaReconciliationState).where(
                OandaReconciliationState.account_id == settings.oanda_account_id
            ).with_for_update())).scalar_one_or_none()
            if not cursor:
                cursor = OandaReconciliationState(
                    account_id=settings.oanda_account_id,
                    environment="practice",
                )
                db.add(cursor)
                await db.commit()
            if not cursor.last_transaction_id:
                snapshot = await asyncio.to_thread(broker.account)
                cursor.last_transaction_id = str(snapshot.get("lastTransactionID") or snapshot.get("account", {}).get("lastTransactionID") or "")
            if cursor.last_transaction_id:
                try:
                    oanda_previous_transaction_id = str(cursor.last_transaction_id)
                    oanda_changes = await asyncio.to_thread(broker.account_changes, cursor.last_transaction_id)
                    cursor.last_transaction_id = str(oanda_changes.get("lastTransactionID") or cursor.last_transaction_id)
                    cursor.status = "READY"
                    cursor.last_error = ""
                    cursor.last_sync_at = utcnow()
                    await db.commit()
                except Exception as exc:
                    cursor.status = "ERROR"
                    cursor.last_error = str(exc)
                    cursor.last_sync_at = utcnow()
                    await db.commit()
                    raise
    for trade_id, broker_order_id, trade_symbol, cid, fee_pending, stored_filled, trade_created_at in snapshots:
        trade_broker = broker
        try:
            async with SessionLocal() as lookup_db:
                trade_row = await lookup_db.get(Trade, trade_id)
                trade_customer_id = trade_row.customer_id if trade_row else None
                trade_exchange = str(trade_row.exchange or exchange) if trade_row else exchange
            if trade_customer_id is not None and not is_oanda:
                if trade_exchange.lower() != "binance":
                    raise RuntimeError("Customer reconciliation requires the configured isolated exchange adapter")
                async with SessionLocal() as credential_db:
                    customer_binance = (await credential_db.execute(
                        select(CustomerBinanceAccount).where(CustomerBinanceAccount.customer_id == trade_customer_id)
                    )).scalar_one_or_none()
                if customer_binance is None:
                    await defer_terminal_fee_retry(trade_id)
                    results.append({
                        "trade_id": trade_id,
                        "resolved": False,
                        "error": "customer_binance_account_missing",
                    })
                    continue
                trade_broker = build_customer_binance_broker(
                    customer_binance, timeout_ms=settings.exchange_timeout_ms, sandbox=settings.broker_sandbox
                )
            order = None
            if is_oanda:
                if broker_order_id:
                    order = await asyncio.to_thread(broker.order, broker_order_id)
                if order is None:
                    order = await asyncio.to_thread(broker.resolve_unknown_order, cid, oanda_previous_transaction_id or None)
            elif broker_order_id:
                order = await asyncio.to_thread(trade_broker.fetch_order, broker_order_id, trade_symbol)
            else:
                opens = await asyncio.to_thread(trade_broker.fetch_open_orders, trade_symbol)
                order = next((o for o in opens if str(o.get("clientOrderId") or o.get("info", {}).get("clientOrderId") or "") == cid), None)
                if order is None:
                    history = await asyncio.to_thread(trade_broker.fetch_orders, trade_symbol)
                    order = next((o for o in history if str(o.get("clientOrderId") or o.get("info", {}).get("clientOrderId") or "") == cid), None)
            if order is None:
                await defer_terminal_fee_retry(trade_id)
                results.append({"trade_id": trade_id, "resolved": False})
                continue
            verified_trade_history_fee = False
            if fee_pending:
                expected_fee_order_id = str(broker_order_id or order.get("id") or "")
                if is_oanda:
                    history = await _fetch_oanda_order_fee_history_or_none(
                        broker,
                        expected_fee_order_id,
                        trade_symbol,
                        stored_filled,
                        trade_id=trade_id,
                    )
                    verified_order = _merge_verified_oanda_fee_history(
                        order,
                        history,
                        expected_order_id=expected_fee_order_id,
                        stored_filled_quantity=stored_filled,
                        symbol=trade_symbol,
                    )
                    if verified_order is not None:
                        order = verified_order
                        verified_trade_history_fee = True
                else:
                    original_order = order
                    order = await _order_with_verified_trade_history_fee(
                        trade_broker,
                        order,
                        symbol=trade_symbol,
                        expected_order_id=expected_fee_order_id,
                        stored_filled_quantity=stored_filled,
                        created_at=trade_created_at,
                    )
                    verified_trade_history_fee = order is not original_order
            async with SessionLocal() as db:
                t = await db.get(Trade, trade_id, with_for_update=True)
                if not t:
                    results.append({"trade_id": trade_id, "resolved": False, "error": "trade disappeared"})
                    continue
                if not t.broker_order_id and order.get("id"):
                    t.broker_order_id = str(order["id"])
                await _apply_broker_snapshot(
                    db, t, order,
                    verified_trade_history_fee=verified_trade_history_fee,
                )
                command_row = (await db.execute(select(OrderCommand).where(OrderCommand.trade_id == t.id).with_for_update())).scalar_one_or_none()
                if command_row:
                    command_row.status = "RECONCILED"
                    if order.get("id"):
                        command_row.broker_order_id = str(order["id"])[:120]
                    command_row.error = ""
                    command_row.updated_at = utcnow()
                await db.commit()
                results.append({"trade_id": t.id, "status": t.status, "resolved": True})
        except Exception as exc:
            if trade_id in terminal_fee_trade_ids:
                await defer_terminal_fee_retry(trade_id)
            if isinstance(exc, ValueError):
                await _report_snapshot_rejection(trade_id, None, exc)
            results.append({"trade_id": trade_id, "resolved": False, "error": str(exc)})
    if is_oanda:
        try:
            account_data = await asyncio.to_thread(broker.account)
            account = {"balance": account_data.get("account", {}).get("balance"),
                       "NAV": account_data.get("account", {}).get("NAV"),
                       "marginAvailable": account_data.get("account", {}).get("marginAvailable")}
        except Exception as exc:
            account = {"error": str(exc)}
        finally:
            broker.close()
    elif settings.live_trading_enabled and not settings.paper_trading:
        try:
            account = await sync_live_account(exchange, [symbol] if symbol else None)
        except Exception as exc:
            account = {"error": str(exc)}
    else:
        account = {"paper": True}
    reconciliation_meta = None
    if is_oanda:
        reconciliation_meta = {
            "cursor_advanced": bool(oanda_changes),
            "last_transaction_id": str((oanda_changes or {}).get("lastTransactionID") or ""),
            "changes": {k: len(v) if isinstance(v, list) else bool(v) for k, v in ((oanda_changes or {}).get("changes") or {}).items()},
        }
    await audit("RECONCILIATION", {"exchange": exchange, "symbol": symbol, "results": results, "account": account, "reconciliation": reconciliation_meta})
    return {"results": results, "account": account, "reconciliation": reconciliation_meta}


def _position_amount_from_exchange_row(row: dict[str, Any]) -> float | None:
    """Extract an explicit open-position quantity, never a contract-size multiplier.

    None means the exchange row cannot be interpreted safely; zero means the provider
    explicitly reported no exposure. Emergency-stop callers must distinguish those states.
    """
    if not isinstance(row, dict):
        return None
    info = row.get("info") if isinstance(row.get("info"), dict) else {}
    # Only accept CCXT's normalized position contract count or the known Binance
    # positionAmt field. Generic amount/quantity keys are venue-specific and may
    # describe a different unit; guessing could submit an oversized reduce-only order.
    values = (row.get("contracts"), info.get("positionAmt"))
    parsed_values: list[Decimal] = []
    for value in values:
        if value is None:
            continue
        try:
            exact = Decimal(str(value).strip())
        except (TypeError, ValueError, ArithmeticError):
            return None
        if not exact.is_finite():
            return None
        parsed_values.append(abs(exact))
    if not parsed_values:
        return None
    # These venue fields can use different positive units (e.g. contracts vs base units),
    # but they cannot safely disagree about whether exposure exists at all.
    presence = {value != 0 for value in parsed_values}
    if len(presence) > 1:
        return None
    amount = float(parsed_values[0])
    if amount == float("inf"):
        return None
    return amount


def _position_side_from_exchange_row(row: dict[str, Any]) -> str:
    side = str(row.get("side") or "").lower()
    if side in {"long", "short"}:
        return side
    info = row.get("info") if isinstance(row.get("info"), dict) else {}
    raw = str(info.get("positionSide") or info.get("side") or "").lower()
    return raw if raw in {"long", "short"} else ""


def _parse_oanda_position_units(position: Any, side: str) -> Decimal | None:
    """Return an explicit OANDA long/short unit quantity; None means unverifiable."""
    if not isinstance(position, dict):
        return None
    side_data = position.get(side)
    if not isinstance(side_data, dict) or "units" not in side_data:
        return None
    raw = side_data.get("units")
    if raw is None or str(raw).strip() == "":
        return None
    if str(raw).strip().upper() == "NONE":
        return Decimal("0")
    try:
        units = Decimal(str(raw).strip())
    except (ArithmeticError, TypeError, ValueError):
        return None
    return units if units.is_finite() else None


async def _flatten_exchange_positions(broker: Any, scope: str, failures: list[dict[str, str]], canceled: list[dict[str, str]]) -> None:
    try:
        rows = await asyncio.to_thread(broker.fetch_positions)
    except Exception as exc:
        failures.append({"scope": scope, "error": f"Unable to read open positions for flattening: {exc}"})
        return
    for row in rows or []:
        if not isinstance(row, dict):
            failures.append({"scope": scope, "error": "Exchange returned a malformed position row; cannot confirm exposure is flat"})
            continue
        symbol = str(row.get("symbol") or "").strip()
        amount = _position_amount_from_exchange_row(row)
        side = _position_side_from_exchange_row(row)
        if not symbol:
            failures.append({"scope": scope, "error": "Exchange position row has no symbol; cannot confirm exposure is flat"})
            continue
        if amount is None:
            failures.append({"scope": scope, "symbol": symbol, "error": "Open-position quantity is missing or invalid; refusing to assume flat or submit a guessed flatten quantity"})
            continue
        if amount <= 0:
            continue
        if side not in {"long", "short"}:
            failures.append({"scope": scope, "symbol": symbol, "error": "Open position has no unambiguous long/short side; refusing to submit a flattening order"})
            continue
        close_side = "sell" if side == "long" else "buy"
        try:
            order = await asyncio.to_thread(broker.market_order, symbol, close_side, amount, f"emergency-flat-{uuid.uuid4().hex[:20]}", None, None, True)
            canceled.append({"scope": scope, "position_symbol": symbol, "order_id": str(order.get("id") or "")})
        except Exception as exc:
            failures.append({"scope": scope, "symbol": symbol, "error": f"Reduce-only flatten failed: {exc}"})
    try:
        remaining = await asyncio.to_thread(broker.fetch_positions)
        unresolved = []
        for row in remaining or []:
            if not isinstance(row, dict):
                unresolved.append("<malformed-position-row>")
                continue
            symbol = str(row.get("symbol") or "").strip()
            amount = _position_amount_from_exchange_row(row)
            if not symbol or amount is None or amount > 0:
                unresolved.append(symbol or "<missing-symbol>")
        if unresolved:
            failures.append({"scope": scope, "error": f"Positions remain after reduce-only flatten or could not be verified: {unresolved[:20]}"})
    except Exception as exc:
        failures.append({"scope": scope, "error": f"Unable to verify positions after flattening: {exc}"})


async def _flatten_customer_spot_positions(account: Any, broker: Any, failures: list[dict[str, str]], canceled: list[dict[str, str]]) -> None:
    async with SessionLocal() as db:
        positions = (await db.execute(select(Position).where(
            Position.customer_id == account.customer_id,
            Position.exchange == "binance",
            Position.quantity != 0,
            Position.entry_trade_id.in_(select(Trade.id).where(Trade.mode == "LIVE")),
        ).with_for_update())).scalars().all()
        snapshot = [(p.symbol, float(p.quantity or 0.0)) for p in positions]
    for symbol, quantity in snapshot:
        if quantity < 0:
            failures.append({"scope": f"customer:{account.customer_id}", "symbol": symbol, "error": "Negative Spot position is unsupported; refusing to guess a close"})
            continue
        if quantity <= 0:
            continue
        try:
            market = await asyncio.to_thread(broker.market_info, symbol)
            base = str(market.get("base") or symbol.split("/")[0] or "").strip()
            balance = await asyncio.to_thread(broker.fetch_balance)
            free = float((balance.get("free") or {}).get(base) or 0.0)
            amount = min(quantity, free)
            if amount <= 0:
                raise RuntimeError(f"no free {base} balance available to close recorded live position")
            amount = await asyncio.to_thread(broker.normalize_amount, symbol, amount)
            if amount <= 0:
                raise RuntimeError("exchange precision normalized the flatten quantity to zero")
            order = await asyncio.to_thread(broker.market_order, symbol, "sell", amount, f"emergency-spot-flat-{uuid.uuid4().hex[:16]}", None, None, False)
            order_id = str(order.get("id") or "")
            status = str(order.get("status") or "").lower()
            filled = float(order.get("filled") or 0.0)
            if not order_id or status not in {"closed", "filled"} or filled + 1e-12 < amount:
                raise RuntimeError(f"Spot flatten order was not fully filled: id={order_id!r} status={status!r} filled={filled} requested={amount}")
            canceled.append({"scope": f"customer:{account.customer_id}", "position_symbol": symbol, "order_id": order_id})
        except Exception as exc:
            failures.append({"scope": f"customer:{account.customer_id}", "symbol": symbol, "error": f"Spot flatten failed: {exc}"})
    return


async def enforce_platform_loss_limits() -> dict[str, Any]:
    """Evaluate live platform equity limits from the latest broker-synchronized AppState and halt on breach."""
    if not settings.auto_kill_on_loss_limit:
        return {"status": "DISABLED"}
    async with SessionLocal() as db:
        s = await _get_state_locked(db)
        if s.kill_switch or not s.live_enabled:
            return {"status": "NOT_LIVE"}
        await _ensure_daily_boundary(db, s)
        equity = max(0.0, float(s.equity or 0.0))
        peak = float(s.peak_equity or equity)
        daily_start = float(s.daily_start_equity or equity)
        dd = 1 - (equity / peak) if peak else 0.0
        daily_loss = 1 - (equity / daily_start) if daily_start else 0.0
        # _get_state_locked() applies a UTC daily-boundary reset to AppState. Commit
        # that baseline explicitly and finish the transaction before incident delivery
        # or broker-stop calls; do not leave a pooled DB connection checked out.
        await db.commit()
    if not (dd >= settings.max_drawdown or daily_loss >= settings.daily_loss_limit):
        return {"status": "WITHIN_LIMITS", "drawdown": dd, "daily_loss": daily_loss}
    await open_incident(
        key="LOSS_LIMIT_AUTO_KILL", severity="CRITICAL", category="RISK_LIMIT",
        summary="Platform loss limit breached; emergency stop triggered automatically",
        detail={"drawdown": dd, "daily_loss": daily_loss, "equity": equity,
                "peak_equity": peak, "daily_start_equity": daily_start,
                "max_drawdown": settings.max_drawdown, "daily_loss_limit": settings.daily_loss_limit},
    )
    exchange = settings.default_exchange if (settings.exchange_api_key and settings.exchange_api_secret) else None
    result = await emergency_stop(exchange)
    await audit("LOSS_LIMIT_AUTO_KILL", {
        "drawdown": dd, "daily_loss": daily_loss,
        "broker_halt_confirmed": bool(result.get("broker_halt_confirmed")),
    })
    return {"status": "KILLED", "drawdown": dd, "daily_loss": daily_loss, "result": result}


async def emergency_stop(exchange: str | None = None):
    """Fence new live submissions, wait for any in-flight broker call, then cancel and verify open orders."""
    async with SessionLocal() as db:
        s = await _get_state_locked(db)
        s.kill_switch = True
        s.live_enabled = False
        s.mode = "HALTED"
        await db.commit()

    canceled: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    cancel_error = None
    barrier_timeout = max(15.0, float(settings.exchange_timeout_ms) / 1000.0 + 15.0)
    barrier_confirmed = await _wait_for_live_submission_barrier(barrier_timeout)
    if not barrier_confirmed:
        failure = {"scope": "live_submission_barrier", "error": "A live broker submission is still in flight or the distributed barrier is unavailable"}
        failures.append(failure)
        try:
            await open_incident(key="EMERGENCY_STOP_SUBMISSION_BARRIER", severity="CRITICAL", category="EMERGENCY_STOP", summary="Emergency stop could not confirm the live submission barrier; cancellation/reconciliation will continue", detail=failure)
        except Exception:
            logging.getLogger(__name__).warning("emergency_stop_barrier_incident_write_failed", exc_info=True)
        await audit("EMERGENCY_CANCEL_FAILED", failure)
    if exchange and exchange.lower() == "oanda":
        if settings.oanda_account_id and settings.oanda_api_token:
            broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, settings.oanda_practice, settings.oanda_timeout_seconds))
            try:
                orders = await asyncio.to_thread(broker.orders)
                order_cancel_errors: list[dict[str, str]] = []
                for order in orders:
                    if not isinstance(order, dict):
                        failure = {
                            "scope": "platform_oanda_order_cancel",
                            "error_type": "InvalidOpenOrder",
                            "error": "OANDA returned a malformed order row; cannot confirm the order book is clear",
                        }
                        failures.append(failure)
                        order_cancel_errors.append(failure)
                        continue
                    order_id = str(order.get("id") or "")
                    state = str(order.get("state") or "").upper()
                    if not state:
                        failure = {
                            "scope": "platform_oanda_order_cancel",
                            "order_id": order_id,
                            "error_type": "InvalidOpenOrder",
                            "error": "OANDA order row lacks a state; refusing to treat it as non-open",
                        }
                        failures.append(failure)
                        order_cancel_errors.append(failure)
                        continue
                    if state not in {"PENDING", "OPEN"}:
                        continue
                    if not order_id:
                        failure = {
                            "scope": "platform_oanda_order_cancel",
                            "error_type": "InvalidOpenOrder",
                            "error": "Open OANDA order is missing its order id; refusing to guess cancellation scope",
                        }
                        failures.append(failure)
                        order_cancel_errors.append(failure)
                        continue
                    try:
                        await asyncio.to_thread(broker.cancel_order, order_id)
                        canceled.append({"scope": "platform_oanda", "order_id": order_id})
                    except Exception as exc:
                        # Continue the halt sweep; the cancellation may have reached OANDA
                        # before a timeout. Always re-fetch orders and positions below.
                        failure = {
                            "scope": "platform_oanda_order_cancel",
                            "order_id": order_id,
                            "error_type": type(exc).__name__,
                            "error": str(exc)[:1000],
                        }
                        order_cancel_errors.append(failure)
                        warnings.append(failure)
                        logging.getLogger(__name__).warning(
                            "emergency_stop_oanda_cancel_failed order_id=%s error_type=%s error=%s",
                            order_id, failure["error_type"], failure["error"], exc_info=True,
                        )
                remaining = await asyncio.to_thread(broker.orders)
                still_open = []
                for order in remaining:
                    if not isinstance(order, dict):
                        still_open.append("<malformed-order-row>")
                        continue
                    order_state = str(order.get("state") or "").upper()
                    if not order_state:
                        still_open.append(str(order.get("id") or "<missing-order-id>"))
                    elif order_state in {"PENDING", "OPEN"}:
                        still_open.append(str(order.get("id") or "<missing-order-id>"))
                if still_open:
                    failures.append({
                        "scope": "platform_oanda",
                        "error": f"Open orders remain after cancellation: {still_open[:20]}",
                        "cancel_errors": order_cancel_errors[:50],
                    })
                positions = await asyncio.to_thread(broker.positions)
                for position in positions or []:
                    if not isinstance(position, dict):
                        failures.append({"scope": "platform_oanda", "error": "Malformed OANDA position row; cannot confirm exposure is flat"})
                        continue
                    instrument = str(position.get("instrument") or "").strip()
                    long_value = _parse_oanda_position_units(position, "long")
                    short_value = _parse_oanda_position_units(position, "short")
                    if not instrument:
                        failures.append({"scope": "platform_oanda", "error": "Open OANDA position has no instrument; refusing to guess"})
                        continue
                    if long_value is None or short_value is None:
                        failures.append({"scope": "platform_oanda", "symbol": instrument,
                                         "error": "OANDA position units are missing or invalid; refusing to assume flat"})
                        continue
                    long_units = str(position["long"]["units"])
                    short_units = str(position["short"]["units"])
                    try:
                        if long_value != 0 or short_value != 0:
                            await asyncio.to_thread(broker.close_position, instrument, long_units, short_units)
                            canceled.append({"scope": "platform_oanda", "position_symbol": instrument, "order_id": ""})
                    except Exception as exc:
                        failures.append({"scope": "platform_oanda", "symbol": instrument, "error": f"OANDA position close failed: {exc}"})
                remaining_positions = await asyncio.to_thread(broker.positions)
                unresolved_positions = []
                for position in remaining_positions or []:
                    if not isinstance(position, dict):
                        unresolved_positions.append("<malformed-position-row>")
                        continue
                    instrument = str(position.get("instrument") or "").strip()
                    long_value = _parse_oanda_position_units(position, "long")
                    short_value = _parse_oanda_position_units(position, "short")
                    if not instrument or long_value is None or short_value is None or long_value != 0 or short_value != 0:
                        unresolved_positions.append(instrument or "<missing-instrument>")
                if unresolved_positions:
                    failures.append({"scope": "platform_oanda", "error": f"OANDA positions remain or could not be verified after flatten: {unresolved_positions[:20]}"})
            except Exception as exc:
                cancel_error = str(exc)
                failures.append({"scope": "platform_oanda", "error": cancel_error})
                await audit("EMERGENCY_CANCEL_FAILED", {"exchange": exchange, "error": cancel_error})
            finally:
                broker.close()
        else:
            cancel_error = "OANDA credentials are not configured"
            failures.append({"scope": "platform_oanda", "error": cancel_error})
    elif exchange and settings.exchange_api_key and settings.exchange_api_secret:
        cfg = BrokerConfig(exchange_id=exchange, api_key=settings.exchange_api_key, api_secret=settings.exchange_api_secret,
                           password=settings.exchange_password, sandbox=settings.broker_sandbox,
                           market_type=settings.default_market_type, timeout_ms=settings.exchange_timeout_ms)
        broker = Broker.get(cfg)
        try:
            platform_cancel_errors: list[dict[str, str]] = []
            remaining = []
            # Retry cancellation and re-read the exchange order book. Only an empty
            # authoritative order-book read can confirm that cancellation succeeded.
            for attempt in range(3):
                rows = await asyncio.to_thread(broker.cancel_all_orders)
                for item in rows or []:
                    canceled.append({"scope": "platform_exchange", "order_id": str(item.get("id") or "")})
                platform_cancel_errors.extend(list(getattr(broker, "last_cancel_errors", []) or []))
                remaining = await asyncio.to_thread(broker.fetch_open_orders)
                if not remaining:
                    break
                if attempt < 2:
                    await asyncio.sleep(0.25 * (attempt + 1))
            warnings.extend({"scope": "platform_exchange_order_cancel", **item} for item in platform_cancel_errors)
            if remaining:
                failure = {
                    "scope": "platform_exchange",
                    "error": f"Open orders remain after 3 cancellation attempts: {len(remaining)}",
                    "open_order_ids": [str(item.get("id") or "") for item in remaining[:50]],
                    "cancel_errors": platform_cancel_errors[:50],
                }
                failures.append(failure)
                await open_incident(key="EMERGENCY_STOP_PLATFORM_ORDERS_REMAIN", severity="CRITICAL",
                                    category="EMERGENCY_STOP",
                                    summary="Emergency stop could not cancel all platform exchange orders",
                                    detail=failure)
                await audit("EMERGENCY_CANCEL_FAILED", failure)
            if _is_derivatives_market(broker):
                await _flatten_exchange_positions(broker, "platform_exchange", failures, canceled)
            else:
                # Platform SPOT positions require a separately verified, symbol-aware flatten path.
                # Never report the broker halt as fully confirmed while residual spot exposure is present.
                try:
                    spot_positions = await asyncio.to_thread(broker.fetch_positions)
                except Exception as exc:
                    spot_positions = None
                    failures.append({"scope": "platform_exchange_spot", "error": f"Could not verify spot positions: {exc}"})
                if spot_positions is not None:
                    unresolved_spot = []
                    for position in spot_positions or []:
                        if not isinstance(position, dict):
                            unresolved_spot.append({"symbol": "<malformed-position-row>", "quantity": "UNKNOWN"})
                            continue
                        info = position.get("info") if isinstance(position.get("info"), dict) else {}
                        symbol = str(position.get("symbol") or info.get("symbol") or "").strip()
                        exposure = _position_amount_from_exchange_row(position)
                        if not symbol or exposure is None:
                            unresolved_spot.append({"symbol": symbol or "<missing-symbol>", "quantity": "UNKNOWN"})
                        elif exposure > 0:
                            unresolved_spot.append({"symbol": symbol, "quantity": exposure})
                    if unresolved_spot:
                        failures.append({
                            "scope": "platform_exchange_spot",
                            "error": "Unflattened platform spot positions remain or are unverifiable",
                            "positions": unresolved_spot[:50],
                        })

                # Binance/spot broker position APIs may not expose ordinary asset holdings.
                # Reconcile the platform spot ledger before confirming the emergency stop.
                async with SessionLocal() as db:
                    ledger_spot_rows = (await db.execute(
                        select(Position).where(
                            Position.customer_id.is_(None),
                            Position.exchange == str(exchange or settings.default_exchange).lower(),
                            Position.quantity != 0,
                        )
                    )).scalars().all()
                ledger_spot = [
                    {"symbol": str(position.symbol), "quantity": float(position.quantity)}
                    for position in ledger_spot_rows
                ]
                if ledger_spot:
                    failure = {
                        "scope": "platform_exchange_spot_ledger",
                        "error": "Unresolved platform spot ledger positions remain",
                        "positions": ledger_spot[:50],
                    }
                    failures.append(failure)
                    try:
                        await open_incident(
                            key="EMERGENCY_STOP_PLATFORM_SPOT_LEDGER",
                            severity="CRITICAL",
                            category="EMERGENCY_STOP",
                            summary="Emergency stop found unresolved platform spot ledger exposure",
                            detail=failure,
                        )
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "emergency_stop_spot_ledger_incident_write_failed",
                            exc_info=True,
                        )
        except Exception as exc:
            cancel_error = str(exc)
            failures.append({"scope": "platform_exchange", "error": cancel_error})
            await audit("EMERGENCY_CANCEL_FAILED", {"exchange": exchange, "error": cancel_error})

    # Customer live trading uses isolated Binance credentials; kill must sweep them too.
    if settings.customer_live_trading_enabled:
        async with SessionLocal() as db:
            customer_accounts = (await db.execute(
                select(CustomerBinanceAccount).where(
                    CustomerBinanceAccount.status == "VERIFIED",
                    CustomerBinanceAccount.can_trade.is_(True),
                )
            )).scalars().all()
        async def _sweep_customer(account):
            try:
                broker = await asyncio.to_thread(
                    build_customer_binance_broker, account, timeout_ms=settings.exchange_timeout_ms, sandbox=False
                )
                customer_cancel_errors: list[dict[str, str]] = []
                remaining = []
                for attempt in range(3):
                    rows = await asyncio.to_thread(broker.cancel_all_orders)
                    for item in rows or []:
                        canceled.append({"scope": f"customer:{account.customer_id}", "order_id": str(item.get("id") or "")})
                    customer_cancel_errors.extend(list(getattr(broker, "last_cancel_errors", []) or []))
                    remaining = await asyncio.to_thread(broker.fetch_open_orders)
                    if not remaining:
                        break
                    if attempt < 2:
                        await asyncio.sleep(0.25 * (attempt + 1))
                warnings.extend({"scope": f"customer:{account.customer_id}_order_cancel", **item} for item in customer_cancel_errors)
                if remaining:
                    failure = {
                        "scope": f"customer:{account.customer_id}",
                        "error": f"Open orders remain after 3 cancellation attempts: {len(remaining)}",
                        "open_order_ids": [str(item.get("id") or "") for item in remaining[:50]],
                        "cancel_errors": customer_cancel_errors[:50],
                    }
                    failures.append(failure)
                    await open_incident(key=f"EMERGENCY_STOP_CUSTOMER_ORDERS_REMAIN:{account.customer_id}",
                                        severity="CRITICAL", category="EMERGENCY_STOP",
                                        summary="Emergency stop could not cancel all customer exchange orders",
                                        detail=failure, customer_id=account.customer_id)
                    await audit("EMERGENCY_CANCEL_FAILED", failure)
                await _flatten_customer_spot_positions(account, broker, failures, canceled)
            except Exception as exc:
                failure = {"scope": f"customer:{account.customer_id}", "error": str(exc)[:1000]}
                failures.append(failure)
                try:
                    await open_incident(
                        key=f"EMERGENCY_CANCEL_FAILED:CUSTOMER:{account.customer_id}",
                        severity="CRITICAL", category="EMERGENCY_STOP",
                        summary="Emergency stop could not cancel all customer exchange orders",
                        detail=failure, customer_id=account.customer_id,
                    )
                except Exception:
                    logging.getLogger(__name__).warning("emergency_stop_incident_write_failed", exc_info=True)

        sweep_slots = asyncio.Semaphore(max(1, int(settings.emergency_stop_concurrency)))
        async def _bounded_sweep(account):
            async with sweep_slots:
                await _sweep_customer(account)
        await asyncio.gather(*(_bounded_sweep(account) for account in customer_accounts))

    broker_halt_confirmed = not failures
    broker_halt_confirmed = bool(barrier_confirmed and not failures)
    await audit("EMERGENCY_STOP", {
        "exchange": exchange, "canceled_count": len(canceled),
        "failure_count": len(failures), "cancel_error": cancel_error,
        "broker_halt_confirmed": broker_halt_confirmed,
    })
    return {"ok": broker_halt_confirmed, "broker_halt_confirmed": broker_halt_confirmed,
            "canceled_count": len(canceled), "failure_count": len(failures),
            "warning_count": len(warnings), "warnings": warnings,
            "cancel_error": cancel_error, "failures": failures, "mode": "HALTED"}
