"""Isolated, append-only customer paper order/fill/position lifecycle.

This module deliberately never imports the real-money ledger or broker adapters. Every
operation writes only through the separately configured paper endpoint, which may target
a dedicated database or the approved customer_paper schema in the existing database after
the full isolation preflight passes. Feature enablement remains off by default.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from typing import Any

from sqlalchemy import text

from .config import settings
from .correlation_risk import RISK_GROUPS, shares_risk_budget
from .customer_paper_ledger import (
    CustomerPaperIdempotencyConflict,
    CustomerPaperLedgerBlocked,
    CustomerPaperLedgerInvariantError,
    _assert_customer_paper_ready,
    _paper_engine,
    _validated_paper_journal,
)


_AMOUNT_QUANTUM = Decimal("0.000000000000000001")
_CURRENCY_RE = re.compile(r"^[A-Z0-9]{2,12}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9/_:.-]{0,79}$")
_VENUE_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
_MARKET_TYPES = {"spot"}

logger = logging.getLogger(__name__)


class CustomerPaperOrderConflict(CustomerPaperLedgerBlocked):
    """An immutable customer paper order conflicts with an existing intent or state."""


class CustomerPaperCashShortfall(CustomerPaperOrderConflict):
    """A fill cannot be applied because concurrent paper cash consumption won the race."""


class CustomerPaperMarkVerificationError(CustomerPaperOrderConflict):
    """A fresh correlation-group quote could not be obtained or validated."""


def _customer_id(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("customer_id must be a positive integer")
    return value


def _key(value: str, name: str, max_length: int = 150) -> str:
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > max_length:
        raise ValueError(f"{name} must contain 1 to {max_length} characters")
    return normalized


def _input_decimal(value: Any, name: str, *, positive: bool = False, non_negative: bool = False) -> Decimal:
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(f"{name} must be an exact decimal string, integer, or Decimal")
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError(f"{name} must be finite")
        with localcontext() as context:
            context.prec = 50
            quantized = result.quantize(_AMOUNT_QUANTUM)
    except (InvalidOperation, ValueError) as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"{name} is outside numeric(38,18) precision") from exc
    if result != quantized or max(quantized.adjusted() + 1, 0) > 20:
        raise ValueError(f"{name} must be exactly representable as numeric(38,18)")
    if positive and quantized <= 0:
        raise ValueError(f"{name} must be positive")
    if non_negative and quantized < 0:
        raise ValueError(f"{name} must be non-negative")
    return quantized


def _money(value: Decimal, name: str) -> Decimal:
    """Round a derived monetary result once to the database's 18-place scale."""
    try:
        with localcontext() as context:
            context.prec = 50
            result = Decimal(value).quantize(_AMOUNT_QUANTUM, rounding=ROUND_HALF_EVEN)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is outside numeric(38,18) precision") from exc
    if not result.is_finite() or max(result.adjusted() + 1, 0) > 20:
        raise ValueError(f"{name} is outside numeric(38,18) precision")
    return result


def _fmt(value: Decimal) -> str:
    # Numeric(38,18) inputs can exceed Decimal's default precision (28).
    with localcontext() as context:
        context.prec = 50
        return format(value.quantize(_AMOUNT_QUANTUM), "f")

_BAR_SPECIFIC_RETRY_METADATA_KEYS = frozenset({
    "submission_bar_at",
    "submission_bar_sha256",
    "dataset_sha256",
    "data_source",
    "fetched_at_utc",
    "bar_data_sha256",
})


def _stable_retry_metadata(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        return None
    return {str(key): item for key, item in value.items() if str(key) not in _BAR_SPECIFIC_RETRY_METADATA_KEYS}


def _existing_order_intent_matches(existing: Mapping[str, Any], *, venue: str, market_type: str,
                                   symbol: str, side: str, order_type: str, quantity: Decimal,
                                   limit_price: Decimal | None, currency: str,
                                   metadata: Mapping[str, Any]) -> bool:
    """Compare customer intent while ignoring a retry request's newer market bar."""
    stored_metadata = _stable_retry_metadata(existing.get("metadata_json"))
    requested_metadata = _stable_retry_metadata(metadata)
    if stored_metadata is None or requested_metadata is None:
        return False
    try:
        stored_quantity = Decimal(str(existing.get("quantity")))
        stored_limit = None if existing.get("limit_price") is None else Decimal(str(existing.get("limit_price")))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (
        str(existing.get("venue") or "").strip().lower() == venue
        and str(existing.get("market_type") or "").strip().lower() == market_type
        and str(existing.get("symbol") or "").strip().upper() == symbol
        and str(existing.get("side") or "").strip().upper() == side
        and str(existing.get("order_type") or "").strip().upper() == order_type
        and str(existing.get("currency") or "").strip().upper() == currency
        and stored_quantity == quantity
        and stored_limit == limit_price
        and stored_metadata == requested_metadata
    )


def _canonical_sha(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _metadata(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if value is not None and not isinstance(value, Mapping):
        raise ValueError("metadata must be a JSON-compatible mapping")
    try:
        encoded = json.dumps(dict(value or {}), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise ValueError("metadata must be finite JSON data") from exc


async def _set_tenant(conn: Any, customer_id: int) -> None:
    await conn.execute(
        text("SELECT set_config('app.customer_id', :customer_id, true)"),
        {"customer_id": str(customer_id)},
    )


async def _append_journal_on_connection(
    conn: Any,
    *,
    customer_id: int,
    idempotency_key: str,
    event_type: str,
    currency: str,
    lines: list[dict[str, Any]],
    reference: str,
    metadata: Mapping[str, Any],
) -> str:
    """Append a balanced journal in the caller's transaction (no partial-fill window)."""
    payload = _validated_paper_journal(
        customer_id=customer_id,
        idempotency_key=idempotency_key,
        event_type=event_type,
        currency=currency,
        lines=lines,
        reference=reference,
        metadata=metadata,
    )
    inserted = (await conn.execute(text(
        """
        INSERT INTO customer_paper.journals
            (id, customer_id, idempotency_key, event_type, reference, metadata_json)
        VALUES
            (:id, :customer_id, :idempotency_key, :event_type, :reference,
             CAST(:metadata_json AS jsonb))
        ON CONFLICT (customer_id, idempotency_key) DO NOTHING
        RETURNING id
        """
    ), {
        "id": str(uuid.uuid4()),
        "customer_id": payload["customer_id"],
        "idempotency_key": payload["idempotency_key"],
        "event_type": payload["event_type"],
        "reference": payload["reference"],
        "metadata_json": json.dumps(
            payload["metadata_json"], sort_keys=True, separators=(",", ":"), allow_nan=False
        ),
    })).first()
    if inserted is None:
        raise CustomerPaperIdempotencyConflict(
            "journal idempotency key already exists outside the atomic paper lifecycle transaction"
        )
    journal_id = str(inserted[0])
    account_ids: dict[str, int] = {}
    for line in payload["lines"]:
        code = line["account_code"]
        account = (await conn.execute(text(
            """
            INSERT INTO customer_paper.accounts (customer_id, currency, account_code)
            VALUES (:customer_id, :currency, :account_code)
            ON CONFLICT (customer_id, currency, account_code) DO NOTHING
            RETURNING id
            """
        ), {
            "customer_id": customer_id,
            "currency": payload["currency"],
            "account_code": code,
        })).first()
        if account is None:
            account = (await conn.execute(text(
                """
                SELECT id FROM customer_paper.accounts
                WHERE customer_id=:customer_id AND currency=:currency AND account_code=:account_code
                """
            ), {
                "customer_id": customer_id,
                "currency": payload["currency"],
                "account_code": code,
            })).first()
        if account is None:
            raise CustomerPaperLedgerInvariantError("paper account insert/read failed under tenant policy")
        account_ids[code] = int(account[0])

    for line in payload["lines"]:
        await conn.execute(text(
            """
            INSERT INTO customer_paper.journal_lines
                (journal_id, account_id, customer_id, currency, signed_amount)
            VALUES (:journal_id, :account_id, :customer_id, :currency, :signed_amount)
            """
        ), {
            "journal_id": journal_id,
            "account_id": account_ids[line["account_code"]],
            "customer_id": customer_id,
            "currency": payload["currency"],
            "signed_amount": Decimal(line["signed_amount"]),
        })
    return journal_id


async def _insert_order_event(
    conn: Any,
    *,
    customer_id: int,
    order_id: str,
    event_key: str,
    event_type: str,
    filled_quantity: Decimal,
    metadata: Mapping[str, Any],
) -> None:
    safe_metadata = json.dumps(dict(metadata), sort_keys=True, separators=(",", ":"), allow_nan=False)
    row = (await conn.execute(text(
        """
        INSERT INTO customer_paper.order_events
            (customer_id, order_id, event_key, event_type, filled_quantity, metadata_json)
        VALUES (:customer_id, :order_id, :event_key, :event_type, :filled_quantity, CAST(:metadata AS jsonb))
        ON CONFLICT (customer_id, event_key) DO NOTHING
        RETURNING id
        """
    ), {
        "customer_id": customer_id,
        "order_id": order_id,
        "event_key": event_key,
        "event_type": event_type,
        "filled_quantity": filled_quantity,
        "metadata": safe_metadata,
    })).first()
    if row is not None:
        return
    existing = (await conn.execute(text(
        """
        SELECT order_id, event_type, filled_quantity, metadata_json
        FROM customer_paper.order_events
        WHERE customer_id=:customer_id AND event_key=:event_key
        """
    ), {"customer_id": customer_id, "event_key": event_key})).mappings().first()
    if (
        existing is None
        or str(existing["order_id"]) != order_id
        or str(existing["event_type"]) != event_type
        or Decimal(existing["filled_quantity"]) != filled_quantity
        or _metadata(existing["metadata_json"] if isinstance(existing["metadata_json"], Mapping) else json.loads(existing["metadata_json"] or "{}")) != dict(metadata)
    ):
        raise CustomerPaperIdempotencyConflict("order-event idempotency key conflicts with an immutable event")


async def _current_order_state(conn: Any, customer_id: int, order_id: str) -> str:
    row = (await conn.execute(text(
        """
        SELECT event_type FROM customer_paper.order_events
        WHERE customer_id=:customer_id AND order_id=:order_id
        ORDER BY id DESC LIMIT 1
        """
    ), {"customer_id": customer_id, "order_id": order_id})).first()
    return str(row[0]) if row is not None else "UNKNOWN"


async def submit_customer_paper_order(
    *,
    customer_id: int,
    client_order_id: str,
    venue: str,
    market_type: str,
    symbol: str,
    side: str,
    quantity: str | int | Decimal,
    currency: str,
    order_type: str = "MARKET",
    limit_price: str | int | Decimal | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist an immutable order intent in the isolated paper database."""
    customer_id = _customer_id(customer_id)
    client_id = _key(client_order_id, "client_order_id", 180)
    normalized_venue = str(venue or "").strip().lower()
    if not _VENUE_RE.fullmatch(normalized_venue):
        raise ValueError("venue must be a normalized provider identifier")
    normalized_market = str(market_type or "").strip().lower()
    if normalized_market not in _MARKET_TYPES:
        raise ValueError("customer paper lifecycle currently supports spot only; derivative, FX and commodity execution require separate models")
    normalized_symbol = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.fullmatch(normalized_symbol):
        raise ValueError("symbol is malformed")
    normalized_side = str(side or "").strip().upper()
    if normalized_side not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")
    normalized_order_type = str(order_type or "").strip().upper()
    if normalized_order_type not in {"MARKET", "LIMIT"}:
        raise ValueError("order_type must be MARKET or LIMIT")
    amount = _input_decimal(quantity, "quantity", positive=True)
    normalized_currency = str(currency or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(normalized_currency):
        raise ValueError("currency must be 2 to 12 uppercase alphanumeric characters")
    # This lifecycle models long-only spot assets in quote currency. Do not let a
    # derivative/FX/commodity contract or mismatched quote asset silently reuse it.
    symbol_parts = normalized_symbol.split("/")
    if len(symbol_parts) != 2 or not all(symbol_parts) or symbol_parts[1] != normalized_currency:
        raise ValueError("spot symbols must be BASE/QUOTE and QUOTE must match the ledger currency")
    limit = None if limit_price is None else _input_decimal(limit_price, "limit_price", positive=True)
    if normalized_order_type == "LIMIT" and limit is None:
        raise ValueError("LIMIT orders require a positive limit_price")
    if normalized_order_type == "MARKET" and limit is not None:
        raise ValueError("MARKET orders must not set a limit_price")
    safe_metadata = _metadata(metadata)
    payload = {
        "customer_id": customer_id, "client_order_id": client_id, "venue": normalized_venue,
        "market_type": normalized_market, "symbol": normalized_symbol, "side": normalized_side,
        "order_type": normalized_order_type, "quantity": _fmt(amount), "limit_price": _fmt(limit) if limit is not None else None,
        "currency": normalized_currency, "metadata": safe_metadata,
    }
    digest = _canonical_sha(payload)
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"paper-order-intent:{customer_id}:{client_id}"},
            )
            # Resolve idempotent retries before evaluating entry controls.
            existing_intent = (await conn.execute(text(
                """
                SELECT id, venue, market_type, symbol, side, order_type, quantity, limit_price, currency, metadata_json FROM customer_paper.orders
                WHERE customer_id=:customer_id AND client_order_id=:client_order_id
                """
            ), {"customer_id": customer_id, "client_order_id": client_id})).mappings().first()
            if existing_intent is not None:
                if not _existing_order_intent_matches(
                    existing_intent,
                    venue=normalized_venue, market_type=normalized_market,
                    symbol=normalized_symbol, side=normalized_side, order_type=normalized_order_type,
                    quantity=amount, limit_price=limit, currency=normalized_currency,
                    metadata=safe_metadata,
                ):
                    raise CustomerPaperIdempotencyConflict(
                        "client_order_id already exists for a different immutable order intent"
                    )
                return {
                    "status": "REPLAYED", "order_id": str(existing_intent["id"]),
                    "client_order_id": client_id,
                }

            new_owner = str(
                safe_metadata.get("execution_owner")
                or "manual_customer_api"
            )
            protective_exit = str(safe_metadata.get("order_role") or "").upper() == "PROTECTIVE_EXIT"
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"paper-market-intents:{customer_id}:{normalized_venue}:{normalized_market}:{normalized_symbol}"},
            )
            if not protective_exit:
                existing_market_orders = (await conn.execute(text(
                    """
                    SELECT o.client_order_id, o.metadata_json
                    FROM customer_paper.orders o
                    JOIN LATERAL (
                        SELECT event_type FROM customer_paper.order_events
                        WHERE customer_id=o.customer_id AND order_id=o.id
                        ORDER BY id DESC LIMIT 1
                    ) latest ON TRUE
                    WHERE o.customer_id=:customer_id
                      AND o.venue=:venue AND o.market_type=:market_type AND o.symbol=:symbol
                      AND latest.event_type IN ('SUBMITTED','PARTIALLY_FILLED')
                    """
                ), {
                    "customer_id": customer_id, "venue": normalized_venue,
                    "market_type": normalized_market, "symbol": normalized_symbol,
                })).mappings().all()
                for market_order in existing_market_orders:
                    if str(market_order["client_order_id"]) == client_id:
                        continue
                    raw_owner = market_order["metadata_json"]
                    if isinstance(raw_owner, str):
                        try:
                            raw_owner = json.loads(raw_owner)
                        except ValueError:
                            raw_owner = {}
                    prior_metadata = dict(raw_owner) if isinstance(raw_owner, Mapping) else {}
                    prior_execution_owner = str(
                        prior_metadata.get("execution_owner") or ""
                    ).strip()
                    if (
                        not prior_execution_owner
                        and str(prior_metadata.get("paper_flow_version") or "") == "1"
                    ):
                        raise CustomerPaperOrderConflict(
                            "An ownerless legacy customer paper order must be reconciled or expired before another order can be submitted for this market"
                        )
                    prior_owner = prior_execution_owner or "manual_customer_api"
                    if prior_owner != new_owner:
                        raise CustomerPaperOrderConflict(
                            "Manual and autonomous customer paper orders cannot coexist for the same market; reconcile the pending order first"
                        )

            # Ownership applies to open positions as well as pending orders. Without
            # this gate a manual API BUY could add to a bot-owned position (or a manual
            # SELL could interfere with the bot's position lifecycle), even if no order
            # happened to remain pending. Protective exits are the sole explicit bypass.
            if not protective_exit:
                position_owner_row = (await conn.execute(text(
                    """
                    SELECT pe.quantity_after, entry_order.metadata_json
                    FROM customer_paper.position_events AS pe
                    LEFT JOIN LATERAL (
                        SELECT entry_order.metadata_json
                        FROM customer_paper.position_events AS entry_event
                        JOIN customer_paper.fills AS entry_fill
                          ON entry_fill.id = entry_event.fill_id
                         AND entry_fill.customer_id = entry_event.customer_id
                        JOIN customer_paper.orders AS entry_order
                          ON entry_order.id = entry_fill.order_id
                         AND entry_order.customer_id = entry_fill.customer_id
                        WHERE entry_event.customer_id = pe.customer_id
                          AND entry_event.venue = pe.venue
                          AND entry_event.market_type = pe.market_type
                          AND entry_event.symbol = pe.symbol
                          AND entry_event.id <= pe.id
                          AND entry_event.quantity_before = 0
                          AND entry_event.quantity_after > 0
                          AND entry_order.side = 'BUY'
                        ORDER BY entry_event.id DESC
                        LIMIT 1
                    ) AS entry_order ON TRUE
                    WHERE pe.customer_id=:customer_id AND pe.venue=:venue
                      AND pe.market_type=:market_type AND pe.symbol=:symbol
                    ORDER BY pe.id DESC
                    LIMIT 1
                    """
                ), {
                    "customer_id": customer_id, "venue": normalized_venue,
                    "market_type": normalized_market, "symbol": normalized_symbol,
                })).first()
                if position_owner_row is not None and Decimal(position_owner_row[0]) > 0:
                    prior_position_metadata = position_owner_row[1]
                    if isinstance(prior_position_metadata, str):
                        try:
                            prior_position_metadata = json.loads(prior_position_metadata)
                        except ValueError:
                            prior_position_metadata = {}
                    prior_position_metadata = dict(prior_position_metadata) if isinstance(prior_position_metadata, Mapping) else {}
                    position_owner = str(
                        prior_position_metadata.get("execution_owner")
                        or "manual_customer_api"
                    )
                    if position_owner != new_owner:
                        raise CustomerPaperOrderConflict(
                            "Manual and autonomous customer paper flows cannot operate on the same open position; reconcile/close it through its owning flow"
                        )

            if normalized_side == "BUY" and bool(settings.discipline_enabled):
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": f"paper-entry-discipline:{customer_id}"},
                )
                now = datetime.now(timezone.utc)
                day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                todays_entries = (await conn.execute(text(
                    """
                    SELECT COUNT(*)
                    FROM customer_paper.orders o
                    JOIN LATERAL (
                        SELECT event_type FROM customer_paper.order_events
                        WHERE customer_id=o.customer_id AND order_id=o.id
                        ORDER BY id DESC LIMIT 1
                    ) latest ON TRUE
                    WHERE o.customer_id=:customer_id AND o.side='BUY'
                      AND o.created_at >= :day_start
                      AND (
                          latest.event_type IN ('SUBMITTED','PARTIALLY_FILLED','FILLED')
                          OR EXISTS (
                              SELECT 1 FROM customer_paper.fills f
                              WHERE f.customer_id=o.customer_id AND f.order_id=o.id
                          )
                      )
                    """
                ), {"customer_id": customer_id, "day_start": day_start})).scalar_one()
                if int(todays_entries or 0) >= int(settings.discipline_max_entries_per_day):
                    raise CustomerPaperOrderConflict(
                        "Trading-discipline daily entry limit reached for isolated paper ledger"
                    )
                cooldown_start = now - timedelta(
                    seconds=int(settings.discipline_entry_cooldown_seconds)
                )
                last_entry = (await conn.execute(text(
                    """
                    SELECT o.created_at
                    FROM customer_paper.orders o
                    JOIN LATERAL (
                        SELECT event_type FROM customer_paper.order_events
                        WHERE customer_id=o.customer_id AND order_id=o.id
                        ORDER BY id DESC LIMIT 1
                    ) latest ON TRUE
                    WHERE o.customer_id=:customer_id AND o.side='BUY'
                      AND o.created_at >= :cooldown_start
                      AND (
                          latest.event_type IN ('SUBMITTED','PARTIALLY_FILLED','FILLED')
                          OR EXISTS (
                              SELECT 1 FROM customer_paper.fills f
                              WHERE f.customer_id=o.customer_id AND f.order_id=o.id
                          )
                      )
                    ORDER BY o.created_at DESC, o.client_order_id DESC
                    LIMIT 1
                    """
                ), {"customer_id": customer_id, "cooldown_start": cooldown_start})).scalar_one_or_none()
                if last_entry is not None:
                    if last_entry.tzinfo is None or last_entry.utcoffset() is None:
                        last_entry = last_entry.replace(tzinfo=timezone.utc)
                    if (now - last_entry.astimezone(timezone.utc)).total_seconds() < int(settings.discipline_entry_cooldown_seconds):
                        raise CustomerPaperOrderConflict(
                            "Trading-discipline entry cooldown is active for isolated paper ledger"
                        )

            row = (await conn.execute(text(
                """
                INSERT INTO customer_paper.orders
                    (id, customer_id, client_order_id, venue, market_type, symbol, side, order_type,
                     quantity, limit_price, currency, payload_sha256, metadata_json)
                VALUES
                    (:id, :customer_id, :client_order_id, :venue, :market_type, :symbol, :side, :order_type,
                     :quantity, :limit_price, :currency, :payload_sha256, CAST(:metadata AS jsonb))
                ON CONFLICT (customer_id, client_order_id) DO NOTHING
                RETURNING id
                """
            ), {
                "id": str(uuid.uuid4()), "customer_id": customer_id, "client_order_id": client_id,
                "venue": normalized_venue, "market_type": normalized_market, "symbol": normalized_symbol,
                "side": normalized_side, "order_type": normalized_order_type, "quantity": amount,
                "limit_price": limit, "currency": normalized_currency, "payload_sha256": digest,
                "metadata": json.dumps(safe_metadata, sort_keys=True, separators=(",", ":"), allow_nan=False),
            })).first()
            if row is None:
                existing = (await conn.execute(text(
                    """
                    SELECT id, venue, market_type, symbol, side, order_type, quantity, limit_price, currency, metadata_json FROM customer_paper.orders
                    WHERE customer_id=:customer_id AND client_order_id=:client_order_id
                    """
                ), {"customer_id": customer_id, "client_order_id": client_id})).mappings().first()
                if existing is None or not _existing_order_intent_matches(
                    existing,
                    venue=normalized_venue,
                    market_type=normalized_market,
                    symbol=normalized_symbol,
                    side=normalized_side,
                    order_type=normalized_order_type,
                    quantity=amount,
                    limit_price=limit,
                    currency=normalized_currency,
                    metadata=safe_metadata,
                ):
                    raise CustomerPaperIdempotencyConflict(
                        "client_order_id already exists for a different immutable order intent"
                    )
                return {
                    "status": "REPLAYED", "order_id": str(existing["id"]),
                    "client_order_id": client_id,
                }
            order_id = str(row[0])
            await _insert_order_event(
                conn, customer_id=customer_id, order_id=order_id,
                event_key=f"order-submitted:{digest}", event_type="SUBMITTED",
                filled_quantity=Decimal("0"), metadata={"payload_sha256": digest},
            )
        return {"status": "APPENDED", "order_id": order_id, "client_order_id": client_id, "payload_sha256": digest}
    finally:
        await engine.dispose()

 
async def register_customer_paper_market_bar(
    *,
    venue: str,
    symbol: str,
    timeframe: str,
    bar_at: datetime | str,
    bar_data_sha256: str,
    base_volume: str | int | Decimal,
    participation_rate: str | int | Decimal,
) -> dict[str, str]:
    """Persist a stable, shared bar budget before any tenant can consume its liquidity.

    Only public market metadata is stored. The bar identity excludes fetched-at time so
    that retries for the same completed candle share one capacity record; immutable OHLCV
    digest equality rejects conflicting source payloads for that candle.
    """
    normalized_venue = str(venue or "").strip().lower()
    if not _VENUE_RE.fullmatch(normalized_venue):
        raise ValueError("venue must be a normalized provider identifier")
    normalized_symbol = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.fullmatch(normalized_symbol):
        raise ValueError("symbol is malformed")
    normalized_timeframe = str(timeframe or "").strip().lower()
    if normalized_timeframe not in {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}:
        raise ValueError("unsupported market-bar timeframe")
    try:
        stamp = bar_at if isinstance(bar_at, datetime) else datetime.fromisoformat(str(bar_at).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("bar_at must be an ISO timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("bar_at must be timezone-aware")
    stamp = stamp.astimezone(timezone.utc)
    stamp_text = stamp.isoformat()
    digest = str(bar_data_sha256 or "").strip().lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("bar_data_sha256 must be a SHA-256 hex digest")
    volume = _input_decimal(base_volume, "base_volume", non_negative=True)
    try:
        participation = Decimal(str(participation_rate))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("participation_rate must be a finite decimal between zero and one") from exc
    if not participation.is_finite() or participation < 0 or participation > 1:
        raise ValueError("participation_rate must be between zero and one")
    capacity = _money(volume * participation, "market bar capacity")
    bar_key = hashlib.sha256(
        f"paper-market-bar-v1|{normalized_venue}|spot|{normalized_symbol}|{normalized_timeframe}|{stamp_text}".encode("utf-8")
    ).hexdigest()
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"paper-market-bar:{bar_key}"},
            )
            inserted = (await conn.execute(text(
                """
                INSERT INTO customer_paper.market_bar_budgets
                    (bar_key, venue, market_type, symbol, timeframe, bar_at,
                     bar_data_sha256, base_volume, capacity)
                VALUES
                    (:bar_key, :venue, 'spot', :symbol, :timeframe, :bar_at,
                     :bar_data_sha256, :base_volume, :capacity)
                ON CONFLICT (bar_key) DO NOTHING
                RETURNING bar_key
                """
            ), {
                "bar_key": bar_key, "venue": normalized_venue, "symbol": normalized_symbol,
                "timeframe": normalized_timeframe, "bar_at": stamp, "bar_data_sha256": digest,
                "base_volume": volume, "capacity": capacity,
            })).first()
            row = (await conn.execute(text(
                """
                SELECT venue, market_type, symbol, timeframe, bar_at, bar_data_sha256,
                       base_volume, capacity
                FROM customer_paper.market_bar_budgets WHERE bar_key=:bar_key
                """
            ), {"bar_key": bar_key})).mappings().first()
            if row is None:
                raise CustomerPaperLedgerInvariantError("market bar budget could not be read after insert")
            same_bar = (
                str(row["venue"]) == normalized_venue
                and str(row["market_type"]) == "spot"
                and str(row["symbol"]) == normalized_symbol
                and str(row["timeframe"]) == normalized_timeframe
                and row["bar_at"].astimezone(timezone.utc) == stamp
                and str(row["bar_data_sha256"]) == digest
                and Decimal(row["base_volume"]) == volume
                and Decimal(row["capacity"]) == capacity
            )
            if not same_bar:
                raise CustomerPaperOrderConflict(
                    "completed-bar provenance conflicts with the immutable shared paper budget"
                )
            consumed = Decimal((await conn.execute(text(
                "SELECT COALESCE(SUM(allocated_quantity), 0) FROM customer_paper.market_bar_allocations WHERE bar_key=:bar_key"
            ), {"bar_key": bar_key})).scalar_one())
            available = capacity - consumed
            if available < 0:
                raise CustomerPaperLedgerInvariantError("persisted market-bar allocations exceed their capacity")
        return {
            "status": "APPENDED" if inserted is not None else "REPLAYED",
            "bar_key": bar_key,
            "capacity": _fmt(capacity),
            "consumed": _fmt(consumed),
            "available": _fmt(available),
            "bar_at": stamp_text,
        }
    finally:
        await engine.dispose()


async def verify_customer_paper_market_bar_provenance(
    *,
    venue: str,
    symbol: str,
    timeframe: str,
    bar_at: datetime | str,
    bar_data_sha256: str,
    base_volume: str | int | Decimal,
) -> dict[str, str]:
    """Verify an existing fill's candle against its immutable shared-bar record.

    This is intentionally read-only and does not recompute capacity from the current
    participation-rate setting. Historical fills remain replayable after that setting
    changes, but a changed digest, timestamp, or base volume is rejected.
    """
    normalized_venue = str(venue or "").strip().lower()
    if not _VENUE_RE.fullmatch(normalized_venue):
        raise ValueError("venue must be a normalized provider identifier")
    normalized_symbol = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.fullmatch(normalized_symbol):
        raise ValueError("symbol is malformed")
    normalized_timeframe = str(timeframe or "").strip().lower()
    if normalized_timeframe not in {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}:
        raise ValueError("unsupported market-bar timeframe")
    try:
        stamp = (
            bar_at
            if isinstance(bar_at, datetime)
            else datetime.fromisoformat(str(bar_at).replace("Z", "+00:00"))
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("bar_at must be an ISO timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("bar_at must be timezone-aware")
    stamp = stamp.astimezone(timezone.utc)
    digest = str(bar_data_sha256 or "").strip().lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("bar_data_sha256 must be a SHA-256 hex digest")
    volume = _input_decimal(base_volume, "base_volume", non_negative=True)
    bar_key = hashlib.sha256(
        f"paper-market-bar-v1|{normalized_venue}|spot|{normalized_symbol}|{normalized_timeframe}|{stamp.isoformat()}".encode("utf-8")
    ).hexdigest()

    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            row = (await conn.execute(text(
                """
                SELECT venue, market_type, symbol, timeframe, bar_at,
                       bar_data_sha256, base_volume, capacity
                FROM customer_paper.market_bar_budgets
                WHERE bar_key=:bar_key
                """
            ), {"bar_key": bar_key})).mappings().first()
        if row is None:
            raise CustomerPaperOrderConflict(
                "existing paper fill has no matching immutable shared-bar provenance"
            )
        stored_at = row["bar_at"]
        if isinstance(stored_at, str):
            stored_at = datetime.fromisoformat(stored_at.replace("Z", "+00:00"))
        if (
            str(row["venue"]) != normalized_venue
            or str(row["market_type"]) != "spot"
            or str(row["symbol"]) != normalized_symbol
            or str(row["timeframe"]) != normalized_timeframe
            or stored_at.astimezone(timezone.utc) != stamp
            or str(row["bar_data_sha256"]).strip().lower() != digest
            or Decimal(row["base_volume"]) != volume
        ):
            raise CustomerPaperOrderConflict(
                "replayed completed-bar provenance conflicts with the immutable shared paper budget"
            )
        return {
            "status": "VERIFIED",
            "bar_key": bar_key,
            "bar_at": stamp.isoformat(),
            "capacity": _fmt(Decimal(row["capacity"])),
        }
    finally:
        await engine.dispose()


async def get_customer_paper_fill_for_bar(
    *, customer_id: int, client_order_id: str, bar_key: str
) -> dict[str, Any] | None:
    """Return the immutable fill already recorded for this order/bar, for safe same-bar retries."""
    customer_id = _customer_id(customer_id)
    client_id = _key(client_order_id, "client_order_id", 180)
    normalized_bar_key = _key(bar_key, "bar_key", 180)
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            row = (await conn.execute(text(
                """
                SELECT f.id, f.idempotency_key, f.quantity, f.price, f.fee_amount, f.bar_key,
                       f.order_id, f.metadata_json
                FROM customer_paper.fills AS f
                JOIN customer_paper.orders AS o
                  ON o.id=f.order_id AND o.customer_id=f.customer_id
                WHERE f.customer_id=:customer_id
                  AND o.client_order_id=:client_order_id
                  AND f.bar_key=:bar_key
                LIMIT 1
                """
            ), {
                "customer_id": customer_id,
                "client_order_id": client_id,
                "bar_key": normalized_bar_key,
            })).mappings().first()
        if row is None:
            return None
        stored_metadata = row["metadata_json"]
        if isinstance(stored_metadata, str):
            try:
                stored_metadata = json.loads(stored_metadata)
            except (TypeError, ValueError):
                stored_metadata = {}
        stored_metadata = dict(stored_metadata) if isinstance(stored_metadata, Mapping) else {}
        return {
            "status": "REPLAYED",
            "fill_id": str(row["id"]),
            "order_id": str(row["order_id"]),
            "idempotency_key": str(row["idempotency_key"]),
            "bar_key": str(row["bar_key"]),
            "quantity": _fmt(Decimal(row["quantity"])),
            "price": _fmt(Decimal(row["price"])),
            "fee_amount": _fmt(Decimal(row["fee_amount"])),
            "execution_model": stored_metadata.get("execution_model"),
        }
    finally:
        await engine.dispose()


async def record_customer_paper_fill(
    *,
    customer_id: int,
    client_order_id: str,
    idempotency_key: str,
    bar_key: str,
    quantity: str | int | Decimal,
    price: str | int | Decimal,
    fee_amount: str | int | Decimal = "0",
    execution_model: Mapping[str, Any] | None = None,
    enforce_market_bar_budget: bool = False,
    group_mark_prices: Mapping[tuple[str, str, str], object] | None = None,
    group_mark_prices_loader: Callable[
        [], Awaitable[Mapping[tuple[str, str, str], object]]
    ] | None = None,
) -> dict[str, Any]:
    """Atomically append one simulated fill, fee, position event and balanced journal.

    Only BUY entries and SELLs that close an existing long spot-style position are
    supported. Shorting, overfills, off-limit fills, negative cash and duplicate
    order/bar attempts fail closed. The unique bar key and idempotency digest make
    retries safe across worker restarts.
    """
    customer_id = _customer_id(customer_id)
    client_id = _key(client_order_id, "client_order_id", 180)
    fill_key = _key(idempotency_key, "idempotency_key", 150)
    normalized_bar_key = _key(bar_key, "bar_key", 180)
    requested_amount = _input_decimal(quantity, "quantity", positive=True)
    amount = requested_amount
    fill_price = _input_decimal(price, "price", positive=True)
    requested_fee = _input_decimal(fee_amount, "fee_amount", non_negative=True)
    fee = requested_fee
    execution_model_metadata = _metadata(execution_model) if execution_model is not None else None
    # Obtain a validated group mark only after the full ledger readiness
    # preflight. A mark fetched before preflight can age beyond the five-second
    # limit while database identity and RLS checks run.
    await _assert_customer_paper_ready()
    if group_mark_prices_loader is not None and group_mark_prices is not None:
        raise ValueError("provide either group_mark_prices or group_mark_prices_loader, not both")
    engine = _paper_engine()
    try:
        async with engine.connect() as conn:
            risk_lock_acquisition_attempted = False
            risk_budget_lock_keys: list[str] = []
            try:
                # Read the immutable order side, then finish the read transaction
                # before taking a session-level customer lock. This connection stays
                # checked out, but no database transaction or row lock remains open
                # while fresh quotes are fetched from providers.
                async with conn.begin():
                    await _set_tenant(conn, customer_id)
                    preflight_order = (await conn.execute(text(
                        """
                        SELECT side FROM customer_paper.orders
                        WHERE customer_id=:customer_id AND client_order_id=:client_order_id
                        """
                    ), {"customer_id": customer_id, "client_order_id": client_id})).mappings().first()
                if preflight_order is None:
                    raise CustomerPaperOrderConflict("customer paper order does not exist for this tenant")

                if str(preflight_order["side"] or "").upper() == "BUY":
                    # New workers serialize all customer BUY budgets while current
                    # marks are fetched. Keep the legacy per-group locks out of this
                    # preflight phase: old workers acquire order/bar locks before their
                    # group lock, so taking group locks here would invert lock order.
                    risk_lock_key = f"paper-risk-budget:{customer_id}"
                    # Mark the attempt before awaiting PostgreSQL. If the
                    # response is lost after the server grants the session lock,
                    # the connection must be invalidated rather than returned pooled.
                    risk_lock_acquisition_attempted = True
                    await conn.execute(
                        text("SELECT pg_advisory_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": risk_lock_key},
                    )
                    # Only confirmed acquisitions are eligible for unlock. A lock
                    # wait failure must not be mislabeled as a release failure.
                    risk_budget_lock_keys.append(risk_lock_key)
                    # Session-level locks survive COMMIT. End the implicit transaction
                    # before any provider/network call.
                    await conn.commit()
                    if group_mark_prices_loader is not None:
                        try:
                            group_mark_prices = await group_mark_prices_loader()
                        except CustomerPaperMarkVerificationError:
                            raise
                        except CustomerPaperLedgerBlocked:
                            raise
                        except Exception as exc:
                            raise CustomerPaperMarkVerificationError(
                                "current correlation-group marks could not be verified"
                            ) from exc
                        if not isinstance(group_mark_prices, Mapping):
                            raise CustomerPaperMarkVerificationError(
                                "current correlation-group mark loader returned invalid data"
                            )

                # Re-read the order and all position state after quote collection.
                # The session advisory lock serializes this customer's BUY fills
                # without holding a transaction open during provider calls.
                async with conn.begin():
                    await _set_tenant(conn, customer_id)
                    order = (await conn.execute(text(
                        """
                        SELECT id, venue, market_type, symbol, side, order_type, quantity, limit_price, currency, metadata_json
                        FROM customer_paper.orders
                        WHERE customer_id=:customer_id AND client_order_id=:client_order_id
                        """
                    ), {"customer_id": customer_id, "client_order_id": client_id})).mappings().first()
                    if order is None:
                        raise CustomerPaperOrderConflict("customer paper order does not exist for this tenant")
                    order_id = str(order["id"])
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": f"paper-order-fill:{customer_id}:{order_id}"},
                    )
                    if enforce_market_bar_budget:
                        await conn.execute(
                            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                            {"lock_key": f"paper-market-bar:{normalized_bar_key}"},
                        )
                    if str(preflight_order["side"] or "").upper() == "BUY":
                        # Preserve compatibility with older workers that still use
                        # per-group xact locks. Acquire them only after order and bar
                        # locks, matching the legacy lock order and avoiding roll-deploy
                        # deadlocks. Sorted acquisition is deterministic across workers.
                        for group in RISK_GROUPS:
                            await conn.execute(
                                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                                {"lock_key": f"paper-correlation-group:{customer_id}:{group}"},
                            )
                    currency = str(order["currency"])
                    payload = {
                        "customer_id": customer_id, "order_id": order_id, "idempotency_key": fill_key,
                        "bar_key": normalized_bar_key, "quantity": _fmt(requested_amount), "price": _fmt(fill_price),
                        "fee_amount": _fmt(requested_fee), "currency": currency,
                    }
                    if execution_model_metadata is not None:
                        payload["execution_model"] = execution_model_metadata
                    digest = _canonical_sha(payload)
                    existing = (await conn.execute(text(
                        """
                        SELECT id, payload_sha256, metadata_json FROM customer_paper.fills
                        WHERE customer_id=:customer_id AND idempotency_key=:idempotency_key
                        """
                    ), {"customer_id": customer_id, "idempotency_key": fill_key})).first()
                    if existing is not None:
                        if str(existing[1]) != digest:
                            raise CustomerPaperIdempotencyConflict(
                                "fill idempotency key already exists for a different fill payload"
                            )
                        replay_metadata = _metadata(existing[2])
                        return {
                            "status": "REPLAYED",
                            "fill_id": str(existing[0]),
                            "idempotency_key": fill_key,
                            **({"execution_model": replay_metadata["execution_model"]}
                               if isinstance(replay_metadata.get("execution_model"), Mapping) else {}),
                        }

                    duplicate_bar = (await conn.execute(text(
                        """
                        SELECT id FROM customer_paper.fills
                        WHERE customer_id=:customer_id AND order_id=:order_id AND bar_key=:bar_key
                        """
                    ), {"customer_id": customer_id, "order_id": order_id, "bar_key": normalized_bar_key})).first()
                    if duplicate_bar is not None:
                        raise CustomerPaperIdempotencyConflict(
                            "an order may receive at most one fill attempt per completed bar"
                        )
                    status = await _current_order_state(conn, customer_id, order_id)
                    if status not in {"SUBMITTED", "PARTIALLY_FILLED"}:
                        raise CustomerPaperOrderConflict(f"order is not fillable from state {status}")
                    total_filled = Decimal((await conn.execute(text(
                        "SELECT COALESCE(SUM(quantity), 0) FROM customer_paper.fills WHERE customer_id=:customer_id AND order_id=:order_id"
                    ), {"customer_id": customer_id, "order_id": order_id})).scalar_one())
                    order_quantity = Decimal(order["quantity"])
                    venue = str(order["venue"])
                    market_type = str(order["market_type"])
                    symbol = str(order["symbol"])
                    stored_metadata = order["metadata_json"]
                    if isinstance(stored_metadata, str):
                        try:
                            stored_metadata = json.loads(stored_metadata)
                        except ValueError:
                            stored_metadata = {}
                    order_metadata = dict(stored_metadata) if isinstance(stored_metadata, Mapping) else {}
                    if enforce_market_bar_budget:
                        budget = (await conn.execute(text(
                            """
                            SELECT venue, market_type, symbol, timeframe, bar_at, capacity
                            FROM customer_paper.market_bar_budgets WHERE bar_key=:bar_key
                            """
                        ), {"bar_key": normalized_bar_key})).mappings().first()
                        if budget is None:
                            raise CustomerPaperOrderConflict("fill lacks a registered immutable market-bar budget")
                        if (
                            str(budget["venue"]) != venue
                            or str(budget["market_type"]) != market_type
                            or str(budget["symbol"]) != symbol
                            or str(order_metadata.get("exchange") or "") != venue
                            or str(order_metadata.get("timeframe") or "") != str(budget["timeframe"])
                        ):
                            raise CustomerPaperOrderConflict("market-bar budget does not match the persisted order market")
                        try:
                            submitted_at = datetime.fromisoformat(str(order_metadata["submission_bar_at"]).replace("Z", "+00:00"))
                        except (KeyError, TypeError, ValueError) as exc:
                            raise CustomerPaperOrderConflict("persisted paper order has no valid submission-bar timestamp") from exc
                        if submitted_at.tzinfo is None or submitted_at.utcoffset() is None:
                            raise CustomerPaperOrderConflict("persisted paper order submission timestamp is not timezone-aware")
                        if budget["bar_at"].astimezone(timezone.utc) <= submitted_at.astimezone(timezone.utc):
                            raise CustomerPaperOrderConflict("paper fills must use a completed bar strictly after the submission bar")
                        expected_bar_key = hashlib.sha256(
                            f"paper-market-bar-v1|{venue}|spot|{symbol}|{budget['timeframe']}|{budget['bar_at'].astimezone(timezone.utc).isoformat()}".encode("utf-8")
                        ).hexdigest()
                        if expected_bar_key != normalized_bar_key:
                            raise CustomerPaperOrderConflict("market-bar key does not match persisted bar identity")
                        consumed = Decimal((await conn.execute(text(
                            "SELECT COALESCE(SUM(allocated_quantity), 0) FROM customer_paper.market_bar_allocations WHERE bar_key=:bar_key"
                        ), {"bar_key": normalized_bar_key})).scalar_one())
                        available = Decimal(budget["capacity"]) - consumed
                        remaining = order_quantity - total_filled
                        if available < 0 or remaining < 0:
                            raise CustomerPaperLedgerInvariantError("paper bar allocation or order fill totals are inconsistent")
                        amount = min(requested_amount, remaining, available)
                        if amount <= 0:
                            return {
                                "status": "NO_LIQUIDITY", "order_id": order_id, "bar_key": normalized_bar_key,
                                "available_quantity": _fmt(max(Decimal("0"), available)),
                            }
                        if amount < requested_amount and execution_model_metadata is not None:
                            return {
                                "status": "NO_LIQUIDITY",
                                "order_id": order_id,
                                "bar_key": normalized_bar_key,
                                "available_quantity": _fmt(max(Decimal("0"), available)),
                                "requested_quantity": _fmt(requested_amount),
                                "reason": "shared bar capacity changed after calibrated fill estimation",
                            }
                        if amount < requested_amount:
                            fee = _money(requested_fee * amount / requested_amount, "pro-rated fill fee")
                        else:
                            fee = requested_fee
                    elif total_filled + amount > order_quantity:
                        raise CustomerPaperOrderConflict("simulated fill would exceed the immutable order quantity")
                    limit = Decimal(order["limit_price"]) if order["limit_price"] is not None else None
                    side = str(order["side"])
                    if limit is not None and ((side == "BUY" and fill_price > limit) or (side == "SELL" and fill_price < limit)):
                        raise CustomerPaperOrderConflict("fill price violates the immutable limit price")

                    if side == "BUY":
                        if not risk_budget_lock_keys:
                            raise CustomerPaperLedgerInvariantError(
                                "customer risk-budget lock was not acquired before the BUY transaction"
                            )
                        cap = Decimal(str(settings.correlation_group_cap_usd))
                        if not cap.is_finite() or cap < 0:
                            raise CustomerPaperLedgerInvariantError("correlation-group cap is not a finite non-negative amount")
                        latest_positions = (await conn.execute(text("""
                            SELECT DISTINCT ON (venue, market_type, symbol)
                                   venue, market_type, symbol, quantity_after, average_entry_after
                            FROM customer_paper.position_events
                            WHERE customer_id = :customer_id
                            ORDER BY venue, market_type, symbol, id DESC
                        """), {"customer_id": customer_id})).mappings().all()
                        existing_group_notional = Decimal("0")
                        for current_position in latest_positions:
                            current_symbol = str(current_position["symbol"] or "")
                            if not shares_risk_budget(symbol, current_symbol):
                                continue
                            current_quantity = Decimal(str(current_position["quantity_after"] or "0"))
                            if not current_quantity.is_finite():
                                raise CustomerPaperLedgerInvariantError(
                                    "current correlation-group position quantity is not finite"
                                )
                            if current_quantity == 0:
                                continue
                            average_entry = Decimal(str(current_position["average_entry_after"] or "0"))
                            if not average_entry.is_finite() or average_entry <= 0:
                                raise CustomerPaperLedgerInvariantError(
                                    "current correlation-group position has no valid entry valuation"
                                )
                            mark_key = (
                                str(current_position["venue"] or "").strip().lower(),
                                str(current_position["market_type"] or "").strip().lower(),
                                current_symbol.strip().upper(),
                            )
                            raw_mark = (group_mark_prices or {}).get(mark_key)
                            if raw_mark is None:
                                raise CustomerPaperMarkVerificationError(
                                    "current mark is missing for an open correlation-group position; refusing to add exposure"
                                )
                            if not isinstance(raw_mark, Mapping):
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark must include a price and quote timestamp"
                                )
                            try:
                                mark_price = Decimal(str(raw_mark.get("price")))
                                raw_quote_timestamp = str(
                                    raw_mark.get("quote_timestamp_utc") or ""
                                ).strip()
                                mark_timestamp = datetime.fromisoformat(
                                    raw_quote_timestamp.replace("Z", "+00:00")
                                )
                            except (InvalidOperation, TypeError, ValueError) as exc:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark or quote timestamp is invalid"
                                ) from exc
                            if mark_timestamp.tzinfo is None or mark_timestamp.utcoffset() is None:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark timestamp must be timezone-aware"
                                )
                            mark_age_seconds = (
                                datetime.now(timezone.utc)
                                - mark_timestamp.astimezone(timezone.utc)
                            ).total_seconds()
                            if mark_age_seconds < -1.0 or mark_age_seconds > 5.0:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark is stale or from the future"
                                )
                            if not mark_price.is_finite() or mark_price <= 0:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark is not finite and positive"
                                )
                            # A price drop must not free cap headroom below the booked entry cost.
                            # Value exposure at the higher of its booked average entry or latest verified market mark.
                            existing_group_notional += abs(current_quantity) * max(average_entry, mark_price)

                        projected_notional = existing_group_notional + amount * fill_price
                        if projected_notional > cap:
                            # Preserve safe partial fills where there is headroom; never append a
                            # fill whose actual fill-price notional would exceed the shared cap.
                            headroom = max(Decimal("0"), cap - existing_group_notional)
                            with localcontext() as calculation:
                                calculation.prec = 50
                                cap_quantity = (headroom / fill_price).quantize(
                                    _AMOUNT_QUANTUM, rounding=ROUND_DOWN
                                )
                            previous_amount = amount
                            amount = min(amount, cap_quantity)
                            if amount <= 0:
                                return {
                                    "status": "NO_CORRELATION_GROUP_HEADROOM",
                                    "order_id": order_id,
                                    "bar_key": normalized_bar_key,
                                    "existing_group_notional": _fmt(existing_group_notional),
                                    "cap_usd": _fmt(cap),
                                }
                            if amount < previous_amount and execution_model_metadata is not None:
                                return {
                                    "status": "NO_CORRELATION_GROUP_HEADROOM",
                                    "order_id": order_id,
                                    "bar_key": normalized_bar_key,
                                    "existing_group_notional": _fmt(existing_group_notional),
                                    "cap_usd": _fmt(cap),
                                    "reason": "correlation-group capacity changed after calibrated fill estimation",
                                }
                            if amount < previous_amount:
                                fee = _money(
                                    fee * amount / previous_amount,
                                    "correlation-cap prorated fill fee",
                                )

                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": f"paper-position:{customer_id}:{venue}:{market_type}:{symbol}"},
                    )
                    position = (await conn.execute(text(
                        """
                        SELECT pe.quantity_after, pe.average_entry_after, pe.cost_basis_after,
                               pe.realized_pnl_after, entry_order.metadata_json AS entry_metadata
                        FROM customer_paper.position_events AS pe
                        LEFT JOIN LATERAL (
                            SELECT opening_order.metadata_json
                            FROM customer_paper.position_events AS opening_event
                            JOIN customer_paper.fills AS opening_fill
                              ON opening_fill.id = opening_event.fill_id
                             AND opening_fill.customer_id = opening_event.customer_id
                            JOIN customer_paper.orders AS opening_order
                              ON opening_order.id = opening_fill.order_id
                             AND opening_order.customer_id = opening_fill.customer_id
                            WHERE opening_event.customer_id = pe.customer_id
                              AND opening_event.venue = pe.venue
                              AND opening_event.market_type = pe.market_type
                              AND opening_event.symbol = pe.symbol
                              AND opening_event.id <= pe.id
                              AND opening_event.quantity_before = 0
                              AND opening_event.quantity_after > 0
                              AND opening_order.side = 'BUY'
                            ORDER BY opening_event.id DESC
                            LIMIT 1
                        ) AS entry_order ON TRUE
                        WHERE pe.customer_id=:customer_id AND pe.venue=:venue
                          AND pe.market_type=:market_type AND pe.symbol=:symbol
                        ORDER BY pe.id DESC
                        LIMIT 1
                        """
                    ), {"customer_id": customer_id, "venue": venue, "market_type": market_type, "symbol": symbol})).first()
                    quantity_before = Decimal(position[0]) if position is not None else Decimal("0")
                    if quantity_before > 0:
                        position_metadata = position[4] if position is not None else {}
                        if isinstance(position_metadata, str):
                            try:
                                position_metadata = json.loads(position_metadata)
                            except ValueError:
                                position_metadata = {}
                        position_metadata = (
                            dict(position_metadata)
                            if isinstance(position_metadata, Mapping)
                            else {}
                        )
                        position_owner = str(
                            position_metadata.get("execution_owner") or "manual_customer_api"
                        ).strip()
                        order_owner = str(
                            order_metadata.get("execution_owner") or "manual_customer_api"
                        ).strip()
                        if position_owner != order_owner:
                            action = "SELL" if side == "SELL" else "BUY"
                            raise CustomerPaperOrderConflict(
                                f"{action} fill owner does not match the owner of the open customer paper position"
                            )
                    average_before = Decimal(position[1]) if position is not None else Decimal("0")
                    cost_before = Decimal(position[2]) if position is not None else Decimal("0")
                    realized_before = Decimal(position[3]) if position is not None else Decimal("0")
                    notional = _money(amount * fill_price, "fill notional")
                    if side == "BUY":
                        quantity_after = _money(quantity_before + amount, "position quantity after BUY")
                        cost_after = _money(cost_before + notional, "position cost basis after BUY")
                        position_delta = notional
                        realized = Decimal("0")
                        average_after = _money(cost_after / quantity_after, "average entry price after BUY")
                    else:
                        if quantity_before <= 0 or amount > quantity_before:
                            raise CustomerPaperOrderConflict("SELL fills cannot create a short position or exceed the open long quantity")
                        cost_closed = cost_before if amount == quantity_before else _money(cost_before * amount / quantity_before, "closed position cost basis")
                        quantity_after = _money(quantity_before - amount, "position quantity after SELL")
                        cost_after = _money(cost_before - cost_closed, "position cost basis after SELL")
                        if quantity_after == 0:
                            cost_after = Decimal("0")
                            average_after = Decimal("0")
                        else:
                            average_after = _money(cost_after / quantity_after, "average entry price after SELL")
                        position_delta = -cost_closed
                        realized = _money(notional - cost_closed, "realized P&L")
                    pnl_delta = -realized
                    cash_delta = _money((-notional if side == "BUY" else notional) - fee, "cash delta")
                    realized_after = _money(realized_before + realized, "cumulative realized P&L")
                    # Serialize cash checks across different symbols for this tenant/currency.
                    # The position lock alone is insufficient: concurrent orders in two symbols
                    # otherwise can both spend the same available paper cash.
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": "paper-cash:" + str(customer_id) + ":" + currency},
                    )
                    cash_before = Decimal((await conn.execute(text(
                        """
                        SELECT COALESCE(SUM(l.signed_amount), 0)
                        FROM customer_paper.accounts a
                        LEFT JOIN customer_paper.journal_lines l
                          ON l.account_id=a.id AND l.customer_id=a.customer_id AND l.currency=a.currency
                        WHERE a.customer_id=:customer_id AND a.currency=:currency AND a.account_code='PAPER_CASH'
                        """
                    ), {"customer_id": customer_id, "currency": currency})).scalar_one())
                    if cash_before + cash_delta < 0:
                        raise CustomerPaperCashShortfall("paper fill would overdraw the customer's paper cash")

                    fill_id = str(uuid.uuid4())
                    filled_row = (await conn.execute(text(
                        """
                        INSERT INTO customer_paper.fills
                            (id, customer_id, order_id, idempotency_key, bar_key, venue, market_type, symbol, side,
                             quantity, price, fee_amount, currency, realized_pnl, cash_delta, position_delta, pnl_delta,
                             quantity_before, average_entry_before, cost_basis_before,
                             quantity_after, average_entry_after, cost_basis_after,
                             realized_pnl_before, realized_pnl_after, payload_sha256, metadata_json)
                        VALUES
                            (:id, :customer_id, :order_id, :idempotency_key, :bar_key, :venue, :market_type, :symbol, :side,
                             :quantity, :price, :fee_amount, :currency, :realized_pnl, :cash_delta, :position_delta, :pnl_delta,
                             :quantity_before, :average_entry_before, :cost_basis_before,
                             :quantity_after, :average_entry_after, :cost_basis_after,
                             :realized_pnl_before, :realized_pnl_after, :payload_sha256, CAST(:metadata AS jsonb))
                        ON CONFLICT (customer_id, idempotency_key) DO NOTHING
                        RETURNING id
                        """
                    ), {
                        "id": fill_id, "customer_id": customer_id, "order_id": order_id, "idempotency_key": fill_key,
                        "bar_key": normalized_bar_key, "venue": venue, "market_type": market_type, "symbol": symbol,
                        "side": side, "quantity": amount, "price": fill_price, "fee_amount": fee, "currency": currency,
                        "realized_pnl": realized, "cash_delta": cash_delta, "position_delta": position_delta, "pnl_delta": pnl_delta,
                        "quantity_before": quantity_before, "average_entry_before": average_before, "cost_basis_before": cost_before,
                        "quantity_after": quantity_after, "average_entry_after": average_after, "cost_basis_after": cost_after,
                        "realized_pnl_before": realized_before, "realized_pnl_after": realized_after,
                        "payload_sha256": digest,
                        "metadata": json.dumps(
                            {
                                "bar_key": normalized_bar_key,
                                "input_sha256": digest,
                                **({"execution_model": execution_model_metadata} if execution_model_metadata is not None else {}),
                            },
                            sort_keys=True, separators=(",", ":"),
                        ),
                    })).first()
                    if filled_row is None:
                        raise CustomerPaperIdempotencyConflict("fill idempotency key raced with a concurrent request")
                    if enforce_market_bar_budget:
                        await conn.execute(text(
                            """
                            INSERT INTO customer_paper.market_bar_allocations
                                (allocation_id, bar_key, allocated_quantity)
                            VALUES (:allocation_id, :bar_key, :allocated_quantity)
                            """
                        ), {
                            "allocation_id": fill_id,
                            "bar_key": normalized_bar_key,
                            "allocated_quantity": amount,
                        })

                    journal_lines: list[dict[str, Any]] = [
                        {"account_code": "PAPER_CASH", "signed_amount": cash_delta},
                        {"account_code": "PAPER_POSITION", "signed_amount": position_delta},
                    ]
                    if pnl_delta != 0:
                        journal_lines.append({"account_code": "PAPER_PNL", "signed_amount": pnl_delta})
                    if fee != 0:
                        journal_lines.append({"account_code": "PAPER_FEES", "signed_amount": fee})
                    journal_id = await _append_journal_on_connection(
                        conn, customer_id=customer_id, idempotency_key=f"fill:{fill_key}",
                        event_type="SIMULATED_FILL", currency=currency, lines=journal_lines,
                        reference=fill_id,
                        metadata={
                            "fill_id": fill_id, "order_id": order_id, "symbol": symbol,
                            "side": side, "payload_sha256": digest,
                            **({"execution_model": execution_model_metadata} if execution_model_metadata is not None else {}),
                        },
                    )
                    await conn.execute(text(
                        """
                        INSERT INTO customer_paper.position_events
                            (customer_id, venue, market_type, symbol, fill_id, event_type, idempotency_key,
                             signed_quantity, fill_price, quantity_before, average_entry_before, cost_basis_before,
                             quantity_after, average_entry_after, cost_basis_after, realized_pnl_delta, realized_pnl_after)
                        VALUES
                            (:customer_id, :venue, :market_type, :symbol, :fill_id, 'FILL', :idempotency_key,
                             :signed_quantity, :price, :quantity_before, :average_entry_before, :cost_basis_before,
                             :quantity_after, :average_entry_after, :cost_basis_after, :realized_pnl_delta, :realized_pnl_after)
                        """
                    ), {
                        "customer_id": customer_id, "venue": venue, "market_type": market_type, "symbol": symbol,
                        "fill_id": fill_id, "idempotency_key": f"fill:{fill_key}",
                        "signed_quantity": amount if side == "BUY" else -amount, "price": fill_price,
                        "quantity_before": quantity_before, "average_entry_before": average_before, "cost_basis_before": cost_before,
                        "quantity_after": quantity_after, "average_entry_after": average_after, "cost_basis_after": cost_after,
                        "realized_pnl_delta": realized, "realized_pnl_after": realized_after,
                    })
                    filled_after = total_filled + amount
                    next_state = "FILLED" if filled_after == order_quantity else "PARTIALLY_FILLED"
                    await _insert_order_event(
                        conn, customer_id=customer_id, order_id=order_id,
                        event_key=f"fill-state:{fill_key}", event_type=next_state,
                        filled_quantity=filled_after,
                        metadata={
                            "fill_id": fill_id, "bar_key": normalized_bar_key, "journal_id": journal_id,
                            **({"execution_model": execution_model_metadata} if execution_model_metadata is not None else {}),
                        },
                    )
                return {
                    "status": "APPENDED", "fill_id": fill_id, "journal_id": journal_id,
                    "order_id": order_id, "idempotency_key": fill_key, "order_status": next_state,
                    "filled_quantity": _fmt(filled_after), "position_quantity": _fmt(quantity_after),
                    "average_entry_price": _fmt(average_after), "realized_pnl": _fmt(realized),
                    **({"execution_model": execution_model_metadata} if execution_model_metadata is not None else {}),
                }

            finally:
                if risk_budget_lock_keys:
                    try:
                        if conn.in_transaction():
                            await conn.rollback()
                        for risk_lock_key in reversed(risk_budget_lock_keys):
                            unlocked = (await conn.execute(
                                text("SELECT pg_advisory_unlock(hashtextextended(:lock_key, 0))"),
                                {"lock_key": risk_lock_key},
                            )).scalar_one()
                            if not unlocked:
                                raise CustomerPaperLedgerInvariantError(
                                    "customer risk-budget advisory lock could not be released"
                                )
                        await conn.commit()
                    except Exception:
                        # A cleanup failure must never turn a committed fill into a
                        # reported failure or replace the original domain exception.
                        logger.exception(
                            "customer_paper_risk_lock_release_failed customer_id=%s",
                            customer_id,
                        )
                        # Invalidation drops any session locks that PostgreSQL may
                        # still associate with this physical connection.
                        try:
                            await conn.invalidate()
                        except Exception:
                            logger.exception(
                                "customer_paper_risk_lock_connection_invalidation_failed customer_id=%s",
                                customer_id,
                            )
                elif risk_lock_acquisition_attempted:
                    # Acquisition did not return a confirmed lock result. It may
                    # nevertheless have succeeded server-side before a connection
                    # failure, so drop the physical connection without attempting
                    # an unlock or emitting a false release-failure event.
                    try:
                        await conn.invalidate()
                    except Exception:
                        logger.exception(
                            "customer_paper_risk_lock_connection_invalidation_failed customer_id=%s",
                            customer_id,
                        )
    finally:
        await engine.dispose()


async def _close_customer_paper_order(
    *,
    customer_id: int,
    client_order_id: str,
    idempotency_key: str,
    terminal_state: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    customer_id = _customer_id(customer_id)
    client_id = _key(client_order_id, "client_order_id", 180)
    key = _key(idempotency_key, "idempotency_key", 150)
    if terminal_state not in {"CANCELLED", "EXPIRED", "REJECTED"}:
        raise ValueError("unsupported terminal paper-order state")
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            order = (await conn.execute(text(
                "SELECT id, quantity FROM customer_paper.orders WHERE customer_id=:customer_id AND client_order_id=:client_order_id"
            ), {"customer_id": customer_id, "client_order_id": client_id})).first()
            if order is None:
                raise CustomerPaperOrderConflict("customer paper order does not exist for this tenant")
            order_id, ordered_qty = str(order[0]), Decimal(order[1])
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"paper-order-fill:{customer_id}:{order_id}"},
            )
            event_key = f"order-close:{key}"
            filled = Decimal((await conn.execute(text(
                "SELECT COALESCE(SUM(quantity), 0) FROM customer_paper.fills WHERE customer_id=:customer_id AND order_id=:order_id"
            ), {"customer_id": customer_id, "order_id": order_id})).scalar_one())
            requested_metadata = {
                "remaining_quantity": _fmt(ordered_qty - filled),
                **(_metadata(metadata) if metadata is not None else {}),
            }
            same_key = (await conn.execute(text(
                "SELECT order_id, event_type, metadata_json FROM customer_paper.order_events WHERE customer_id=:customer_id AND event_key=:event_key"
            ), {"customer_id": customer_id, "event_key": event_key})).first()
            if same_key is not None:
                if str(same_key[0]) != order_id or str(same_key[1]) != terminal_state:
                    raise CustomerPaperIdempotencyConflict("order-close idempotency key conflicts with existing event")
                stored_metadata = _metadata(same_key[2])
                if stored_metadata != requested_metadata:
                    raise CustomerPaperIdempotencyConflict(
                        "order-close idempotency key was reused with different execution evidence"
                    )
                return {
                    "status": "REPLAYED",
                    "order_id": order_id,
                    "state": terminal_state,
                    "metadata": stored_metadata,
                }
            state = await _current_order_state(conn, customer_id, order_id)
            if state not in {"SUBMITTED", "PARTIALLY_FILLED"}:
                raise CustomerPaperOrderConflict(f"order cannot transition from state {state}")
            await _insert_order_event(
                conn, customer_id=customer_id, order_id=order_id, event_key=event_key,
                event_type=terminal_state, filled_quantity=filled,
                metadata=requested_metadata,
            )
        return {
            "status": "APPENDED",
            "order_id": order_id,
            "state": terminal_state,
            "metadata": {
                "remaining_quantity": _fmt(ordered_qty - filled),
                **(_metadata(metadata) if metadata is not None else {}),
            },
        }
    finally:
        await engine.dispose()


async def cancel_customer_paper_order(
    *, customer_id: int, client_order_id: str, idempotency_key: str
) -> dict[str, Any]:
    """Cancel an unfilled or partially filled order without mutating prior events."""
    return await _close_customer_paper_order(
        customer_id=customer_id, client_order_id=client_order_id,
        idempotency_key=idempotency_key, terminal_state="CANCELLED",
    )


async def expire_customer_paper_order(
    *, customer_id: int, client_order_id: str, idempotency_key: str
) -> dict[str, Any]:
    """Persist TTL expiry as a terminal order event."""
    return await _close_customer_paper_order(
        customer_id=customer_id, client_order_id=client_order_id,
        idempotency_key=idempotency_key, terminal_state="EXPIRED",
    )


async def reject_customer_paper_order(
    *, customer_id: int, client_order_id: str, idempotency_key: str,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """Persist calibrated simulated rejection with its immutable execution evidence."""
    return await _close_customer_paper_order(
        customer_id=customer_id,
        client_order_id=client_order_id,
        idempotency_key=idempotency_key,
        terminal_state="REJECTED",
        metadata=metadata,
    )


async def get_customer_paper_order(*, customer_id: int, client_order_id: str) -> dict[str, Any] | None:
    """Read durable order status and fill progress for crash/restart recovery."""
    customer_id = _customer_id(customer_id)
    client_id = _key(client_order_id, "client_order_id", 180)
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            row = (await conn.execute(text(
                """
                SELECT o.id, o.client_order_id, o.venue, o.market_type, o.symbol, o.side, o.order_type,
                       o.quantity, o.limit_price, o.currency, o.metadata_json, e.event_type AS status,
                       COALESCE(f.filled_quantity,0) AS filled_quantity,
                       e.metadata_json AS last_event_metadata
                FROM customer_paper.orders o
                LEFT JOIN LATERAL (
                    SELECT event_type, metadata_json FROM customer_paper.order_events
                    WHERE customer_id=o.customer_id AND order_id=o.id ORDER BY id DESC LIMIT 1
                ) e ON true
                LEFT JOIN LATERAL (
                    SELECT SUM(quantity) AS filled_quantity FROM customer_paper.fills
                    WHERE customer_id=o.customer_id AND order_id=o.id
                ) f ON true
                WHERE o.customer_id=:customer_id AND o.client_order_id=:client_order_id
                """
            ), {"customer_id": customer_id, "client_order_id": client_id})).mappings().first()
        if row is None:
            return None
        limit = row["limit_price"]
        filled = Decimal(row["filled_quantity"] or 0)
        quantity = Decimal(row["quantity"])
        stored_metadata = row["metadata_json"]
        if isinstance(stored_metadata, str):
            try:
                stored_metadata = json.loads(stored_metadata)
            except ValueError:
                stored_metadata = {}
        safe_metadata = dict(stored_metadata) if isinstance(stored_metadata, Mapping) else {}
        last_event_metadata = _metadata(row["last_event_metadata"])
        return {
            "order_id": str(row["id"]), "client_order_id": str(row["client_order_id"]),
            "venue": str(row["venue"]), "market_type": str(row["market_type"]),
            "symbol": str(row["symbol"]), "side": str(row["side"]), "order_type": str(row["order_type"]),
            "quantity": _fmt(quantity), "filled_quantity": _fmt(filled),
            "remaining_quantity": _fmt(quantity - filled), "limit_price": _fmt(Decimal(limit)) if limit is not None else None,
            "currency": str(row["currency"]), "status": str(row["status"] or "UNKNOWN"),
            "metadata": safe_metadata,
            "last_event_metadata": last_event_metadata,
        }
    finally:
        await engine.dispose()


async def list_open_customer_paper_orders(*, customer_id: int) -> list[dict[str, Any]]:
    """Rebuild open/partial orders from persisted intents, events, and fills after restart."""
    customer_id = _customer_id(customer_id)
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            rows = (await conn.execute(text(
                """
                SELECT o.id AS order_id, o.client_order_id, o.venue, o.market_type, o.symbol, o.side,
                       o.order_type, o.limit_price, o.quantity, o.metadata_json,
                       COALESCE(f.filled_quantity,0) AS filled_quantity, e.event_type AS status
                FROM customer_paper.orders o
                LEFT JOIN LATERAL (
                    SELECT event_type FROM customer_paper.order_events
                    WHERE customer_id=o.customer_id AND order_id=o.id ORDER BY id DESC LIMIT 1
                ) e ON true
                LEFT JOIN LATERAL (
                    SELECT SUM(quantity) AS filled_quantity FROM customer_paper.fills
                    WHERE customer_id=o.customer_id AND order_id=o.id
                ) f ON true
                WHERE o.customer_id=:customer_id
                  AND e.event_type IN ('SUBMITTED','PARTIALLY_FILLED')
                  AND COALESCE(f.filled_quantity,0) < o.quantity
                ORDER BY o.created_at, o.client_order_id
                """
            ), {"customer_id": customer_id})).mappings().all()
        orders = []
        for row in rows:
            raw_metadata = row["metadata_json"]
            if isinstance(raw_metadata, str):
                try:
                    raw_metadata = json.loads(raw_metadata)
                except ValueError:
                    raw_metadata = {}
            metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
            orders.append({
                # customer_paper.orders.id is a UUID; preserve its stable text form
                # for recovery callers instead of coercing it to an integer.
                "order_id": str(row["order_id"]),
                "client_order_id": str(row["client_order_id"]),
                "venue": str(row["venue"]).lower(),
                "market_type": str(row["market_type"]),
                "symbol": str(row["symbol"]),
                "side": str(row["side"]),
                "order_type": str(row["order_type"]),
                "limit_price": (
                    _fmt(Decimal(row["limit_price"]))
                    if row["limit_price"] is not None else None
                ),
                "quantity": _fmt(Decimal(row["quantity"])),
                "filled_quantity": _fmt(Decimal(row["filled_quantity"] or 0)),
                "status": str(row["status"]),
                "metadata": metadata,
            })
        return orders
    finally:
        await engine.dispose()


async def list_customer_paper_order_history(
    *, customer_id: int, limit: int = 50
) -> list[dict[str, Any]]:
    """Return recent tenant-scoped paper orders with durable fill totals for test review."""
    customer_id = _customer_id(customer_id)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("order history limit must be an integer between 1 and 100")
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            rows = (await conn.execute(text(
                """
                SELECT
                    o.id AS order_id, o.client_order_id, o.venue, o.market_type,
                    o.symbol, o.side, o.order_type, o.quantity, o.limit_price,
                    o.currency, o.metadata_json, o.created_at::text AS created_at,
                    COALESCE(e.event_type, 'UNKNOWN') AS status,
                    e.created_at::text AS status_changed_at,
                    COALESCE(f.filled_quantity, 0) AS filled_quantity,
                    COALESCE(f.fill_count, 0) AS fill_count,
                    f.average_fill_price
                FROM customer_paper.orders AS o
                LEFT JOIN LATERAL (
                    SELECT event_type, created_at
                    FROM customer_paper.order_events
                    WHERE customer_id = o.customer_id AND order_id = o.id
                    ORDER BY id DESC
                    LIMIT 1
                ) AS e ON true
                LEFT JOIN LATERAL (
                    SELECT
                        SUM(quantity) AS filled_quantity,
                        COUNT(*) AS fill_count,
                        SUM(quantity * price) / NULLIF(SUM(quantity), 0) AS average_fill_price
                    FROM customer_paper.fills
                    WHERE customer_id = o.customer_id AND order_id = o.id
                ) AS f ON true
                WHERE o.customer_id = :customer_id
                ORDER BY o.created_at DESC, o.client_order_id DESC
                LIMIT :limit
                """
            ), {"customer_id": customer_id, "limit": limit})).mappings().all()
        history: list[dict[str, Any]] = []
        for row in rows:
            raw_metadata = row["metadata_json"]
            if isinstance(raw_metadata, str):
                try:
                    raw_metadata = json.loads(raw_metadata)
                except ValueError:
                    raw_metadata = {}
            metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
            quantity = Decimal(row["quantity"])
            filled = Decimal(row["filled_quantity"] or 0)
            limit_price = row["limit_price"]
            average_fill_price = row["average_fill_price"]
            history.append({
                "order_id": str(row["order_id"]),
                "client_order_id": str(row["client_order_id"]),
                "venue": str(row["venue"]).lower(),
                "market_type": str(row["market_type"]),
                "symbol": str(row["symbol"]),
                "side": str(row["side"]),
                "order_type": str(row["order_type"]),
                "quantity": _fmt(quantity),
                "filled_quantity": _fmt(filled),
                "remaining_quantity": _fmt(max(Decimal("0"), quantity - filled)),
                "limit_price": _fmt(Decimal(limit_price)) if limit_price is not None else None,
                "average_fill_price": _fmt(Decimal(average_fill_price)) if average_fill_price is not None else None,
                "fill_count": int(row["fill_count"] or 0),
                "currency": str(row["currency"]),
                "status": str(row["status"] or "UNKNOWN"),
                "created_at": _canonical_timestamp_text(row["created_at"]),
                "status_changed_at": _canonical_timestamp_text(row["status_changed_at"]),
                "metadata": metadata,
            })
        return history
    finally:
        await engine.dispose()


def _canonical_timestamp_text(value: Any) -> str:
    """Return persisted timestamps in a stable UTC ISO-8601 form across DB drivers."""
    raw = str(value or "")
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return raw
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return raw
    return parsed.astimezone(timezone.utc).isoformat()


async def get_customer_paper_positions(*, customer_id: int) -> list[dict[str, str]]:
    """Return latest immutable position snapshots; no in-memory state is required on restart."""
    customer_id = _customer_id(customer_id)
    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.begin() as conn:
            await _set_tenant(conn, customer_id)
            rows = (await conn.execute(text(
                """
                SELECT DISTINCT ON (pe.venue, pe.market_type, pe.symbol)
                    pe.venue, pe.market_type, pe.symbol, pe.quantity_after, pe.average_entry_after,
                    pe.cost_basis_after, pe.realized_pnl_after,
                    COALESCE(o.metadata_json ->> 'timeframe', '') AS timeframe,
                    COALESCE(mb.bar_at::text, o.metadata_json ->> 'signal_bar_timestamp', '') AS last_event_bar_key,
                    COALESCE(entry_order.metadata_json ->> 'stop_loss_price', '') AS stop_loss_price,
                    COALESCE(entry_order.metadata_json ->> 'take_profit_price', '') AS take_profit_price,
                    COALESCE(
                        entry_order.metadata_json ->> 'execution_owner',
                        'manual_customer_api'
                    ) AS execution_owner
                FROM customer_paper.position_events AS pe
                JOIN customer_paper.fills AS f
                  ON f.id = pe.fill_id AND f.customer_id = pe.customer_id
                LEFT JOIN customer_paper.market_bar_budgets AS mb
                  ON mb.bar_key = f.bar_key
                JOIN customer_paper.orders AS o
                  ON o.id = f.order_id AND o.customer_id = f.customer_id
                LEFT JOIN LATERAL (
                    SELECT entry_order.metadata_json
                    FROM customer_paper.position_events AS entry_event
                    JOIN customer_paper.fills AS entry_fill
                      ON entry_fill.id = entry_event.fill_id
                     AND entry_fill.customer_id = entry_event.customer_id
                    JOIN customer_paper.orders AS entry_order
                      ON entry_order.id = entry_fill.order_id
                     AND entry_order.customer_id = entry_fill.customer_id
                    WHERE entry_event.customer_id = pe.customer_id
                      AND entry_event.venue = pe.venue
                      AND entry_event.market_type = pe.market_type
                      AND entry_event.symbol = pe.symbol
                      AND entry_event.id <= pe.id
                      AND entry_event.quantity_before = 0
                      AND entry_event.quantity_after > 0
                      AND entry_order.side = 'BUY'
                    ORDER BY entry_event.id DESC
                    LIMIT 1
                ) AS entry_order ON true
                WHERE pe.customer_id=:customer_id
                ORDER BY pe.venue, pe.market_type, pe.symbol, pe.id DESC
                """
            ), {"customer_id": customer_id})).mappings().all()
        return [{
            "venue": str(row["venue"]), "market_type": str(row["market_type"]), "symbol": str(row["symbol"]),
            "quantity": _fmt(Decimal(row["quantity_after"])),
            "average_entry_price": _fmt(Decimal(row["average_entry_after"])),
            "cost_basis": _fmt(Decimal(row["cost_basis_after"])),
            "realized_pnl": _fmt(Decimal(row["realized_pnl_after"])),
            "timeframe": str(row["timeframe"] or ""),
            "last_event_bar_key": _canonical_timestamp_text(row["last_event_bar_key"]),
            "stop_loss_price": str(row["stop_loss_price"] or ""),
            "take_profit_price": str(row["take_profit_price"] or ""),
            "execution_owner": str(row["execution_owner"] or "manual_customer_api"),
        } for row in rows if Decimal(row["quantity_after"]) > 0]
    finally:
        await engine.dispose()


async def reverse_customer_paper_fill(
    *,
    customer_id: int,
    fill_id: str,
    idempotency_key: str,
    group_mark_prices: Mapping[tuple[str, str, str], object] | None = None,
    group_mark_prices_loader: Callable[
        [], Awaitable[Mapping[tuple[str, str, str], object]]
    ] | None = None,
) -> dict[str, Any]:
    """Append a compensating reversal only when the fill is the position's latest event.

    Reversing an older fill after later fills would require a full restatement of those
    later trades and realized P&L. It is rejected instead of silently corrupting history.

    Reversing a SELL restores exposure, so it participates in the same customer-scoped
    risk lock as BUY fills. The resulting correlated portfolio is valued from fresh,
    verified marks before the reversal is appended. A missing mark or cap breach fails
    closed; reversing a BUY only reduces exposure and does not need market marks.
    """
    customer_id = _customer_id(customer_id)
    key = _key(idempotency_key, "idempotency_key", 120)
    try:
        canonical_fill_id = str(uuid.UUID(str(fill_id)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("fill_id must be a valid UUID") from exc
    if group_mark_prices_loader is not None and group_mark_prices is not None:
        raise ValueError("provide either group_mark_prices or group_mark_prices_loader, not both")

    await _assert_customer_paper_ready()
    engine = _paper_engine()
    try:
        async with engine.connect() as conn:
            risk_lock_key = f"paper-risk-budget:{customer_id}"
            risk_lock_attempted = False
            risk_lock_acquired = False
            try:
                # Determine whether this reversal restores exposure before acquiring
                # locks. This read is closed before the customer-wide session lock.
                async with conn.begin():
                    await _set_tenant(conn, customer_id)
                    reversal_key = f"reverse:{key}"
                    previous = (await conn.execute(text(
                        """
                        SELECT reversal_of_fill_id, event_type
                        FROM customer_paper.position_events
                        WHERE customer_id=:customer_id AND idempotency_key=:idempotency_key
                        """
                    ), {"customer_id": customer_id, "idempotency_key": reversal_key})).first()
                    if previous is not None:
                        if str(previous[0]) != canonical_fill_id or str(previous[1]) != "REVERSAL":
                            raise CustomerPaperIdempotencyConflict(
                                "reversal idempotency key conflicts with another event"
                            )
                        return {
                            "status": "REPLAYED",
                            "fill_id": canonical_fill_id,
                            "idempotency_key": key,
                        }
                    identity = (await conn.execute(text(
                        """
                        SELECT side FROM customer_paper.fills
                        WHERE customer_id=:customer_id AND id=:fill_id
                        """
                    ), {"customer_id": customer_id, "fill_id": canonical_fill_id})).mappings().first()
                    if identity is None:
                        raise CustomerPaperOrderConflict(
                            "fill is not present in this customer's paper ledger"
                        )

                exposure_restoring = str(identity["side"] or "").upper() == "SELL"
                if exposure_restoring:
                    # BUY fills take this same session-level lock before obtaining
                    # fresh marks. This serializes SELL reversals with every new BUY
                    # budget decision for the customer.
                    risk_lock_attempted = True
                    try:
                        await conn.execute(
                            text("SELECT pg_advisory_lock(hashtextextended(:lock_key, 0))"),
                            {"lock_key": risk_lock_key},
                        )
                    except Exception:
                        # The outcome may be uncertain if the server granted the lock
                        # before the response was lost. The finally block invalidates
                        # this connection without attempting an unlock.
                        raise
                    risk_lock_acquired = True
                    await conn.commit()

                    if group_mark_prices_loader is not None:
                        try:
                            group_mark_prices = await group_mark_prices_loader()
                        except CustomerPaperMarkVerificationError:
                            raise
                        except CustomerPaperLedgerBlocked:
                            raise
                        except Exception as exc:
                            raise CustomerPaperMarkVerificationError(
                                "current correlation-group marks could not be verified for reversal"
                            ) from exc
                    if not isinstance(group_mark_prices, Mapping):
                        raise CustomerPaperMarkVerificationError(
                            "reversing a SELL requires fresh verified marks for every open correlation-group position"
                        )

                async with conn.begin():
                    await _set_tenant(conn, customer_id)
                    reversal_key = f"reverse:{key}"
                    previous = (await conn.execute(text(
                        """
                        SELECT reversal_of_fill_id, event_type
                        FROM customer_paper.position_events
                        WHERE customer_id=:customer_id AND idempotency_key=:idempotency_key
                        """
                    ), {"customer_id": customer_id, "idempotency_key": reversal_key})).first()
                    if previous is not None:
                        if str(previous[0]) != canonical_fill_id or str(previous[1]) != "REVERSAL":
                            raise CustomerPaperIdempotencyConflict(
                                "reversal idempotency key conflicts with another event"
                            )
                        return {
                            "status": "REPLAYED",
                            "fill_id": canonical_fill_id,
                            "idempotency_key": key,
                        }

                    fill = (await conn.execute(text(
                        """
                        SELECT id, order_id, idempotency_key, venue, market_type, symbol, side, quantity, price,
                               fee_amount, currency, realized_pnl, cash_delta, position_delta, pnl_delta,
                               quantity_before, average_entry_before, cost_basis_before,
                               quantity_after, average_entry_after, cost_basis_after,
                               realized_pnl_before, realized_pnl_after
                        FROM customer_paper.fills
                        WHERE customer_id=:customer_id AND id=:fill_id
                        """
                    ), {"customer_id": customer_id, "fill_id": canonical_fill_id})).mappings().first()
                    if fill is None:
                        raise CustomerPaperOrderConflict(
                            "fill is not present in this customer's paper ledger"
                        )
                    venue = str(fill["venue"])
                    market_type = str(fill["market_type"])
                    symbol = str(fill["symbol"])
                    restoring_sell = str(fill["side"] or "").upper() == "SELL"

                    if restoring_sell:
                        # Match record_customer_paper_fill's legacy lock ordering so
                        # older workers and reversals serialize on the same group keys.
                        for group in RISK_GROUPS:
                            await conn.execute(
                                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                                {"lock_key": f"paper-correlation-group:{customer_id}:{group}"},
                            )

                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": f"paper-position:{customer_id}:{venue}:{market_type}:{symbol}"},
                    )
                    already_reversed = (await conn.execute(text(
                        """
                        SELECT id FROM customer_paper.position_events
                        WHERE customer_id=:customer_id AND reversal_of_fill_id=:fill_id
                        """
                    ), {"customer_id": customer_id, "fill_id": canonical_fill_id})).first()
                    if already_reversed is not None:
                        raise CustomerPaperOrderConflict("a fill can be reversed only once")
                    latest = (await conn.execute(text(
                        """
                        SELECT fill_id, event_type, quantity_after, average_entry_after,
                               cost_basis_after, realized_pnl_after
                        FROM customer_paper.position_events
                        WHERE customer_id=:customer_id AND venue=:venue
                          AND market_type=:market_type AND symbol=:symbol
                        ORDER BY id DESC LIMIT 1
                        """
                    ), {
                        "customer_id": customer_id,
                        "venue": venue,
                        "market_type": market_type,
                        "symbol": symbol,
                    })).first()
                    if latest is None or str(latest[0]) != canonical_fill_id or str(latest[1]) != "FILL":
                        raise CustomerPaperOrderConflict(
                            "only the latest non-reversed fill for this position can be reversed safely"
                        )

                    if restoring_sell:
                        cap = Decimal(str(settings.correlation_group_cap_usd))
                        if not cap.is_finite() or cap < 0:
                            raise CustomerPaperLedgerInvariantError(
                                "correlation-group cap is not a finite non-negative amount"
                            )
                        latest_positions = (await conn.execute(text("""
                            SELECT DISTINCT ON (venue, market_type, symbol)
                                   venue, market_type, symbol, quantity_after, average_entry_after
                            FROM customer_paper.position_events
                            WHERE customer_id=:customer_id
                            ORDER BY venue, market_type, symbol, id DESC
                        """), {"customer_id": customer_id})).mappings().all()

                        projected_group_notional = Decimal("0")
                        restored_position_seen = False
                        for current_position in latest_positions:
                            current_symbol = str(current_position["symbol"] or "")
                            if not shares_risk_budget(symbol, current_symbol):
                                continue
                            current_quantity = Decimal(str(current_position["quantity_after"] or "0"))
                            average_entry = Decimal(str(current_position["average_entry_after"] or "0"))
                            same_position = (
                                str(current_position["venue"]) == venue
                                and str(current_position["market_type"]) == market_type
                                and current_symbol == symbol
                            )
                            if same_position:
                                # The reversal restores the pre-SELL quantity and cost
                                # basis, not the post-SELL snapshot in the current row.
                                current_quantity = Decimal(str(fill["quantity_before"]))
                                average_entry = Decimal(str(fill["average_entry_before"]))
                                restored_position_seen = True
                            if not current_quantity.is_finite():
                                raise CustomerPaperLedgerInvariantError(
                                    "current correlation-group position quantity is not finite"
                                )
                            if current_quantity == 0:
                                continue
                            if not average_entry.is_finite() or average_entry <= 0:
                                raise CustomerPaperLedgerInvariantError(
                                    "current correlation-group position has no valid entry valuation"
                                )
                            mark_key = (
                                str(current_position["venue"] or "").strip().lower(),
                                str(current_position["market_type"] or "").strip().lower(),
                                current_symbol.strip().upper(),
                            )
                            raw_mark = group_mark_prices.get(mark_key)
                            if not isinstance(raw_mark, Mapping):
                                raise CustomerPaperMarkVerificationError(
                                    "current mark is missing or invalid for an open correlation-group position"
                                )
                            try:
                                mark_price = Decimal(str(raw_mark.get("price")))
                                raw_quote_timestamp = str(
                                    raw_mark.get("quote_timestamp_utc") or ""
                                ).strip()
                                mark_timestamp = datetime.fromisoformat(
                                    raw_quote_timestamp.replace("Z", "+00:00")
                                )
                            except (InvalidOperation, TypeError, ValueError) as exc:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark or timestamp is invalid"
                                ) from exc
                            if mark_timestamp.tzinfo is None or mark_timestamp.utcoffset() is None:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark timestamp must be timezone-aware"
                                )
                            mark_age_seconds = (
                                datetime.now(timezone.utc)
                                - mark_timestamp.astimezone(timezone.utc)
                            ).total_seconds()
                            if mark_age_seconds < -1.0 or mark_age_seconds > 5.0:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark is stale or from the future"
                                )
                            if not mark_price.is_finite() or mark_price <= 0:
                                raise CustomerPaperMarkVerificationError(
                                    "current correlation-group position mark is not finite and positive"
                                )
                            # Never let a market-price dip manufacture cap headroom.
                            projected_group_notional += abs(current_quantity) * max(
                                average_entry, mark_price
                            )
                        if not restored_position_seen:
                            raise CustomerPaperLedgerInvariantError(
                                "the SELL position disappeared before its reversal risk check"
                            )
                        if projected_group_notional > cap:
                            raise CustomerPaperOrderConflict(
                                "reversing this SELL would exceed the shared correlation-group exposure cap"
                            )

                    reversal_cash_delta = -Decimal(fill["cash_delta"])
                    fill_currency = str(fill["currency"])
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                        {"lock_key": "paper-cash:" + str(customer_id) + ":" + fill_currency},
                    )
                    cash_before = Decimal((await conn.execute(text(
                        """
                        SELECT COALESCE(SUM(l.signed_amount), 0)
                        FROM customer_paper.accounts a
                        LEFT JOIN customer_paper.journal_lines l
                          ON l.account_id=a.id AND l.customer_id=a.customer_id AND l.currency=a.currency
                        WHERE a.customer_id=:customer_id AND a.currency=:currency
                          AND a.account_code='PAPER_CASH'
                        """
                    ), {"customer_id": customer_id, "currency": fill_currency})).scalar_one())
                    if cash_before + reversal_cash_delta < 0:
                        raise CustomerPaperOrderConflict(
                            "reversing this fill would overdraw paper cash after subsequent activity"
                        )
                    reversal_lines: list[dict[str, Any]] = [
                        {"account_code": "PAPER_CASH", "signed_amount": reversal_cash_delta},
                        {"account_code": "PAPER_POSITION", "signed_amount": -Decimal(fill["position_delta"])},
                    ]
                    if Decimal(fill["pnl_delta"]) != 0:
                        reversal_lines.append({
                            "account_code": "PAPER_PNL",
                            "signed_amount": -Decimal(fill["pnl_delta"]),
                        })
                    if Decimal(fill["fee_amount"]) != 0:
                        reversal_lines.append({
                            "account_code": "PAPER_FEES",
                            "signed_amount": -Decimal(fill["fee_amount"]),
                        })
                    journal_id = await _append_journal_on_connection(
                        conn,
                        customer_id=customer_id,
                        idempotency_key=f"reversal:{key}",
                        event_type="REVERSAL",
                        currency=str(fill["currency"]),
                        lines=reversal_lines,
                        reference=canonical_fill_id,
                        metadata={
                            "reversal_of_fill_id": canonical_fill_id,
                            "reversal_idempotency_key": key,
                        },
                    )
                    signed_original = (
                        Decimal(fill["quantity"])
                        if str(fill["side"]) == "BUY"
                        else -Decimal(fill["quantity"])
                    )
                    await conn.execute(text(
                        """
                        INSERT INTO customer_paper.position_events
                            (customer_id, venue, market_type, symbol, fill_id, reversal_of_fill_id,
                             event_type, idempotency_key, signed_quantity, fill_price, quantity_before,
                             average_entry_before, cost_basis_before, quantity_after, average_entry_after,
                             cost_basis_after, realized_pnl_delta, realized_pnl_after)
                        VALUES
                            (:customer_id, :venue, :market_type, :symbol, :fill_id, :reversal_of_fill_id,
                             'REVERSAL', :idempotency_key, :signed_quantity, :fill_price, :quantity_before,
                             :average_entry_before, :cost_basis_before, :quantity_after, :average_entry_after,
                             :cost_basis_after, :realized_pnl_delta, :realized_pnl_after)
                        """
                    ), {
                        "customer_id": customer_id,
                        "venue": venue,
                        "market_type": market_type,
                        "symbol": symbol,
                        "fill_id": canonical_fill_id,
                        "reversal_of_fill_id": canonical_fill_id,
                        "idempotency_key": reversal_key,
                        "signed_quantity": -signed_original,
                        "fill_price": Decimal(fill["price"]),
                        "quantity_before": Decimal(latest[2]),
                        "average_entry_before": Decimal(latest[3]),
                        "cost_basis_before": Decimal(latest[4]),
                        "quantity_after": Decimal(fill["quantity_before"]),
                        "average_entry_after": Decimal(fill["average_entry_before"]),
                        "cost_basis_after": Decimal(fill["cost_basis_before"]),
                        "realized_pnl_delta": -Decimal(fill["realized_pnl"]),
                        "realized_pnl_after": Decimal(fill["realized_pnl_before"]),
                    })
                return {
                    "status": "APPENDED",
                    "fill_id": canonical_fill_id,
                    "journal_id": journal_id,
                    "idempotency_key": key,
                }
            finally:
                if risk_lock_acquired:
                    try:
                        unlocked = await conn.execute(
                            text("SELECT pg_advisory_unlock(hashtextextended(:lock_key, 0))"),
                            {"lock_key": risk_lock_key},
                        )
                        did_unlock = bool(unlocked.scalar_one())
                        await conn.commit()
                        if not did_unlock:
                            logger.error(
                                "customer_paper_risk_lock_release_failed",
                                extra={"customer_id": customer_id, "operation": "reverse_customer_paper_fill"},
                            )
                            await conn.invalidate()
                    except Exception:
                        logger.exception(
                            "customer_paper_risk_lock_release_failed",
                            extra={"customer_id": customer_id, "operation": "reverse_customer_paper_fill"},
                        )
                        try:
                            await conn.invalidate()
                        except Exception:
                            logger.exception(
                                "customer_paper_risk_lock_connection_invalidation_failed",
                                extra={"customer_id": customer_id, "operation": "reverse_customer_paper_fill"},
                            )
                elif risk_lock_attempted:
                    # Unknown lock-acquisition outcome: close the connection so a
                    # server-side session lock cannot leak back into the pool. Keep
                    # cleanup failures from masking the original database error.
                    try:
                        await conn.invalidate()
                    except Exception:
                        logger.exception(
                            "customer_paper_risk_lock_connection_invalidation_failed",
                            extra={"customer_id": customer_id, "operation": "reverse_customer_paper_fill"},
                        )
    finally:
        await engine.dispose()
