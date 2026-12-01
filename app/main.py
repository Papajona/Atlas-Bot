from __future__ import annotations
from typing import Any
from collections.abc import Mapping
import logging
import traceback
import contextlib
from pathlib import Path
import hmac
import os
import base64
import asyncio
import re
import hashlib
import time
import math
import json
import uuid
from decimal import Decimal, localcontext
from contextvars import ContextVar
from dataclasses import asdict
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, timezone
from .withdrawal_ids import next_customer_withdrawal_request_id
from fastapi import FastAPI, Request, HTTPException, Header, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, desc, or_, exists, func, case, cast, Numeric, Text, update, delete, tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from .config import settings
from .paper_execution_model import configured_paper_execution_settings
from .db import _UUID_AUTH_REFERENCE_PATTERN, _UUID_AUTH_REFERENCE_GLOB, dispose_identity_quarantine_engine
from .db import init_db, SessionLocal, IdentityQuarantineSessionLocal, AppState, TradingAccount, Trade, Position, AuditLog, CustomerPaperSubmissionAuditRetry, Withdrawal, CustomerProfile, Wallet, FundingTransaction, WithdrawalStepUpToken, WithdrawalOtpIntent, ServiceHeartbeat, OandaReconciliationState, Plan, Subscription, ReferralCode, Referral, ReferralCommission, RevenueLedger, CostLedger, SmartTrade, DcaBot, CustomerAlert, StrategyDraft, ArbitrageOpportunity, CustomerLedgerAccount, TronDepositCursor, TronSweep, CustomerBinanceAccount, LiveExecutionLease, CustomerOandaAccount, CustomerDerivAccount, GridBot, AdaptiveTradingBot, StrategyCandidate, StrategyCandidateRun, TradeExecutor, WebhookEndpoint, WebhookEvent, ExchangeConnector, ModelExperiment, ResearchRun, StrategyOutcome, TradeLearningEpisode, TradeReplayResult, BenchmarkPromptCapture, CustomerEquitySnapshot, CustomerWorkspacePreference, AdminRole, Incident, quantize_money
from .data import fetch_crypto, fetch_forex, fetch_forex_oanda
from .trading_core import train_model, predict_latest, ai_walk_forward_backtest
from .adaptive_bot import AdaptiveModelPolicy, ensure_adaptive_model, adaptive_model_status
from .strategy_engine import StrategyConfig, strategy_signal, strategy_backtest
from .strategy_router import select_strategy, policy_walk_forward_backtest, strategy_trade_plan, online_strategy_scores, classify_regime
from .trade_learning import process_trade_learning_episodes
from .entry_exit_engine import EntryExitConfig, start_bot_decision, gated_entry_exit_backtest
from .ai_providers import dual_ai_trade_safety_review, AIProviderError
from .native_ai import NativeAIInputError
from .groq_ai import groq_trade_context_review
from .strategy_ai import generate_strategy_draft
from .research_engine import backtest_all_strategies, ai_market_review, paper_candidates, live_strategy_signals
from .research_trial_archive import archive_research_trials
from .research_execution_costs import (
    build_research_execution_cost_context,
    is_verified_research_execution_cost_context,
)
from .research_validation import oos_promotion_gate, monte_carlo_bootstrap
from .daily_research import run_daily_research, latest_macro_context
from .execution import execute_signal, advance_platform_paper_orders, reconcile, emergency_stop, RiskBlocked, mark_paper_equity, reconcile_customer_live_orders, enforce_platform_loss_limits
from .customer_paper_api import build_customer_paper_router
from .customer_paper_flow import CustomerPaperFlowBlocked, ensure_customer_paper_account, recover_customer_paper_spot_flow, execute_customer_paper_spot_signal, conservative_customer_paper_buy_price
from .live_execution import assert_live_system_enabled, LiveExecutionBlocked
from .payout import get_payout_provider, PayoutError, PayoutUnknown, PayoutNotFound
from .withdrawal_security import destination_allowed, destination_fingerprint, proposal_digest, release_separation_violation, verify_release_operator
from .usdt_tron import derive_usdt_tron_address_from_xpub, validate_tron_account_xpub
from .tron_reconciliation import parse_tron_usdt_balance
from .tron_sweep import build_sweep_intent, serialize_sweep_intent, SweepError, classify_solidified_sweep, USDT_SCALE
from .custody_locations import create_custody_transfer, transition_custody_transfer, flag_stale_custody_transfers
from .customer_funds import record_ledger_incident, persist_withdrawal_replay_mismatch, WithdrawalReplayMismatch, get_or_create_ledger, post_deposit, sync_wallet_from_ledger, customer_balance, customer_balance_api, ledger_statement, ledger_statement_export_bounds, reserve_withdrawal, release_withdrawal as ledger_release_withdrawal, settle_withdrawal, verify_existing_withdrawal_action_replay, verify_customer_ledger_balances_match_journals
from .distributed import allow_rate_limit, check_redis, acquire_lock, release_lock, refresh_lock
from .market_scanner import MAX_CONCURRENT_FETCHES as _SCANNER_MAX_CONCURRENT_FETCHES, normalize_symbols as _scanner_normalize_symbols, scan_symbols as _scanner_scan_symbols
from .request_limits import read_limited_body
from .withdrawal_risk import score_withdrawal
from .security_audit import emit_security_audit
from .incidents import open_incident
from .model_registry import verify_model_file, rollback_champion
from .correlation_risk import adjusted_group_exposure, cap_quantity_preserving_reduction, conservative_position_valuation_price, limit_increase_when_valuation_incomplete, shares_risk_budget
from .custody_signer import validate_signer_config
from .custody_reconciliation import reconcile_usdt_custody
from .meta_labeling import meta_label_gate, meta_label_walk_forward
from .derivatives_context import fetch_public_derivatives_context
from .multi_timeframe import multi_timeframe_signal
from .grid_trading import build_grid, grid_profit_pct
from .arbitrage import TriangleQuote, evaluate_triangle, compounded_stake
from .execution_optimizer import BookLevel, build_execution_plan, execution_plan_payload
from .fx_engine import FXModelConfig, fx_model_signal, fx_walk_forward_score
from .deriv import DerivBroker, DerivConfig, DerivError, DerivUnknown

from .binance_subaccounts import build_provision_plan, BinanceSubAccountError
from .customer_oanda import build_customer_oanda_broker
from .customer_binance_execution import build_customer_binance_broker, CustomerBinanceExecutionError
from .trading_requirements import spot_requirement, oanda_requirement, deriv_requirement
from .executor_engine import ExecutorConfig, ExecutorValidationError, build_executor_plan, next_slice
from .admin_rbac import require_role, get_roles, upsert_role, ROLES
from .transaction_policy import register_or_check_destination, verify_destination
from .audit_chain import (
    append_audit,
    append_audit_once,
    claim_external_audit_delivery,
    finish_external_audit_delivery,
    EXTERNAL_AUDIT_DELIVERY_IN_FLIGHT,
)
from .crypto import decrypt_text, EncryptionKeyConfigurationError
from .startup_guards import assert_multidict_safe_backend, assert_database_migrations_current, assert_database_role_compatible_with_rls_lockdown



async def _attach_groq_trade_review(
    packet: dict, *, timeout_seconds: float | None = None
) -> dict:
    """Attach a bounded Groq review; Native AI remains the sole trade-safety authority."""
    required = bool(settings.groq_trade_review_enabled)
    packet["groq_trade_review_required"] = required
    if not required:
        result = {
            "status": "DISABLED",
            "provider": "groq",
            "reason": "GROQ_TRADE_REVIEW_ENABLED is false",
            "input_truncated": False,
            "execution_authority": False,
        }
    else:
        try:
            # Groq receives only the reserved slice of the overall decision budget.
            configured_budget = float(settings.groq_trade_review_timeout_seconds)
            transport_timeout = float(settings.groq_timeout_seconds)
            if (
                not math.isfinite(configured_budget) or configured_budget <= 0
                or not math.isfinite(transport_timeout) or transport_timeout <= 0
            ):
                raise ValueError("Groq trade-review timeout configuration must be finite and positive")
            budget = configured_budget
            if timeout_seconds is not None:
                reserved_budget = float(timeout_seconds)
                if not math.isfinite(reserved_budget) or reserved_budget <= 0:
                    raise asyncio.TimeoutError
                budget = min(budget, reserved_budget)
            result = await asyncio.wait_for(
                groq_trade_context_review(packet),
                timeout=min(budget, transport_timeout),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "groq_trade_review_failed",
                extra={"error_type": type(exc).__name__},
                exc_info=True,
            )
            # Preserve the timeout itself as the diagnostic cause. asyncio.wait_for
            # chains TimeoutError from CancelledError on supported Python versions;
            # unwrapping that chain would misreport a budget timeout as cancellation.
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                cause = exc
            else:
                cause = exc
                while (
                    getattr(cause, "__cause__", None) is not None
                    and not isinstance(cause.__cause__, asyncio.CancelledError)
                ):
                    cause = cause.__cause__
            response = getattr(cause, "response", None)
            raw_status = getattr(response, "status_code", None)
            http_status = (
                raw_status
                if isinstance(raw_status, int) and not isinstance(raw_status, bool)
                else None
            )
            result = {
                "status": "ERROR",
                "provider": "groq",
                "error": type(exc).__name__,
                "cause": type(cause).__name__,
                "http_status": http_status,
                "reason": "groq_provider_call_failed",
                "input_truncated": None,
                "execution_authority": False,
            }
    packet["groq_trade_review"] = result
    return result


def _trade_safety_timeout_metadata() -> dict[str, float]:
    """Expose the effective total, optional Groq window and protected Native AI reserve."""
    if settings.groq_trade_review_enabled:
        try:
            configured_total = float(settings.ai_trade_decision_total_timeout_seconds)
            configured_native = float(settings.ai_strategy_provider_timeout_seconds)
            configured_groq = float(settings.groq_trade_review_timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            configured_total = configured_native = configured_groq = 0.0
        total = configured_total if math.isfinite(configured_total) and configured_total > 0 else 0.0
        native_reserve = configured_native if math.isfinite(configured_native) and configured_native > 0 else 0.0
        if (
            native_reserve > 0
            and total > native_reserve
            and math.isfinite(configured_groq)
            and configured_groq > 0
        ):
            groq_budget = min(configured_groq, total - native_reserve)
        else:
            # A Groq-enabled decision is invalid without a positive reserved
            # Native AI veto window; never let Groq run alone.
            groq_budget = 0.0
    else:
        try:
            configured_native = float(settings.ai_strategy_provider_timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            configured_native = 0.0
        total = configured_native if math.isfinite(configured_native) and configured_native > 0 else 0.0
        native_reserve = total
        groq_budget = 0.0
    return {
        "timeout_seconds": total,
        "total_timeout_seconds": total,
        "groq_provider_timeout_seconds": groq_budget,
        "native_veto_reserve_seconds": native_reserve,
    }


async def _run_trade_safety_review(packet: dict) -> dict:
    """Run optional Groq evidence and Native AI within one explicit deadline.

    When Groq is enabled, reserve the configured local Native AI timeout and give
    Groq only the remaining portion of the end-to-end decision budget. When it is
    disabled, retain the original local-only timeout unchanged.
    """
    timeout_meta = _trade_safety_timeout_metadata()
    timeout = timeout_meta["total_timeout_seconds"]
    groq_budget = timeout_meta["groq_provider_timeout_seconds"]
    native_reserve = timeout_meta["native_veto_reserve_seconds"]
    if not math.isfinite(timeout) or timeout <= 0:
        raise asyncio.TimeoutError
    if not math.isfinite(native_reserve) or native_reserve <= 0:
        raise asyncio.TimeoutError
    if settings.groq_trade_review_enabled and (
        timeout <= native_reserve
        or not math.isfinite(groq_budget)
        or groq_budget <= 0
    ):
        raise asyncio.TimeoutError

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    if settings.groq_trade_review_enabled:
        # The helper converts its bounded provider timeout into an ERROR envelope;
        # Native AI receives the remaining reserved veto time for its final decision.
        await _attach_groq_trade_review(packet, timeout_seconds=groq_budget)
    else:
        await _attach_groq_trade_review(packet)

    remaining = deadline - loop.time()
    if remaining <= 0:
        raise asyncio.TimeoutError
    # A prompt Groq response must not expand Native AI beyond its separately
    # configured veto reserve. The shared deadline remains an additional cap.
    native_timeout = min(native_reserve, remaining)
    if not math.isfinite(native_timeout) or native_timeout <= 0:
        raise asyncio.TimeoutError
    return await asyncio.wait_for(
        dual_ai_trade_safety_review(packet), timeout=native_timeout
    )



class CustomerPaperSubmissionAuditDeliveryInFlight(RuntimeError):
    """Another worker currently owns this audit outbox delivery lease."""


class CustomerPaperSubmissionAuditPayloadCorrupt(RuntimeError):
    """Persisted immutable audit payload is authenticated-invalid or identity-invalid."""


def _is_transient_customer_audit_payload_read_error(exc: Exception) -> bool:
    """Identify temporary database/key-availability failures without hiding bad payloads."""
    if isinstance(exc, (SQLAlchemyError, EncryptionKeyConfigurationError, OSError, TimeoutError)):
        return True
    error_type = type(exc)
    driver = str(getattr(error_type, "__module__", "")).split(".", 1)[0]
    name = str(getattr(error_type, "__name__", ""))
    return driver in {"asyncpg", "psycopg", "psycopg2"} and name in {
        "CannotConnectNowError",
        "ConnectionDoesNotExistError",
        "ConnectionFailureError",
        "TooManyConnectionsError",
        "InterfaceError",
        "OperationalError",
    }


async def _audit_customer_paper_order_submitted_once(detail: dict) -> bool:
    """Persist one submission event per customer/order identity, including recovery repairs."""
    actor = f"customer:{int(detail['customer_id'])}"
    async with SessionLocal() as db:
        row, created = await append_audit_once(
            db,
            event="CUSTOMER_PAPER_ORDER_SUBMITTED",
            detail=detail,
            actor_id=actor,
            idempotency_fields=("customer_id", "client_order_id"),
        )

    # Do not decrypt AuditLog.detail on ordinary idempotent replays. The outbox
    # claim is checked first; delivered/in-flight events return without reading it.
    claim_token = await claim_external_audit_delivery(row.event_hash)
    if claim_token == EXTERNAL_AUDIT_DELIVERY_IN_FLIGHT:
        raise CustomerPaperSubmissionAuditDeliveryInFlight(
            "external customer paper submission audit delivery is already in flight"
        )
    if claim_token is None:
        # None is reserved for an outbox row already acknowledged as DELIVERED.
        return True

    try:
        if created:
            # Newly inserted ORM instances still hold the just-persisted plaintext
            # payload in memory; no database result processor is involved.
            persisted_detail = row.detail
        else:
            # Only a pending external delivery requires the encrypted payload.
            # A damaged historical ciphertext must not block order recovery.
            async with SessionLocal() as payload_db:
                persisted_detail = (
                    await payload_db.execute(
                        select(AuditLog.detail).where(AuditLog.id == row.id)
                    )
                ).scalar_one()
        if isinstance(persisted_detail, str):
            persisted_detail = json.loads(persisted_detail)
        if not isinstance(persisted_detail, dict):
            raise ValueError("stored customer paper audit payload is not an object")
        if (
            int(persisted_detail.get("customer_id", -1)) != int(detail["customer_id"])
            or str(persisted_detail.get("client_order_id") or "") != str(detail["client_order_id"])
        ):
            raise ValueError("stored customer paper audit identity does not match the idempotency key")
    except Exception as exc:
        try:
            await finish_external_audit_delivery(
                row.event_hash,
                claim_token=claim_token,
                delivered=False,
                error_type=type(exc).__name__,
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "failed to release customer paper audit outbox lease after payload-read failure"
            )
        logging.getLogger(__name__).exception(
            "customer paper audit payload could not be loaded for external delivery"
        )
        # Database/key-configuration failures are transient and remain retryable.
        # Malformed, unauthenticated or identity-mismatched immutable payloads are
        # permanent corruption and must be quarantined rather than acknowledged.
        if _is_transient_customer_audit_payload_read_error(exc):
            return False
        raise CustomerPaperSubmissionAuditPayloadCorrupt(
            "stored customer paper audit payload is permanently unreadable or invalid"
        ) from exc

    safe_detail = {
        key: value for key, value in persisted_detail.items()
        if key not in {"token", "secret", "api_token", "api_secret", "authorization", "destination"}
    }
    try:
        emitted = bool(emit_security_audit(
            event="CUSTOMER_PAPER_ORDER_SUBMITTED",
            actor_id=str(row.actor_id or actor),
            detail=safe_detail,
            event_hash=row.event_hash,
        ))
    except Exception as exc:
        try:
            await finish_external_audit_delivery(
                row.event_hash,
                claim_token=claim_token,
                delivered=False,
                error_type=type(exc).__name__,
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "failed to release customer paper audit outbox lease after sink failure"
            )
        raise

    finished = await finish_external_audit_delivery(
        row.event_hash,
        claim_token=claim_token,
        delivered=emitted,
        error_type=None if emitted else "DeliveryNotConfirmed",
    )
    if not finished:
        logging.getLogger(__name__).warning(
            "customer paper audit delivery result arrived after its lease was superseded"
        )
        raise CustomerPaperSubmissionAuditDeliveryInFlight(
            "external customer paper submission audit delivery lease was superseded"
        )
    if not emitted:
        raise RuntimeError("external customer paper submission audit sink did not confirm delivery")
    return True

def _log_customer_paper_submission_audit_retry_failure(
    *,
    event: str,
    customer_id: int,
    client_order_id: str,
    retry_id: int | None,
    step: str,
    exc: Exception,
) -> None:
    """Log bounded retry diagnostics with stack frames but without SQL/error text."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    safe_frames = " > ".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in frames[-8:]
    )
    logging.getLogger(__name__).warning(
        "%s customer_id=%s client_order_id=%s retry_id=%s step=%s error_type=%s traceback_frames=%s",
        event,
        int(customer_id),
        str(client_order_id or "")[:120],
        retry_id if retry_id is not None else "unavailable",
        step,
        type(exc).__name__,
        safe_frames or "unavailable",
    )


async def _persist_customer_paper_submission_audit_retry(
    *,
    customer_id: int,
    submission_detail: dict,
    error_type: str,
    increment_attempts: bool = True,
) -> None:
    """Upsert retry metadata while preserving the first snapshot and corrupt quarantine."""
    customer_id = int(customer_id)
    client_order_id = str(submission_detail.get("client_order_id") or "").strip()
    if not client_order_id:
        raise ValueError("customer paper audit retry requires a client_order_id")
    now = datetime.now(timezone.utc)
    payload = json.dumps(submission_detail, sort_keys=True, separators=(",", ":"), default=str)
    values = {
        "customer_id": customer_id,
        "client_order_id": client_order_id,
        "submission_detail": payload,
        "status": "PENDING",
        "attempt_count": 0,
        "last_error_type": str(error_type or "UnknownError")[:80],
        "created_at": now,
        "updated_at": now,
    }
    async with SessionLocal() as db:
        dialect_name = db.get_bind().dialect.name
        insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert
        conflict_values = {
            "status": case(
                (CustomerPaperSubmissionAuditRetry.status == "CORRUPT", "CORRUPT"),
                else_="PENDING",
            ),
            "last_error_type": case(
                (
                    CustomerPaperSubmissionAuditRetry.status == "CORRUPT",
                    CustomerPaperSubmissionAuditRetry.last_error_type,
                ),
                else_=str(error_type or "UnknownError")[:80],
            ),
            "updated_at": now,
        }
        if increment_attempts:
            conflict_values["attempt_count"] = case(
                (
                    CustomerPaperSubmissionAuditRetry.status == "CORRUPT",
                    CustomerPaperSubmissionAuditRetry.attempt_count,
                ),
                else_=CustomerPaperSubmissionAuditRetry.attempt_count + 1,
            )
        statement = (
            insert_fn(CustomerPaperSubmissionAuditRetry)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[
                    CustomerPaperSubmissionAuditRetry.customer_id,
                    CustomerPaperSubmissionAuditRetry.client_order_id,
                ],
                set_=conflict_values,
            )
        )
        await db.execute(statement)
        await db.commit()


async def _restore_customer_paper_submission_audit_retry_snapshot(
    *,
    customer_id: int,
    client_order_id: str,
) -> bool:
    """Restore a corrupt retry only from its indexed original audit-log event.

    The recovery payload is read and decrypted from AuditLog itself. No caller-
    supplied dictionary or asserted source label can authorize a retry snapshot.
    If the original append does not exist or cannot be decrypted, the row remains
    quarantined for manual investigation rather than replaying unverified details.
    """
    customer_id = int(customer_id)
    client_order_id = str(client_order_id or "").strip()
    if not client_order_id:
        raise ValueError("corrupt retry restoration requires a customer/order identity")

    identity_payload = json.dumps(
        {
            "event": "CUSTOMER_PAPER_ORDER_SUBMITTED",
            "identity": {
                "customer_id": customer_id,
                "client_order_id": client_order_id,
            },
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    idempotency_key = hashlib.sha256(identity_payload.encode("utf-8")).hexdigest()

    async with SessionLocal() as db:
        stored_detail = (
            await db.execute(
                select(AuditLog.detail)
                .where(
                    AuditLog.event == "CUSTOMER_PAPER_ORDER_SUBMITTED",
                    AuditLog.idempotency_key == idempotency_key,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if stored_detail is None:
            return False
        if isinstance(stored_detail, str):
            stored_detail = json.loads(stored_detail)
        if not isinstance(stored_detail, dict):
            raise ValueError("authoritative audit-log submission detail is not an object")

        # append_audit_once may attach only these chain-level rate-limit markers;
        # they are not part of the original customer submission snapshot.
        original_detail = dict(stored_detail)
        original_detail.pop("audit_chain_rate_limited", None)
        original_detail.pop("audit_chain_rate_limit", None)
        if (
            int(original_detail.get("customer_id", -1)) != customer_id
            or str(original_detail.get("client_order_id") or "").strip() != client_order_id
        ):
            raise ValueError("authoritative audit-log identity does not match the quarantined retry")
        payload = json.dumps(
            original_detail,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        result = await db.execute(
            update(CustomerPaperSubmissionAuditRetry)
            .where(
                CustomerPaperSubmissionAuditRetry.customer_id == customer_id,
                CustomerPaperSubmissionAuditRetry.client_order_id == client_order_id,
                CustomerPaperSubmissionAuditRetry.status == "CORRUPT",
            )
            .values(
                submission_detail=payload,
                status="PENDING",
                last_error_type="RestoredFromAuditLog",
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
    return int(getattr(result, "rowcount", 0) or 0) == 1


async def _defer_corrupt_customer_paper_submission_audit_retry(
    *, customer_id: int, retry_id: int, error_type: str
) -> None:
    """Move an un-restorable quarantined row behind the next bounded recovery page."""
    async with SessionLocal() as db:
        await db.execute(
            update(CustomerPaperSubmissionAuditRetry)
            .where(
                CustomerPaperSubmissionAuditRetry.id == int(retry_id),
                CustomerPaperSubmissionAuditRetry.customer_id == int(customer_id),
                CustomerPaperSubmissionAuditRetry.status == "CORRUPT",
            )
            .values(
                last_error_type=str(error_type or "RestoreFailed")[:80],
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()


async def _restore_corrupt_customer_paper_submission_audit_retries(customer_id: int) -> None:
    """Rehydrate quarantined retries only from their indexed immutable audit events.

    This bounded recovery runs as part of the ordinary paper-order repair cycle.
    It never trusts caller-supplied replacement details; rows without a matching,
    authenticated original audit event remain quarantined for manual investigation.
    """
    customer_id = int(customer_id)
    try:
        async with SessionLocal() as db:
            rows = (
                await db.execute(
                    select(
                        CustomerPaperSubmissionAuditRetry.id,
                        CustomerPaperSubmissionAuditRetry.client_order_id,
                    )
                    .where(
                        CustomerPaperSubmissionAuditRetry.customer_id == customer_id,
                        CustomerPaperSubmissionAuditRetry.status == "CORRUPT",
                    )
                    .order_by(
                        CustomerPaperSubmissionAuditRetry.updated_at.asc(),
                        CustomerPaperSubmissionAuditRetry.id.asc(),
                    )
                    .limit(100)
                )
            ).all()
    except Exception as exc:
        _log_customer_paper_submission_audit_retry_failure(
            event="customer_paper_submission_audit_retry_restore_scan_failed",
            customer_id=customer_id,
            client_order_id="",
            retry_id=None,
            step="load_quarantined_retry_identities",
            exc=exc,
        )
        return

    for row in rows:
        retry_id = int(row.id)
        client_order_id = str(row.client_order_id or "").strip()
        restore_error = "AuthoritativeAuditEventNotFound"
        restored = False
        if client_order_id:
            try:
                restored = await _restore_customer_paper_submission_audit_retry_snapshot(
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                )
            except Exception as exc:
                restore_error = type(exc).__name__
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_restore_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=retry_id,
                    step="restore_from_immutable_audit_event",
                    exc=exc,
                )
        if restored:
            logging.getLogger(__name__).info(
                "customer_paper_submission_audit_retry_restored customer_id=%s client_order_id=%s",
                customer_id,
                client_order_id,
            )
            continue

        # Move a row that has no verifiable source event behind the next bounded
        # scan page. Keep it CORRUPT and do not change its retry attempt count.
        try:
            await _defer_corrupt_customer_paper_submission_audit_retry(
                customer_id=customer_id,
                retry_id=retry_id,
                error_type=restore_error,
            )
        except Exception as state_exc:
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_restore_defer_failed",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=retry_id,
                step="defer_unrecoverable_quarantined_row",
                exc=state_exc,
            )


async def _set_customer_paper_submission_audit_retry_state(
    retry_id: int,
    *,
    status: str,
    error_type: str = "",
    increment_attempts: bool = False,
) -> None:
    """Compare-and-set a pending retry so a stale worker cannot undo a repair."""
    values = {
        "status": str(status).upper(),
        "last_error_type": str(error_type or "")[:80],
        "updated_at": datetime.now(timezone.utc),
    }
    if increment_attempts:
        values["attempt_count"] = CustomerPaperSubmissionAuditRetry.attempt_count + 1
    async with SessionLocal() as db:
        await db.execute(
            update(CustomerPaperSubmissionAuditRetry)
            .where(
                CustomerPaperSubmissionAuditRetry.id == int(retry_id),
                CustomerPaperSubmissionAuditRetry.status == "PENDING",
            )
            .values(**values)
        )
        await db.commit()


async def _load_customer_paper_submission_audit_retries(customer_id: int) -> list[dict]:
    """Read only indexed pending rows for this customer and decrypt each row independently."""
    customer_id = int(customer_id)
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    CustomerPaperSubmissionAuditRetry.id,
                    CustomerPaperSubmissionAuditRetry.client_order_id,
                    cast(CustomerPaperSubmissionAuditRetry.submission_detail, Text).label("raw_detail"),
                )
                .where(
                    CustomerPaperSubmissionAuditRetry.customer_id == customer_id,
                    CustomerPaperSubmissionAuditRetry.status == "PENDING",
                )
                .order_by(
                    CustomerPaperSubmissionAuditRetry.updated_at.asc(),
                    CustomerPaperSubmissionAuditRetry.id.asc(),
                )
                .limit(100)
            )
        ).all()

    pending: list[dict] = []
    for row in rows:
        client_order_id = str(row.client_order_id or "")
        try:
            parsed = json.loads(decrypt_text(row.raw_detail))
            if (
                not isinstance(parsed, dict)
                or int(parsed.get("customer_id", -1)) != customer_id
                or str(parsed.get("client_order_id") or "").strip() != client_order_id
            ):
                raise ValueError("retry detail identity does not match its indexed key")
        except EncryptionKeyConfigurationError as exc:
            # Missing historical key material is a configuration outage, not
            # ciphertext corruption. Keep the row pending and move it behind
            # other work in the bounded oldest-first selection.
            try:
                await _set_customer_paper_submission_audit_retry_state(
                    int(row.id),
                    status="PENDING",
                    error_type=type(exc).__name__,
                    increment_attempts=False,
                )
            except Exception as state_exc:
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_key_defer_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=int(row.id),
                    step="defer_unavailable_retry_key",
                    exc=state_exc,
                )
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_key_unavailable",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=int(row.id),
                step="decrypt_retry_detail",
                exc=exc,
            )
            continue
        except Exception as exc:
            # One damaged ciphertext is quarantined; it must not prevent other order retries.
            try:
                await _set_customer_paper_submission_audit_retry_state(
                    int(row.id),
                    status="CORRUPT",
                    error_type=type(exc).__name__,
                    increment_attempts=True,
                )
            except Exception as state_exc:
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_quarantine_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=int(row.id),
                    step="quarantine_corrupt_retry",
                    exc=state_exc,
                )
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_corrupt",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=int(row.id),
                step="decrypt_and_validate_retry_detail",
                exc=exc,
            )
            continue
        pending.append({
            "retry_id": int(row.id),
            "customer_id": customer_id,
            "client_order_id": client_order_id,
            "submission_detail": parsed,
        })
    return pending


async def _repair_customer_paper_submission_audit_retries(customer_id: int) -> None:
    """Replay indexed pending audit deliveries; isolate every record's failure."""
    customer_id = int(customer_id)
    await _restore_corrupt_customer_paper_submission_audit_retries(customer_id)
    try:
        pending = await _load_customer_paper_submission_audit_retries(customer_id)
    except Exception as exc:
        _log_customer_paper_submission_audit_retry_failure(
            event="customer_paper_submission_audit_retry_load_failed",
            customer_id=customer_id,
            client_order_id="",
            retry_id=None,
            step="load_customer_pending_retries",
            exc=exc,
        )
        return

    for record in pending:
        retry_id = int(record["retry_id"])
        client_order_id = str(record["client_order_id"])
        try:
            # The audit helper returns normally only when the external delivery is
            # already DELIVERED or this worker confirmed delivery. An active lease
            # is raised separately so the retry stays eligible after lease expiry.
            delivered = await _audit_customer_paper_order_submitted_once(record["submission_detail"])
            if delivered is not True:
                # A lease was acquired but delivery could not be confirmed (for
                # example, a temporary DB/key read error). Never mark it repaired.
                await _set_customer_paper_submission_audit_retry_state(
                    retry_id,
                    status="PENDING",
                    error_type="DeliveryIncomplete",
                    increment_attempts=True,
                )
                continue
            await _set_customer_paper_submission_audit_retry_state(
                retry_id,
                status="REPAIRED",
                error_type="",
            )
        except CustomerPaperSubmissionAuditDeliveryInFlight as exc:
            # Do not consume an attempt while a competing worker owns the lease.
            # Refresh updated_at so a bounded oldest-first page cannot starve newer rows.
            try:
                await _set_customer_paper_submission_audit_retry_state(
                    retry_id,
                    status="PENDING",
                    error_type=type(exc).__name__,
                    increment_attempts=False,
                )
            except Exception as state_exc:
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_defer_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=retry_id,
                    step="defer_active_external_delivery_lease",
                    exc=state_exc,
                )
            continue
        except CustomerPaperSubmissionAuditPayloadCorrupt as exc:
            try:
                await _set_customer_paper_submission_audit_retry_state(
                    retry_id,
                    status="CORRUPT",
                    error_type=type(exc).__name__,
                    increment_attempts=True,
                )
            except Exception as state_exc:
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_quarantine_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=retry_id,
                    step="quarantine_corrupt_audit_payload",
                    exc=state_exc,
                )
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_corrupt_audit_event",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=retry_id,
                step="read_immutable_audit_payload",
                exc=exc,
            )
            continue
        except Exception as exc:
            try:
                await _set_customer_paper_submission_audit_retry_state(
                    retry_id,
                    status="PENDING",
                    error_type=type(exc).__name__,
                    increment_attempts=True,
                )
            except Exception as state_exc:
                _log_customer_paper_submission_audit_retry_failure(
                    event="customer_paper_submission_audit_retry_state_write_failed",
                    customer_id=customer_id,
                    client_order_id=client_order_id,
                    retry_id=retry_id,
                    step="persist_retry_failure_state",
                    exc=state_exc,
                )
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_failed",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=retry_id,
                step="replay_submission_and_mark_repaired",
                exc=exc,
            )


async def _customer_paper_submission_stage(
    execution: dict,
    *,
    customer_id: int,
    trading_account_id: int,
    req,
) -> str | None:
    """Audit first submissions and repair missing audit events during pending-order recovery."""
    if not isinstance(execution, dict):
        return None

    # Retry prior terminal and pending deliveries without scanning audit history.
    await _repair_customer_paper_submission_audit_retries(customer_id)

    intent = execution.get("order_intent")
    if not isinstance(intent, dict):
        nested = execution.get("execution")
        intent = nested.get("order_intent") if isinstance(nested, dict) else None

    pending_statuses = {
        "WAITING_FOR_NEXT_COMPLETED_BAR",
        "WAITING_FOR_FILL_LATENCY",
        "WAITING_FOR_PRICE_PRECISION",
        "NO_LIQUIDITY",
        "NO_CORRELATION_GROUP_HEADROOM",
    }
    nested_execution = execution.get("execution")
    nested_status = str(
        nested_execution.get("status") or ""
    ).upper() if isinstance(nested_execution, dict) else ""
    outer_status = str(execution.get("status") or "").upper()
    intent_status = (
        str(intent.get("execution_status") or "").upper()
        if isinstance(intent, dict) else ""
    )
    # The persisted intent carries the order's terminal result even when a wrapper
    # reports only REPLAYED; prefer that durable status when constructing the audit.
    status = intent_status or nested_status or outer_status
    if not isinstance(intent, dict):
        if status in pending_statuses:
            await _safe_audit("CUSTOMER_PAPER_ORDER_SUBMISSION_AUDIT_INCOMPLETE", {
                "customer_id": customer_id,
                "trading_account_id": trading_account_id,
                "symbol": str(req.symbol),
                "exchange": str(req.exchange),
                "reason": "pending execution omitted order_intent evidence",
            }, actor_id=f"customer:{customer_id}")
            return "customer_paper_order_pending"
        return None

    client_order_id = str(intent.get("client_order_id") or "").strip()
    if not client_order_id:
        await _safe_audit("CUSTOMER_PAPER_ORDER_SUBMISSION_AUDIT_INCOMPLETE", {
            "customer_id": customer_id,
            "trading_account_id": trading_account_id,
            "symbol": str(req.symbol),
            "exchange": str(req.exchange),
            "execution_status": status,
            "reason": "order intent omitted client_order_id evidence",
        }, actor_id=f"customer:{customer_id}")
        return "customer_paper_order_pending" if status in pending_statuses else None

    submission_status = str(
        intent.get("submission_status")
        or (status if status in pending_statuses else "SUBMITTED")
    ).upper()
    detail = {
        "customer_id": customer_id,
        "trading_account_id": trading_account_id,
        "symbol": str(req.symbol),
        "exchange": str(req.exchange),
        "timeframe": str(req.timeframe),
        "client_order_id": client_order_id,
        "order_id": intent.get("order_id"),
        "side": str(intent.get("side") or "").upper(),
        "quantity": str(intent.get("quantity") or ""),
        "bar_timestamp": str(intent.get("bar_timestamp") or ""),
        "status": submission_status,
        "execution_status": status or str(intent.get("execution_status") or ""),
        "order_role": str(intent.get("order_role") or "STRATEGY"),
    }
    # The ledger submission is durable. Never convert an accepted order into an
    # HTTP error or invite a duplicate retry when the audit store is unavailable.
    try:
        delivered = await _audit_customer_paper_order_submitted_once(detail)
        if delivered is not True:
            raise RuntimeError("external customer paper submission audit delivery was not confirmed")
    except CustomerPaperSubmissionAuditDeliveryInFlight as exc:
        # A competing lease is not a failed attempt. Create a retry row when absent,
        # but leave an existing counter unchanged until this worker actually claims delivery.
        try:
            await _persist_customer_paper_submission_audit_retry(
                customer_id=customer_id,
                submission_detail=detail,
                error_type=type(exc).__name__,
                increment_attempts=False,
            )
        except Exception as persist_exc:
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_persist_failed",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=None,
                step="persist_in_flight_defer_state",
                exc=persist_exc,
            )
        _log_customer_paper_submission_audit_retry_failure(
            event="customer_paper_submission_audit_delivery_deferred",
            customer_id=customer_id,
            client_order_id=client_order_id,
            retry_id=None,
            step="defer_active_external_delivery_lease",
            exc=exc,
        )
        if status in pending_statuses:
            return (
                "customer_paper_order_submitted"
                if intent.get("newly_submitted") is True
                else "customer_paper_order_pending"
            )
        return None
    except CustomerPaperSubmissionAuditPayloadCorrupt as exc:
        # A permanently invalid immutable source event is not a retryable new
        # submission. Quarantine an existing pending row by its indexed identity;
        # never manufacture a PENDING row from caller-supplied execution data.
        try:
            async with SessionLocal() as db:
                await db.execute(
                    update(CustomerPaperSubmissionAuditRetry)
                    .where(
                        CustomerPaperSubmissionAuditRetry.customer_id == int(customer_id),
                        CustomerPaperSubmissionAuditRetry.client_order_id == client_order_id,
                        CustomerPaperSubmissionAuditRetry.status == "PENDING",
                    )
                    .values(
                        status="CORRUPT",
                        last_error_type=type(exc).__name__[:80],
                        attempt_count=CustomerPaperSubmissionAuditRetry.attempt_count + 1,
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                await db.commit()
        except Exception as state_exc:
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_quarantine_failed",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=None,
                step="quarantine_corrupt_submission_event",
                exc=state_exc,
            )
        _log_customer_paper_submission_audit_retry_failure(
            event="customer_paper_submission_audit_corrupt",
            customer_id=customer_id,
            client_order_id=client_order_id,
            retry_id=None,
            step="read_immutable_submission_event",
            exc=exc,
        )
        await _safe_audit("CUSTOMER_PAPER_ORDER_SUBMISSION_AUDIT_INCOMPLETE", {
            "customer_id": customer_id,
            "trading_account_id": trading_account_id,
            "client_order_id": client_order_id,
            "symbol": str(req.symbol),
            "exchange": str(req.exchange),
            "submission_status": submission_status,
            "execution_status": status,
            "reason": type(exc).__name__,
        }, actor_id=f"customer:{customer_id}")
        return "customer_paper_order_audit_incomplete" if status in pending_statuses else None
    except Exception as exc:
        # Persist a customer/order-scoped retry state even for terminal fills. This
        # gives the next bot cycle a bounded indexed lookup instead of a history scan.
        try:
            await _persist_customer_paper_submission_audit_retry(
                customer_id=customer_id,
                submission_detail=detail,
                error_type=type(exc).__name__,
            )
        except Exception as persist_exc:
            _log_customer_paper_submission_audit_retry_failure(
                event="customer_paper_submission_audit_retry_persist_failed",
                customer_id=customer_id,
                client_order_id=client_order_id,
                retry_id=None,
                step="persist_initial_retry_state",
                exc=persist_exc,
            )
        _log_customer_paper_submission_audit_retry_failure(
            event="customer_paper_submission_audit_failed",
            customer_id=customer_id,
            client_order_id=client_order_id,
            retry_id=None,
            step="append_submission_audit",
            exc=exc,
        )
        await _safe_audit("CUSTOMER_PAPER_ORDER_SUBMISSION_AUDIT_INCOMPLETE", {
            "customer_id": customer_id,
            "trading_account_id": trading_account_id,
            "client_order_id": client_order_id,
            "symbol": str(req.symbol),
            "exchange": str(req.exchange),
            "submission_status": submission_status,
            "execution_status": status,
            "reason": type(exc).__name__,
        }, actor_id=f"customer:{customer_id}")
        return "customer_paper_order_audit_incomplete" if status in pending_statuses else None
    # Only live pending states should be reported as pending or short-circuit the
    # strategy route. Filled, replayed, expired or terminal orders keep their real
    # execution result after the missing submission audit has been repaired.
    if status in pending_statuses:
        return (
            "customer_paper_order_submitted"
            if intent.get("newly_submitted") is True
            else "customer_paper_order_pending"
        )
    return None


def _validated_customer_paper_mark(context: dict | None) -> tuple[float, str]:
    """Return a positive bid and timestamp only when the quote is demonstrably current."""
    if not isinstance(context, dict):
        raise ValueError("current mark context is unavailable")
    try:
        mark = float(context.get("bid", 0))
        reported_age = float(context.get("quote_age_seconds"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("current mark price or quote age is invalid") from exc
    if (
        not math.isfinite(mark) or mark <= 0
        or not math.isfinite(reported_age)
        or reported_age < -1.0 or reported_age > 5.0
    ):
        raise ValueError("current mark price or quote age is outside the accepted range")

    raw_timestamp = str(context.get("quote_timestamp_utc") or "").strip()
    try:
        quote_dt = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("current mark quote timestamp is invalid") from exc
    if quote_dt.tzinfo is None or quote_dt.utcoffset() is None:
        raise ValueError("current mark quote timestamp must be timezone-aware")
    quote_dt = quote_dt.astimezone(timezone.utc)
    age_seconds = (datetime.now(timezone.utc) - quote_dt).total_seconds()
    if not math.isfinite(age_seconds) or age_seconds < -1.0 or age_seconds > 5.0:
        raise ValueError("current mark quote timestamp is stale or in the future")
    return mark, quote_dt.isoformat()


async def _customer_paper_positions_for_exposure(
    *, customer_id: int, req, market_context: dict | None
) -> dict[str, Any]:
    """Load same-group and unclassified paper positions before a BUY cap check.

    Unrelated known groups do not consume this candidate budget. Unclassified positions
    count against every known budget, and an unclassified candidate considers all open
    positions. Marks are fetched concurrently with bounded fan-out; every included
    nonzero position must still pass the five-second freshness check when the fill
    transaction consumes the returned timestamps.
    """
    from types import SimpleNamespace
    from .customer_paper_lifecycle import get_customer_paper_positions

    try:
        paper_positions = await get_customer_paper_positions(customer_id=customer_id)
    except Exception as exc:
        return {
            "ok": False,
            "stage": "paper_exposure_positions_unavailable",
            "reason": f"isolated paper positions could not be verified ({type(exc).__name__})",
        }

    # Filter BEFORE requesting marks. Unrelated known groups do not consume this
    # budget, but unclassified positions conservatively count against every group.
    relevant_positions = [
        row for row in paper_positions
        if shares_risk_budget(req.symbol, str(row.get("symbol") or ""))
    ]
    semaphore = asyncio.Semaphore(8)

    async def load_one_position(row):
        symbol = str(row.get("symbol") or "")
        venue = str(row.get("venue") or "").lower()
        try:
            quantity = float(row.get("quantity") or 0)
            average = float(row.get("average_entry_price") or 0)
        except (TypeError, ValueError, OverflowError):
            return {
                "error": {
                    "ok": False,
                    "stage": "paper_exposure_mark_unavailable",
                    "reason": f"same-group paper exposure is malformed for {symbol or 'unknown symbol'}",
                }
            }
        if not math.isfinite(quantity):
            return {
                "error": {
                    "ok": False,
                    "stage": "paper_exposure_mark_unavailable",
                    "reason": f"same-group paper quantity is not finite for {symbol or 'unknown symbol'}",
                }
            }
        if quantity == 0:
            return {"position": None}

        try:
            if (
                venue == str(req.exchange).lower()
                and symbol.upper() == str(req.symbol).upper()
                and market_context is not None
            ):
                mark, mark_timestamp = _validated_customer_paper_mark(market_context)
            else:
                mark_req = req.model_copy(update={"symbol": symbol, "exchange": venue})
                async with semaphore:
                    mark_df = await asyncio.to_thread(market_data, mark_req)
                    mark_context = await asyncio.to_thread(
                        _server_paper_market_context, mark_req, mark_df
                    )
                if mark_context is None:
                    raise ValueError("no fresh validated bid")
                mark, mark_timestamp = _validated_customer_paper_mark(mark_context)
        except Exception as exc:
            return {
                "error": {
                    "ok": False,
                    "stage": "paper_exposure_mark_unavailable",
                    "reason": f"current server mark unavailable for same-group position {symbol} ({type(exc).__name__})",
                    "symbol": symbol,
                }
            }

        return {
            "position": SimpleNamespace(
                exchange=venue,
                symbol=symbol,
                quantity=quantity,
                average_entry_price=average,
                mark_price=mark,
                mark_quote_timestamp_utc=mark_timestamp,
            )
        }

    # Concurrent requests reduce the age spread between the first and last mark.
    # Fan-out is capped to avoid exhausting provider connections or worker threads.
    loaded = await asyncio.gather(*(load_one_position(row) for row in relevant_positions))
    for item in loaded:
        if item.get("error") is not None:
            return item["error"]
    return {
        "ok": True,
        "positions": [item["position"] for item in loaded if item["position"] is not None],
    }




async def _customer_paper_group_mark_prices(
    customer_id: int, req, market_context: dict | None
) -> dict[tuple[str, str, str], dict[str, str]]:
    """Return fresh marks for each nonzero holding in the candidate's correlation group."""
    context = market_context
    try:
        bid = float(context.get("bid", 0)) if isinstance(context, dict) else 0.0
    except (TypeError, ValueError, OverflowError):
        bid = 0.0
    if not math.isfinite(bid) or bid <= 0:
        # The manual API uses a candle-only context. Force fresh server marks rather
        # than interpreting a candle close as a current quote.
        context = None
    exposure = await _customer_paper_positions_for_exposure(
        customer_id=customer_id, req=req, market_context=context
    )
    if not exposure.get("ok"):
        raise CustomerPaperFlowBlocked(
            str(exposure.get("reason") or "current correlation-group marks could not be verified")
        )
    marks: dict[tuple[str, str, str], str] = {}
    for position in exposure["positions"]:
        venue = str(getattr(position, "exchange", "") or "").strip().lower()
        symbol = str(getattr(position, "symbol", "") or "").strip().upper()
        price = float(getattr(position, "mark_price", 0) or 0)
        if not venue or not symbol or not math.isfinite(price) or price <= 0:
            raise CustomerPaperFlowBlocked("current correlation-group position mark is invalid")
        quote_timestamp = str(
            getattr(position, "mark_quote_timestamp_utc", "") or ""
        ).strip()
        if not quote_timestamp:
            raise CustomerPaperFlowBlocked(
                "current correlation-group position mark timestamp is missing"
            )
        marks[(venue, "spot", symbol)] = {
            "price": format(price, ".18f"),
            "quote_timestamp_utc": quote_timestamp,
        }
    return marks

async def _customer_paper_protective_history(req, start_bar: datetime, end_bar: datetime):
    """Fetch a larger verified spot-candle window when a held position predates req.days."""
    span_days = math.ceil(max(0.0, (end_bar - start_bar).total_seconds()) / 86_400) + 2
    try:
        requested_days = max(int(getattr(req, "days", 1)), span_days)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CustomerPaperFlowBlocked("Protective history window is invalid") from exc
    if requested_days > 1500:
        raise CustomerPaperFlowBlocked(
            "Protective history exceeds the maximum supported verified candle window"
        )
    historical_req = req.model_copy(update={"days": requested_days})
    try:
        return await asyncio.to_thread(market_data, historical_req)
    except Exception as exc:
        raise CustomerPaperFlowBlocked(
            f"Protective history fetch failed ({type(exc).__name__})"
        ) from exc

def _stepup_token(uid: str, purpose: str = "withdrawal", destination_fingerprint: str = "", proposal_digest_value: str = "") -> tuple[str, str, int]:
    if not settings.secret_key:
        raise HTTPException(503, "Step-up authentication is not configured")
    now = int(time.time())
    exp = now + settings.withdrawal_step_up_minutes * 60
    jti = uuid.uuid4().hex
    payload = {"uid": uid, "purpose": purpose, "destination_fingerprint": destination_fingerprint, "proposal_digest": proposal_digest_value, "exp": exp, "jti": jti}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=").decode()
    sig = hmac.new(settings.secret_key.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig, jti, exp


def _parse_stepup_token(token: str | None, uid: str, purpose: str = "withdrawal", destination_fingerprint: str = "", proposal_digest_value: str = "") -> tuple[str, int, str] | None:
    if not token or not settings.secret_key or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    expected = hmac.new(settings.secret_key.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not _constant_time_text_equal(sig, expected):
        return None
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        jti = str(payload.get("jti") or "")
        exp = int(payload.get("exp", 0))
        token_fp = str(payload.get("destination_fingerprint") or "")
        token_digest = str(payload.get("proposal_digest") or "")
        if not jti or payload.get("uid") != uid or payload.get("purpose") != purpose or token_fp != str(destination_fingerprint or "") or token_digest != str(proposal_digest_value or "") or exp < int(time.time()):
            return None
        return jti, exp, token_fp
    except Exception:
        return None


def _constant_time_text_equal(left: object, right: object) -> bool:
    return hmac.compare_digest(str(left or "").encode("utf-8"), str(right or "").encode("utf-8"))


def verify_local_signature(signature: str, digest: str) -> bool:
    if not settings.local_signing_enabled or not settings.local_signing_public_key or not signature:
        return False
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        key = serialization.load_pem_public_key(settings.local_signing_public_key.encode())
        if not isinstance(key, Ed25519PublicKey):
            return False
        key.verify(base64.b64decode(signature), digest.encode())
        return True
    except Exception:
        return False
from .monitoring import TelemetryMiddleware, metrics_response, logger
from .body_limit import BodySizeLimitMiddleware
from .risk_metrics import performance_ratios
from .schemas import (
    MarketRequest,
    CustomerPaperMarketRequest,
    ResearchMarketRequest,
    CustomerBotStartRequest,
    SmartTradeRequest,
    DcaBotRequest,
    AlertRequest,
    StrategyLabRequest,
    ExecutorCreateRequest,
    StrategyBuilderRequest,
    GridBotRequest,
    WebhookCreateRequest,
    DerivPreflightRequest,
    DerivConnectRequest,
    DerivTradeRequest,
    BinanceArbitrageLiveRequest,
    ArbitragePaperRequest,
    ExecutionPlanRequest,
    BotActionRequest,
    TrainRequest,
    ExecuteRequest,
    LiveEnableRequest,
    WithdrawalCreate,
    CustomerWithdrawalCreate,
    WithdrawalDecision,
    WithdrawalExecuteRequest,
    WithdrawalReconcileRequest,
    WithdrawalNotSentRequest,
    WithdrawalLedgerRepairRequest,
    ModelRollbackRequest,
    ReferralCodeRequest,
    CostEventRequest,
    RevenueEventRequest,
    BinanceSubAccountProvisionRequest,
    AdminLoginRequest,
    CustomerCredentials,
    OtpSendRequest,
    OtpVerifyRequest,
    FundingWebhook,
    MfaChallengeRequest,
    MfaVerifyRequest,
    CustomerOandaConnectRequest,
    TradingRequirementsRequest,
    CustomerPilotRequest,
)  # noqa: F401


docs_url = "/docs" if settings.docs_enabled else None
redoc_url = "/redoc" if settings.docs_enabled else None
# The schema lists every route and model; it must be as private as /docs and /redoc.
openapi_url = "/openapi.json" if settings.docs_enabled else None
@contextlib.asynccontextmanager
async def app_lifespan(app: FastAPI):
    """Use FastAPI's lifespan protocol for deterministic worker startup/shutdown."""
    try:
        await startup()
        yield
    finally:
        await shutdown()


_CUSTOMER_WEBHOOK_MAX_BODY_BYTES = 64 * 1024


app = FastAPI(title=settings.app_name, version=settings.app_version, docs_url=docs_url, redoc_url=redoc_url, openapi_url=openapi_url, lifespan=app_lifespan)
_APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(_APP_DIR / "templates"))
app.mount("/static", StaticFiles(directory=str(_APP_DIR / "static")), name="static")
# Keep telemetry outside the body limiter so 413 responses receive the normal security headers.
app.add_middleware(
    BodySizeLimitMiddleware,
    max_bytes=settings.max_request_body_bytes,
    body_idle_timeout_seconds=settings.request_body_idle_timeout_seconds,
    body_total_timeout_seconds=settings.request_body_total_timeout_seconds,
    path_prefix_limits={"/api/webhooks/": _CUSTOMER_WEBHOOK_MAX_BODY_BYTES},
)
app.add_middleware(TelemetryMiddleware)

_instance_id = os.getenv("K_REVISION", "local") + ":" + uuid.uuid4().hex[:12]
_background_task: asyncio.Task | None = None
_usdt_task: asyncio.Task | None = None
_worker_tasks: set[asyncio.Task] = set()
_worker_loop_health: dict[str, dict] = {}
# Per-process cap on authenticated risk telemetry sockets; release reservations on every exit.
_WS_MAX_CONNECTIONS_PER_USER = 5
_ws_user_connections: dict[str, set[int]] = {}
_ws_connection_lock = asyncio.Lock()
_audit_actor: ContextVar[str] = ContextVar("atlas_audit_actor", default="system")
_expensive_paths = {"/api/train", "/api/backtest", "/api/strategy/backtest", "/api/customer/bot/start"}

@app.middleware("http")
async def api_rate_limit(request: Request, call_next):
    if request.url.path in {"/health", "/healthz", "/readyz", "/api/risk/kill"}:
        return await call_next(request)
    if request.url.path.startswith("/api/auth/otp/"):
        bucket, limit = "otp", settings.otp_rate_limit_per_minute
    elif request.url.path.startswith("/api/auth/"):
        bucket, limit = "auth", settings.auth_rate_limit_per_minute
    else:
        bucket = "expensive" if request.url.path in _expensive_paths else "normal"
        limit = settings.expensive_api_rate_limit_per_minute if bucket == "expensive" else settings.api_rate_limit_per_minute
    client = _trusted_client_ip(request)
    # IMPORTANT: client IP and authenticated identity are independent mandatory dimensions.
    # Client-controlled device identifiers are never allowed to create a fresh quota bucket.
    auth_raw = str(request.headers.get("authorization") or "")
    auth_id = hashlib.sha256(auth_raw.encode()).hexdigest()[:24] if auth_raw else "anon"
    allowed_ip, _ = await allow_rate_limit(f"{bucket}:ip:{client}", max(1, limit))
    if not allowed_ip:
        return JSONResponse({"detail": "Rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"})
    if auth_raw:
        allowed_identity, _ = await allow_rate_limit(f"{bucket}:auth:{auth_id}", max(1, limit))
        if not allowed_identity:
            return JSONResponse({"detail": "Rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"})
    return await call_next(request)


def _mark_worker_loop_success(name: str) -> None:
    state = _worker_loop_health.setdefault(name, {"restart_count": 0})
    state["status"] = "RUNNING"
    state["last_success_at"] = datetime.now(timezone.utc).isoformat()
    state.pop("last_error_type", None)


def _mark_worker_loop_failure(name: str, exc: Exception) -> None:
    state = _worker_loop_health.setdefault(name, {"restart_count": 0})
    state["status"] = "DEGRADED"
    state["last_failure_at"] = datetime.now(timezone.utc).isoformat()
    state["last_error_type"] = type(exc).__name__


def _worker_loop_health_snapshot() -> dict:
    return {name: dict(state) for name, state in _worker_loop_health.items()}


async def _supervise_worker_loop(factory, name: str) -> None:
    """Restart a failed long-running worker loop with capped exponential backoff."""
    delay = 1.0
    while True:
        state = _worker_loop_health.setdefault(name, {"restart_count": 0})
        state["status"] = "RUNNING"
        state["last_started_at"] = datetime.now(timezone.utc).isoformat()
        try:
            await factory()
            delay = 1.0
            raise RuntimeError(f"worker loop {name} returned unexpectedly")
        except asyncio.CancelledError:
            state["status"] = "STOPPED"
            raise
        except Exception as exc:
            state["status"] = "RESTARTING"
            state["restart_count"] = int(state.get("restart_count", 0)) + 1
            state["last_error_type"] = type(exc).__name__
            state["last_failure_at"] = datetime.now(timezone.utc).isoformat()
            logger.exception("worker_loop_failed; restarting name=%s backoff_seconds=%s", name, delay)
            await asyncio.sleep(delay)
            delay = min(60.0, delay * 2.0)


def _track_worker_task(coro):
    task = asyncio.create_task(coro)
    _worker_tasks.add(task)
    task.add_done_callback(_worker_tasks.discard)
    return task


async def _reserve_ws_connection(user_id: str, connection_id: int) -> bool:
    """Atomically reserve one of a user's per-process telemetry connection slots."""
    async with _ws_connection_lock:
        active = _ws_user_connections.get(user_id)
        if active is None:
            active = set()
            _ws_user_connections[user_id] = active
        if len(active) >= _WS_MAX_CONNECTIONS_PER_USER:
            if not active:
                _ws_user_connections.pop(user_id, None)
            return False
        active.add(connection_id)
        return True


async def _release_ws_connection(user_id: str, connection_id: int) -> None:
    """Release a telemetry reservation and delete empty user buckets."""
    async with _ws_connection_lock:
        active = _ws_user_connections.get(user_id)
        if active is not None:
            active.discard(connection_id)
            if not active:
                _ws_user_connections.pop(user_id, None)


def _trusted_client_ip(request: Request) -> str:
    """Resolve client IP only from a trusted reverse-proxy chain.

    Uvicorn itself also honors FORWARDED_ALLOW_IPS. The application only parses
    X-Forwarded-For when that environment is explicitly configured; otherwise it
    uses the direct peer IP and fails closed against client-spoofed forwarding headers.
    """
    peer = str(request.client.host if request.client else "unknown")
    trusted = {x.strip() for x in str(settings.forwarded_allow_ips or "").split(",") if x.strip()}
    if not trusted:
        return peer
    try:
        import ipaddress
        peer_ip = ipaddress.ip_address(peer)
        trusted_peers = [ipaddress.ip_network(x, strict=False) for x in trusted]
        if not any(peer_ip in net for net in trusted_peers):
            return peer
    except Exception:
        return peer
    forwarded = str(request.headers.get("x-forwarded-for") or "").strip()
    if not forwarded:
        return peer
    import ipaddress
    # XFF is ordered client -> proxy -> proxy. Only trust the chain from the
    # known peer inward: the first untrusted hop encountered from the right is
    # the client. Any malformed/empty token fails closed because skipping it can
    # change which hop is treated as authoritative.
    raw_chain = [raw.strip() for raw in forwarded.split(",")]
    if not raw_chain or any(not raw for raw in raw_chain):
        return peer
    try:
        chain = [ipaddress.ip_address(raw) for raw in raw_chain]
    except ValueError:
        return peer
    for candidate_ip in reversed(chain):
        if not any(candidate_ip in net for net in trusted_peers):
            return str(candidate_ip)
    return str(chain[0]) if chain else peer


async def _benchmark_capture_retention_loop() -> None:
    """Delete expired consent captures hourly, even when pg_cron is unavailable."""
    from .benchmark_capture import (
        benchmark_capture_permissions,
        purge_expired_benchmark_captures,
    )

    while True:
        try:
            async with SessionLocal() as db:
                permissions = await benchmark_capture_permissions(db)
                if permissions["can_delete"]:
                    deleted = await purge_expired_benchmark_captures(db)
                    await db.commit()
                    _mark_worker_loop_success("benchmark-capture-retention")
                else:
                    state = _worker_loop_health.setdefault(
                        "benchmark-capture-retention", {"restart_count": 0}
                    )
                    state["status"] = "DISABLED"
                    state["reason"] = "database_role_has_no_benchmark_capture_delete"
                    deleted = 0
            if deleted:
                logger.info("benchmark_capture_retention_deleted count=%s", deleted)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("benchmark-capture-retention", exc)
            logger.exception("benchmark_capture_retention_cleanup_failed")
        await asyncio.sleep(60 * 60)


async def startup():
    global _background_task, _usdt_task
    assert_multidict_safe_backend()
    if settings.environment.lower() == "staging" and not settings.redis_url:
        logger.warning(
            "Staging is running without REDIS_URL: distributed rate limiting fails open; "
            "provision Redis if staging must mirror production."
        )
    if settings.forex_live_enabled:
        raise RuntimeError("OANDA live trading is permanently disabled in AtlasRisk; use OANDA practice/demo for learning and backtesting")
    if settings.deriv_live_enabled:
        raise RuntimeError("Deriv real-account live execution is disabled until it is integrated into the unified live execution outbox/ledger path")
    if settings.binance_arbitrage_live_enabled:
        raise RuntimeError("Binance arbitrage live execution is disabled until it is integrated into the unified live execution outbox/ledger path")
    if settings.database_url.lower().startswith("sqlite") and settings.environment.lower() in {"production", "staging"}:
        raise RuntimeError("PostgreSQL is required outside development; SQLite row-level locks are unavailable")
    if settings.environment.lower() == "production":
        try:
            from .crypto import validate_encryption_config
            validate_encryption_config()
        except Exception as exc:
            raise RuntimeError(f"Encryption configuration is invalid: {exc}") from exc
        if not settings.secret_key:
            raise RuntimeError("SECRET_KEY is required in production")
        if settings.distributed_rate_limit_required and not settings.redis_url:
            raise RuntimeError("REDIS_URL is required in production for distributed rate limiting")
        if settings.payout_live_enabled and not settings.external_custody_signer_required:
            raise RuntimeError("EXTERNAL_CUSTODY_SIGNER_REQUIRED=true is mandatory for production live payouts")
        if settings.adaptive_bot_controller_enabled and not settings.redis_url:
            # The per-model training lock uses the same distributed lock, which refuses
            # unconditionally in production without Redis: every adaptive bot cycle would
            # silently return MODEL_LOCK_BUSY forever and no model would ever train.
            raise RuntimeError("REDIS_URL is required in production when adaptive bot training/promotion is enabled")
        if settings.require_backup_recovery_config and not settings.backup_recovery_url:
            raise RuntimeError("BACKUP_RECOVERY_URL is required in production")
        if settings.external_security_audit_required and not settings.external_security_audit_enabled:
            raise RuntimeError("EXTERNAL_SECURITY_AUDIT_ENABLED must remain true in production")
        if not re.fullmatch(r"[0-9a-f]{40}", str(settings.release_sha or "").lower()):
            raise RuntimeError("RELEASE_SHA is required in production and must be a full 40-character git SHA")
        if str(settings.release_version or "") != str(settings.app_version or ""):
            raise RuntimeError("RELEASE_VERSION must exactly match the application release version")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(settings.image_digest or "").lower()):
            raise RuntimeError("IMAGE_DIGEST is required in production and must be a sha256 digest")
        if settings.payout_live_enabled:
            if not settings.withdrawals_enabled:
                raise RuntimeError("PAYOUT_LIVE_ENABLED requires WITHDRAWALS_ENABLED=true")
            if str(settings.payout_provider).lower() == "disabled":
                raise RuntimeError("PAYOUT_LIVE_ENABLED requires an explicit PAYOUT_PROVIDER")
            if str(settings.payout_provider).lower() == "ccxt":
                raise RuntimeError("Direct CCXT withdrawals are prohibited in production; use the external signer custody boundary")
            if settings.external_custody_signer_required:
                validate_signer_config()
        if int(os.getenv("WEB_CONCURRENCY", "1")) > 1 and settings.require_single_worker_for_live and settings.live_trading_enabled:
            raise RuntimeError("Live trading requires a distributed execution lock before multi-worker deployment")
    if settings.usdt_tron_enabled:
        from .usdt_tron import require_tron_wallet_backend
        require_tron_wallet_backend()
    await assert_database_migrations_current()
    await assert_database_role_compatible_with_rls_lockdown()
    await init_db()
    async with SessionLocal() as billing_db:
        await _ensure_billing_plans(billing_db)
        await billing_db.commit()
    process_role = str(settings.process_role or os.getenv("ATLAS_PROCESS_ROLE", "api")).lower().strip()
    if process_role not in {"api", "worker", "job"}:
        raise RuntimeError("PROCESS_ROLE/ATLAS_PROCESS_ROLE must be api, worker, or job")
    # HTTP services expose the API only. Continuous reconciliation, custody scanning,
    # adaptive controllers and recovery loops belong to the worker pool.
    if process_role == "worker":
        if settings.background_reconciliation_enabled:
            _background_task = _track_worker_task(_supervise_worker_loop(_reconciliation_loop, "reconciliation"))
        if settings.custody_reconciliation_enabled:
            _track_worker_task(_supervise_worker_loop(_custody_reconciliation_loop, "custody-reconciliation"))
        if settings.usdt_tron_enabled and settings.usdt_trongrid_api_key:
            _usdt_task = _track_worker_task(_supervise_worker_loop(_usdt_tron_monitor_loop, "usdt-tron"))
        _track_worker_task(_heartbeat_loop())
        _track_worker_task(_continuous_risk_enforcement_loop())
        _track_worker_task(_withdrawal_recovery_loop())
        _track_worker_task(_customer_key_audit_loop())
        if settings.daily_research_enabled:
            _track_worker_task(_supervise_worker_loop(_daily_research_loop, "daily-research"))
        if settings.trade_learning_enabled:
            _track_worker_task(_supervise_worker_loop(_trade_learning_replay_loop, "trade-learning-replay"))
        if settings.adaptive_bot_controller_enabled:
            _track_worker_task(_supervise_worker_loop(_adaptive_bot_controller_loop, "adaptive-controller"))
            _track_worker_task(_supervise_worker_loop(_executor_controller_loop, "executor-controller"))
    elif process_role == "job":
        _track_worker_task(_heartbeat_loop())


    # Keep consented captures on the same bounded application-side expiry path
    # on plans where pg_cron is unavailable. Read-only runtimes self-disable.
    _track_worker_task(
        _supervise_worker_loop(
            _benchmark_capture_retention_loop,
            "benchmark-capture-retention",
        )
    )


async def shutdown():
    """Cancel worker loops and allow up to 30 seconds for cancellation cleanup.

    Tasks use async context managers for database sessions, so awaiting their
    cancellation lets those contexts roll back/close before process exit. A task
    that suppresses cancellation is force-cancelled after the bounded grace period.
    """
    global _background_task, _usdt_task
    tasks = {task for task in _worker_tasks if not task.done()}
    for task in (_background_task, _usdt_task):
        if task and not task.done():
            tasks.add(task)
    for task in tasks:
        task.cancel()
    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=30.0)
        if pending:
            logger.error("worker_shutdown_grace_expired pending_tasks=%s", len(pending))
            for task in pending:
                task.cancel()
            forced_done, forced_pending = await asyncio.wait(pending, timeout=1.0)
            if forced_done:
                await asyncio.gather(*forced_done, return_exceptions=True)
            if forced_pending:
                logger.critical(
                    "worker_shutdown_tasks_unresponsive count=%s", len(forced_pending)
                )
        if done:
            await asyncio.gather(*done, return_exceptions=True)
    _worker_tasks.clear()
    _background_task = None
    _usdt_task = None
    try:
        await dispose_identity_quarantine_engine()
    except Exception:
        logger.exception("identity_quarantine_pool_dispose_failed")


async def _record_model_experiment(model_path: str, asset: str, result: dict) -> None:
    """Persist a retrain attempt / drift reading. Best-effort: tracking must never break trading."""
    try:
        status = str(result.get("status", ""))
        drift = result.get("feature_drift") or {}
        # CHAMPION_FRESH fires every bot cycle; only record it when drift is noteworthy,
        # otherwise the table would grow by a row per cycle per bot forever.
        if status == "CHAMPION_FRESH" and drift.get("status") not in ("WARN", "ALERT"):
            return
        if status not in ("CHAMPION_PROMOTED", "CHALLENGER_REJECTED", "CHAMPION_FRESH", "CHALLENGER_PASSED_AWAITING_CONFIRMATION"):
            return
        async with SessionLocal() as db:
            db.add(ModelExperiment(
                model_path=model_path[:400], asset=asset, status=status,
                model_sha256=str(result.get("model_version", "")),
                gate_json=json.dumps(result.get("gate") or {}, default=str),
                wfo_json=json.dumps(result.get("wfo") or {}, default=str),
                feature_drift_json=json.dumps(drift, default=str),
            ))
            await db.commit()
        if drift.get("status") == "ALERT":
            await _audit("MODEL_FEATURE_DRIFT_ALERT", {"model_path": model_path, "asset": asset, "mean_psi": drift.get("mean_psi"), "max_psi_feature": drift.get("max_psi_feature")})
    except Exception:
        logging.getLogger(__name__).warning("model_feature_drift_audit_failed", exc_info=True)


async def _ensure_adaptive_model_locked(req: MarketRequest, df, policy: AdaptiveModelPolicy) -> dict:
    """Serialize shared model training/promotion per market artifact."""
    model_path = model_file(req)
    lock_key = "adaptive-model:" + hashlib.sha256(model_path.encode("utf-8")).hexdigest()
    if not await acquire_lock(lock_key, ttl_seconds=1800):
        return {"status": "MODEL_LOCK_BUSY", "promotion": "RETRY_LATER"}
    try:
        result = await asyncio.to_thread(
            ensure_adaptive_model, df, model_path, asset=req.asset,
            min_train=settings.research_min_train, folds=settings.research_folds,
            threshold=settings.research_ai_threshold, policy=policy,
        )
        await _record_model_experiment(model_path, req.asset, result)
        return result
    finally:
        await release_lock(lock_key)


def _customer_paper_configuration_ready() -> bool:
    """Independent switches required before customer orders can touch the paper schema."""
    return bool(
        settings.paper_trading
        and not settings.live_trading_enabled
        and not settings.customer_live_trading_enabled
        and not settings.payout_live_enabled
        and settings.broker_sandbox
        and not getattr(settings, "deriv_live_enabled", False)
        and not settings.usdt_tron_enabled
        and not getattr(settings, "usdt_tron_sweep_enabled", False)
        and not getattr(settings, "forex_live_enabled", False)
        and not getattr(settings, "binance_arbitrage_live_enabled", False)
        and settings.customer_paper_ledger_enabled
        and str(settings.customer_paper_database_url or "").strip()
    )


async def _customer_paper_isolation_preflight() -> dict:
    """Read-only proof that the paper runtime role is isolated before any paper write."""
    if not _customer_paper_configuration_ready():
        return {"status": "BLOCKED", "reason": "CUSTOMER_PAPER_SAFETY_FLAGS_NOT_READY"}
    try:
        from .customer_paper_ledger import preflight_isolated_customer_paper_ledger
        result = await preflight_isolated_customer_paper_ledger(require_enabled=True)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "customer_paper_isolation_preflight_failed error_type=%s",
            type(exc).__name__,
        )
        return {"status": "BLOCKED", "reason": "CUSTOMER_PAPER_PREFLIGHT_EXCEPTION"}
    if not isinstance(result, dict) or str(result.get("status") or "").upper() != "PASS":
        return result if isinstance(result, dict) else {
            "status": "BLOCKED", "reason": "CUSTOMER_PAPER_PREFLIGHT_INVALID_RESULT"
        }
    return result


async def _adaptive_bot_runtime_gate(bot_id: int, customer_id: int, trading_account_id: int) -> tuple[bool, bool, str]:
    """Re-check mutable customer, billing and risk state immediately before execution."""
    async with SessionLocal() as db:
        bot = await db.get(AdaptiveTradingBot, bot_id)
        profile = await db.get(CustomerProfile, customer_id)
        account = await db.get(TradingAccount, trading_account_id)
        state = await db.get(AppState, 1)
        if not bot or bot.status != "RUNNING":
            return False, True, "bot_stopped"
        if not profile or not await _customer_profile_effectively_active(db, profile):
            return False, True, "customer_inactive"
        if not account or account.status != "ACTIVE":
            return False, True, "trading_account_inactive"
        if not state or state.kill_switch:
            return False, True, "platform_kill_switch"
        plan, _ = await _subscription_entitlements(db, customer_id)
        if "automated_entry_exit" not in plan.get("features", []):
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Automation entitlement is no longer active"
            await db.commit()
            return False, True, "automation_entitlement"
        live_requested = bot.mode == "LIVE"
        paper_mode = bool(settings.paper_trading or not settings.live_trading_enabled or not state.live_enabled or not live_requested)
        if live_requested and (not plan.get("live") or not settings.customer_live_trading_enabled):
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Live automation entitlement or customer-live gate is no longer active"
            await db.commit()
            return False, True, "live_entitlement"
        return True, paper_mode, "ok"


_DECISION_MEMORY_SECRET_KEYS = {
    "token", "secret", "api_token", "api_key", "api_secret", "secret_key",
    "client_secret", "authorization", "password", "access_token", "refresh_token",
    "private_key", "mnemonic", "seed", "destination", "webhook_secret",
    "credential", "credentials", "cookie", "session", "bearer",
}


def _decision_memory_sanitize(value, *, depth: int = 0):
    """Bound and redact decision evidence before it enters the audit chain/log sink."""
    if depth >= 5:
        return "[depth-limited]"
    if isinstance(value, dict):
        out = {}
        for key, item in list(value.items())[:80]:
            name = str(key)
            normalized = name.strip().lower().replace("-", "_")
            if normalized in _DECISION_MEMORY_SECRET_KEYS or any(
                marker in normalized
                for marker in ("token", "secret", "password", "credential", "private_key", "authorization")
            ):
                continue
            out[name[:100]] = _decision_memory_sanitize(item, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_decision_memory_sanitize(item, depth=depth + 1) for item in list(value)[:50]]
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    return f"[unsupported:{type(value).__name__}]"


def _decision_memory_pick(value: dict, keys: tuple[str, ...]) -> dict:
    if not isinstance(value, dict):
        return {}
    return {
        key: _decision_memory_sanitize(value[key])
        for key in keys
        if key in value
    }


def _build_adaptive_decision_memory(
    *,
    decision_id: str,
    bot_id: int | None,
    customer_id: int,
    mode: str,
    req,
    result: dict,
    cycle_started_at: datetime,
) -> dict:
    """Build immutable point-in-time decision evidence, excluding realized outcomes."""
    result = result if isinstance(result, dict) else {}
    analysis = result.get("analysis") if isinstance(result.get("analysis"), dict) else {}
    adaptive = result.get("adaptive_model") if isinstance(result.get("adaptive_model"), dict) else {}
    ml_signal = result.get("ml_signal") if isinstance(result.get("ml_signal"), dict) else {}
    ai_review = result.get("ai_review") if isinstance(result.get("ai_review"), dict) else {}
    meta_label = result.get("meta_label") if isinstance(result.get("meta_label"), dict) else {}
    mtf_context = result.get("mtf_context") if isinstance(result.get("mtf_context"), dict) else {}
    drift = result.get("drift") if isinstance(result.get("drift"), dict) else {}
    derivatives = result.get("derivatives_context") if isinstance(result.get("derivatives_context"), dict) else {}
    group_exposure = result.get("group_exposure") if isinstance(result.get("group_exposure"), dict) else {}
    strategy_router = result.get("strategy_router") if isinstance(result.get("strategy_router"), dict) else {}
    trade_plan = result.get("trade_plan") if isinstance(result.get("trade_plan"), dict) else {}
    decision = str(result.get("decision") or "ERROR").upper()
    if decision not in {"TRADE", "NO_TRADE", "ERROR"}:
        decision = "ERROR"

    market_timestamp = analysis.get("timestamp")
    decision_context = {
        "decision_outcome": _decision_memory_pick(
            result, ("reason", "gate_reason", "reason_code", "error_type", "http_status")
        ),
        "execution_policy": _decision_memory_pick(result, ("strategy", "regime", "model_version")),
        "analysis": _decision_memory_pick(
            analysis,
            ("decision", "timestamp", "side", "signal", "score", "reward_risk",
             "reasons", "rules", "data_quality", "trade_plan"),
        ),
        "adaptive_model": _decision_memory_pick(
            adaptive, ("status", "promotion", "model_version", "feature_drift", "promotion_reason", "reasons")
        ),
        "ml_signal": _decision_memory_pick(
            ml_signal, ("signal", "side", "confidence", "threshold", "model_version", "status")
        ),
        "ai_review": _decision_memory_pick(
            ai_review, ("safe", "configured", "status", "reason", "reasons", "reason_codes",
                        "veto_reason", "provider_status")
        ),
        "meta_label": _decision_memory_pick(
            meta_label, ("status", "take_trade", "probability", "edge_bps", "reasons")
        ),
        "mtf_context": _decision_memory_pick(
            mtf_context, ("status", "confirmed", "side", "reasons")
        ),
        "drift": _decision_memory_pick(drift, ("status", "mean_psi", "max_psi_feature")),
        "derivatives_context": _decision_memory_pick(derivatives, ("status", "state")),
        "group_exposure": _decision_memory_pick(
            group_exposure, ("allowed", "existing_notional", "proposed_notional", "reason")
        ),
        "strategy_router": _decision_memory_pick(
            strategy_router, ("status", "action", "strategy", "regime", "signal", "score",
                              "ranked", "blend", "validation_gate", "policy", "reason")
        ),
        "trade_plan": _decision_memory_pick(
            trade_plan, ("side", "entry_price", "stop_loss_price", "take_profit_price",
                         "quantity", "risk_cash", "reward_risk")
        ),
    }
    stage = str(result.get("stage") or ("execution" if decision == "TRADE" else "unknown"))[:100]
    canonical_snapshot = {
        "decision_id": str(decision_id),
        "bot_id": int(bot_id) if bot_id else None,
        "customer_id": int(customer_id) if customer_id else None,
        "cycle_started_at": cycle_started_at.isoformat(),
        "decision": decision,
        "stage": stage,
        "asset": str(getattr(req, "asset", "") or ""),
        "symbol": str(getattr(req, "symbol", "") or ""),
        "exchange": str(getattr(req, "exchange", "") or ""),
        "timeframe": str(getattr(req, "timeframe", "") or ""),
        "mode": str(mode or ""),
        "market_timestamp": str(market_timestamp) if market_timestamp is not None else None,
        "decision_context": decision_context,
    }
    canonical = json.dumps(
        canonical_snapshot, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
    )
    execution = result.get("execution") if isinstance(result.get("execution"), dict) else {}
    return {
        "schema_version": 1,
        "record_type": "adaptive_trade_decision",
        "decision_id": str(decision_id),
        "bot_id": int(bot_id) if bot_id else None,
        "customer_id": int(customer_id) if customer_id else None,
        "asset": str(getattr(req, "asset", "") or ""),
        "symbol": str(getattr(req, "symbol", "") or ""),
        "exchange": str(getattr(req, "exchange", "") or ""),
        "timeframe": str(getattr(req, "timeframe", "") or ""),
        "mode": str(mode or ""),
        "effective_mode": str(result.get("mode") or execution.get("mode") or "NOT_EXECUTED"),
        "decision": decision,
        "stage": stage,
        "cycle_started_at": cycle_started_at.isoformat(),
        "market_timestamp": str(market_timestamp) if market_timestamp is not None else None,
        "market_timestamp_source": "analysis_timestamp" if market_timestamp is not None else "unavailable",
        "snapshot_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "decision_context": decision_context,
        # Execution acknowledgement is deliberately separated from the point-in-time
        # signal snapshot; no realized P&L, exit prices, or future candle data is included.
        "execution_ack": _decision_memory_pick(execution, ("trade_id", "id", "status", "mode")),
    }


def _adaptive_decision_external_summary(payload: dict) -> dict:
    """Allowlist the small subset safe for external security logs."""
    return {
        key: payload.get(key)
        for key in (
            "decision_id", "bot_id", "asset", "symbol", "timeframe",
            "decision", "stage", "market_timestamp", "snapshot_sha256",
        )
    }


async def _append_adaptive_decision_audit(payload: dict) -> None:
    """Store the full encrypted snapshot; emit only a compact summary to external logs."""
    async with SessionLocal() as db:
        row = await append_audit(
            db, event="ADAPTIVE_DECISION_MEMORY", detail=payload, actor_id="adaptive-bot"
        )
    summary = _adaptive_decision_external_summary(payload)
    try:
        emit_security_audit(
            event="ADAPTIVE_DECISION_MEMORY",
            actor_id="adaptive-bot",
            detail=summary,
            event_hash=row.event_hash,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "adaptive_decision_memory_external_audit_failed decision_id=%s",
            payload.get("decision_id"), exc_info=True,
        )


async def _record_adaptive_decision_memory(
    *,
    decision_id: str,
    bot_id: int | None,
    customer_id: int,
    mode: str,
    req,
    result: dict,
    cycle_started_at: datetime,
) -> None:
    """Append decision/no-trade evidence without allowing audit failure to affect trading."""
    try:
        payload = _build_adaptive_decision_memory(
            decision_id=decision_id,
            bot_id=bot_id,
            customer_id=customer_id,
            mode=mode,
            req=req,
            result=result,
            cycle_started_at=cycle_started_at,
        )
        await _append_adaptive_decision_audit(payload)
    except Exception:
        logging.getLogger(__name__).warning(
            "adaptive_decision_memory_write_failed bot_id=%s decision_id=%s",
            bot_id, decision_id, exc_info=True,
        )


async def _adaptive_bot_controller_loop():
    """Continuously run persisted customer adaptive bots on completed-bar schedules.

    START requires customer AAL2 and creates an approved persistent controller. The loop
    never bypasses the normal market-quality, ML, AI-safety, risk, ledger and execution gates.
    """
    poll = max(10, int(settings.adaptive_bot_poll_seconds))
    while True:
        try:
            now = datetime.now(timezone.utc)
            async with SessionLocal() as db:
                bots = (await db.execute(select(AdaptiveTradingBot).where(AdaptiveTradingBot.status == "RUNNING", or_(AdaptiveTradingBot.next_run_at.is_(None), AdaptiveTradingBot.next_run_at <= now)).order_by(AdaptiveTradingBot.id).limit(25))).scalars().all()
                work = [(b.id, b.customer_id, b.trading_account_id, b.asset, b.symbol, b.exchange, b.timeframe, b.days, b.risk_fraction, b.interval_seconds, b.mode) for b in bots]
            _mark_worker_loop_success("adaptive-controller")
            for bot_id, customer_id, account_id, asset, symbol, exchange, timeframe, days, _risk_fraction, interval_seconds, mode in work:
                lock_key = f"adaptive-bot:{bot_id}"
                if not await acquire_lock(lock_key, ttl_seconds=max(120, int(interval_seconds) + 120)):
                    continue
                decision_id = None
                cycle_started_at = datetime.now(timezone.utc)
                try:
                    # The persisted risk fraction must be validated by the cycle, not by this constrained request.
                    # This ensures corrupt stored values become risk_fraction_invalid/NO_TRADE, not controller ERROR.
                    req = CustomerBotStartRequest(asset=asset, symbol=symbol, exchange=exchange, timeframe=timeframe, days=days, autonomous=False, interval_seconds=interval_seconds)
                    # The Redis scheduler lease can expire while a slow market/model cycle runs.
                    # Refreshing immediately before the execution path prevents an expired worker
                    # from submitting a trade after another worker acquired the bot lock.
                    if not await refresh_lock(lock_key, ttl_seconds=max(120, int(interval_seconds) + 120)):
                        continue
                    # Reuse the authenticated execution path through a dedicated internal runner.
                    decision_id = uuid.uuid4().hex
                    cycle_started_at = datetime.now(timezone.utc)
                    result = await _run_persisted_adaptive_bot_cycle(
                        bot_id, req, decision_id=decision_id
                    )
                    await _record_adaptive_decision_memory(
                        decision_id=decision_id,
                        bot_id=bot_id,
                        customer_id=customer_id,
                        mode=mode,
                        req=req,
                        result=result,
                        cycle_started_at=cycle_started_at,
                    )
                    async with SessionLocal() as db:
                        row = await db.get(AdaptiveTradingBot, bot_id)
                        if row:
                            row.last_run_at = now
                            row.last_decision = str(result.get("decision", "ERROR"))
                            row.last_stage = str(result.get("stage", "execution"))
                            row.last_model_version = str((result.get("ml_signal") or {}).get("model_version", ""))
                            if row.status == "RUNNING":
                                row.next_run_at = now + timedelta(seconds=max(60, interval_seconds))
                                row.last_error = ""
                                row.consecutive_errors = 0
                            elif row.status == "STOPPED":
                                # A stop is committed by the cycle itself. Preserve its diagnostic
                                # error and never re-schedule it after the supervisor resumes.
                                row.next_run_at = None
                            # For any other status, preserve its schedule/error rather than
                            # treating a non-running bot as eligible for another cycle.
                            await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if decision_id:
                        await _record_adaptive_decision_memory(
                            decision_id=decision_id,
                            bot_id=bot_id,
                            customer_id=customer_id,
                            mode=mode,
                            req=req,
                            result={"decision": "ERROR", "stage": "controller_exception",
                                    "error_type": type(exc).__name__},
                            cycle_started_at=cycle_started_at,
                        )
                    async with SessionLocal() as db:
                        row = await db.get(AdaptiveTradingBot, bot_id)
                        # A risk-gated cycle may already have committed STOPPED plus its
                        # diagnostic. Never overwrite that durable stop or reschedule it.
                        if row and str(row.status).upper() == "RUNNING":
                            row.last_run_at = now
                            row.consecutive_errors = int(row.consecutive_errors or 0) + 1
                            if row.consecutive_errors >= 3:
                                row.status = "STOPPED"
                                row.next_run_at = None
                            else:
                                row.next_run_at = now + timedelta(seconds=max(60, interval_seconds))
                            row.last_decision = "ERROR"
                            row.last_stage = "controller"
                            row.last_error = str(exc)[:2000]
                            await db.commit()
                finally:
                    await release_lock(lock_key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("adaptive-controller", exc)
            await _safe_audit("ADAPTIVE_BOT_CONTROLLER_FAILED", {"error": str(exc)})
        await asyncio.sleep(poll)


async def _fetch_customer_oanda_data(customer_id: int, req: CustomerBotStartRequest):
    async with SessionLocal() as cdb:
        customer_oanda = (await cdb.execute(select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == customer_id))).scalar_one_or_none()
    if customer_oanda is None or str(customer_oanda.status).upper() != "VERIFIED" or not customer_oanda.can_trade:
        raise RuntimeError("Customer OANDA account is not configured and verified")
    broker = build_customer_oanda_broker(customer_oanda, timeout_seconds=settings.oanda_timeout_seconds)
    try:
        gran = {"1m":"M1","5m":"M5","15m":"M15","30m":"M30","1h":"H1","4h":"H4","1d":"D"}.get(req.timeframe)
        if not gran:
            raise RuntimeError("Unsupported OANDA timeframe")
        # Bar count must scale with the bot's real timeframe. A fixed "days * 24" (hourly)
        # assumption starves sub-hourly bots of history, so their model can never reach
        # min_train samples and never trains.
        bars_per_day = {"1m": 1440, "5m": 288, "15m": 96, "30m": 48, "1h": 24, "4h": 6, "1d": 1}[req.timeframe]
        candles = await asyncio.to_thread(broker.candles, req.symbol, gran, min(5000, max(250, req.days * bars_per_day)))
        rows=[]
        for c in candles:
            if c.get("complete"):
                m=c.get("mid") or {}
                rows.append([c.get("time"),float(m.get("o")),float(m.get("h")),float(m.get("l")),float(m.get("c")),float(c.get("volume") or 0)])
        if not rows:
            raise RuntimeError("No completed OANDA candles returned")
        df=pd.DataFrame(rows,columns=["ts","open","high","low","close","volume"])
        df["ts"]=pd.to_datetime(df["ts"],utc=True)
        return df.set_index("ts").sort_index()
    finally:
        broker.close()


async def _run_persisted_adaptive_bot_cycle(
    bot_id: int, req: CustomerBotStartRequest, *, decision_id: str | None = None
) -> dict:
    """Run one persisted bot cycle under the same gates as customer Start Bot."""
    async with SessionLocal() as db:
        bot = (await db.execute(select(AdaptiveTradingBot).where(AdaptiveTradingBot.id == bot_id).with_for_update())).scalar_one_or_none()
        if not bot or bot.status != "RUNNING":
            return {"decision": "NO_TRADE", "stage": "controller_stopped"}
        profile = await db.get(CustomerProfile, bot.customer_id)
        account = await db.get(TradingAccount, bot.trading_account_id)
        state = await db.get(AppState, 1)
        if not profile or not await _customer_profile_effectively_active(db, profile):
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Customer identity is pending manual review or remains conflicted"
            bot.last_decision = "NO_TRADE"
            bot.last_stage = "customer_identity"
            await db.commit()
            return {
                "decision": "NO_TRADE",
                "stage": "customer_identity",
                "reason": "Customer identity must be verified before another persisted bot cycle",
            }
        if not account or account.status != "ACTIVE" or not state or state.kill_switch:
            return {"decision": "NO_TRADE", "stage": "risk_state"}
        # Do not mask malformed or non-finite equity by clamping it to zero.
        # Customer-paper cycles replace this value with their isolated paper cash below.
        try:
            equity = float(account.equity)
        except (TypeError, ValueError, OverflowError):
            equity = float("nan")

        # None means use the configured default. Other falsy/corrupt persisted values
        # must not silently fall back to a larger risk budget.
        configured_risk_fraction = (
            settings.risk_per_trade if bot.risk_fraction is None else bot.risk_fraction
        )
        try:
            risk_fraction = float(configured_risk_fraction)
        except (TypeError, ValueError, OverflowError):
            risk_fraction = float("nan")
        if not math.isfinite(risk_fraction) or not 0.0 < risk_fraction <= 0.02:
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Persisted risk fraction is invalid; expected a finite value in (0, 0.02]"
            bot.last_decision = "NO_TRADE"
            bot.last_stage = "risk_fraction_invalid"
            await db.commit()
            return {
                "decision": "NO_TRADE",
                "stage": "risk_fraction_invalid",
                "reason": "Persisted risk fraction must be finite and in (0, 0.02]",
            }

        paper_mode = bool(settings.paper_trading or not settings.live_trading_enabled or not state.live_enabled or bot.mode != "LIVE")
        needs_customer_paper = bool(paper_mode and profile.id is not None)
        if not needs_customer_paper and (not math.isfinite(equity) or equity <= 0.0):
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Account equity is invalid; live risk sizing requires finite positive account equity"
            bot.last_decision = "NO_TRADE"
            bot.last_stage = "risk_equity_invalid"
            await db.commit()
            return {
                "decision": "NO_TRADE",
                "stage": "risk_equity_invalid",
                "reason": "Live risk sizing requires finite positive account equity",
            }
        if needs_customer_paper and not _customer_paper_configuration_ready():
            bot.status = "STOPPED"
            bot.next_run_at = None
            bot.last_error = "Customer paper execution requires an enabled isolated paper ledger and paper-only configuration"
            bot.last_decision = "NO_TRADE"
            bot.last_stage = "simulation_ledger_required"
            await db.commit()
            return {"decision": "NO_TRADE", "stage": "simulation_ledger_required",
                    "reason": "Customer paper execution requires an enabled isolated paper ledger"}
    customer_paper_market_context = None
    if needs_customer_paper:
        if req.asset != "crypto":
            return {"decision": "NO_TRADE", "stage": "customer_paper_asset_gate",
                    "reason": "Customer paper controller currently supports verified crypto spot only"}
        paper_preflight = await _customer_paper_isolation_preflight()
        if str(paper_preflight.get("status") or "").upper() != "PASS":
            return {"decision": "NO_TRADE", "stage": "customer_paper_ledger_preflight",
                    "reason": str(paper_preflight.get("reason") or "isolated paper ledger preflight did not pass")}
        paper_currency = str(req.symbol or "").rsplit("/", 1)[-1].strip().upper()
        try:
            paper_account = await ensure_customer_paper_account(profile.id, paper_currency)
            equity = max(0.0, float(paper_account["paper_cash"]))
        except CustomerPaperFlowBlocked as exc:
            return {"decision": "NO_TRADE", "stage": "customer_paper_ledger_seed",
                    "reason": str(exc)}
    if req.asset in {"forex", "commodity"}:
        try:
            df = await _fetch_customer_oanda_data(profile.id, req)
        except Exception as exc:
            return {"decision": "NO_TRADE", "stage": "customer_oanda_data_gate", "reason": str(exc)}
    else:
        df = await asyncio.to_thread(market_data, req)
    data_safe, data_reasons = (
        _customer_paper_market_data_quality(df, req.timeframe, req.asset)
        if needs_customer_paper else _market_data_quality(df, req.timeframe, req.asset)
    )
    if needs_customer_paper:
        if not data_safe:
            return {"decision": "NO_TRADE", "stage": "customer_paper_data_quality",
                    "reasons": data_reasons}
        customer_paper_market_context = await asyncio.to_thread(_server_paper_market_context, req, df)
        if customer_paper_market_context is None:
            return {"decision": "NO_TRADE", "stage": "customer_paper_market_context",
                    "reason": "Verified completed spot candles and a fresh server quote are required"}
        spread_bps = float(customer_paper_market_context["spread_bps"])
        allowed, confirmed_paper_mode, gate_reason = await _adaptive_bot_runtime_gate(
            bot_id, profile.id, account.id
        )
        if not allowed or not confirmed_paper_mode:
            return {"decision": "NO_TRADE", "stage": "customer_paper_runtime_gate",
                    "reason": gate_reason}
        try:
            recovered = await recover_customer_paper_spot_flow(
                customer_id=profile.id, req=req, df=df,
                market_context=customer_paper_market_context,
                history_loader=lambda start_bar, end_bar: _customer_paper_protective_history(req, start_bar, end_bar),
                group_mark_price_loader=_customer_paper_group_mark_prices,
            )
        except CustomerPaperFlowBlocked as exc:
            return {"decision": "NO_TRADE", "stage": "customer_paper_recovery",
                    "reason": str(exc)}
        if recovered is not None:
            pending_stage = await _customer_paper_submission_stage(
                recovered, customer_id=profile.id, trading_account_id=account.id, req=req,
            )
            if pending_stage:
                return {
                    **recovered,
                    "stage": pending_stage,
                    "analysis": {"market_timestamp": str(df.index[-1].isoformat()), "data_quality": "PASS"},
                }
            if (
                str(recovered.get("decision") or "").upper() == "TRADE"
                and str(((recovered.get("execution") or {}).get("fill") or {}).get("status") or "").upper() == "APPENDED"
            ):
                recovered_execution = recovered.get("execution") or {}
                recovered_fill = recovered_execution.get("fill") or {}
                await _safe_audit("CUSTOMER_BOT_TRADE", {
                    "customer_id": profile.id, "bot_id": bot_id, "symbol": req.symbol,
                    "decision": "TRADE", "mode": "CUSTOMER_PAPER",
                    "stage": "customer_paper_recovery",
                    "order_id": recovered_execution.get("order_id") or recovered_fill.get("order_id"),
                    "fill_id": recovered_fill.get("fill_id"),
                    "fill_status": recovered_fill.get("status") or recovered_execution.get("status"),
                })
            return {
                **recovered,
                "stage": "customer_paper_recovery",
                "analysis": {"market_timestamp": str(df.index[-1].isoformat()), "data_quality": "PASS"},
            }
    else:
        spread_bps = await _customer_oanda_spread_bps(profile.id, req.symbol) if req.asset in {"forex", "commodity"} else await asyncio.to_thread(_current_spread_bps, req)
    if spread_bps is None and not paper_mode:
        data_safe = False
        data_reasons.append("live_spread_unavailable")
    derivatives_context = {"status":"DISABLED"}
    if req.asset == "crypto" and settings.derivatives_risk_enabled:
        try:
            derivatives_context = await fetch_public_derivatives_context(req.exchange, req.symbol)
        except Exception as exc:
            derivatives_context = {"status":"ERROR","reason":str(exc)}
        if not paper_mode and settings.derivatives_risk_fail_closed_live and derivatives_context.get("status") in {"ERROR","UNAVAILABLE","UNSUPPORTED_EXCHANGE","SYMBOL_UNAVAILABLE"}:
            return {"decision":"NO_TRADE","stage":"derivatives_context_gate","reason":"Live derivatives risk context unavailable","derivatives_context":derivatives_context}
        if not paper_mode and derivatives_context.get("state") == "SEVERE":
            await open_incident(key=f"DERIVATIVES_STRESS:{profile.id}:{req.symbol}",severity="HIGH",category="MARKET_STRESS",summary="Live entry blocked by severe derivatives stress",detail=derivatives_context,customer_id=profile.id)
            return {"decision":"NO_TRADE","stage":"derivatives_stress_gate","derivatives_context":derivatives_context}

    policy = AdaptiveModelPolicy(max_age_hours=settings.adaptive_retrain_hours, min_sharpe=settings.adaptive_min_sharpe, max_drawdown=settings.adaptive_max_drawdown, min_trades=settings.adaptive_min_trades, min_total_return=settings.adaptive_min_total_return, research_min_deflated_sharpe=settings.research_min_deflated_sharpe, research_require_cost_stress=settings.research_require_cost_stress, research_cost_stress_multiplier=settings.research_cost_stress_multiplier)
    # Learning is independent of trade opportunity: the controller retrains/backtests
    # on schedule even when the current candle produces no deterministic setup.
    adaptive = await _ensure_adaptive_model_locked(req, df, policy)
    drift = adaptive.get("feature_drift") or {}
    if not paper_mode and settings.model_drift_alert_blocks_live and drift.get("status") == "ALERT":
        async with SessionLocal() as idb:
            ibot = await idb.get(AdaptiveTradingBot, bot_id)
            if ibot:
                ibot.status = "HALTED_DRIFT"; ibot.next_run_at = None; ibot.last_error = "Model feature drift ALERT; live entries halted pending review"
                await idb.commit()
        await open_incident(key=f"MODEL_DRIFT:{bot_id}", severity="HIGH", category="MODEL_DRIFT", summary="Live adaptive bot halted by feature drift ALERT", detail={"bot_id":bot_id,"customer_id":profile.id,"symbol":req.symbol,"drift":drift}, customer_id=profile.id)
        await _audit("MODEL_DRIFT_LIVE_HALT", {"bot_id":bot_id,"customer_id":profile.id,"drift":drift})
        return {"decision":"NO_TRADE","stage":"model_drift_alert","analysis":{},"adaptive_model":adaptive,"drift":drift}
    if not paper_mode and settings.model_require_feature_baseline_for_live and drift.get("status") in {"NO_BASELINE","INSUFFICIENT_DATA","ERROR"}:
        return {"decision":"NO_TRADE","stage":"model_drift_baseline_gate","adaptive_model":adaptive,"drift":drift}
    model_meta = adaptive_model_status(model_file(req), policy)
    if not paper_mode and settings.model_integrity_required_for_live:
        meta_sha = str(model_meta.get("model_version") or "")
        if not verify_model_file(model_file(req), meta_sha):
            await open_incident(key=f"MODEL_INTEGRITY:{req.asset}:{req.symbol}", severity="CRITICAL", category="MODEL_INTEGRITY", summary="Live model artifact integrity verification failed", detail={"model_path":str(model_file(req)),"model_version":meta_sha})
            return {"decision":"NO_TRADE","stage":"model_integrity_gate","adaptive_model":adaptive}
    deterministic = await asyncio.to_thread(start_bot_decision, df, EntryExitConfig(), ai_safe=True, data_safe=data_safe, spread_bps=spread_bps)
    deterministic["data_quality"] = {"safe": data_safe, "reasons": data_reasons, "spread_bps": spread_bps, "derivatives_context": derivatives_context}
    if deterministic["decision"] != "TRADE":
        return {"decision": "NO_TRADE", "stage": "deterministic_gate", "analysis": deterministic, "adaptive_model": adaptive}
    mtf_context={"status":"SKIPPED"}
    if req.asset == "crypto" and req.timeframe in {"5m","15m"}:
        try:
            mtf_context = await asyncio.to_thread(multi_timeframe_signal, df)
        except Exception as exc:
            mtf_context={"status":"ERROR","reason":str(exc)}
        if not mtf_context.get("confirmed",False):
            return {"decision":"NO_TRADE","stage":"multi_timeframe_gate","analysis":deterministic,"adaptive_model":adaptive,"mtf_context":mtf_context}
        if mtf_context.get("side") != deterministic.get("trade_plan",{}).get("side"):
            return {"decision":"NO_TRADE","stage":"multi_timeframe_alignment","analysis":deterministic,"adaptive_model":adaptive,"mtf_context":mtf_context}
    meta_label = await asyncio.to_thread(meta_label_gate, df, horizon=settings.meta_label_horizon_bars, min_edge_bps=settings.meta_label_min_edge_bps, threshold=settings.meta_label_probability_threshold) if settings.meta_labeling_enabled else {"status":"DISABLED","take_trade":True}
    if not meta_label.get("take_trade", False):
        return {"decision":"NO_TRADE","stage":"meta_label_gate","analysis":deterministic,"adaptive_model":adaptive,"meta_label":meta_label}
    if adaptive.get("status") == "CHALLENGER_REJECTED" and adaptive.get("promotion") == "NO_MODEL":
        return {"decision": "NO_TRADE", "stage": "adaptive_model_gate", "analysis": deterministic, "adaptive_model": adaptive}
    if not model_meta.get("fresh", False):
        return {"decision": "NO_TRADE", "stage": "adaptive_model_stale", "analysis": deterministic, "adaptive_model": adaptive}
    ml_signal = await asyncio.to_thread(predict_latest, df, model_file(req), settings.research_ai_threshold)
    plan = deterministic["trade_plan"]
    deterministic_side = str(plan["side"])
    ml_side = "buy" if ml_signal["signal"] > 0 else ("sell" if ml_signal["signal"] < 0 else "flat")
    if deterministic_side != ml_side:
        return {"decision": "NO_TRADE", "stage": "adaptive_model_confirmation", "analysis": deterministic, "adaptive_model": adaptive, "meta_label": meta_label, "ml_signal": ml_signal}
    # Global macro/news context from the daily Yahoo Finance + Fed/ECB research run (see
    # daily_research.latest_macro_context). This is advisory context for the veto review
    # only -- it does not gate on its own and never blocks a trade by itself.
    macro_context = await latest_macro_context()
    packet = {"symbol": req.symbol, "asset": req.asset, "exchange": req.exchange, "timeframe": req.timeframe, "market_timestamp": deterministic["timestamp"], "trade_plan": plan, "deterministic_rules": deterministic["rules"], "strategy_router": deterministic.get("strategy_router", {}), "price_context": {"latest_close": float(df.close.iloc[-1]), "bars": int(len(df)), "spread_bps": spread_bps, "max_spread_bps": float(settings.max_spread_bps)}, "data_quality": deterministic["data_quality"], "adaptive_model": adaptive, "ml_signal": ml_signal, "macro_context": macro_context, "derivatives_context": derivatives_context}
    try:
        ai_review = await _run_trade_safety_review(packet)
    except asyncio.TimeoutError:
        await _audit("ADAPTIVE_BOT_AI_TIMEOUT", {"bot_id": bot_id, "customer_id": profile.id, "symbol": req.symbol, **_trade_safety_timeout_metadata()})
        return {"decision": "NO_TRADE", "stage": "ai_safety_timeout", "analysis": deterministic, "adaptive_model": adaptive, "ml_signal": ml_signal}
    if not ai_review["safe"]:
        stage = "ai_safety_not_configured" if not ai_review.get("configured", True) else "ai_safety_gate"
        await _audit("ADAPTIVE_BOT_AI_VETO" if stage == "ai_safety_gate" else "ADAPTIVE_BOT_AI_NOT_CONFIGURED",
                     {"bot_id": bot_id, "customer_id": profile.id, "symbol": req.symbol, "ai_review": ai_review})
        return {"decision": "NO_TRADE", "stage": stage, "analysis": deterministic, "adaptive_model": adaptive, "ml_signal": ml_signal, "ai_review": ai_review}
    distance = abs(float(plan["entry_price"]) - float(plan["stop_loss_price"]))
    if distance <= 0:
        return {"decision": "NO_TRADE", "stage": "risk_distance"}
    risk_cash = equity * risk_fraction
    quantity = min(risk_cash / distance, settings.max_notional_usd / max(float(plan["entry_price"]), 1e-12))
    if derivatives_context.get("state") == "ELEVATED":
        quantity *= max(0.0, min(1.0, settings.derivatives_elevated_size_multiplier))
    if quantity <= 0:
        return {"decision": "NO_TRADE", "stage": "risk_quantity"}
    # Apply the correlation-group cap before the runtime and execution gates.
    if needs_customer_paper and str(plan.get("side") or "").upper() == "BUY":
        paper_exposure = await _customer_paper_positions_for_exposure(
            customer_id=profile.id, req=req, market_context=customer_paper_market_context
        )
        if not paper_exposure.get("ok"):
            return {
                "decision": "NO_TRADE",
                "stage": paper_exposure.get("stage", "paper_exposure_mark_unavailable"),
                "reason": paper_exposure.get("reason", "same-group paper exposure could not be valued"),
            }
        open_positions = paper_exposure["positions"]
    elif needs_customer_paper:
        from types import SimpleNamespace
        from .customer_paper_lifecycle import get_customer_paper_positions
        try:
            paper_positions = await get_customer_paper_positions(customer_id=profile.id)
        except Exception as exc:
            return {
                "decision": "NO_TRADE", "stage": "paper_exposure_positions_unavailable",
                "reason": f"isolated paper positions could not be verified ({type(exc).__name__})",
            }
        # SELL/exit behavior is unchanged: no extra marks are requested for exits.
        open_positions = [
            SimpleNamespace(
                exchange=str(row.get("venue") or "").strip().lower(),
                symbol=str(row.get("symbol") or ""),
                quantity=float(row.get("quantity") or 0),
                average_entry_price=float(row.get("average_entry_price") or 0),
                mark_price=float(row.get("average_entry_price") or 0),
            )
            for row in paper_positions
        ]
    else:
        async with SessionLocal() as db2:
            open_positions = (await db2.execute(select(Position).where(
                Position.customer_id == profile.id, Position.quantity != 0,
            ))).scalars().all()

    exposure_price = float(plan["entry_price"])
    if needs_customer_paper and str(plan.get("side") or "").upper() == "BUY":
        try:
            # Match the simulator's ask + configured slippage + upward rounding.
            exposure_price = float(conservative_customer_paper_buy_price(customer_paper_market_context))
        except Exception as exc:
            return {
                "decision": "NO_TRADE",
                "stage": "paper_exposure_price_unavailable",
                "reason": f"conservative paper BUY price could not be verified ({type(exc).__name__})",
            }
    proposed_notional = quantity * exposure_price
    group_check = adjusted_group_exposure(
        open_positions, proposed_symbol=req.symbol, proposed_notional=proposed_notional,
        cap_usd=settings.correlation_group_cap_usd,
    )
    if (
        needs_customer_paper
        and str(plan.get("side") or "").upper() == "BUY"
        and not group_check.get("valuation_complete", False)
    ):
        return {
            "decision": "NO_TRADE", "stage": "paper_exposure_mark_unavailable",
            "reason": "one or more same-group paper positions could not be valued",
            "group_exposure": group_check,
        }
    group_side = str(plan.get("side") or "").upper()
    candidate_symbol = str(req.symbol or "").strip().upper().replace(":USDT", "")
    requested_exchange = str(req.exchange or "").strip().lower()
    opposing_positions = []
    opposing_quantity = 0.0
    for position in open_positions:
        position_symbol = str(getattr(position, "symbol", "") or "").strip().upper().replace(":USDT", "")
        position_exchange = str(
            getattr(position, "exchange", getattr(position, "venue", "")) or ""
        ).strip().lower()
        # A reduction on a different venue cannot satisfy the requested order's reduce-only
        # proof; it must not bypass this venue's correlation-group limit.
        if position_symbol != candidate_symbol or position_exchange != requested_exchange:
            continue
        try:
            position_quantity = float(getattr(position, "quantity", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(position_quantity) and (
            (group_side == "BUY" and position_quantity < 0)
            or (group_side == "SELL" and position_quantity > 0)
        ):
            opposing_quantity += abs(position_quantity)
            opposing_positions.append((position, abs(position_quantity)))

    reducing_quantity = min(max(0.0, quantity), opposing_quantity)
    group_reduce_only = False
    if reducing_quantity > 0:
        if needs_customer_paper and group_side == "SELL":
            # The isolated spot fill path is clamped to positive holdings on the matching
            # venue. Submit only that reducing quantity; do not leave a short remainder open.
            quantity = reducing_quantity
            group_reduce_only = True
        else:
            remaining_to_close = reducing_quantity
            reducing_notional = 0.0
            reduction_valuation_complete = True
            for position, position_quantity in opposing_positions:
                close_quantity = min(remaining_to_close, position_quantity)
                if close_quantity <= 0:
                    continue
                mark = conservative_position_valuation_price(
                    getattr(position, "mark_price", 0),
                    getattr(position, "average_entry_price", 0),
                )
                if not math.isfinite(mark) or mark <= 0:
                    reduction_valuation_complete = False
                    break
                reducing_notional += close_quantity * mark
                remaining_to_close -= close_quantity
                if remaining_to_close <= 1e-9:
                    break
            if reduction_valuation_complete and remaining_to_close <= 1e-9:
                quantity = cap_quantity_preserving_reduction(
                    quantity,
                    reducing_quantity,
                    existing_notional=float(group_check["existing_notional"]),
                    reducing_notional=reducing_notional,
                    cap_usd=float(settings.correlation_group_cap_usd),
                    unit_price=exposure_price,
                )
            else:
                # Preserve the known close, but never guess headroom for an increase when
                # the notional released by that close cannot be established.
                quantity = reducing_quantity
            group_reduce_only = True

    # An unvalued correlated holding cannot supply guessed headroom for an
    # increasing remainder. Retain only the portion that offsets a verified
    # opposing position; block the rest until every relevant holding is valued.
    quantity = limit_increase_when_valuation_incomplete(
        quantity,
        reducing_quantity,
        valuation_complete=bool(group_check.get("valuation_complete", False)),
    )
    if not group_check["allowed"] and not group_reduce_only:
        headroom = max(0.0, settings.correlation_group_cap_usd - group_check["existing_notional"])
        quantity = min(quantity, headroom / max(exposure_price, 1e-12))
    if quantity <= 0:
        await _audit("ADAPTIVE_BOT_CORRELATION_CAP", {"bot_id": bot_id, "customer_id": profile.id, "symbol": req.symbol, "group_exposure": group_check})
        return {"decision": "NO_TRADE", "stage": "correlation_group_cap", "group_exposure": group_check}
    allowed, paper_mode, gate_reason = await _adaptive_bot_runtime_gate(bot_id, profile.id, account.id)
    if not allowed:
        return {"decision": "NO_TRADE", "stage": "runtime_gate", "reason": gate_reason, "analysis": deterministic, "adaptive_model": adaptive, "ml_signal": ml_signal, "ai_review": ai_review}
    signal = {
        "score": float(deterministic.get("reward_risk", 0.0)),
        "side": plan["side"],
        "strategy": "atlas-adaptive-autonomous-v1",
        "regime": str(
            ((deterministic.get("strategy_router") or {}).get("regime")
             if isinstance(deterministic.get("strategy_router"), dict) else "")
            or deterministic.get("regime") or "UNKNOWN"
        ),
        "asset": req.asset,
        "bot_id": bot_id,
        "model_version": str(ml_signal.get("model_version") or model_meta.get("model_version") or ""),
        "decision_id": str(decision_id or ""),
        "decision_timestamp": str(deterministic.get("timestamp") or ""),
        "deterministic_gate": deterministic,
        "ai_safety_review": ai_review,
        "ml_signal": _decision_memory_pick(ml_signal, ("signal", "model_version", "confidence", "status")),
        "customer_id": profile.id,
        "trading_account_id": account.id,
    }
    if needs_customer_paper:
        fresh_paper_context = await asyncio.to_thread(_server_paper_market_context, req, df)
        if fresh_paper_context is None:
            return {"decision": "NO_TRADE", "stage": "customer_paper_market_context",
                    "reason": "Fresh verified spot quote unavailable before paper order submission"}
        allowed, confirmed_paper_mode, gate_reason = await _adaptive_bot_runtime_gate(
            bot_id, profile.id, account.id
        )
        if not allowed or not confirmed_paper_mode:
            return {"decision": "NO_TRADE", "stage": "customer_paper_runtime_gate",
                    "reason": gate_reason}
        try:
            execution = await execute_customer_paper_spot_signal(
                customer_id=profile.id, req=req, df=df,
                market_context=fresh_paper_context,
                side=plan["side"], quantity=str(quantity),
                stop_loss_price=str(plan["stop_loss_price"]),
                take_profit_price=str(plan["take_profit_price"]),
                strategy="atlas-adaptive-autonomous-v1",
                signal_metadata={
                    "model_version": str(ml_signal.get("model_version") or model_meta.get("model_version") or ""),
                    "strategy_version": "atlas-adaptive-autonomous-v1",
                },
                history_loader=lambda start_bar, end_bar: _customer_paper_protective_history(
                    req, start_bar, end_bar
                ),
                group_mark_price_loader=_customer_paper_group_mark_prices,
            )
        except CustomerPaperFlowBlocked as exc:
            return {"decision": "NO_TRADE", "stage": "customer_paper_execution",
                    "reason": str(exc)}
        pending_stage = await _customer_paper_submission_stage(
            execution, customer_id=profile.id, trading_account_id=account.id, req=req,
        )
        if pending_stage:
            return {
                "decision": "NO_TRADE", "stage": pending_stage, "mode": "CUSTOMER_PAPER",
                "analysis": deterministic, "adaptive_model": adaptive, "ml_signal": ml_signal,
                "ai_review": ai_review, "execution": execution,
            }
        if execution.get("decision") != "TRADE":
            return {
                "decision": "NO_TRADE", "stage": "customer_paper_order_gate", "mode": "CUSTOMER_PAPER",
                "analysis": deterministic, "adaptive_model": adaptive, "ml_signal": ml_signal,
                "ai_review": ai_review, "execution": execution,
            }
    else:
        execution = await execute_signal(req.symbol, plan["side"], quantity, float(plan["entry_price"]), signal, req.exchange, req.timeframe, deterministic["timestamp"], force_paper=paper_mode, stop_loss_price=float(plan["stop_loss_price"]), take_profit_price=float(plan["take_profit_price"]), strategy="atlas-adaptive-autonomous-v1", asset=req.asset, customer_id=profile.id)
    return {
        "decision": execution.get("decision", "TRADE") if needs_customer_paper else "TRADE",
        "mode": execution.get("mode"),
        "analysis": deterministic,
        "adaptive_model": adaptive,
        "ml_signal": ml_signal,
        "ai_review": ai_review,
        "strategy": "atlas-adaptive-autonomous-v1",
        "regime": str(signal.get("regime") or "UNKNOWN"),
        "trade_plan": {**plan, "quantity": quantity, "risk_cash": risk_cash},
        "execution": execution,
    }


async def _executor_controller_loop():
    """Run persisted DCA/TWAP executors with a fresh live-authority check per slice."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            async with SessionLocal() as db:
                rows = (await db.execute(
                    select(TradeExecutor).where(
                        TradeExecutor.status == "ARMED",
                        or_(TradeExecutor.next_run_at.is_(None), TradeExecutor.next_run_at <= now),
                    ).order_by(TradeExecutor.id).limit(25)
                )).scalars().all()
                work = [r.id for r in rows]
                _mark_worker_loop_success("executor-controller")
            for eid in work:
                lock_key = f"executor:{eid}"
                if not await acquire_lock(lock_key, ttl_seconds=180):
                    continue
                try:
                    async with SessionLocal() as db:
                        row = (await db.execute(select(TradeExecutor).where(TradeExecutor.id == eid).with_for_update())).scalar_one_or_none()
                        if not row or row.status != "ARMED":
                            continue
                        cid, asset, exchange, symbol, timeframe = row.customer_id, row.asset, row.exchange, row.symbol, row.timeframe
                        cfg = json.loads(row.config_json or "{}")
                        executed = float(row.executed_quantity or 0)
                        target = float(row.target_quantity or 0)
                        mode = str(row.mode or "PAPER").upper()
                        live_approved = bool(row.live_approved)
                        profile = await db.get(CustomerProfile, cid) if cid is not None else None
                        if cid is not None and (
                            not profile
                            or not await _customer_profile_effectively_active(db, profile)
                        ):
                            row.status = "STOPPED"
                            row.next_run_at = None
                            row.last_error = "Customer identity is pending manual review or remains conflicted"
                            await db.commit()
                            continue
                        if mode == "LIVE":
                            account = await db.get(TradingAccount, row.trading_account_id)
                            state = await db.get(AppState, 1)
                            plan, _ = await _subscription_entitlements(db, cid)
                            profile_active = bool(
                                profile
                                and await _customer_profile_effectively_active(db, profile)
                            )
                            live_ok = bool(
                                live_approved and profile_active and account and account.status == "ACTIVE"
                                and state and not state.kill_switch and state.live_enabled
                                and settings.customer_live_trading_enabled and settings.live_trading_enabled and not settings.paper_trading
                                and not settings.broker_sandbox and bool(plan.get("live"))
                            )
                            if not live_ok:
                                row.status = "STOPPED"
                                row.next_run_at = None
                                row.last_error = "Live authority or customer entitlement is no longer valid"
                                await db.commit()
                                continue
                        req = CustomerBotStartRequest(asset=asset, symbol=symbol, exchange=exchange, timeframe=timeframe, days=365, autonomous=False)
                    if target <= 0:
                        async with SessionLocal() as db:
                            row = await db.get(TradeExecutor, eid, with_for_update=True)
                            if row:
                                row.status = "COMPLETED"; row.next_run_at = None; await db.commit()
                        continue
                    df = await _fetch_customer_oanda_data(cid, req) if asset in {"forex", "commodity"} else await asyncio.to_thread(market_data, req)
                    price = float(df.close.iloc[-1])
                    sl = next_slice(cfg, executed)
                    if sl is None:
                        async with SessionLocal() as db:
                            row = await db.get(TradeExecutor, eid, with_for_update=True)
                            if row:
                                row.status = "COMPLETED"; row.next_run_at = None; await db.commit()
                        continue
                    qty = float(sl["quantity"])
                    side = str(cfg.get("side", "buy"))
                    if not await refresh_lock(lock_key, ttl_seconds=180):
                        continue
                    execution = await execute_signal(
                        symbol, side, qty, price,
                        {"executor_id": eid, "strategy": f"executor:{cfg.get('kind','POSITION')}", "customer_id": cid, "asset": asset},
                        exchange, timeframe, df.index[-1].isoformat(), force_paper=(mode != "LIVE"),
                        stop_loss_price=cfg.get("stop_loss_price"), take_profit_price=cfg.get("take_profit_price"),
                        strategy=f"atlas-executor-{str(cfg.get('kind','POSITION')).lower()}", asset=asset, customer_id=cid,
                    )
                    actual_filled = float(execution.get("filled") or (qty if execution.get("status") == "SIMULATED" else 0.0))
                    if mode == "LIVE" and execution.get("status") in {"PROTECTION_MISSING", "UNKNOWN"}:
                        async with SessionLocal() as db:
                            row = await db.get(TradeExecutor, eid, with_for_update=True)
                            if row:
                                row.status = "STOPPED"; row.next_run_at = None; row.last_error = str(execution.get("status")); await db.commit()
                        continue
                    if actual_filled <= 0 and mode == "LIVE":
                        async with SessionLocal() as db:
                            row = await db.get(TradeExecutor, eid, with_for_update=True)
                            if row:
                                row.last_error = "No live fill confirmed; executor did not advance progress"
                                row.last_run_at = now; row.next_run_at = now + timedelta(seconds=60); await db.commit()
                        continue
                    async with SessionLocal() as db:
                        row = await db.get(TradeExecutor, eid, with_for_update=True)
                        if row:
                            row.executed_quantity = min(float(row.target_quantity or 0), float(row.executed_quantity or 0) + actual_filled)
                            row.last_run_at = now
                            row.next_run_at = now + timedelta(seconds=max(1, int(cfg.get("interval_seconds", 60))))
                            if row.executed_quantity + 1e-12 >= row.target_quantity:
                                row.status = "COMPLETED"; row.next_run_at = None
                            row.last_error = ""
                            await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    async with SessionLocal() as db:
                        row = await db.get(TradeExecutor, eid, with_for_update=True)
                        if row:
                            row.last_error = str(exc)[:2000]; row.last_run_at = now; row.next_run_at = now + timedelta(seconds=60); await db.commit()
                finally:
                    await release_lock(lock_key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("executor-controller", exc)
            await _safe_audit("EXECUTOR_CONTROLLER_FAILED", {"error": str(exc)})
        await asyncio.sleep(max(5, int(settings.adaptive_bot_poll_seconds)))


async def _trade_learning_replay_loop():
    """Turn completed trading episodes into persistent post-trade market memory.

    This loop is strictly post-trade: future bars are used only after an episode is
    completed, and replay results never feed directly into the same decision that created
    the trade. They become bounded research inputs for subsequent router decisions.
    """
    poll = max(30, int(settings.trade_learning_poll_seconds))
    while True:
        try:
            result = await process_trade_learning_episodes(
                limit=settings.trade_learning_max_episodes_per_cycle,
                lookback_days=settings.trade_learning_lookback_days,
            )
            _mark_worker_loop_success("trade-learning-replay")
            if result.get("processed") or result.get("failed") or result.get("skipped"):
                await _audit("TRADE_LEARNING_REPLAY_CYCLE", result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("trade-learning-replay", exc)
            await _safe_audit("TRADE_LEARNING_REPLAY_FAILED", {"error": str(exc)})
        await asyncio.sleep(poll)


async def _daily_research_loop():
    """Run one autonomous research cycle per UTC day, protected by a distributed Redis lock."""
    from datetime import timedelta
    while True:
        now = datetime.now(timezone.utc)
        target = now.replace(hour=max(0, min(23, settings.daily_research_hour_utc)),
                             minute=max(0, min(59, settings.daily_research_minute_utc)),
                             second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep(max(5, (target - now).total_seconds()))
        try:
            result = await run_daily_research()
            status = result.get("status")
            payload = {
                "status": status,
                "symbols": result.get("symbols_requested", []),
                "real_money_execution": False,
                "drift_flags": {r.get("symbol"): ((r.get("review") or {}).get("run_drift") or {}).get("flags", [])
                                for r in result.get("runs", []) if r.get("review")},
            }
            if status in {"FAILED", "PARTIAL_FAILURE"}:
                detail = (
                    f"daily research {status.lower()}: "
                    f"stage={result.get('stage', 'per_symbol_research')} "
                    f"error={result.get('error', 'one or more symbols failed')}"
                )
                _mark_worker_loop_failure("daily-research", RuntimeError(detail))
                failure_payload = {
                    **payload,
                    "stage": result.get("stage", "per_symbol_research"),
                    "error": result.get("error", "one or more symbols failed"),
                }
                event = (
                    "RESEARCH_DAILY_FAILED"
                    if status == "FAILED"
                    else "RESEARCH_DAILY_PARTIAL_FAILURE"
                )
                await _safe_audit(event, failure_payload)
                continue

            _mark_worker_loop_success("daily-research")
            if status == "SKIPPED_NO_DISTRIBUTED_LOCK_BACKEND":
                # This is not a normal day's outcome: the job never even attempted to run.
                # Give it its own event name so it can't be mistaken for a real completion
                # by anyone monitoring audit event *types* rather than reading payloads.
                await _audit("RESEARCH_DAILY_MISCONFIGURED", payload)
            elif status == "ALREADY_RUNNING":
                await _audit("RESEARCH_DAILY_SKIPPED", payload)
            else:
                await _audit("RESEARCH_DAILY_COMPLETED", payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("daily-research", exc)
            await _safe_audit("RESEARCH_DAILY_FAILED", {"error": str(exc)})



class _RateGate:
    """Pace concurrent TronGrid request starts to a configured process-wide QPS ceiling."""
    def __init__(self, qps: float):
        self._interval = 1.0 / max(0.1, float(qps))
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        import time as _time
        async with self._lock:
            now = _time.monotonic()
            delay = self._next - now
            if delay > 0:
                await asyncio.sleep(delay)
                now = _time.monotonic()
            self._next = max(now, self._next) + self._interval

async def _usdt_tron_monitor_loop():
    """Reconcile confirmed TRC-20 USDT deposits into customer ledgers.

    The cursor is explicitly stored in milliseconds (TRON ``block_timestamp`` units).
    Each wallet is isolated so one bad wallet/API response cannot stop the remaining
    customer wallets. The per-wallet Redis lock prevents duplicate scans across workers.
    """
    import httpx
    poll_seconds = max(15, settings.usdt_tron_poll_seconds)
    overlap_ms = max(0, int(settings.usdt_tron_cursor_overlap_seconds)) * 1000
    while True:
        try:
            async with SessionLocal() as db:
                wallets = (await db.execute(select(Wallet).where(
                    Wallet.currency == "USDT", Wallet.network == "TRON", Wallet.status == "ACTIVE"))).scalars().all()
            wallets = [w for w in wallets if w.deposit_address]
            _mark_worker_loop_success("usdt-tron")
            headers = {"accept": "application/json", "TRON-PRO-API-KEY": settings.usdt_trongrid_api_key}
            gate = _RateGate(settings.usdt_tron_max_qps)
            async def _pace(_request, _gate=gate):
                await _gate.wait()
            scan_slots = asyncio.Semaphore(max(1, int(settings.usdt_tron_scan_concurrency)))
            async with httpx.AsyncClient(timeout=15.0, event_hooks={"request": [_pace]}) as client:
                async def _scan_one(wallet, _headers=headers):
                    lock_key = f"tron-deposit-scan:{wallet.id}"
                    if not await acquire_lock(lock_key, ttl_seconds=max(120, poll_seconds + 120)):
                        return
                    try:
                        async with SessionLocal() as db:
                            cursor = (await db.execute(select(TronDepositCursor).where(
                                TronDepositCursor.wallet_id == wallet.id).with_for_update())).scalar_one_or_none()
                            if not cursor:
                                cursor = TronDepositCursor(wallet_id=wallet.id, last_block_timestamp=0)
                                db.add(cursor)
                                await db.flush()
                            min_ts = max(0, int(cursor.last_block_timestamp or 0) - overlap_ms)
                            highest_ts = int(cursor.last_block_timestamp or 0)
                            await db.commit()

                        fingerprint = None
                        page_count = 0
                        earliest_deferred_ts: int | None = None
                        seen_refs: dict = {}
                        now_ms = int(time.time() * 1000)
                        defer_window_ms = 24 * 3600 * 1000  # older than this and still unconfirmed: stop pinning the cursor

                        def _defer(ts: int) -> None:
                            nonlocal earliest_deferred_ts
                            if now_ms - ts < defer_window_ms:
                                earliest_deferred_ts = ts if earliest_deferred_ts is None else min(earliest_deferred_ts, ts)
                            else:
                                logger.warning("tron_deposit_permanently_skipped txid_ts=%s", ts)

                        while page_count < max(1, settings.usdt_tron_scan_pages):
                            params = {"only_confirmed": "true", "limit": "200",
                                      "contract_address": settings.usdt_tron_usdt_contract,
                                      "min_timestamp": str(min_ts), "order_by": "block_timestamp,asc"}
                            if fingerprint:
                                params["fingerprint"] = fingerprint
                            url = f"{settings.usdt_trongrid_base_url.rstrip('/')}/v1/accounts/{wallet.deposit_address}/transactions/trc20"
                            response = await client.get(url, params=params, headers=_headers)
                            response.raise_for_status()
                            body = response.json()
                            items = body.get("data", []) or []
                            if not items:
                                break
                            for item in items:
                                if item.get("type") != "Transfer" or item.get("success") is False:
                                    continue
                                if str(item.get("to", "")) != wallet.deposit_address:
                                    continue
                                token = item.get("token_info") or {}
                                if str(token.get("address") or "") != settings.usdt_tron_usdt_contract:
                                    continue
                                decimals = int(token.get("decimals") or 0)
                                if decimals != 6:
                                    continue
                                raw_value = int(str(item.get("value", "0")))
                                if raw_value <= 0:
                                    continue
                                txid = str(item.get("transaction_id") or "")
                                sender = str(item.get("from") or "")
                                block_ts = int(item.get("block_timestamp") or 0)
                                if not txid or block_ts <= 0:
                                    continue

                                transfer_key = f"{txid}:{sender}:{wallet.deposit_address}:{raw_value}:{block_ts}"
                                prior_count = seen_refs.get(transfer_key, 0)
                                # A TRON transaction can contain multiple transfers. If the upstream
                                # response does not expose a stable event/log index, identical transfer
                                # records inside one tx cannot be distinguished safely. Do not invent an
                                # ordinal (#1/#2) as a financial identity: API pagination/order can change.
                                if prior_count > 0:
                                    # The provider does not expose a stable event index, so do not invent
                                    # a financial identity or credit this ambiguous transfer. Persist one
                                    # operator-visible incident and do not reopen it on every cursor replay.
                                    async with SessionLocal() as incident_db:
                                        await record_ledger_incident(
                                            incident_db,
                                            key=f"TRON_DEPOSIT_IDENTITY_AMBIGUOUS:{wallet.id}:{txid}",
                                            summary="Duplicate identical TRC-20 transfers in one transaction; extra transfer not credited",
                                            detail={
                                                "wallet_id": wallet.id, "txid": txid, "sender": sender,
                                                "recipient": wallet.deposit_address, "raw_value": str(raw_value),
                                                "block_timestamp": block_ts,
                                                "reason": "duplicate transfer signature without stable event index",
                                            },
                                            customer_id=wallet.customer_id, severity="HIGH",
                                            reopen_resolved=False,
                                        )
                                        await incident_db.commit()
                                    _defer(block_ts)
                                    seen_refs[transfer_key] = prior_count + 1
                                    continue
                                seen_refs[transfer_key] = 1
                                provider_ref = _tron_deposit_reference({}, txid=txid, sender=sender,
                                                                       address=wallet.deposit_address, raw_value=raw_value, block_ts=block_ts)
                                async with SessionLocal() as db:
                                    already_credited = (await db.execute(select(FundingTransaction.id).where(
                                        FundingTransaction.provider == "tron-usdt",
                                        FundingTransaction.provider_reference == provider_ref))).first() is not None
                                if not already_credited and settings.usdt_tron_verify_receipt:
                                    receipt_url = f"{settings.usdt_trongrid_base_url.rstrip('/')}/walletsolidity/gettransactioninfobyid"
                                    receipt_response = await client.post(receipt_url, json={"value": txid}, headers=_headers)
                                    receipt_response.raise_for_status()
                                    receipt = receipt_response.json() or {}
                                    if str((receipt.get("receipt") or {}).get("result", "")).upper() != "SUCCESS":
                                        _defer(block_ts)
                                        continue
                                    min_confirmations = max(0, int(settings.usdt_tron_min_confirmations))
                                    if min_confirmations > 0:
                                        block_number = int(receipt.get("blockNumber") or 0)
                                        if block_number <= 0:
                                            _defer(block_ts)
                                            continue
                                        now_block_response = await client.post(
                                            f"{settings.usdt_trongrid_base_url.rstrip('/')}/wallet/getnowblock",
                                            headers=_headers, json={})
                                        now_block_response.raise_for_status()
                                        now_block = now_block_response.json() or {}
                                        current_height = int(((now_block.get("block_header") or {}).get("raw_data") or {}).get("number") or 0)
                                        if current_height <= 0 or (current_height - block_number + 1) < min_confirmations:
                                            _defer(block_ts)
                                            continue

                                highest_ts = max(highest_ts, block_ts)
                                if already_credited:
                                    continue
                                amount = Decimal(raw_value) / Decimal("1000000")
                                async with SessionLocal() as db:
                                    existing = (await db.execute(select(FundingTransaction).where(
                                        FundingTransaction.provider == "tron-usdt",
                                        FundingTransaction.provider_reference == provider_ref
                                    ).with_for_update())).scalar_one_or_none()
                                    if existing:
                                        continue
                                    # Keep the ledger -> wallet -> trading-account lock order used by
                                    # withdrawals and the generic funding webhook.
                                    if not settings.funding_manual_review_required:
                                        await get_or_create_ledger(db, wallet.customer_id, "USDT")
                                    locked_wallet = (await db.execute(
                                        select(Wallet).where(Wallet.id == wallet.id).with_for_update()
                                    )).scalar_one_or_none()
                                    if not locked_wallet or locked_wallet.customer_id != wallet.customer_id:
                                        raise RuntimeError("TRON deposit wallet ownership changed during scan")
                                    funding = FundingTransaction(
                                        customer_id=locked_wallet.customer_id, wallet_id=locked_wallet.id,
                                        provider="tron-usdt", provider_reference=provider_ref,
                                        amount=amount, currency="USDT",
                                        status=("PENDING_REVIEW" if settings.funding_manual_review_required else "CONFIRMED"),
                                        metadata_json=json.dumps({"network": "TRON", "contract": settings.usdt_tron_usdt_contract,
                                                                  "txid": txid, "from": sender, "to": wallet.deposit_address,
                                                                  "raw_value": str(raw_value), "decimals": decimals,
                                                                  "block_timestamp": block_ts, "confirmed_history": True}, separators=(",", ":")))
                                    db.add(funding)
                                    if not settings.funding_manual_review_required:
                                        funding.confirmed_at = datetime.now(timezone.utc)
                                        await post_deposit(
                                            db, customer_id=locked_wallet.customer_id, wallet_id=locked_wallet.id,
                                            amount=amount, provider_reference=provider_ref, provider="tron-usdt",
                                            metadata={"network": "TRON", "contract": settings.usdt_tron_usdt_contract,
                                                      "txid": txid, "from": sender, "to": wallet.deposit_address,
                                                      "raw_value": str(raw_value), "decimals": decimals,
                                                      "block_timestamp": block_ts},
                                        )
                                        await sync_wallet_from_ledger(db, locked_wallet.customer_id, "USDT")
                                        account = (await db.execute(select(TradingAccount).where(
                                            TradingAccount.customer_id == locked_wallet.customer_id).with_for_update())).scalar_one_or_none()
                                        if account:
                                            balance = await customer_balance(db, locked_wallet.customer_id, "USDT")
                                            account.cash_equity = balance["available"] + balance["trading_reserved"]
                                            account.equity = max(0.0, account.cash_equity + account.realized_pnl + account.unrealized_pnl)
                                            account.peak_equity = max(account.peak_equity, account.equity)
                                    await db.commit()

                            meta = body.get("meta") or {}
                            next_fingerprint = meta.get("fingerprint")
                            page_count += 1
                            if not next_fingerprint or len(items) < 200:
                                break
                            fingerprint = next_fingerprint

                        async with SessionLocal() as db:
                            cursor = (await db.execute(select(TronDepositCursor).where(
                                TronDepositCursor.wallet_id == wallet.id).with_for_update())).scalar_one_or_none()
                            if cursor:
                                cursor.last_block_timestamp = _next_tron_cursor(cursor.last_block_timestamp, highest_ts, earliest_deferred_ts)
                                await db.commit()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        _mark_worker_loop_failure("usdt-tron", exc)
                        await _safe_audit("TRON_WALLET_SCAN_FAILED", {"wallet_id": wallet.id, "error": str(exc)})
                    finally:
                        await release_lock(lock_key)

                async def _bounded(wallet, _slots=scan_slots, _scan=_scan_one):
                    async with _slots:
                        await _scan(wallet)
                await asyncio.gather(*(_bounded(w) for w in wallets))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _mark_worker_loop_failure("usdt-tron", exc)
            await _safe_audit("TRON_SCAN_CYCLE_FAILED", {"error": str(exc)})
        await asyncio.sleep(poll_seconds)


_reconciliation_failure_state: dict[str, dict[str, Any]] = {}


async def _record_reconciliation_failure(scope: str, exc: Exception) -> int:
    """Persist one CRITICAL incident after three consecutive failures per provider scope."""
    key = str(scope or "").strip().lower()
    state = _reconciliation_failure_state.setdefault(
        key, {"consecutive_failures": 0, "episode": 0, "alerted": False, "last_error_type": ""}
    )
    if state["consecutive_failures"] == 0:
        state["episode"] = int(state["episode"]) + 1
        state["alerted"] = False
    state["consecutive_failures"] = int(state["consecutive_failures"]) + 1
    state["last_error_type"] = type(exc).__name__
    count = int(state["consecutive_failures"])
    if count >= 3 and not state["alerted"]:
        try:
            incident_id = await open_incident(
                key=f"RECONCILIATION_PROVIDER_FAILURE:{key}:episode:{state['episode']}",
                severity="CRITICAL",
                category="RECONCILIATION",
                summary=f"Repeated {key} reconciliation failures",
                detail={
                    "scope": key,
                    "consecutive_failures": count,
                    "error_type": type(exc).__name__,
                    "episode": int(state["episode"]),
                },
            )
            state["alerted"] = incident_id is not None
        except Exception:
            # Do not mark the alert delivered when persistence failed. The next failed
            # poll retries incident creation; raw provider error text is not put in detail.
            logger.exception("reconciliation_failure_incident_write_failed scope=%s", key)
    return count


async def _record_reconciliation_success(scope: str) -> None:
    key = str(scope or "").strip().lower()
    state = _reconciliation_failure_state.setdefault(
        key, {"consecutive_failures": 0, "episode": 0, "alerted": False, "last_error_type": ""}
    )
    prior = int(state["consecutive_failures"])
    if prior:
        logger.warning(
            "reconciliation_provider_recovered scope=%s previous_consecutive_failures=%s",
            key, prior,
        )
        try:
            await _safe_audit("RECONCILIATION_PROVIDER_RECOVERED", {
                "scope": key,
                "previous_consecutive_failures": prior,
                "episode": int(state["episode"]),
            })
        except Exception:
            logger.exception("reconciliation_recovery_audit_failed scope=%s", key)
    state["consecutive_failures"] = 0
    state["alerted"] = False
    state["last_error_type"] = ""


async def _reconciliation_loop():
    """Reconcile providers independently; repeated failures raise durable incidents."""
    while True:
        await asyncio.sleep(max(15, settings.reconciliation_interval_seconds))
        # Existing platform orders still need broker reconciliation after switching to paper.
        # The missing-credentials probe runs inside the crypto scope below so database
        # failures are recorded and cannot prevent independent provider/customer scopes.
        crypto_credentials_available = bool(
            settings.exchange_api_key and settings.exchange_api_secret
        )
        should_oanda = bool(settings.oanda_account_id and settings.oanda_api_token and
                           settings.oanda_practice and settings.forex_demo_enabled)

        cycle_failures: list[tuple[str, Exception]] = []

        async def run_scope(scope: str, operation):
            try:
                result = await operation()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                count = await _record_reconciliation_failure(scope, exc)
                cycle_failures.append((scope, exc))
                _mark_worker_loop_failure("reconciliation", exc)
                logger.exception(
                    "reconciliation_loop_scope_failed scope=%s consecutive_failures=%s",
                    scope, count,
                )
                return False, None
            else:
                await _record_reconciliation_success(scope)
                return True, result

        async def reconcile_crypto_orders():
            # If credentials are absent, first check whether unresolved platform LIVE
            # orders actually need a broker lookup. Keep this DB probe inside run_scope:
            # a query error is a crypto reconciliation failure, not evidence of no orders.
            if not crypto_credentials_available:
                async with SessionLocal() as db:
                    unresolved_platform_live_order = (await db.execute(
                        select(Trade.id).where(
                            Trade.customer_id.is_(None),
                            Trade.mode == "LIVE",
                            Trade.exchange == settings.default_exchange,
                            or_(
                                Trade.status.in_(["PENDING", "OPEN", "PARTIAL", "UNKNOWN"]),
                                Trade.fee_reconciliation_pending.is_(True),
                            ),
                        ).limit(1)
                    )).scalar_one_or_none()
                if unresolved_platform_live_order is None:
                    return {
                        "status": "SKIPPED",
                        "reason": "NO_UNRESOLVED_PLATFORM_LIVE_ORDERS",
                    }
                raise RuntimeError(
                    "Outstanding platform LIVE orders cannot be reconciled because "
                    "exchange API credentials are unavailable"
                )
            result = await reconcile(settings.default_exchange)
            if settings.live_trading_enabled and not settings.paper_trading:
                account = result.get("account") if isinstance(result, Mapping) else None
                if isinstance(account, Mapping) and account.get("error"):
                    raise RuntimeError(
                        "Platform broker account synchronization failed: "
                        + str(account.get("error"))
                    )
            return result

        async def skip_platform_loss_limits_when_live_unavailable():
            # AppState equity is not a live-equity snapshot in paper mode or whenever
            # the platform live-trading feature is disabled.
            reason = (
                "PAPER_MODE_HAS_NO_VALID_LIVE_EQUITY_SNAPSHOT"
                if settings.paper_trading
                else "LIVE_TRADING_DISABLED"
            )
            logger.info("platform_loss_limits_skipped reason=%s", reason)
            return {"status": "SKIPPED", "reason": reason}

        async def enforce_loss_limits_from_fresh_equity(reconciliation_result) -> None:
            account = (
                reconciliation_result.get("account")
                if isinstance(reconciliation_result, Mapping)
                else None
            )
            raw_equity = account.get("equity") if isinstance(account, Mapping) else None
            if raw_equity is None or isinstance(raw_equity, bool):
                raise RuntimeError(
                    "Platform loss limits require a fresh live-equity snapshot; "
                    "broker reconciliation did not return one"
                )
            try:
                live_equity = float(raw_equity)
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError(
                    "Platform loss limits require a numeric live-equity snapshot"
                ) from exc
            if not math.isfinite(live_equity) or live_equity < 0:
                raise RuntimeError(
                    "Platform loss limits require a finite, non-negative live-equity snapshot"
                )
            await enforce_platform_loss_limits()

        async def reconcile_customers() -> None:
            async with SessionLocal() as db:
                customer_exchanges = (await db.execute(
                    select(Trade.exchange).where(
                        Trade.customer_id.is_not(None),
                        or_(
                            Trade.status.in_(["PENDING", "OPEN", "PARTIAL", "UNKNOWN"]),
                            Trade.fee_reconciliation_pending.is_(True),
                        ),
                    ).distinct()
                )).scalars().all()
            selected = [
                str(value) for value in customer_exchanges
                if str(value).strip().lower() == "binance"
            ]
            if selected:
                await reconcile_customer_live_orders(selected)

        # Always run the crypto scope: with missing credentials it performs a scoped
        # unresolved-order probe, and a probe failure must not suppress other providers.
        crypto_ok, crypto_result = await run_scope("crypto", reconcile_crypto_orders)
        crypto_skipped = (
            isinstance(crypto_result, Mapping)
            and str(crypto_result.get("status") or "").upper() == "SKIPPED"
        )
        if not crypto_skipped:
            if settings.paper_trading or not settings.live_trading_enabled:
                await run_scope(
                    "platform-loss-limits",
                    skip_platform_loss_limits_when_live_unavailable,
                )
            elif crypto_ok:
                await run_scope(
                    "platform-loss-limits",
                    lambda: enforce_loss_limits_from_fresh_equity(crypto_result),
                )
            else:
                # Do not evaluate limits against stale AppState equity after a failed
                # broker reconciliation; the crypto scope already records the failure.
                logger.warning(
                    "platform_loss_limits_skipped reason=live_equity_reconciliation_failed"
                )
        if should_oanda:
            await run_scope("oanda", lambda: reconcile("oanda"))
        # Customer reconciliation is independent of platform credentials/provider health.
        await run_scope("customer-live", reconcile_customers)

        if cycle_failures:
            failed_scopes = sorted({scope for scope, _ in cycle_failures})
            _mark_worker_loop_failure(
                "reconciliation",
                RuntimeError("reconciliation failed for scopes: " + ", ".join(failed_scopes)),
            )
        else:
            _mark_worker_loop_success("reconciliation")



async def _custody_reconciliation_loop():
    """Continuously reconcile USDT customer liabilities against configured TRON custody."""
    interval = max(60, int(settings.custody_reconciliation_interval_seconds or 300))
    while True:
        await asyncio.sleep(interval)
        if not settings.custody_reconciliation_enabled:
            continue
        try:
            async with SessionLocal() as db:
                # Timed-out transfers require operator/provider reconciliation; timeout
                # never proves failure and must never release funds automatically.
                flagged_transfers = await flag_stale_custody_transfers(db, timeout_hours=24)
                report = await reconcile_usdt_custody(db)
                await db.commit()
            if flagged_transfers:
                logger.critical(
                    "custody_transfers_require_reconciliation count=%s timeout_hours=24",
                    flagged_transfers,
                )
            if report.get("status") != "OK":
                logger.critical("custody_solvency_reconciliation status=%s ratio=%s gap=%s",
                                report.get("status"), report.get("solvency_ratio"), report.get("coverage_gap"))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("custody_reconciliation_loop: pass failed")


def _classify_worker_health(rows, *, stale_after_seconds: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    threshold = max(15, int(stale_after_seconds or 60))
    healthy = 0
    stale = 0
    latest_at = None
    for row in rows:
        updated = row.updated_at
        if updated is None:
            age = float("inf")
        else:
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age = max(0.0, (now - updated).total_seconds())
            if latest_at is None or updated > latest_at:
                latest_at = updated
        if str(row.status or "").upper() == "READY" and age <= threshold:
            healthy += 1
        else:
            stale += 1
    status = "HEALTHY" if healthy > 0 else ("STALE" if rows else "MISSING")
    age = max(0.0, (now-latest_at).total_seconds()) if latest_at else None
    return {"status":status,"healthy":healthy>0,"instances":len(rows),
            "healthy_instances":healthy,"stale_instances":stale,
            "latest_heartbeat_at":latest_at.isoformat() if latest_at else None,
            "age_seconds":round(age,1) if age is not None else None,
            "stale_after_seconds":threshold}

async def _worker_health_snapshot(db) -> dict:
    rows=(await db.execute(select(ServiceHeartbeat).where(ServiceHeartbeat.role=="worker")
                           .order_by(ServiceHeartbeat.updated_at.desc()).limit(1000))).scalars().all()
    return _classify_worker_health(rows, stale_after_seconds=settings.stale_instance_seconds)


async def _continuous_risk_enforcement_loop():
    """Continuously enforce portfolio loss limits outside the order-request path."""
    while True:
        try:
            breached = []
            baseline_rolled = False
            async with SessionLocal() as db:
                state = await db.get(AppState, 1)
                today_utc = datetime.now(timezone.utc).date()
                if state:
                    if state.daily_start_date != today_utc:
                        state.daily_start_date = today_utc
                        state.daily_start_equity = state.equity
                        baseline_rolled = True
                    peak = float(state.peak_equity or state.equity or 0.0)
                    daily_start = float(state.daily_start_equity or state.equity or 0.0)
                    equity = max(0.0, float(state.equity or 0.0))
                    drawdown = 1.0 - equity / peak if peak > 0 else 0.0
                    daily_loss = 1.0 - equity / daily_start if daily_start > 0 else 0.0
                    if drawdown >= float(settings.max_drawdown) or daily_loss >= float(settings.daily_loss_limit):
                        state.kill_switch = True
                        state.live_enabled = False
                        state.mode = "HALTED"
                        breached.append({
                            "scope": "platform",
                            "drawdown": drawdown,
                            "daily_loss": daily_loss,
                        })
                accounts = (await db.execute(select(TradingAccount).where(TradingAccount.status != "CLOSED"))).scalars().all()
                for account in accounts:
                    if account.daily_start_date != today_utc:
                        account.daily_start_date = today_utc
                        account.daily_start_equity = account.equity
                        baseline_rolled = True
                    peak = float(account.peak_equity or account.equity or 0.0)
                    daily_start = float(account.daily_start_equity or account.equity or 0.0)
                    equity = max(0.0, float(account.equity or 0.0))
                    drawdown = 1.0 - equity / peak if peak > 0 else 0.0
                    daily_loss = 1.0 - equity / daily_start if daily_start > 0 else 0.0
                    if drawdown >= float(settings.max_drawdown) or daily_loss >= float(settings.daily_loss_limit):
                        account.status = "HALTED"
                        breached.append({
                            "scope": "customer",
                            "customer_id": account.customer_id,
                            "drawdown": drawdown,
                            "daily_loss": daily_loss,
                        })
                if breached or baseline_rolled:
                    await db.commit()

            if breached:
                await open_incident(
                    key="CONTINUOUS_RISK_LIMIT_BREACH",
                    severity="CRITICAL",
                    category="EXECUTION_PROTECTION",
                    summary="Continuous risk monitor breached an equity loss limit",
                    detail={"breaches": breached},
                )
                # The emergency stop fences submissions first, then cancels/validates
                # broker orders. It is deliberately invoked outside the DB transaction.
                try:
                    await emergency_stop()
                except Exception:
                    logger.exception("continuous risk monitor emergency stop failed")
        except Exception:
            logger.exception("continuous_risk_enforcement_loop: pass failed")
        await asyncio.sleep(max(1, int(settings.continuous_risk_check_interval_seconds)))


async def _heartbeat_loop():
    while True:
        try:
            async with SessionLocal() as db:
                row = (await db.execute(select(ServiceHeartbeat).where(ServiceHeartbeat.instance_id == _instance_id).with_for_update())).scalar_one_or_none()
                if not row:
                    row = ServiceHeartbeat(instance_id=_instance_id, role=str(settings.process_role or "api"))
                    db.add(row)
                unhealthy_loops = sorted(
                    name for name, state in _worker_loop_health.items()
                    if state.get("status") in {"DEGRADED", "RESTARTING"}
                )
                row.status = "DEGRADED" if unhealthy_loops else "READY"
                row.detail = json.dumps({"runtime": "distributed-runtime", "unhealthy_worker_loops": unhealthy_loops})
                row.updated_at = datetime.now(timezone.utc)
                await db.commit()
        except Exception:
            logger.exception("heartbeat_loop: failed to record heartbeat for instance %s", _instance_id)
        await asyncio.sleep(max(5, settings.heartbeat_interval_seconds))


_RECOVERY_ALERT_INTERVAL_SECONDS = 900.0
_recovery_last_alert: dict[int, float] = {}


def _should_alert_recovery(withdrawal_id: int, now: float | None = None, interval: float | None = None) -> bool:
    """Throttle WITHDRAWAL_RECOVERY_DUE so a stuck payout produces one alert per interval, not one per poll."""
    now = time.monotonic() if now is None else now
    interval = _RECOVERY_ALERT_INTERVAL_SECONDS if interval is None else interval
    last = _recovery_last_alert.get(withdrawal_id)
    if last is not None and now - last < interval:
        return False
    _recovery_last_alert[withdrawal_id] = now
    return True


def _next_tron_cursor(current: int, highest_processed_ts: int, earliest_deferred_ts: int | None) -> int:
    """Advance the deposit cursor only past deposits that were fully handled.

    A deposit skipped for a transient reason (receipt not indexed, too few confirmations) pins the
    cursor just before it so the next scan sees it again. The cursor never moves backwards.
    """
    target = highest_processed_ts
    if earliest_deferred_ts is not None:
        target = min(target, int(earliest_deferred_ts) - 1)
    return max(int(current or 0), int(target))


def _tron_deposit_reference(seen: dict, *, txid: str, sender: str, address: str, raw_value: int, block_ts: int) -> str:
    """Stable per-transfer reference. Identical transfers inside one transaction get a #n suffix (n>=1);
    the first occurrence keeps the historical format so existing deposits stay idempotent."""
    base = f"tron-usdt:{txid}:{sender}:{address}:{raw_value}:{block_ts}"
    n = seen.get(base, 0)
    seen[base] = n + 1
    return base if n == 0 else f"{base}#{n}"


async def _customer_key_audit_loop():
    """Suspend customer exchange keys whose live permissions exceed policy (withdrawal/transfer/margin/futures)."""
    from .key_audit import audit_customer_binance_keys, fetch_binance_restrictions
    while True:
        await asyncio.sleep(max(60, int(settings.customer_key_audit_interval_seconds or 900)))
        if not settings.background_reconciliation_enabled or int(settings.customer_key_audit_interval_seconds or 0) <= 0:
            continue
        try:
            async with SessionLocal() as db:
                result = await audit_customer_binance_keys(db, fetch_binance_restrictions)
            if result["suspended"] or result["unverified"]:
                await _audit("CUSTOMER_KEY_AUDIT", result)
        except Exception:
            logger.exception("customer_key_audit_loop: pass failed")


async def _withdrawal_recovery_loop():
    while True:
        await asyncio.sleep(max(15, settings.recovery_poll_seconds))
        if not settings.background_reconciliation_enabled or not settings.payout_require_reconciliation:
            continue
        try:
            async with SessionLocal() as db:
                rows = (await db.execute(select(Withdrawal).where(Withdrawal.status.in_(["UNKNOWN", "SUBMITTED"])).order_by(Withdrawal.updated_at).limit(25))).scalars().all()
            live_ids = {w.id for w in rows}
            for stale_id in [i for i in _recovery_last_alert if i not in live_ids]:
                _recovery_last_alert.pop(stale_id, None)
            for w in rows:
                # Recovery is intentionally status-only; no blind payout retry is performed.
                if _should_alert_recovery(w.id):
                    payload = {"id": w.id, "request_id": w.request_id, "status": w.status}
                    await _audit("WITHDRAWAL_RECOVERY_DUE", payload)
                    async with SessionLocal() as incident_db:
                        await open_incident(
                            incident_db,
                            key=f"WITHDRAWAL_RECOVERY_DUE:{w.id}",
                            severity="HIGH",
                            category="WITHDRAWAL_RECOVERY",
                            summary=f"Withdrawal {w.request_id or w.id} requires provider reconciliation",
                            detail=payload,
                        )
                        await incident_db.commit()
        except Exception:
            logger.exception("withdrawal_recovery_loop: failed to scan pending withdrawals")



def _tron_base58check_valid(address: str) -> bool:
    """Validate a TRON address through the reference wallet library."""
    try:
        from bip_utils import TrxAddrDecoder
        decoded = TrxAddrDecoder.DecodeAddr(str(address).strip())
        return len(decoded) == 21 and decoded[0] == 0x41
    except (ImportError, ValueError, TypeError, IndexError):
        return False


async def _supabase_request(path: str, payload: dict | None = None, method: str = "POST", access_token: str | None = None) -> dict:
    """Call the Supabase Auth REST API with a single hardened transport helper.

    External provider response bodies are never returned verbatim on errors; the caller gets a
    stable HTTP error while diagnostic details stay in structured logs.
    """
    if not settings.supabase_url or not settings.supabase_anon_key:
        raise HTTPException(503, "Authentication service is not configured")
    import httpx
    url = settings.supabase_url.rstrip("/") + str(path)
    headers = {
        "apikey": settings.supabase_anon_key,
        "Content-Type": "application/json",
    }
    if access_token:
        headers["Authorization"] = f"Bearer {str(access_token).strip()}"
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.request(method.upper(), url, headers=headers, json=payload if method.upper() != "GET" else None)
    except httpx.RequestError as exc:
        logger.warning("supabase_auth_transport_error: %s", type(exc).__name__)
        raise HTTPException(503, "Authentication service temporarily unavailable") from exc
    try:
        data = response.json() if response.content else {}
    except ValueError:
        data = {}
    if response.status_code >= 400:
        if (
            response.status_code == 409
            and str(path).rstrip("/") == "/functions/v1/customer-profile-provision"
        ):
            upstream_error = str(data.get("error") or "").lower()
            if "manual identity review" in upstream_error or "existing customer" in upstream_error:
                raise HTTPException(
                    409,
                    "Customer profile provisioning is paused because legacy customer identities remain unmapped. Manual identity review is required; contact support.",
                )
            raise HTTPException(
                409,
                "Customer profile conflicts with an existing identity. Manual identity review is required before provisioning; contact support.",
            )
        if response.status_code in {400, 401, 403}:
            detail = "Authentication request was rejected"
        elif response.status_code == 404:
            detail = "Authentication resource was not found"
        elif response.status_code == 429:
            detail = "Authentication service is rate limited"
        else:
            detail = "Authentication service temporarily unavailable"
        logger.warning("supabase_auth_http_error: status=%s path=%s code=%s", response.status_code, path, str(data.get("error") or data.get("msg") or data.get("message") or "")[:80])
        raise HTTPException(429 if response.status_code == 429 else (503 if response.status_code >= 500 else response.status_code), detail)
    return data if isinstance(data, dict) else {"data": data}


async def _supabase_user(access_token: str) -> dict:
    """Fetch the authenticated Supabase user profile using the bearer token."""
    token = str(access_token or "").strip()
    if not token:
        raise HTTPException(401, "Authentication required")
    data = await _supabase_request("/auth/v1/user", method="GET", access_token=token)
    user = data.get("user") if isinstance(data, dict) and isinstance(data.get("user"), dict) else data
    if not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(401, "Invalid authenticated user")
    return user


_customer_jwks_cache: dict = {"expires": 0.0, "keys": {}}
_jwks_refresh_lock = asyncio.Lock()
_JWKS_FORCE_REFRESH_COOLDOWN_SECONDS = 30.0  # forged/unknown kid values must not cause an upstream JWKS fetch per request


async def _load_supabase_jwks(force: bool = False) -> dict:
    global _customer_jwks_cache
    async with _jwks_refresh_lock:
        now = time.time()
        if not force and now < _customer_jwks_cache["expires"]:
            return _customer_jwks_cache["keys"]
        if force and _customer_jwks_cache["keys"] and now - float(_customer_jwks_cache.get("fetched_at", 0.0)) < _JWKS_FORCE_REFRESH_COOLDOWN_SECONDS:
            return _customer_jwks_cache["keys"]
        import httpx
        jwks_url = settings.supabase_jwks_url or settings.supabase_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(jwks_url)
                r.raise_for_status()
                data = r.json()
                keys = {k["kid"]: k for k in data.get("keys", []) if k.get("kid")}
                if not keys:
                    raise ValueError("Supabase JWKS returned no usable keys")
        except Exception as exc:
            logger.warning("supabase_jwks_refresh_failed: %s", type(exc).__name__)
            raise HTTPException(503, "Authentication service temporarily unavailable") from exc
        _customer_jwks_cache = {"expires": now + 600, "keys": keys, "fetched_at": now}
        return keys


async def _supabase_claims(access_token: str, require_aal2: bool = False) -> dict:
    """Single authoritative Supabase JWT verifier for both customer/admin flows."""
    token = str(access_token or "").strip()
    if not token or not settings.supabase_url:
        raise HTTPException(401, "Authentication required")
    import jwt
    try:
        header = jwt.get_unverified_header(token)
        token_alg = str(header.get("alg") or "")
        kid = str(header.get("kid") or "")
        if token_alg not in {"RS256", "ES256"} or not kid:
            raise HTTPException(401, "Invalid authentication token")
        keys = await _load_supabase_jwks(False)
        jwk = keys.get(kid)
        if not jwk:
            # Supabase supports key rotation; refresh once before rejecting an unknown kid.
            keys = await _load_supabase_jwks(True)
            jwk = keys.get(kid)
        if not jwk:
            raise HTTPException(401, "Invalid authentication token")
        jwk_alg = str(jwk.get("alg") or "")
        if jwk_alg and jwk_alg != token_alg:
            raise HTTPException(401, "Invalid authentication token")
        key = jwt.PyJWK(jwk).key
        claims = jwt.decode(token, key=key, algorithms=[token_alg], audience=settings.supabase_auth_audience, issuer=settings.supabase_url.rstrip("/") + "/auth/v1",
                            options={"require": ["exp", "sub"]})
        if not claims.get("sub"):
            raise HTTPException(401, "Invalid authentication token")
        if require_aal2 and claims.get("aal", "aal1") != "aal2":
            raise HTTPException(403, "Google Authenticator verification required")
        return claims
    except HTTPException:
        raise
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid authentication token")
    except Exception:
        raise HTTPException(401, "Invalid authentication token")


async def _customer_mfa_state(authorization: str | None) -> dict:
    """Return only verified Supabase MFA factors for the authenticated customer.

    Supabase exposes factor enrollment through the authenticated user session and the JWT
    contains the current AAL claim. Only verified factors count as enrolled for AtlasRisk
    access enforcement.
    """
    token = _bearer_token(authorization)
    claims = await _supabase_claims(token, require_aal2=False)
    user = await _supabase_user(token)
    factors = user.get("factors") or []
    verified = [
        f for f in factors
        if str(f.get("factor_type") or "").lower() == "totp"
        and str(f.get("status") or "").lower() == "verified"
    ]
    return {
        "enabled": bool(verified),
        "aal": str(claims.get("aal") or "aal1"),
        "factor_count": len(verified),
        "factor_ids": [str(f.get("id")) for f in verified if f.get("id")],
    }


async def _customer_mfa_factor_ids(authorization: str | None) -> set[str]:
    """Return TOTP factor IDs owned by this user, including pending enrollment factors.

    Only verified factors count as enrolled in _customer_mfa_state and customer_claims.
    Challenge/verify must also accept the user's own unverified factor so first-time
    enrollment can complete. Phone factors and factors belonging to another user are
    never accepted.
    """
    token = _bearer_token(authorization)
    user = await _supabase_user(token)
    return {
        str(factor.get("id"))
        for factor in (user.get("factors") or [])
        if str(factor.get("id") or "").strip()
        and str(factor.get("factor_type") or "").lower() == "totp"
        and str(factor.get("status") or "").lower() in {"unverified", "verified"}
    }


async def customer_claims(authorization: str | None, require_aal2: bool = True) -> dict:
    token = _bearer_token(authorization)
    claims = await _supabase_claims(token, require_aal2=False)
    if require_aal2 and settings.customer_totp_required:
        state = await _customer_mfa_state(authorization)
        if not state["enabled"]:
            raise HTTPException(403, "Google Authenticator setup is required")
        if claims.get("aal", "aal1") != "aal2":
            raise HTTPException(403, "Google Authenticator verification required")
    return claims


def _bearer_token(authorization: str | None) -> str:
    value = str(authorization or "").strip()
    if not value.lower().startswith("bearer "):
        raise HTTPException(401, "Bearer authentication required")
    token = value.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(401, "Bearer authentication required")
    return token


async def admin_claims(authorization: str | None, require_aal2: bool = True) -> dict:
    token = _bearer_token(authorization)
    claims = await _supabase_claims(token, require_aal2=False)
    allowed = {x.strip() for x in (settings.admin_supabase_user_ids or "").split(",") if x.strip()}
    uid = str(claims.get("sub") or "")
    if uid not in allowed:
        try:
            assigned = await get_roles(uid)
        except Exception as exc:
            raise HTTPException(503, "Administrator role store is unavailable") from exc
        if not assigned:
            raise HTTPException(403, "Administrator account is not authorized")
    if require_aal2 and settings.admin_totp_required and claims.get("aal", "aal1") != "aal2":
        raise HTTPException(403, "Google Authenticator verification required for administrator access")
    _audit_actor.set(str(claims.get("sub") or "admin"))
    return claims


async def auth(x_admin_token: str | None = None, authorization: str | None = None):
    """Authenticate privileged APIs; the legacy shared token is development-only."""
    if authorization and authorization.strip():
        return await admin_claims(authorization, require_aal2=settings.admin_totp_required)
    if str(settings.environment).lower() != "development":
        raise HTTPException(401, "Administrator authentication requires Supabase Auth with MFA outside development")
    configured = str(settings.admin_token or "").strip()
    supplied = str(x_admin_token or "").strip()
    if not configured or not supplied or not _constant_time_text_equal(supplied, configured):
        raise HTTPException(401, "Administrator authentication required")
    _audit_actor.set("legacy-admin-token")
    return {"auth_method": "legacy_admin_token"}


def approver_auth(admin_id: str, approver_token: str | None, admin_token: str | None = None):
    admin_id = str(admin_id or "").strip()
    token = str(approver_token or "").strip()
    if not admin_id or not token:
        raise HTTPException(401, "Distinct withdrawal approver credentials are required")
    pairs = {}
    for item in str(settings.withdrawal_approver_tokens or "").split(","):
        if ":" not in item:
            continue
        key, secret = item.split(":", 1)
        if key.strip() and secret.strip():
            pairs[key.strip()] = secret.strip()
    expected = pairs.get(admin_id)
    if not expected or not _constant_time_text_equal(token, expected):
        raise HTTPException(403, "Invalid withdrawal approver credentials")
    if admin_token and _constant_time_text_equal(token, str(admin_token)):
        raise HTTPException(403, "Approver credential must be distinct from administrator credential")
    return True


async def _legacy_customer_email_conflict(db, auth_user_id: str, email: str) -> bool:
    """Compare a confirmed email against legacy identities after ORM decryption.

    Legacy Auth IDs are not Supabase UUIDs. EncryptedText must be read through the
    application ORM/keyring; SQL LIKE against ciphertext is never meaningful.
    """
    normalized = str(email or "").strip().casefold()
    if not normalized:
        return False
    try:
        bind_getter = getattr(db, "get_bind", None)
        bind = bind_getter() if callable(bind_getter) else getattr(db, "bind", None)
        dialect = getattr(getattr(bind, "dialect", None), "name", "")
        statement = select(
            CustomerProfile.auth_user_id, CustomerProfile.email
        ).where(CustomerProfile.auth_user_id != auth_user_id)
        if dialect == "postgresql":
            # Match revision 0060's partial-index predicate exactly. The fixed
            # literal lets PostgreSQL prove the query implies the index predicate;
            # a bind parameter may prevent partial-index selection.
            from sqlalchemy import literal_column

            uuid_pattern = _UUID_AUTH_REFERENCE_PATTERN
            statement = statement.where(
                CustomerProfile.auth_user_id.op("!~*")(
                    literal_column(f"'{uuid_pattern}'")
                )
            )
        elif dialect == "sqlite":
            # Match the SQLite partial index expression and predicate exactly.
            from sqlalchemy import literal_column

            uuid_glob = (
                "[0-9a-f]" * 8 + "-"
                + "[0-9a-f]" * 4 + "-"
                + "[0-9a-f]" * 4 + "-"
                + "[0-9a-f]" * 4 + "-"
                + "[0-9a-f]" * 12
            )
            statement = statement.where(
                func.lower(CustomerProfile.auth_user_id).op("NOT GLOB")(
                    literal_column(f"'{uuid_glob}'")
                )
            )
        rows = (await db.execute(statement)).all()
    except Exception as exc:
        logger.exception("legacy_customer_identity_lookup_failed")
        raise HTTPException(503, "Customer identity verification is temporarily unavailable") from exc
    for legacy_auth_id, stored_email in rows:
        try:
            uuid.UUID(str(legacy_auth_id))
            continue
        except (ValueError, TypeError, AttributeError):
            pass
        # An unmapped legacy identity with no recoverable email must be treated
        # as a conflict: absence of stored PII is not proof of a distinct person.
        if not str(stored_email or "").strip():
            return True
        if str(stored_email).strip().casefold() == normalized:
            return True
    return False


async def _has_unmapped_legacy_customer_profile(db, auth_user_id: str) -> bool:
    """Return whether any non-UUID legacy Auth reference remains unmapped."""
    bind_getter = getattr(db, "get_bind", None)
    bind = bind_getter() if callable(bind_getter) else getattr(db, "bind", None)
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "postgresql":
        from sqlalchemy import literal_column

        uuid_pattern = _UUID_AUTH_REFERENCE_PATTERN
        statement = select(CustomerProfile.id).where(
            CustomerProfile.auth_user_id != auth_user_id,
            CustomerProfile.auth_user_id.op("!~*")(
                literal_column(f"'{uuid_pattern}'")
            ),
        ).limit(1)
        return (await db.execute(statement)).scalar_one_or_none() is not None
    if dialect == "sqlite":
        from sqlalchemy import literal_column

        uuid_glob = _UUID_AUTH_REFERENCE_GLOB
        statement = select(CustomerProfile.id).where(
            CustomerProfile.auth_user_id != auth_user_id,
            func.lower(CustomerProfile.auth_user_id).op("NOT GLOB")(
                literal_column(f"'{uuid_glob}'")
            ),
        ).limit(1)
        return (await db.execute(statement)).scalar_one_or_none() is not None
    # Conservative fallback for a non-production/test dialect.
    references = (await db.execute(
        select(CustomerProfile.auth_user_id).where(CustomerProfile.auth_user_id != auth_user_id)
    )).scalars().all()
    for reference in references:
        try:
            uuid.UUID(str(reference))
        except (ValueError, TypeError, AttributeError):
            return True
    return False


async def _customer_profile_effectively_active(_db, profile) -> bool:
    """Only an explicitly persisted ACTIVE status authorizes background execution.

    Clearing a legacy identity conflict is not an audited reactivation. A profile
    that remains PENDING_IDENTITY_REVIEW stays blocked until a reviewed flow
    persists status=ACTIVE.
    """
    return str(getattr(profile, "status", "") or "").upper() == "ACTIVE"


async def _quarantine_customer_identity_review(profile_id: int) -> bool:
    """Persist an identity conflict in an isolated transaction, not the request session."""
    async with IdentityQuarantineSessionLocal() as quarantine_db:
        profile = await quarantine_db.get(
            CustomerProfile, int(profile_id), with_for_update=True
        )
        if profile is None:
            return False
        status = str(profile.status or "").upper()
        if status == "ACTIVE":
            profile.status = "PENDING_IDENTITY_REVIEW"
            await quarantine_db.commit()
            return True
        return status == "PENDING_IDENTITY_REVIEW"


async def get_customer(
    authorization: str | None,
    db,
    require_aal2: bool = True,
    allow_identity_review_summary: bool = False,
):
    claims = await customer_claims(authorization, require_aal2=require_aal2)
    uid = str(claims.get("sub") or "").strip()
    if not uid:
        raise HTTPException(401, "Customer authentication is invalid")
    profile = (await db.execute(
        select(CustomerProfile).where(CustomerProfile.auth_user_id == uid)
    )).scalar_one_or_none()

    email = str(claims.get("email") or "").strip().lower()[:320]
    jwt_email_missing = not email
    # Supabase access tokens normally omit confirmation claims. Only explicit
    # unconfirmed values require a live Auth lookup; absence preserves the
    # low-latency path for an existing profile with persisted encrypted PII.
    # A JWT fast path is allowed only with positive signed confirmation
    # evidence. Missing optional claims are not proof of a confirmed address;
    # explicit negative claims always force a current Auth lookup.
    token_app_metadata = claims.get("app_metadata")
    token_app_metadata = (
        token_app_metadata if isinstance(token_app_metadata, dict) else {}
    )
    atlas_email_confirmed = token_app_metadata.get("atlas_email_confirmed")
    jwt_email_unconfirmed = (
        not (
            atlas_email_confirmed is True
            or (
                "email_confirmed_at" in claims
                and bool(claims.get("email_confirmed_at"))
            )
            or claims.get("email_verified") is True
        )
        or (
            (
                "atlas_email_confirmed" in token_app_metadata
                and atlas_email_confirmed is not True
            )
            or (
                "email_confirmed_at" in claims
                and not bool(claims.get("email_confirmed_at"))
            )
            or (
                "email_verified" in claims
                and claims.get("email_verified") is not True
            )
        )
    )
    metadata = claims.get("user_metadata") if isinstance(claims.get("user_metadata"), dict) else {}
    name = str(metadata.get("full_name") or metadata.get("name") or "").strip()[:160]

    # Prefer already-persisted encrypted PII when the verified JWT omits a
    # field. A missing display name is not a reason to call Supabase Auth:
    # users without name metadata would otherwise trigger an Auth request on
    # every customer endpoint.
    if profile is not None:
        email = email or str(profile.email or "").strip().lower()[:320]
        name = name or str(profile.display_name or "").strip()[:160]

    # Keyless Edge provisioning leaves encrypted PII empty. Verify Auth and
    # backfill the email when the existing profile has no encrypted email.
    # Every Auth-backed identity lookup or email backfill requires a confirmed
    # Auth email. A signed JWT that explicitly reports an unconfirmed email is
    # rechecked against the current Auth record, even for an existing profile.
    needs_auth_identity = (
        jwt_email_missing
        or jwt_email_unconfirmed
        or profile is None
        or not str(profile.email or "").strip()
    )
    if needs_auth_identity:
        user = await _supabase_user(_bearer_token(authorization))
        if str(user.get("id") or "") != uid:
            raise HTTPException(401, "Customer Auth identity could not be verified")
        auth_email = str(user.get("email") or "").strip().lower()[:320]
        if not auth_email or not user.get("email_confirmed_at"):
            raise HTTPException(403, "A confirmed email address is required")
        email = auth_email or email
        user_metadata = user.get("user_metadata") if isinstance(user.get("user_metadata"), dict) else {}
        name = str(user_metadata.get("full_name") or user_metadata.get("name") or name).strip()[:160]
    if not email:
        raise HTTPException(403, "A confirmed email address is required")

    # New provisioning is paused while legacy non-UUID identities remain.
    # Existing customers are evaluated per identity, not against a global legacy
    # count that would incorrectly lock every unrelated customer account.
    if profile is None:
        identity_review_required = await _has_unmapped_legacy_customer_profile(db, uid)
        if identity_review_required:
            raise HTTPException(
                409,
                "An unmapped legacy customer identity prevents safe provisioning. Manual identity review is required before creating this profile.",
            )
    else:
        identity_review_required = False
        pending_review = str(profile.status or "").upper() == "PENDING_IDENTITY_REVIEW"
        # Only a pending identity or an Auth-backed email backfill needs a
        # legacy comparison. Active profiles with an existing email must not be
        # blocked by other customers' unmapped legacy references.
        if pending_review or needs_auth_identity:
            identity_review_required = (
                await _legacy_customer_email_conflict(db, uid, email)
                if email
                else await _has_unmapped_legacy_customer_profile(db, uid)
            )
        if identity_review_required and str(profile.status or "").upper() == "ACTIVE":
            # Commit the quarantine through a dedicated transaction. get_customer
            # is also called by read handlers that may share a session with
            # unrelated writes; never commit the caller's request transaction.
            quarantined = await _quarantine_customer_identity_review(profile.id)
            if quarantined:
                profile.status = "PENDING_IDENTITY_REVIEW"
        profile.identity_review_required = identity_review_required
        profile.auth_identity_email = email if identity_review_required else ""

        if identity_review_required and not allow_identity_review_summary:
            raise HTTPException(
                409,
                "This customer identity conflicts with an unmapped legacy profile. Manual identity review is required before using this account.",
            )

    if profile is None:
        # Concurrent first requests can both observe no profile. Use a savepoint so
        # the unique auth_user_id constraint resolves the loser without poisoning
        # the caller's transaction.
        try:
            async with db.begin_nested():
                profile = CustomerProfile(
                    auth_user_id=uid,
                    email=email,
                    display_name=name,
                    status="ACTIVE",
                )
                db.add(profile)
                await db.flush()
        except IntegrityError:
            profile = (await db.execute(
                select(CustomerProfile).where(CustomerProfile.auth_user_id == uid)
            )).scalar_one_or_none()
            if not profile:
                raise
            if not profile.email:
                profile.email = email
            if not profile.display_name:
                profile.display_name = name
            await db.flush()
    else:
        # Never persist an email that matched an unmapped legacy identity; keeping
        # it transient ensures the next request cannot bypass the manual review.
        if not identity_review_required:
            if not profile.email:
                profile.email = email
            if not profile.display_name:
                profile.display_name = name
            await db.flush()

    pending_identity_quarantine = (
        str(profile.status or "").upper() == "PENDING_IDENTITY_REVIEW"
    )
    if str(profile.status or "").upper() != "ACTIVE" and not (
        allow_identity_review_summary and pending_identity_quarantine
    ):
        # A cleared legacy conflict is not an approval to reactivate the account.
        # Protected customer APIs remain blocked until an audited flow persists
        # an explicit transition back to ACTIVE.
        raise HTTPException(403, "Customer account is not active")
    if (
        str(profile.status or "").upper() == "ACTIVE"
        and not identity_review_required
    ):
        await _ensure_customer_subscription(db, profile)
    return profile, claims


def _funding_signature_valid(raw_body: bytes, signature: str | None, timestamp: str | None) -> bool:
    if not settings.funding_webhook_secret or not signature or not timestamp:
        return False
    try:
        ts = int(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - ts) > int(settings.funding_webhook_max_skew_seconds):
        return False
    signed = str(timestamp).strip().encode() + b"." + raw_body
    expected = hmac.new(settings.funding_webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    supplied = signature.removeprefix("sha256=").strip()
    return _constant_time_text_equal(expected, supplied)

def _normalize_oanda_instrument(symbol: str) -> str:
    raw = str(symbol or "").strip().upper().replace("/", "_").replace("-", "_")
    aliases = {
        "EURUSD":"EUR_USD", "GBPUSD":"GBP_USD", "USDJPY":"USD_JPY", "USDCHF":"USD_CHF",
        "AUDUSD":"AUD_USD", "USDCAD":"USD_CAD", "NZDUSD":"NZD_USD",
        "XAUUSD":"XAU_USD", "XAGUSD":"XAG_USD", "WTI":"WTICO_USD", "WTI_USD":"WTICO_USD",
        "BRENT":"BCO_USD", "BRENT_USD":"BCO_USD", "NATGAS":"NATGAS_USD",
    }
    return aliases.get(raw, raw)


def _oanda_credentials_for_customer(customer_id: int | None):
    if customer_id is None:
        return settings.oanda_account_id, settings.oanda_api_token, settings.oanda_practice
    raise RuntimeError("Customer OANDA credentials must be resolved from the customer account mapping")


def _assert_established_noncrypto(req):
    if req.asset == "forex" and settings.adaptive_require_established_noncrypto:
        allowed = {x.strip().upper() for x in settings.adaptive_established_fx_symbols.split(",") if x.strip()}
        if _normalize_oanda_instrument(req.symbol) not in allowed:
            raise HTTPException(400, "FX bot is limited to the configured major currency universe")
    if req.asset == "commodity" and settings.adaptive_require_established_noncrypto:
        allowed = {x.strip().upper() for x in settings.adaptive_established_commodity_symbols.split(",") if x.strip()}
        if _normalize_oanda_instrument(req.symbol) not in allowed:
            raise HTTPException(400, "Commodity bot is limited to the configured established instrument universe")


def market_data(req, customer_id: int | None = None):
    if req.asset == "crypto":
        return fetch_crypto(req.symbol, req.exchange, req.timeframe, req.days, closed_only=True)
    if req.asset not in {"forex", "commodity"}:
        raise RuntimeError(f"Unsupported market-data asset class: {req.asset!r}")
    symbol = _normalize_oanda_instrument(req.symbol)
    if customer_id is not None:
        raise RuntimeError("customer-scoped OANDA data must be loaded by the async customer controller")
    if settings.forex_broker == "oanda" and settings.oanda_account_id and settings.oanda_api_token:
        return fetch_forex_oanda(symbol, req.timeframe, req.days)
    if req.asset == "forex":
        return fetch_forex(req.symbol, req.timeframe, req.days)
    raise RuntimeError(
        "Commodity market data requires configured OANDA practice credentials and an explicitly "
        "supported OANDA instrument; the Yahoo FX fallback must not remap commodity symbols"
    )




def _customer_paper_max_bar_age_seconds(timeframe_seconds: float) -> float:
    """Keep fast-bar freshness strict while allowing a completed slow bar through its next period."""
    configured_seconds = max(60.0, float(settings.stale_data_minutes) * 60.0)
    if not math.isfinite(timeframe_seconds) or timeframe_seconds <= 0:
        raise ValueError("timeframe_seconds must be finite and positive")
    if timeframe_seconds > configured_seconds:
        return timeframe_seconds * 1.25
    return min(configured_seconds, max(60.0, timeframe_seconds * 3.5))


def _server_paper_market_context(req: MarketRequest, df) -> dict[str, Any] | None:
    """Build market context from server-fetched closed CCXT spot candles and a fresh ticker.

    Never accept caller-supplied volume/spread/volatility for the paper fill model.
    Until non-spot quantity normalization is independently verified, derivatives,
    FX, and commodity contexts are intentionally unavailable from this helper.
    """
    try:
        if getattr(req, "asset", None) != "crypto" or df is None or df.empty:
            return None
        provenance = dict(getattr(df, "attrs", {}).get("data_provenance") or {})
        if (
            provenance.get("source") != "ccxt_ohlcv"
            or str(provenance.get("symbol") or "") != str(req.symbol)
            or str(provenance.get("exchange") or "").lower() != str(req.exchange).lower()
            or str(provenance.get("timeframe") or "") != str(req.timeframe)
            or not provenance.get("sha256")
        ):
            return None
        required = {"open", "high", "low", "close", "volume"}
        if not required.issubset(set(df.columns)):
            return None
        if not df.index.is_unique or not df.index.is_monotonic_increasing or len(df) < 21:
            return None

        import ccxt
        if req.exchange not in ccxt.exchanges:
            return None
        ex = getattr(ccxt, req.exchange)({
            "enableRateLimit": True,
            "timeout": int(settings.exchange_timeout_ms),
        })
        try:
            markets = ex.load_markets()
            market = markets.get(req.symbol)
            # The OHLCV volume units for a generic derivative adapter can differ by
            # venue/contract. This context is restricted to active spot markets, where
            # CCXT's unified OHLCV volume is in base-asset units matching spot quantity.
            if not isinstance(market, dict) or market.get("spot") is not True or market.get("active") is not True:
                return None
            if market.get("contract") is True:
                return None

            now_ms = int(ex.milliseconds())
            timeframe_seconds = float(ex.parse_timeframe(req.timeframe))
            if not math.isfinite(timeframe_seconds) or timeframe_seconds <= 0:
                return None
            timeframe_ms = int(timeframe_seconds * 1000)
            last_bar_ms = int(pd.Timestamp(df.index[-1]).timestamp() * 1000)
            if last_bar_ms + timeframe_ms > now_ms:
                return None  # forming candle
            max_bar_age_seconds = _customer_paper_max_bar_age_seconds(timeframe_seconds)
            # OHLCV timestamps identify candle OPEN, not candle CLOSE. A just-closed
            # 1h candle is about an hour old by open timestamp but is not stale. Measure
            # freshness from the completed-candle boundary so paper recovery can advance
            # on the next closed bar instead of rejecting all higher-timeframe bars.
            completed_bar_age_seconds = (now_ms - (last_bar_ms + timeframe_ms)) / 1000.0
            if completed_bar_age_seconds > max_bar_age_seconds:
                return None

            volume = pd.to_numeric(df["volume"], errors="coerce").tail(20)
            close = pd.to_numeric(df["close"], errors="coerce").tail(21)
            if volume.isna().any() or close.isna().any():
                return None
            if not np.isfinite(volume.to_numpy(dtype=float)).all() or not np.isfinite(close.to_numpy(dtype=float)).all():
                return None
            if (volume < 0).any() or (close <= 0).any():
                return None
            tradable_volume_units = float(volume.median())
            if not math.isfinite(tradable_volume_units) or tradable_volume_units <= 0:
                return None
            returns = close.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
            if len(returns) < 10:
                return None
            volatility_bps = float(returns.std(ddof=1) * 10_000.0)
            if not math.isfinite(volatility_bps) or volatility_bps < 0:
                return None

            ticker = ex.fetch_ticker(req.symbol)
            bid = float(ticker.get("bid") or 0)
            ask = float(ticker.get("ask") or 0)
            quote_timestamp = ticker.get("timestamp")
            if (
                not math.isfinite(bid) or not math.isfinite(ask)
                or bid <= 0 or ask <= 0 or ask < bid
                or quote_timestamp is None
            ):
                return None
            quote_age_seconds = (now_ms - int(quote_timestamp)) / 1000.0
            if not math.isfinite(quote_age_seconds) or quote_age_seconds < -1.0 or quote_age_seconds > 5.0:
                return None
            midpoint = (bid + ask) / 2.0
            spread_bps = (ask - bid) / midpoint * 10_000.0
            if not math.isfinite(midpoint) or midpoint <= 0 or not math.isfinite(spread_bps) or spread_bps < 0:
                return None
            return {
                "context_source": "server_ccxt_closed_spot_ohlcv_and_ticker",
                "market_type": "spot",
                "exchange": str(req.exchange).lower(),
                "symbol": str(req.symbol),
                "market_id": str(market.get("id") or ""),
                "base_asset": str(market.get("base") or ""),
                "quote_asset": str(market.get("quote") or ""),
                "tradable_volume_units": tradable_volume_units,
                "volume_units_source": "CCXT_UNIFIED_SPOT_BASE_VOLUME",
                "volume_window_bars": int(len(volume)),
                "bar_duration_ms": timeframe_ms,
                "spread_bps": spread_bps,
                "recent_volatility_bps": volatility_bps,
                "reference_price": midpoint,
                "bid": bid,
                "ask": ask,
                "quote_timestamp_utc": datetime.fromtimestamp(int(quote_timestamp) / 1000.0, tz=timezone.utc).isoformat(),
                "quote_age_seconds": quote_age_seconds,
                "last_completed_bar_timestamp_utc": pd.Timestamp(df.index[-1]).isoformat(),
                "ohlcv_sha256": str(provenance["sha256"]),
            }
        finally:
            if hasattr(ex, "close") and callable(ex.close):
                ex.close()
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "paper_market_context_unavailable exchange=%s symbol=%s reason=%s",
            getattr(req, "exchange", ""), getattr(req, "symbol", ""), type(exc).__name__,
        )
        return None




def _attach_research_evidence(df: pd.DataFrame, req: ResearchMarketRequest) -> pd.DataFrame:
    """Attach caller-supplied signed artifacts without altering market provenance.

    Research validators still verify Ed25519 signatures and bind each artifact to
    the loaded frame's venue, market, symbol, timeframe, dataset and OOS sample.
    """
    if not isinstance(df, pd.DataFrame):
        raise TypeError("research evidence can only be attached to a pandas DataFrame")
    result = df.copy(deep=False)
    # Pandas exposes attrs as a mutable property; update the copied frame rather
    # than assigning to the read-only property itself.
    for field in (
        "point_in_time_universe_manifest",
        "execution_cost_calibration_evidence",
        "trial_performance_archive",
    ):
        document = getattr(req, field, None)
        if document is not None:
            result.attrs[field] = document
    return result




def _router_execution_cost_evidence_checks(
    validation: dict[str, Any],
    context: Mapping[str, Any] | None,
    current_dataset_sha256: str,
) -> dict[str, bool]:
    """Evaluate shared signed-cost evidence predicates for cache and promotion gates."""
    if not isinstance(validation, Mapping):
        validation = {}
    verified_context = is_verified_research_execution_cost_context(context)
    values = context if verified_context else {}
    evidence_id = str(
        values.get("execution_cost_calibration_evidence_id") or values.get("evidence_id") or ""
    ).strip()
    folds = [row for row in (validation.get("folds") or []) if isinstance(row, Mapping)]
    context_match = bool(
        verified_context
        and str(values.get("model_fingerprint") or "").strip()
        and str(values.get("context_sha256") or "").strip()
        and str(validation.get("execution_cost_model_fingerprint") or "").strip()
        == str(values.get("model_fingerprint") or "").strip()
        and str(validation.get("per_bar_execution_context_sha256") or "").strip()
        == str(values.get("context_sha256") or "").strip()
    )
    dataset_match = bool(
        current_dataset_sha256
        and str(validation.get("execution_cost_dataset_sha256") or "").strip().lower()
        == str(current_dataset_sha256).strip().lower()
        and str(values.get("dataset_sha256") or "").strip().lower()
        == str(current_dataset_sha256).strip().lower()
    )
    calibration = bool(
        verified_context
        and str(values.get("execution_cost_calibration_status") or "").strip().upper() == "VERIFIED"
        and evidence_id
        and str(validation.get("execution_cost_calibration_status") or "").strip().upper() == "VERIFIED"
        and validation.get("execution_cost_calibration_verified") is True
        and str(validation.get("execution_cost_calibration_evidence_id") or "").strip() == evidence_id
    )
    per_bar = bool(
        verified_context
        and validation.get("execution_cost_model_complete") is True
        and validation.get("execution_cost_model_status")
        == "VERIFIED_PER_BAR_SPREAD_VOLUME_PARTICIPATION_LATENCY"
        and bool(folds)
        and all(row.get("execution_cost_model_complete") is True for row in folds)
        and context_match
    )
    return {"calibration": calibration, "per_bar": per_bar,
            "context_match": context_match, "dataset_match": dataset_match}


def _router_validation_cache_matches_execution_context(
    validation: dict[str, Any],
    *,
    current_dataset_sha256: str,
    current_execution_cost_context: Mapping[str, Any] | None,
) -> bool:
    """Reject cached router reports unless every signed evidence predicate still matches."""
    checks = _router_execution_cost_evidence_checks(
        validation, current_execution_cost_context, current_dataset_sha256
    )
    return all(checks.values())


def _requires_signed_per_bar_router_context(asset: str, df: pd.DataFrame) -> bool:
    """Limit the new signed per-bar gate to the crypto-spot domain it can verify."""
    provenance = getattr(df, "attrs", {}).get("data_provenance", {})
    if not isinstance(provenance, dict):
        return False
    return bool(
        str(asset or "").strip().lower() == "crypto"
        and str(provenance.get("source") or "") == "ccxt_ohlcv"
        and str(provenance.get("market_type") or "").strip().lower() == "spot"
        and str(provenance.get("asset_class") or "").strip().lower() == "crypto"
        and str(provenance.get("volume_unit") or "").strip().lower() == "base_asset"
        and provenance.get("volume_unit_verified") is True
    )


def _strategy_router_validation_gate(
    validation: dict[str, Any],
    *,
    required_folds: int,
    required_positive_fold_ratio: float,
    current_dataset_sha256: str,
    current_execution_cost_context: Mapping[str, Any] | None,
    require_verified_execution_context: bool = True,
) -> dict[str, Any]:
    """Gate supported crypto spot routing on signed costs; preserve other asset gates."""
    folds = [
        row for row in (validation.get("folds") or [])
        if isinstance(row, dict)
    ]
    fold_returns = [
        float(row.get("total_return", 0.0))
        for row in folds
    ]
    positive_ratio = (
        sum(value > 0.0 for value in fold_returns) / len(fold_returns)
        if fold_returns else 0.0
    )
    evidence_checks = _router_execution_cost_evidence_checks(
        validation, current_execution_cost_context, current_dataset_sha256
    )
    calibration_verified = evidence_checks["calibration"]
    validation_context_matches = evidence_checks["context_match"]
    per_bar_costs_verified = evidence_checks["per_bar"]
    current_dataset_matches = evidence_checks["dataset_match"]
    evidence_id = (
        str(
            current_execution_cost_context.get("execution_cost_calibration_evidence_id")
            or current_execution_cost_context.get("evidence_id")
            or ""
        ).strip()
        if is_verified_research_execution_cost_context(current_execution_cost_context)
        else ""
    )
    research_performance_passed = (
        validation.get("status") == "OK"
        and len(folds) >= int(required_folds)
        and float(validation.get("total_return", -1.0)) >= 0.0
        and positive_ratio >= float(required_positive_fold_ratio)
        and (min(fold_returns) if fold_returns else -1.0) >= -0.20
    )
    signed_execution_gate_passed = bool(
        calibration_verified
        and per_bar_costs_verified
        and current_dataset_matches
        and validation_context_matches
    )
    passed = (
        bool(research_performance_passed and signed_execution_gate_passed)
        if require_verified_execution_context
        else bool(research_performance_passed)
    )
    reasons = []
    if not research_performance_passed:
        reasons.append("ROUTER_WALK_FORWARD_PERFORMANCE_GATE_FAILED")
    if require_verified_execution_context:
        if not calibration_verified:
            reasons.append("SIGNED_VENUE_CALIBRATION_EVIDENCE_NOT_VERIFIED")
        if not per_bar_costs_verified:
            reasons.append("PER_BAR_EXECUTION_COSTS_INCOMPLETE")
        if not validation_context_matches:
            reasons.append("ROUTER_VALIDATION_CONTEXT_DOES_NOT_MATCH_CURRENT_SIGNATURE")
        if not current_dataset_matches:
            reasons.append("EXECUTION_COST_EVIDENCE_DATASET_MISMATCH")
    return {
        "passed": passed,
        "execution_cost_gate_mode": (
            "SIGNED_PER_BAR_REQUIRED" if require_verified_execution_context
            else "PERFORMANCE_ONLY_OUTSIDE_SUPPORTED_CRYPTO_SPOT_DOMAIN"
        ),
        "execution_cost_gate_scope": (
            "SIGNED_CRYPTO_SPOT_PER_BAR" if require_verified_execution_context
            else "UNSUPPORTED_ASSET_OR_VENUE_FOR_SIGNED_PER_BAR_BUILDER"
        ),
        "signed_execution_gate_passed": signed_execution_gate_passed,
        "positive_fold_ratio": positive_ratio,
        "folds": len(folds),
        "required_positive_fold_ratio": float(required_positive_fold_ratio),
        "execution_cost_calibration_verified": calibration_verified,
        "execution_cost_calibration_evidence_id": evidence_id or None,
        "execution_cost_model_complete": per_bar_costs_verified,
        "execution_cost_validation_matches_current_context": validation_context_matches,
        "execution_cost_dataset_matches_current_data": current_dataset_matches,
        "rejection_reasons": reasons,
    }


def _market_data_quality(
    df,
    timeframe: str,
    asset: str = "crypto",
    *,
    completed_bar_close: bool = False,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if df is None or len(df) < settings.min_bars:
        reasons.append("insufficient_bars")
        return False, reasons
    # Crypto-specific liquidity/established-universe checks are intentionally not applied to FX/commodities.
    if asset == "crypto" and settings.adaptive_require_established_crypto:
        try:
            established = {x.strip().upper() for x in settings.adaptive_established_symbols.split(",") if x.strip()}
            normalized_symbol = str(getattr(df, "attrs", {}).get("symbol", ""))
            # Symbol allowlisting is enforced at request level below; volume remains a second independent gate.
            if normalized_symbol and normalized_symbol.upper() not in established:
                reasons.append("symbol_not_in_established_universe")
            if "volume" not in df.columns:
                reasons.append("missing_volume_for_liquidity_gate")
            else:
                tf_seconds = max(60.0, pd.Timedelta(timeframe).total_seconds())
                bars_24h = max(1, int(round(86400.0 / tf_seconds)))
                quote_volume_24h = float((df["close"].astype(float) * df["volume"].astype(float)).tail(bars_24h).sum())
                if quote_volume_24h < settings.adaptive_min_quote_volume_24h_usd:
                    reasons.append("market_liquidity_below_established_threshold")
        except Exception:
            reasons.append("liquidity_gate_unavailable")
    if not getattr(df.index, "is_monotonic_increasing", False):
        reasons.append("timestamps_not_monotonic")
    if df.index.has_duplicates:
        reasons.append("duplicate_timestamps")
    last = df.index[-1]
    try:
        timeframe_delta = pd.Timedelta(timeframe)
        tf_seconds = timeframe_delta.total_seconds()
        if not math.isfinite(tf_seconds) or tf_seconds <= 0:
            raise ValueError("invalid timeframe")
        if completed_bar_close:
            # OHLCV indices label candle opens. Use the completed close boundary so
            # fresh 4-hour and daily candles are not rejected because their open is old.
            last_open = pd.Timestamp(last)
            if last_open.tzinfo is None:
                raise ValueError("naive market timestamp")
            last_close = last_open + timeframe_delta
            close_age = (pd.Timestamp(datetime.now(timezone.utc)) - last_close).total_seconds()
            if close_age < 0:
                reasons.append("incomplete_latest_bar")
            elif close_age > _customer_paper_max_bar_age_seconds(tf_seconds):
                reasons.append("stale_market_data")
        else:
            age = (datetime.now(timezone.utc) - last.to_pydatetime()).total_seconds()
            # Preserve the legacy open-time freshness rule for other consumers.
            allowed = min(float(settings.stale_data_minutes * 60), max(60.0, tf_seconds * 3.5))
            if age > allowed:
                reasons.append("stale_market_data")
    except Exception:
        reasons.append("invalid_market_timestamp")
    return not reasons, reasons


def _require_strategy_market_data_quality(df, req) -> None:
    passed, reasons = _market_data_quality(
        df, req.timeframe, req.asset, completed_bar_close=True
    )
    if not passed:
        raise HTTPException(
            status_code=422,
            detail={"message": "Market data failed the strategy quality gate", "reasons": reasons},
        )


def _customer_paper_router_taker_bps(
    *, needs_customer_paper: bool, asset: str
) -> float:
    """Keep customer-paper crypto-spot routing cost assumptions aligned with fills."""
    if needs_customer_paper and str(asset or "").strip().lower() == "crypto":
        return float(settings.customer_paper_spot_taker_bps)
    return float(settings.research_taker_bps)


def _customer_paper_market_data_quality(df, timeframe: str, asset: str = "crypto") -> tuple[bool, list[str]]:
    """Measure candle freshness from its close boundary for isolated paper execution."""
    safe, reasons = _market_data_quality(df, timeframe, asset)
    if df is None or len(df) == 0:
        return safe, reasons
    try:
        last_open = pd.Timestamp(df.index[-1])
        if last_open.tzinfo is None:
            raise ValueError("naive candle timestamp")
        timeframe_seconds = float(pd.Timedelta(timeframe).total_seconds())
        if timeframe_seconds <= 0:
            raise ValueError("invalid timeframe")
        last_close = last_open + pd.Timedelta(seconds=timeframe_seconds)
        now = pd.Timestamp(datetime.now(timezone.utc))
        close_age = (now - last_close).total_seconds()
        if close_age < 0:
            if "incomplete_latest_bar" not in reasons:
                reasons.append("incomplete_latest_bar")
        elif close_age <= _customer_paper_max_bar_age_seconds(timeframe_seconds):
            if "stale_market_data" in reasons:
                reasons.remove("stale_market_data")
        elif "stale_market_data" not in reasons:
            reasons.append("stale_market_data")
    except Exception:
        if "invalid_market_timestamp" not in reasons:
            reasons.append("invalid_market_timestamp")
    return not reasons, reasons


async def _customer_oanda_spread_bps(customer_id: int, symbol: str) -> float | None:
    async with SessionLocal() as cdb:
        row = (await cdb.execute(select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == customer_id))).scalar_one_or_none()
    broker = build_customer_oanda_broker(row, timeout_seconds=settings.oanda_timeout_seconds)
    try:
        ticker = await asyncio.to_thread(broker.ticker, _normalize_oanda_instrument(symbol))
        bid, ask = float(ticker.get("bid") or 0), float(ticker.get("ask") or 0)
        if bid <= 0 or ask <= 0 or ask < bid:
            raise RuntimeError("OANDA quote has no valid bid/ask")
        return (ask - bid) / ((ask + bid) / 2) * 10_000
    finally:
        broker.close()


def _current_spread_bps(req: MarketRequest, customer_id: int | None = None) -> float | None:
    if req.asset == "crypto":
        import ccxt
        if req.exchange not in ccxt.exchanges:
            raise RuntimeError(f"Unsupported CCXT exchange: {req.exchange}")
        ex = getattr(ccxt, req.exchange)({"enableRateLimit": True})
        try:
            ex.load_markets()
            ticker = ex.fetch_ticker(req.symbol)
            bid = float(ticker.get("bid") or 0)
            ask = float(ticker.get("ask") or 0)
            if bid <= 0 or ask <= 0 or ask < bid:
                raise RuntimeError("Market quote has no valid bid/ask")
            return (ask - bid) / ((ask + bid) / 2) * 10_000
        finally:
            if hasattr(ex, "close") and callable(ex.close):
                ex.close()
    if customer_id is not None and req.asset in {"forex", "commodity"}:
        async def _get_customer_broker():
            async with SessionLocal() as cdb:
                row = (await cdb.execute(select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == customer_id))).scalar_one_or_none()
            return build_customer_oanda_broker(row, timeout_seconds=settings.oanda_timeout_seconds)
        # This function is normally called through asyncio.to_thread; customer-specific OANDA
        # quote retrieval is handled by the autonomous caller before live execution.
        return None
    if settings.oanda_account_id and settings.oanda_api_token:
        from .forex_oanda import OandaBroker, OandaConfig

        broker = OandaBroker(
            OandaConfig(
                settings.oanda_account_id, settings.oanda_api_token, settings.oanda_practice, settings.oanda_timeout_seconds))
        try:
            ticker = broker.ticker(_normalize_oanda_instrument(req.symbol))
            bid, ask = float(ticker.get("bid") or 0), float(ticker.get("ask") or 0)
            if bid <= 0 or ask <= 0 or ask < bid:
                raise RuntimeError("OANDA quote has no valid bid/ask")
            return (ask - bid) / ((ask + bid) / 2) * 10_000
        finally:
            broker.close()
    return None


async def _get_or_create_customer_trading_account(db, profile: CustomerProfile) -> TradingAccount:
    # Canonical customer-cash lock order is ledger -> wallet -> trading account.
    # Keep this order consistent with withdrawals/funding so concurrent cash operations
    # cannot form a ledger/account or ledger/wallet deadlock cycle.
    await get_or_create_ledger(db, profile.id, "USDT")
    wallet = (await db.execute(select(Wallet).where(Wallet.customer_id == profile.id, Wallet.currency == "USDT").with_for_update())).scalar_one_or_none()
    if not wallet or wallet.status != "ACTIVE":
        raise HTTPException(409, "Fund the USDT trading wallet before starting the bot")
    account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == profile.id).with_for_update())).scalar_one_or_none()
    # get_or_create_ledger() above performs the one-time, journaled legacy-wallet migration.
    # Never re-credit the authoritative ledger from the mutable wallet mirror.
    ledger = (await db.execute(select(CustomerLedgerAccount).where(
        CustomerLedgerAccount.customer_id == profile.id,
        CustomerLedgerAccount.currency == "USDT",
    ))).scalar_one()
    if float(ledger.available) + float(ledger.trading_reserved) <= 0:
        raise HTTPException(409, "Fund the USDT trading wallet before starting the bot")
    await sync_wallet_from_ledger(db, profile.id, "USDT")
    total_capital = float(ledger.available) + float(ledger.trading_reserved)
    if not account:
        account = TradingAccount(customer_id=profile.id, currency="USDT", status="ACTIVE",
                                 cash_equity=total_capital, equity=total_capital, peak_equity=total_capital,
                                 daily_start_equity=total_capital, daily_start_date=datetime.now(timezone.utc).date(),
                                 reserved_margin=float(ledger.trading_reserved))
        db.add(account)
        await db.flush()
    elif account.status != "ACTIVE":
        raise HTTPException(409, "Customer trading account is not active")
    account.cash_equity = total_capital
    account.reserved_margin = float(ledger.trading_reserved)
    return account


def _safe_model_component(value: str) -> str:
    raw = str(value or "")
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-") or "value"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{clean[:50]}-{digest}"


def model_file(req):
    # Request fields are user-controlled. Sanitize every path component and add a
    # stable hash so model endpoints cannot escape MODEL_DIR via path traversal.
    safe_asset = _safe_model_component(req.asset)
    safe_exchange = _safe_model_component(req.exchange)
    safe_symbol = _safe_model_component(req.symbol)
    safe_timeframe = _safe_model_component(req.timeframe)
    return str(Path(settings.model_dir) / f"{safe_asset}_{safe_exchange}_{safe_symbol}_{safe_timeframe}.joblib")
























































PLAN_DEFINITIONS = {
    "free": {"name": "Atlas Free", "monthly": 0.0, "annual": 0.0, "ai_credits": 100, "exchanges": 0, "strategies": 0, "live": False, "paper": True, "features": ["market_analysis", "paper_trading", "basic_backtesting"]},
    "starter": {"name": "Atlas Starter", "monthly": 7.99, "annual": 79.90, "ai_credits": 1000, "exchanges": 1, "strategies": 1, "live": True, "paper": True, "features": ["market_analysis", "paper_trading", "backtesting", "automated_entry_exit", "daily_research", "smart_trade", "market_scanner", "alerts","grid_bot", "arbitrage"]},
    "pro": {"name": "Atlas Pro", "monthly": 17.99, "annual": 179.90, "ai_credits": 5000, "exchanges": 3, "strategies": 5, "live": True, "paper": True, "features": ["advanced_ai", "daily_research", "multi_timeframe", "risk_engine", "portfolio_analytics", "automated_entry_exit", "dca_bot", "smart_trade", "market_scanner", "alerts", "trading_journal","grid_bot", "arbitrage"]},
    "elite": {"name": "Atlas Elite", "monthly": 39.99, "annual": 399.90, "ai_credits": 20000, "exchanges": 10, "strategies": 20, "live": True, "paper": True, "features": ["advanced_ai", "daily_research", "walk_forward", "portfolio_risk", "api_access", "priority_support", "dca_bot", "smart_trade", "market_scanner", "alerts", "trading_journal", "strategy_builder", "webhooks", "grid_bot", "arbitrage"]},
}


def _plan_price(code: str, interval: str) -> float:
    d = PLAN_DEFINITIONS.get(code)
    if not d or code == "free":
        return 0.0
    return float(d["annual"] if interval == "annual" else d["monthly"])


async def _ensure_billing_plans(db):
    for code, d in PLAN_DEFINITIONS.items():
        row = (await db.execute(select(Plan).where(Plan.code == code))).scalar_one_or_none()
        if not row:
            db.add(Plan(code=code, name=d["name"], monthly_price=d["monthly"], annual_price=d["annual"], ai_credits=d["ai_credits"], exchange_connections=d["exchanges"], active_strategies=d["strategies"], live_trading=d["live"], paper_trading=d["paper"], features_json=json.dumps(d["features"])))
        else:
            row.name=d["name"]; row.monthly_price=d["monthly"]; row.annual_price=d["annual"]; row.ai_credits=d["ai_credits"]; row.exchange_connections=d["exchanges"]; row.active_strategies=d["strategies"]; row.live_trading=d["live"]; row.paper_trading=d["paper"]; row.features_json=json.dumps(d["features"])
    await db.flush()


async def _get_active_subscription(db, customer_id: int):
    # Select the newest record before evaluating status. Filtering by status here
    # can resurrect an older paid subscription after a newer cancellation/failure.
    sub = (await db.execute(
        select(Subscription)
        .where(Subscription.customer_id == customer_id)
        .order_by(desc(Subscription.created_at), desc(Subscription.id))
        .limit(1)
    )).scalar_one_or_none()
    if sub is None:
        return None

    now = datetime.now(timezone.utc)
    status = str(sub.status or "").strip().lower()
    if status not in {"trialing", "active", "past_due"}:
        return None

    if status == "trialing":
        trial_end = sub.trial_end
        if trial_end is None:
            return None
        if trial_end.tzinfo is None:
            trial_end = trial_end.replace(tzinfo=timezone.utc)
        if trial_end <= now:
            # An expired trial becomes the free tier, never a renewed paid period.
            sub.status = "active"
            sub.plan_code = "free"
            sub.current_period_start = now
            sub.current_period_end = now
            await db.flush()
            return None

    period_end = sub.current_period_end
    if period_end is None:
        return None
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)
    if period_end <= now:
        return None
    return sub


async def _ensure_customer_subscription(db, profile: CustomerProfile, referral_code: str | None = None):
    await _ensure_billing_plans(db)
    sub = await _get_active_subscription(db, profile.id)
    if sub:
        return sub
    now = datetime.now(timezone.utc)
    from datetime import timedelta
    trial_end = now + timedelta(days=max(0, settings.billing_trial_days))
    # A lapsed trial is downgraded to an expired free row that keeps this stable key, so look it up
    # first; blindly inserting would hit the unique key (and burn a sequence value) on every call.
    sub = (await db.execute(select(Subscription).where(Subscription.provider_subscription_id == f"atlas-free-{profile.id}").with_for_update())).scalar_one_or_none()
    if sub is None:
        try:
            async with db.begin_nested():
                sub = Subscription(customer_id=profile.id, plan_code="pro" if settings.billing_trial_days else "free", billing_interval="monthly", status="trialing" if settings.billing_trial_days else "active", provider="internal", provider_subscription_id=f"atlas-free-{profile.id}", current_period_start=now, current_period_end=trial_end, trial_end=trial_end)
                db.add(sub)
                await db.flush()
        except IntegrityError:
            sub = (await db.execute(select(Subscription).where(Subscription.provider_subscription_id == f"atlas-free-{profile.id}").with_for_update())).scalar_one_or_none()
            if not sub:
                raise
    code = (referral_code or "").strip().upper()
    if code:
        rc = (await db.execute(select(ReferralCode).where(ReferralCode.code == code, ReferralCode.active == True))).scalar_one_or_none()
        if rc and rc.customer_id != profile.id:
            existing = (await db.execute(select(Referral).where(Referral.referred_customer_id == profile.id))).scalar_one_or_none()
            if not existing:
                db.add(Referral(referral_code=code, referrer_customer_id=rc.customer_id, referred_customer_id=profile.id, status="PENDING"))
    return sub


async def _subscription_entitlements(db, customer_id: int):
    sub = await _get_active_subscription(db, customer_id)
    if not sub:
        return PLAN_DEFINITIONS["free"], None
    d = PLAN_DEFINITIONS.get(sub.plan_code, PLAN_DEFINITIONS["free"])
    return d, sub










@app.get("/", response_class=HTMLResponse)
async def customer_portal(request: Request):
    return templates.TemplateResponse(request, "customer.html", {"settings": settings})






@app.post("/api/admin/auth/login")
async def admin_auth_login(req: AdminLoginRequest):
    """Authenticate an allow-listed admin with Supabase; TOTP is then required for AAL2."""
    key = hashlib.sha256(req.email.strip().lower().encode()).hexdigest()
    allowed, _ = await allow_rate_limit(f"admin-login:account:{key}", max(1, settings.auth_rate_limit_per_minute))
    if not allowed:
        raise HTTPException(429, "Administrator login rate limit exceeded")
    result = await _supabase_request("/auth/v1/token?grant_type=password", payload={"email": req.email, "password": req.password})
    access_token = str(result.get("access_token") or "")
    if not access_token:
        raise HTTPException(401, "Administrator login failed")
    claims = await _supabase_claims(access_token, require_aal2=False)
    allowed = {x.strip() for x in (settings.admin_supabase_user_ids or "").split(",") if x.strip()}
    if not allowed or claims["sub"] not in allowed:
        raise HTTPException(403, "Administrator account is not authorized")
    user = await _supabase_user(access_token)
    factors = user.get("factors") or []
    verified_totp = [f for f in factors if f.get("factor_type") == "totp" and f.get("status") == "verified"]
    return {
        "ok": True, "access_token": access_token, "refresh_token": result.get("refresh_token"),
        "expires_in": result.get("expires_in"), "user_id": claims["sub"],
        "mfa_required": settings.admin_totp_required, "totp_enrolled": bool(verified_totp),
        "aal": claims.get("aal", "aal1"),
        "message": "Enter the 6-digit Google Authenticator code to complete administrator sign-in." if settings.admin_totp_required else "Administrator sign-in complete."
    }


@app.get("/api/admin/auth/mfa/status")
async def admin_mfa_status(authorization: str | None = Header(default=None)):
    claims = await admin_claims(authorization, require_aal2=False)
    state = await _supabase_user(authorization.split(" ", 1)[1].strip())
    factors = state.get("factors") or []
    verified = [f for f in factors if f.get("factor_type") == "totp" and f.get("status") == "verified"]
    return {"enabled": bool(verified), "aal": claims.get("aal", "aal1"), "factor_count": len(verified), "factor_ids": [str(f.get("id")) for f in verified]}


@app.post("/api/admin/auth/mfa/enroll")
async def admin_mfa_enroll(authorization: str | None = Header(default=None)):
    await admin_claims(authorization, require_aal2=False)
    token = authorization.split(" ", 1)[1].strip()
    return await _supabase_request("/auth/v1/factors", payload={"factor_type": "totp", "friendly_name": "Atlas Trading Admin / Google Authenticator"}, access_token=token)


@app.post("/api/admin/auth/mfa/challenge")
async def admin_mfa_challenge(req: MfaChallengeRequest, authorization: str | None = Header(default=None)):
    await admin_claims(authorization, require_aal2=False)
    token = authorization.split(" ", 1)[1].strip()
    return await _supabase_request(f"/auth/v1/factors/{req.factor_id}/challenge", payload={}, access_token=token)


@app.post("/api/admin/auth/mfa/verify")
async def admin_mfa_verify(req: MfaVerifyRequest, authorization: str | None = Header(default=None)):
    await admin_claims(authorization, require_aal2=False)
    token = authorization.split(" ", 1)[1].strip()
    result = await _supabase_request(f"/auth/v1/factors/{req.factor_id}/verify", payload={"challenge_id": req.challenge_id, "code": req.code}, access_token=token)
    return result


@app.post("/api/admin/custody/tron/sweeps/prepare")
async def admin_prepare_tron_sweep(req: dict, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    """Create a deterministic TRON USDT sweep intent for an external signer.

    This endpoint prepares accounting/audit state only. It never receives a private key,
    signs a transaction, or broadcasts a transaction. The signer boundary must be a
    dedicated custody/HSM/MPC service.
    """
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    if not isinstance(req, dict):
        raise HTTPException(422, "A JSON object body is required")
    try:
        raw_wallet_id = req.get("wallet_id")
        if isinstance(raw_wallet_id, bool):
            raise ValueError("wallet_id must be an integer")
        if isinstance(raw_wallet_id, int):
            wallet_id = raw_wallet_id
        elif isinstance(raw_wallet_id, str) and re.fullmatch(r"[0-9]+", raw_wallet_id.strip()):
            wallet_id = int(raw_wallet_id.strip())
        else:
            raise ValueError("wallet_id must be an integer")
        if wallet_id <= 0:
            raise ValueError("wallet_id must be a positive integer")
        amount = req.get("amount_usdt")
        if isinstance(amount, bool) or not Decimal(str(amount)).is_finite():
            raise ValueError("amount_usdt must be a finite number")
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise HTTPException(422, "wallet_id (integer) and a finite amount_usdt are required") from exc
    try:
        async with SessionLocal() as db:
            # Read owner identity first, then acquire locks in the global customer-cash
            # order: ledger -> wallet. Re-check wallet status/owner after locking it.
            candidate = (await db.execute(select(Wallet).where(
                Wallet.id == wallet_id, Wallet.currency == "USDT", Wallet.network == "TRON",
            ))).scalar_one_or_none()
            if not candidate or not candidate.deposit_address:
                raise HTTPException(404, "active TRON USDT wallet not found")
            await get_or_create_ledger(db, candidate.customer_id, "USDT")
            wallet = (await db.execute(select(Wallet).where(
                Wallet.id == wallet_id, Wallet.currency == "USDT", Wallet.network == "TRON",
                Wallet.status == "ACTIVE").with_for_update())).scalar_one_or_none()
            if not wallet or wallet.customer_id != candidate.customer_id or not wallet.deposit_address:
                raise HTTPException(404, "active TRON USDT wallet not found")
            balance = await customer_balance(db, wallet.customer_id, "USDT")
            if float(amount) < settings.usdt_tron_sweep_min_amount:
                raise HTTPException(400, "sweep amount is below configured minimum")
            # Sweeping only moves on-chain custody; it must not alter the customer liability ledger.
            base_intent = build_sweep_intent(wallet_id=wallet.id, source_address=wallet.deposit_address, amount_usdt=amount)
            active = (await db.execute(select(TronSweep).where(
                TronSweep.wallet_id == wallet.id,
                TronSweep.status.in_({"READY_FOR_SIGNER", "SUBMITTED", "REVIEW", "UNKNOWN"})
            ).with_for_update())).scalars().first()
            if active:
                if active.amount_raw == base_intent.raw_amount and active.treasury_address == base_intent.treasury_address:
                    # Retry of the sweep that is already in flight: return it (with its intent) instead of failing.
                    same = build_sweep_intent(wallet_id=wallet.id, source_address=active.source_address,
                                              amount_usdt=Decimal(active.amount_raw) / USDT_SCALE,
                                              treasury_address=active.treasury_address, idempotency_key=active.idempotency_key)
                    return {"status": active.status, "sweep_id": active.id, "idempotency_key": active.idempotency_key,
                            "custody_transfer_id": active.custody_transfer_id, "intent": serialize_sweep_intent(same)}
                raise HTTPException(409, "an in-flight sweep already exists for this deposit wallet")
            # The default key is a hash of (wallet, addresses, amount): without a sequence a later sweep of the same amount
            # would collide with an earlier, finished sweep and silently return it instead of preparing a new one.
            prior_sweeps = (await db.execute(select(func.count()).select_from(TronSweep).where(TronSweep.wallet_id == wallet.id))).scalar_one()
            intent_key = base_intent.idempotency_key if not prior_sweeps else hashlib.sha256(f"{base_intent.idempotency_key}:seq{int(prior_sweeps)}".encode()).hexdigest()
            intent = build_sweep_intent(wallet_id=wallet.id, source_address=wallet.deposit_address, amount_usdt=amount, idempotency_key=intent_key)
            existing = (await db.execute(select(TronSweep).where(TronSweep.idempotency_key == intent.idempotency_key).with_for_update())).scalar_one_or_none()
            if existing:
                return {"status": existing.status, "sweep_id": existing.id, "idempotency_key": existing.idempotency_key}
            transfer = await create_custody_transfer(
                db, customer_id=wallet.customer_id, currency="USDT",
                amount=amount, source_location=f"TRON:WALLET:{wallet.id}",
                destination_location=f"TRON:TREASURY:{intent.treasury_address}",
                idempotency_key=f"tron-sweep-transfer:{intent.idempotency_key}",
            )
            sweep = TronSweep(wallet_id=wallet.id, source_address=wallet.deposit_address,
                              treasury_address=intent.treasury_address, amount_raw=intent.raw_amount,
                              currency="USDT", contract_address=intent.contract,
                              idempotency_key=intent.idempotency_key, custody_transfer_id=transfer.id,
                              status="READY_FOR_SIGNER",
                              detail_json=json.dumps({"customer_id": wallet.customer_id, "available_ledger": balance["available"],
                                                      "custody_transfer_id": transfer.id,
                                                      "note": "custody movement only; customer liability unchanged"}, separators=(",", ":")))
            db.add(sweep)
            await db.commit()
            return {"status": sweep.status, "sweep_id": sweep.id, "custody_transfer_id": transfer.id, "intent": serialize_sweep_intent(intent)}
    except SweepError as exc:
        raise _safe_http_error(400, exc, "Unable to prepare the sweep request") from exc


@app.post("/api/admin/custody/tron/sweeps/{sweep_id}/record-broadcast")
async def admin_record_tron_sweep_broadcast(sweep_id: int, req: dict, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    """Record a signer/broadcaster result without exposing signing material to Atlas."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    if not isinstance(req, dict):
        raise HTTPException(422, "A JSON object body is required")
    txid = str(req.get("transaction_id") or "").strip()
    outcome = str(req.get("outcome") or "").strip().upper()
    if txid and not re.fullmatch(r"[0-9a-fA-F]{64}", txid):
        raise HTTPException(400, "transaction_id must be a 64-character hexadecimal TRON transaction hash")
    txid = txid.lower()
    if outcome not in {"", "TIMEOUT", "REJECTED"}:
        raise HTTPException(400, "unsupported broadcast outcome")
    if not txid and not outcome:
        raise HTTPException(400, "transaction_id or broadcast outcome is required")
    async with SessionLocal() as db:
        sweep = (await db.execute(select(TronSweep).where(TronSweep.id == sweep_id).with_for_update())).scalar_one_or_none()
        if not sweep:
            raise HTTPException(404, "sweep not found")
        terminal_sweep_states = {"SETTLED", "FAILED", "CANCELED", "CANCELLED"}
        if str(sweep.status or "").upper() in terminal_sweep_states:
            raise HTTPException(409, f"Sweep is {sweep.status}; terminal sweeps cannot be changed")
        if outcome == "TIMEOUT":
            if sweep.transaction_id or sweep.status != "READY_FOR_SIGNER":
                raise HTTPException(409, "Timeout can only be recorded before a transaction ID is known")
            sweep.status = "UNKNOWN"
            sweep.detail_json = json.dumps({**(json.loads(sweep.detail_json or "{}") or {}),
                                            "broadcast_outcome": "TIMEOUT",
                                            "reason": "signer response timed out; transaction identity unknown"}, separators=(",", ":"))
            if sweep.custody_transfer_id:
                await transition_custody_transfer(db, sweep.custody_transfer_id, status="UNKNOWN",
                                                  detail={"broadcast_outcome": "TIMEOUT"})
            await db.commit()
            return {"sweep_id": sweep.id, "status": sweep.status, "transaction_id": ""}
        if outcome == "REJECTED":
            if sweep.transaction_id or sweep.status != "READY_FOR_SIGNER":
                raise HTTPException(409, "A rejection cannot override a prior timeout or known transaction; reconcile it first")
            sweep.status = "FAILED"
            sweep.detail_json = json.dumps({**(json.loads(sweep.detail_json or "{}") or {}),
                                            "broadcast_outcome": "REJECTED"}, separators=(",", ":"))
            if sweep.custody_transfer_id:
                await transition_custody_transfer(db, sweep.custody_transfer_id, status="FAILED",
                                                  detail={"broadcast_outcome": "REJECTED"})
            await db.commit()
            return {"sweep_id": sweep.id, "status": sweep.status, "transaction_id": ""}
        stored_txid = str(sweep.transaction_id or "").strip().lower()
        if stored_txid and stored_txid != txid:
            raise HTTPException(409, "sweep already has a different transaction id")
        if sweep.status == "SUBMITTED" and stored_txid == txid:
            return {"sweep_id": sweep.id, "status": sweep.status, "transaction_id": txid, "idempotent": True}
        if sweep.status not in {"READY_FOR_SIGNER", "UNKNOWN", "SUBMITTED"}:
            raise HTTPException(409, f"Sweep is {sweep.status}; broadcast result cannot be recorded")
        duplicate = (await db.execute(select(TronSweep).where(
            func.lower(TronSweep.transaction_id) == txid,
            TronSweep.id != sweep.id
        ).with_for_update())).scalar_one_or_none()
        if duplicate:
            raise HTTPException(409, "transaction id is already assigned to another sweep")
        sweep.transaction_id = txid
        sweep.status = "SUBMITTED"
        sweep.submitted_at = datetime.now(timezone.utc)
        if sweep.custody_transfer_id:
            await transition_custody_transfer(db, sweep.custody_transfer_id, status="SUBMITTED",
                                              provider_reference=txid, detail={"transaction_id": txid})
        await db.commit()
        return {"sweep_id": sweep.id, "status": sweep.status, "transaction_id": sweep.transaction_id}


@app.post("/api/admin/custody/tron/sweeps/{sweep_id}/reconcile")
async def admin_reconcile_tron_sweep(sweep_id: int, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    """Reconcile a broadcast sweep against TRON solidified transaction + receipt evidence.

    A broadcast response is never treated as settlement. The signer remains outside Atlas.
    """
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    import httpx
    async with SessionLocal() as db:
        sweep = (await db.execute(select(TronSweep).where(TronSweep.id == sweep_id).with_for_update())).scalar_one_or_none()
        if not sweep:
            raise HTTPException(404, "sweep not found")
        if not sweep.transaction_id:
            raise HTTPException(409, "sweep has not been broadcast")
        txid = sweep.transaction_id
        try:
            headers = {"accept": "application/json"}
            if settings.usdt_trongrid_api_key:
                headers["TRON-PRO-API-KEY"] = settings.usdt_trongrid_api_key
            base = settings.usdt_trongrid_base_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                body_r = await client.post(f"{base}/walletsolidity/gettransactionbyid", json={"value": txid}, headers=headers)
                receipt_r = await client.post(f"{base}/walletsolidity/gettransactioninfobyid", json={"value": txid}, headers=headers)
            tx_body = body_r.json() if body_r.status_code == 200 else {}
            receipt = receipt_r.json() if receipt_r.status_code == 200 else {}
            result, evidence = classify_solidified_sweep(
                tx_body=tx_body, receipt=receipt, transaction_id=txid,
                source=sweep.source_address, treasury=sweep.treasury_address,
                contract=sweep.contract_address, expected_raw_amount=sweep.amount_raw)
            sweep.detail_json = json.dumps({**(json.loads(sweep.detail_json or "{}") or {}), "reconciliation": evidence}, separators=(",", ":"))
            if result == "SETTLED":
                sweep.status = "SETTLED"
                sweep.confirmed_at = datetime.now(timezone.utc)
                if sweep.custody_transfer_id:
                    await transition_custody_transfer(db, sweep.custody_transfer_id, status="CONFIRMED",
                                                      provider_reference=txid, detail=evidence)
            elif result == "FAILED":
                sweep.status = "FAILED"
                if sweep.custody_transfer_id:
                    await transition_custody_transfer(db, sweep.custody_transfer_id, status="FAILED",
                                                      provider_reference=txid, detail=evidence)
            elif result == "REVIEW":
                sweep.status = "REVIEW"
                if sweep.custody_transfer_id:
                    await transition_custody_transfer(db, sweep.custody_transfer_id, status="RECONCILIATION_REQUIRED",
                                                      provider_reference=txid, detail=evidence)
            elif result == "UNKNOWN":
                sweep.status = "UNKNOWN"
                if sweep.custody_transfer_id:
                    await transition_custody_transfer(db, sweep.custody_transfer_id, status="UNKNOWN",
                                                      provider_reference=txid, detail=evidence)
            await db.commit()
            if result == "UNKNOWN":
                raise HTTPException(503, "TRON transaction evidence is not yet available; reconcile again")
            return {"sweep_id": sweep.id, "status": sweep.status, "transaction_id": txid, "evidence": evidence}
        except httpx.HTTPError as exc:
            sweep.status = "UNKNOWN"
            if sweep.custody_transfer_id:
                await transition_custody_transfer(db, sweep.custody_transfer_id, status="UNKNOWN",
                                                  provider_reference=txid,
                                                  detail={"reason": "TRON reconciliation API unavailable"})
            await db.commit()
            raise _safe_http_error(503, exc, "TRON reconciliation is temporarily unavailable") from exc


@app.get("/api/admin/custody/tron/sweeps")
async def admin_list_tron_sweeps(authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None), status: str | None = None):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    async with SessionLocal() as db:
        stmt = select(TronSweep).order_by(desc(TronSweep.created_at)).limit(200)
        if status:
            stmt = stmt.where(TronSweep.status == status.upper())
        rows = (await db.execute(stmt)).scalars().all()
        return [{"id": r.id, "wallet_id": r.wallet_id, "amount_raw": r.amount_raw, "currency": r.currency,
                 "status": r.status, "transaction_id": r.transaction_id, "idempotency_key": r.idempotency_key,
                 "created_at": r.created_at.isoformat() if r.created_at else None,
                 "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
                 "confirmed_at": r.confirmed_at.isoformat() if r.confirmed_at else None} for r in rows]


@app.get("/api/admin/ledger/invariants")
async def admin_ledger_invariants(authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    """Read-only ledger self-consistency proof; opens a CRITICAL incident if the books disagree."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    from .customer_funds import ledger_invariant_report
    async with SessionLocal() as db:
        report = await ledger_invariant_report(db)
        await db.commit()
    return report


@app.get("/api/admin/custody/reconciliation")
async def admin_custody_reconciliation(authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    """Show customer-liability ledger and the configured TRON treasury balance.

    This endpoint is monitoring-only. It never credits a customer from the chain and never
    initiates a sweep. Customer credits originate only from confirmed, idempotent deposit events.
    """
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    import httpx
    async with SessionLocal() as db:
        rows = (await db.execute(select(CustomerLedgerAccount).where(CustomerLedgerAccount.currency == "USDT"))).scalars().all()
        # Numeric(38, 6) account balances can exceed Decimal's default 28-digit context.
        # Preserve the full stored precision through each liability aggregation.
        with localcontext() as decimal_context:
            decimal_context.prec = 60
            liability_available = sum((Decimal(str(r.available or 0)) for r in rows), Decimal("0"))
            liability_trading_reserved = sum((Decimal(str(r.trading_reserved or 0)) for r in rows), Decimal("0"))
            liability_withdrawal_reserved = sum((Decimal(str(r.withdrawal_reserved or 0)) for r in rows), Decimal("0"))
            customer_liabilities = liability_available + liability_trading_reserved + liability_withdrawal_reserved
        virtual_wallets = (await db.execute(select(Wallet).where(Wallet.currency == "USDT", Wallet.network == "TRON", Wallet.status == "ACTIVE"))).scalars().all()
    treasury_balance: Decimal | None = None
    virtual_wallet_balances: dict[str, Decimal] = {}
    chain_error = ""
    if settings.usdt_trongrid_api_key and settings.usdt_tron_treasury_address:
        try:
            headers = {"accept": "application/json", "TRON-PRO-API-KEY": settings.usdt_trongrid_api_key}
            base = settings.usdt_trongrid_base_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                addresses = [settings.usdt_tron_treasury_address] + [w.deposit_address for w in virtual_wallets if w.deposit_address]
                for address in addresses:
                    response = await client.get(f"{base}/v1/accounts/{address}/trc20/balance",
                                                params={"contract_address": settings.usdt_tron_usdt_contract}, headers=headers)
                    response.raise_for_status()
                    body = response.json()
                    if not isinstance(body, dict):
                        raise ValueError("TRON provider returned a malformed JSON balance response")
                    balance = parse_tron_usdt_balance(body.get("data"), settings.usdt_tron_usdt_contract)
                    if address == settings.usdt_tron_treasury_address:
                        treasury_balance = balance
                    else:
                        virtual_wallet_balances[address] = balance
        except Exception as exc:
            # Return REVIEW with no coverage value when provider evidence is unreliable.
            chain_error = f"{type(exc).__name__}: TRON USDT balance verification failed"
    with localcontext() as decimal_context:
        decimal_context.prec = 60
        virtual_wallet_total = sum(virtual_wallet_balances.values(), Decimal("0"))
        custody_onchain = (
            (treasury_balance or Decimal("0")) + virtual_wallet_total
            if not chain_error else None
        )
        coverage_gap = None if custody_onchain is None else custody_onchain - customer_liabilities
    return {
        "asset": "USDT", "network": "TRON", "treasury_address": settings.usdt_tron_treasury_address,
        "customer_liabilities": {"available": liability_available, "trading_reserved": liability_trading_reserved,
                                  "withdrawal_reserved": liability_withdrawal_reserved, "total": customer_liabilities},
        "active_virtual_deposit_addresses": len(virtual_wallets),
        "treasury_onchain_balance": treasury_balance,
        "virtual_wallet_onchain_balance": virtual_wallet_total,
        "custody_onchain_balance": custody_onchain,
        "coverage_gap": coverage_gap,
        "status": "OK" if coverage_gap is not None and coverage_gap >= Decimal("-0.000001") else "REVIEW",
        "chain_error": chain_error,
    }

@app.get("/api/admin/security/roles")
async def admin_list_roles(authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "ADMINISTRATOR")
    async with SessionLocal() as db:
        rows = (await db.execute(select(AdminRole).order_by(AdminRole.auth_user_id, AdminRole.role))).scalars().all()
        return [{"id": r.id, "auth_user_id": r.auth_user_id, "role": r.role, "active": r.active, "created_at": r.created_at.isoformat() if r.created_at else None} for r in rows]


@app.get("/api/admin/security/audit/verify")
async def admin_verify_audit_chain(authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None), limit: int = 5000):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "ADMINISTRATOR", "COMPLIANCE")
    import hashlib
    async with SessionLocal() as db:
        rows = (await db.execute(select(AuditLog).order_by(AuditLog.id.asc()).limit(max(1, min(20000, int(limit)))))).scalars().all()
    previous = ""
    checked = 0
    for row in rows:
        payload = json.dumps({"event": row.event, "detail": json_loads(row.detail), "actor_id": row.actor_id, "created_at": row.created_at.isoformat() if row.created_at else None, "previous_hash": previous}, sort_keys=True, separators=(",", ":"), default=str)
        expected = hashlib.sha256(payload.encode()).hexdigest()
        if row.previous_hash != previous or row.event_hash != expected:
            return {"ok": False, "checked": checked, "broken_at_id": row.id}
        previous = row.event_hash
        checked += 1
    return {"ok": True, "checked": checked, "head_hash": previous}


@app.post("/api/admin/security/roles")
async def admin_set_role(req: dict, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "ADMINISTRATOR")
    if not isinstance(req, dict):
        raise HTTPException(422, "A JSON object body is required")
    uid = str(req.get("auth_user_id") or "").strip()
    role = str(req.get("role") or "").strip().upper()
    active = req.get("active", True)
    if not isinstance(active, bool):
        raise HTTPException(400, "active must be a JSON boolean (true or false)")
    if not uid or role not in ROLES:
        raise HTTPException(400, "auth_user_id and a valid role are required")
    row = await upsert_role(uid, role, active)
    await _audit("ADMIN_ROLE_CHANGED", {"target_user_id": uid, "role": role, "active": active})
    return {"id": row.id, "auth_user_id": row.auth_user_id, "role": row.role, "active": row.active}


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", {"settings": settings})










@app.post("/api/auth/signup")
async def customer_signup(req: CustomerCredentials):
    payload={"email": req.email, "password": req.password}
    result = await _supabase_request("/auth/v1/signup", payload=payload)
    # Referral attribution is completed when the authenticated customer profile is first created.
    if req.referral_code:
        result["referral_code"] = req.referral_code.strip().upper()
    return result


@app.post("/api/auth/login")
async def customer_login(req: CustomerCredentials):
    return await _supabase_request("/auth/v1/token?grant_type=password", payload={"email": req.email, "password": req.password})


@app.get("/api/auth/mfa/status")
async def customer_mfa_status(authorization: str | None = Header(default=None)):
    state = await _customer_mfa_state(authorization)
    return {"enabled": state["enabled"], "aal": state["aal"], "factor_count": state["factor_count"], "factor_ids": state["factor_ids"]}


@app.post("/api/auth/mfa/enroll")
async def customer_mfa_enroll(authorization: str | None = Header(default=None)):
    await customer_claims(authorization, require_aal2=False)
    token = authorization.split(" ", 1)[1].strip() if authorization else ""
    return await _supabase_request("/auth/v1/factors", payload={"factor_type": "totp", "friendly_name": "Atlas Trading / Google Authenticator"}, access_token=token)






@app.post("/api/auth/mfa/challenge")
async def customer_mfa_challenge(req: MfaChallengeRequest, authorization: str | None = Header(default=None)):
    await customer_claims(authorization, require_aal2=False)
    token = _bearer_token(authorization)
    factor_ids = await _customer_mfa_factor_ids(authorization)
    if req.factor_id not in factor_ids:
        raise HTTPException(403, "Invalid authenticator factor")
    return await _supabase_request(f"/auth/v1/factors/{req.factor_id}/challenge", payload={}, access_token=token)


@app.post("/api/auth/mfa/verify")
async def customer_mfa_verify(req: MfaVerifyRequest, authorization: str | None = Header(default=None)):
    await customer_claims(authorization, require_aal2=False)
    token = _bearer_token(authorization)
    factor_ids = await _customer_mfa_factor_ids(authorization)
    if req.factor_id not in factor_ids:
        raise HTTPException(403, "Invalid authenticator factor")
    return await _supabase_request(f"/auth/v1/factors/{req.factor_id}/verify", payload={"challenge_id": req.challenge_id, "code": req.code}, access_token=token)


def _otp_contact(user: dict, requested_email: str | None, requested_phone: str | None) -> tuple[str, str]:
    user_email = str(user.get("email") or "").strip().lower()
    user_phone = str(user.get("phone") or "").strip()
    supplied_email = str(requested_email or "").strip().lower()
    supplied_phone = str(requested_phone or "").strip()
    if supplied_email and supplied_phone:
        raise HTTPException(422, "Provide exactly one OTP contact")
    if supplied_email:
        if not user_email or not _constant_time_text_equal(supplied_email, user_email):
            raise HTTPException(403, "OTP contact does not match the signed-in account")
        if not user.get("email_confirmed_at"):
            raise HTTPException(403, "The account email must be verified before withdrawal OTP can be used")
        return "email", user_email
    if supplied_phone:
        if not user_phone or not _constant_time_text_equal(supplied_phone, user_phone):
            raise HTTPException(403, "OTP contact does not match the signed-in account")
        if not user.get("phone_confirmed_at"):
            raise HTTPException(403, "The account phone must be verified before withdrawal OTP can be used")
        return "sms", user_phone
    if user_email and user.get("email_confirmed_at"):
        return "email", user_email
    if user_phone and user.get("phone_confirmed_at"):
        return "sms", user_phone
    raise HTTPException(422, "No verified email or phone contact is available for this account")


def _otp_intent_token(uid: str, purpose: str, contact_hash: str, destination_fingerprint_value: str, proposal_digest_value: str) -> tuple[str, str, int]:
    token, jti, exp = _stepup_token(uid, purpose="otp_intent", destination_fingerprint=destination_fingerprint_value, proposal_digest_value=proposal_digest_value)
    # Contact identity is bound server-side in WithdrawalOtpIntent; the signed token carries only the jti and exact withdrawal digest.
    return token, jti, exp


@app.post("/api/auth/otp/send")
async def customer_otp_send(req: OtpSendRequest, authorization: str | None = Header(default=None)):
    purpose = req.purpose
    if purpose in {"withdrawal", "destination_verification"}:
        claims = await customer_claims(authorization)
        access_token = _bearer_token(authorization)
        user = await _supabase_user(access_token)
        user_id = str(claims.get("sub") or "")
        contact_type, contact = _otp_contact(user, req.email, req.phone)
        if req.network.upper() != "TRON":
            raise HTTPException(422, "Withdrawal verification currently supports TRON only")
        if not req.destination or not _tron_base58check_valid(req.destination.strip()):
            raise HTTPException(422, "A valid TRON destination is required")
        if purpose == "withdrawal" and req.amount is None:
            raise HTTPException(422, "Withdrawal OTP requires the withdrawal amount")
        async with SessionLocal() as db:
            profile = (await db.execute(select(CustomerProfile).where(CustomerProfile.auth_user_id == user_id))).scalar_one_or_none()
            if not profile:
                raise HTTPException(404, "Customer profile not found")
            fp = destination_fingerprint(req.destination.strip(), "USDT", req.network.upper())
            digest = proposal_digest(
                request_id="STEPUP", amount=req.amount or 0, currency="USDT",
                destination=req.destination.strip(), tag=req.destination_tag or "", network=req.network.upper(), provider=settings.payout_provider,
            )
            intent_token, jti, exp = _otp_intent_token(user_id, purpose, hashlib.sha256(contact.encode()).hexdigest(), fp, digest if purpose == "withdrawal" else "")
            db.add(WithdrawalOtpIntent(
                jti=jti, auth_user_id=user_id, purpose=purpose,
                contact_hash=hashlib.sha256(contact.encode()).hexdigest(),
                destination_fingerprint=fp if purpose in {"withdrawal", "destination_verification"} else "",
                proposal_digest=digest if purpose == "withdrawal" else "",
                expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
            ))
            await db.commit()
        contact_key = hashlib.sha256((purpose + ":" + contact).encode()).hexdigest()
        allowed_contact, _ = await allow_rate_limit(f"otp:contact:{contact_key}", max(1, settings.otp_rate_limit_per_minute))
        if not allowed_contact:
            raise HTTPException(429, "Verification code rate limit exceeded")
        try:
            result = await _supabase_request(
                "/auth/v1/otp",
                payload={contact_type: contact, "create_user": False},
            )
            if isinstance(result, dict):
                provider_error = result.get("error") or result.get("error_code")
                if provider_error:
                    raise HTTPException(502, "Verification code provider rejected the request")
        except HTTPException:
            async with SessionLocal() as db:
                row = (await db.execute(select(WithdrawalOtpIntent).where(WithdrawalOtpIntent.jti == jti))).scalar_one_or_none()
                if row and not row.consumed_at:
                    row.consumed_at = datetime.now(timezone.utc)
                    await db.commit()
            raise
        return {"ok": True, "purpose": purpose, "otp_intent": intent_token, "expires_in": settings.withdrawal_step_up_minutes * 60, "contact_type": contact_type, "message": "Verification code sent."}

    if bool(req.email) == bool(req.phone):
        raise HTTPException(422, "Provide exactly one of email or phone")
    contact_type = "email" if req.email else "phone"
    contact = req.email.strip().lower() if req.email else req.phone.strip()
    await _supabase_request("/auth/v1/otp", payload={contact_type: contact, "create_user": bool(req.create_user)})
    return {"ok": True, "purpose": "login", "contact_type": contact_type, "message": "Verification code sent."}


@app.post("/api/auth/otp/verify")
async def customer_otp_verify(req: OtpVerifyRequest, authorization: str | None = Header(default=None)):
    if req.purpose == "login":
        if bool(req.email) == bool(req.phone):
            raise HTTPException(422, "Provide exactly one of email or phone")
        verify_type = "email" if req.email else "sms"
        contact = req.email.strip().lower() if req.email else req.phone.strip()
        result = await _supabase_request(
            "/auth/v1/verify",
            payload={"type": verify_type, verify_type if verify_type == "email" else "phone": contact, "token": req.token},
        )
        return result

    claims = await customer_claims(authorization)
    uid = str(claims.get("sub") or "")
    if not req.otp_intent_token:
        raise HTTPException(422, "OTP intent is required")
    access_token = _bearer_token(authorization)
    user = await _supabase_user(access_token)
    verify_type, contact = _otp_contact(user, req.email, req.phone)
    if req.network.upper() != "TRON" or not req.destination or not _tron_base58check_valid(req.destination.strip()):
        raise HTTPException(422, "A valid TRON destination is required")
    fp = destination_fingerprint(req.destination.strip(), "USDT", req.network.upper())
    expected_digest = proposal_digest(
        request_id="STEPUP", amount=req.amount or 0, currency="USDT",
        destination=req.destination.strip(), tag=req.destination_tag or "", network=req.network.upper(), provider=settings.payout_provider,
    ) if req.purpose == "withdrawal" else ""
    probe = _parse_stepup_token(req.otp_intent_token, uid, purpose="otp_intent", destination_fingerprint=fp, proposal_digest_value=expected_digest)
    if not probe:
        raise HTTPException(401, "OTP verification session has expired or is invalid")
    jti, _, _ = probe
    async with SessionLocal() as db:
        intent = (await db.execute(select(WithdrawalOtpIntent).where(WithdrawalOtpIntent.jti == jti, WithdrawalOtpIntent.auth_user_id == uid).with_for_update())).scalar_one_or_none()
        if not intent or intent.consumed_at or intent.expires_at < datetime.now(timezone.utc):
            raise HTTPException(401, "OTP verification session has expired or is invalid")
        if not _constant_time_text_equal(intent.contact_hash, hashlib.sha256(contact.encode()).hexdigest()):
            raise HTTPException(403, "OTP contact does not match the issued verification")
        if not _constant_time_text_equal(str(intent.destination_fingerprint), fp) or (intent.purpose == "withdrawal" and not _constant_time_text_equal(str(intent.proposal_digest), expected_digest)):
            raise HTTPException(409, "Withdrawal details do not match the OTP verification request")
        # Verify the actual Supabase OTP before minting any local privilege.
        await _supabase_request(
            "/auth/v1/verify",
            payload={"type": verify_type, verify_type if verify_type == "email" else "phone": contact, "token": req.token},
        )
        intent.consumed_at = datetime.now(timezone.utc)
        if intent.purpose == "destination_verification":
            profile = (await db.execute(select(CustomerProfile).where(CustomerProfile.auth_user_id == uid))).scalar_one_or_none()
            if not profile:
                raise HTTPException(404, "Customer profile not found")
            await verify_destination(db, customer_id=profile.id, fingerprint=fp)
            await db.commit()
            await _audit("WITHDRAWAL_DESTINATION_VERIFIED", {"customer_id": profile.id, "fingerprint": fp})
            return {"ok": True, "purpose": "destination_verification", "destination_verified": True, "fingerprint": fp}
        token, token_jti, exp = _stepup_token(uid, "withdrawal", fp, expected_digest)
        db.add(WithdrawalStepUpToken(
            token_hash=hashlib.sha256(token.encode()).hexdigest(), jti=token_jti, auth_user_id=uid,
            purpose="withdrawal", destination_fingerprint=fp, proposal_digest=expected_digest,
            expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
        ))
        await db.commit()
    return {"ok": True, "purpose": "withdrawal", "step_up_token": token, "proposal_digest": expected_digest, "expires_in": settings.withdrawal_step_up_minutes * 60}


def _is_valid_password_reset_email(email: str) -> bool:
    """Accept a bounded dot-atom mailbox with a valid fully qualified domain."""
    if not isinstance(email, str) or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    if (
        not local
        or len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or not re.fullmatch(
            r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*",
            local,
        )
        or not domain
    ):
        return False
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if len(domain) > 253:
        return False
    labels = domain.split(".")
    if len(labels) < 2 or len(labels[-1]) < 2:
        return False
    return all(
        1 <= len(label) <= 63
        and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
        for label in labels
    )


@app.post("/api/auth/password-reset")
async def customer_password_reset(req: dict):
    if not isinstance(req, dict):
        raise HTTPException(422, "A JSON object body is required")
    email = str(req.get("email") or "").strip()
    if not email:
        raise HTTPException(422, "Email is required")
    if not _is_valid_password_reset_email(email):
        raise HTTPException(422, "A valid email address is required")
    key = hashlib.sha256(email.lower().encode()).hexdigest()
    allowed, _ = await allow_rate_limit(f"password-reset:contact:{key}", max(1, settings.auth_rate_limit_per_minute))
    if not allowed:
        raise HTTPException(429, "Password reset rate limit exceeded")
    return await _supabase_request("/auth/v1/recover", payload={"email": email})


@app.post("/api/auth/logout")
async def customer_logout(authorization: str | None = Header(default=None)):
    # The Android client also clears its local bearer token. Server-side revocation is best-effort.
    if authorization:
        try:
            await _supabase_request("/auth/v1/logout", method="POST", access_token=authorization.split(" ", 1)[-1])
        except Exception:
            logging.getLogger(__name__).warning("supabase_logout_failed (token expires on its own)", exc_info=True)
    return {"ok": True}


@app.get("/api/plans")
async def public_plans():
    return [{"code":k, **v} for k,v in PLAN_DEFINITIONS.items()]


@app.get("/api/customer/billing")
async def customer_billing(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        sub = await _get_active_subscription(db, profile.id)
        plan = PLAN_DEFINITIONS.get(sub.plan_code if sub else "free", PLAN_DEFINITIONS["free"])
        code = (await db.execute(select(ReferralCode).where(ReferralCode.customer_id == profile.id))).scalar_one_or_none()
        referrals = (await db.execute(select(Referral).where(Referral.referrer_customer_id == profile.id))).scalars().all()
        commissions = (await db.execute(select(func.coalesce(func.sum(ReferralCommission.commission_amount), 0.0)).where(ReferralCommission.referral_customer_id == profile.id, ReferralCommission.status.in_(["PENDING","ELIGIBLE"])))).scalar_one()
        return {"plan": {"code": sub.plan_code if sub else "free", **plan}, "subscription": {"status": sub.status if sub else "active", "interval": sub.billing_interval if sub else "monthly", "period_end": sub.current_period_end.isoformat() if sub else None, "cancel_at_period_end": bool(sub.cancel_at_period_end) if sub else False}, "referral": {"code": code.code if code else None, "referred_count": len(referrals), "pending_commissions": float(commissions or 0)}}


@app.post("/api/customer/referral/code")
async def customer_referral_code(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        existing=(await db.execute(select(ReferralCode).where(ReferralCode.customer_id==profile.id))).scalar_one_or_none()
        if existing:
            return {"code":existing.code}
        code=f"ATLAS-{hashlib.sha256(f'{profile.auth_user_id}:{profile.id}'.encode()).hexdigest()[:10].upper()}"
        row=ReferralCode(customer_id=profile.id, code=code)
        db.add(row); await db.commit()
        return {"code":code}


@app.post("/api/customer/referral/claim")
async def customer_claim_referral(req: ReferralCodeRequest, authorization: str | None = Header(default=None)):
    code=(req.code or "").strip().upper()
    if not code: raise HTTPException(422,"Referral code is required")
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        existing=(await db.execute(select(Referral).where(Referral.referred_customer_id==profile.id))).scalar_one_or_none()
        if existing: return {"ok":True,"status":existing.status,"code":existing.referral_code}
        rc=(await db.execute(select(ReferralCode).where(ReferralCode.code==code,ReferralCode.active==True))).scalar_one_or_none()
        if not rc or rc.customer_id==profile.id: raise HTTPException(409,"Referral code is invalid")
        row=Referral(referral_code=code,referrer_customer_id=rc.customer_id,referred_customer_id=profile.id,status="PENDING")
        db.add(row); await db.commit(); return {"ok":True,"status":"PENDING","code":code}


@app.get("/api/customer/referrals")
async def customer_referrals(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        rows=(await db.execute(select(Referral).where(Referral.referrer_customer_id==profile.id).order_by(desc(Referral.created_at)))).scalars().all()
        comm=(await db.execute(select(ReferralCommission).where(ReferralCommission.referral_customer_id==profile.id).order_by(desc(ReferralCommission.created_at)).limit(100))).scalars().all()
        return {"referrals":[{"id":r.id,"code":r.referral_code,"status":r.status,"created_at":r.created_at.isoformat(),"qualified_at":r.qualified_at.isoformat() if r.qualified_at else None} for r in rows],"commissions":[{"amount":c.commission_amount,"status":c.status,"eligible_at":c.eligible_at.isoformat(),"paid_at":c.paid_at.isoformat() if c.paid_at else None} for c in comm]}


@app.post("/api/admin/billing/cost")
async def admin_billing_cost(req: CostEventRequest, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "FINANCE")
    async with SessionLocal() as db:
        row=CostLedger(customer_id=req.customer_id,category=req.category,provider=req.provider,amount=req.amount,currency=req.currency.upper(),reference=req.reference)
        db.add(row); await db.commit()
        return {"ok":True,"id":row.id}


@app.post("/api/admin/billing/revenue")
async def admin_billing_revenue(req: RevenueEventRequest, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "FINANCE")
    async with SessionLocal() as db:
        existing=(await db.execute(select(RevenueLedger).where(RevenueLedger.provider==req.provider,RevenueLedger.provider_reference==req.provider_reference))).scalar_one_or_none()
        if existing: return {"ok":True,"id":existing.id,"duplicate":True}
        row=RevenueLedger(customer_id=req.customer_id,subscription_id=req.subscription_id,provider=req.provider,provider_reference=req.provider_reference,gross_amount=req.gross_amount,refunds=req.refunds,net_amount=max(0,req.gross_amount-req.refunds),currency=req.currency.upper())
        db.add(row); await db.commit()
        return {"ok":True,"id":row.id}


@app.get("/api/admin/billing/margin")
async def admin_billing_margin(months: int = 1, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "FINANCE")
    months=max(1,min(months,24)); cutoff=datetime.now(timezone.utc)-timedelta(days=31*months)
    async with SessionLocal() as db:
        revenue=float((await db.execute(select(func.coalesce(func.sum(RevenueLedger.net_amount),0.0)).where(RevenueLedger.created_at>=cutoff))).scalar_one() or 0)
        costs=float((await db.execute(select(func.coalesce(func.sum(CostLedger.amount),0.0)).where(CostLedger.created_at>=cutoff))).scalar_one() or 0)
        commissions=float((await db.execute(select(func.coalesce(func.sum(ReferralCommission.commission_amount),0.0)).where(ReferralCommission.created_at>=cutoff))).scalar_one() or 0)
        contribution=revenue-costs-commissions
        margin=(contribution/revenue*100) if revenue else 0.0
        active=int((await db.execute(select(func.count(Subscription.id)).where(Subscription.status.in_(["trialing","active","past_due"]),Subscription.plan_code!="free"))).scalar_one() or 0)
        return {"period_days":31*months,"gross_subscription_revenue":revenue,"operating_costs":costs,"referral_commissions":commissions,"contribution_profit":contribution,"contribution_margin_pct":margin,"active_paying_customers":active}


@app.get("/api/customer/me")
async def customer_me(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        # This endpoint is a read-only identity summary. It may show the verified
        # user's own Auth PII while the account is quarantined for manual legacy
        # identity review; all trading/ledger endpoints retain the default denial.
        profile, claims = await get_customer(
            authorization, db, allow_identity_review_summary=True
        )
        sub = await _get_active_subscription(db, profile.id)
        await db.commit()
        return {"id": profile.id, "auth_user_id": profile.auth_user_id,
                "email": getattr(profile, "auth_identity_email", "") or profile.email,
                "display_name": profile.display_name, "status": (
                    "PENDING_IDENTITY_REVIEW"
                    if str(profile.status or "").upper() == "PENDING_IDENTITY_REVIEW"
                    else ("ACTIVE" if str(profile.status or "").upper() == "PENDING_IDENTITY_REVIEW" else profile.status)
                ),
                "identity_review_required": bool(getattr(profile, "identity_review_required", False)),
                "plan": sub.plan_code if sub else "free", "subscription_status": sub.status if sub else "active"}


@app.get("/api/customer/wallets")
async def customer_wallets(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        rows = (await db.execute(select(Wallet).where(Wallet.customer_id == profile.id).order_by(Wallet.currency))).scalars().all()
        await db.commit()
        out = []
        for w in rows:
            bal = customer_balance_api(await customer_balance(db, profile.id, w.currency))
            out.append({"id": w.id, "currency": w.currency, "wallet_type": w.wallet_type,
                 "available_balance": bal["available"], "locked_balance": bal["locked"],
                 "trading_reserved": bal["trading_reserved"], "withdrawal_reserved": bal["withdrawal_reserved"],
                 "available_balance_exact": bal["available_exact"], "locked_balance_exact": bal["locked_exact"],
                 "trading_reserved_exact": bal["trading_reserved_exact"],
                 "withdrawal_reserved_exact": bal["withdrawal_reserved_exact"],
                 "available_minor_units": bal["available_minor_units"],
                 "locked_minor_units": bal["locked_minor_units"],
                 "minor_units_scale": bal["minor_units_scale"],
                 "status": w.status, "network": w.network, "deposit_address": w.deposit_address,
                 "token_contract": w.token_contract, "derivation_path": w.derivation_path, "created_at": w.created_at.isoformat()})
        return out


@app.get("/api/customer/usdt/deposit")
async def customer_usdt_deposit(authorization: str | None = Header(default=None)):
    if not settings.usdt_tron_enabled:
        raise HTTPException(503, "USDT TRON deposits are not enabled")
    if not settings.usdt_tron_account_xpub or not validate_tron_account_xpub(settings.usdt_tron_account_xpub):
        raise HTTPException(503, "USDT public wallet derivation is not configured correctly")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        # There is one wallet row per customer/currency. Reuse a pre-existing USDT
        # wallet created by a funding provider instead of querying only TRON and
        # attempting a second USDT row (which would violate uq_wallet_customer_currency).
        wallet = (await db.execute(select(Wallet).where(
            Wallet.customer_id == profile.id, Wallet.currency == "USDT"
        ).with_for_update())).scalar_one_or_none()
        if wallet and wallet.network not in ("", "TRON"):
            raise HTTPException(409, "The customer USDT wallet is assigned to a different network")
        if not wallet or not wallet.deposit_address or wallet.network != "TRON":
            address = derive_usdt_tron_address_from_xpub(settings.usdt_tron_account_xpub, profile.id)
            standard_path = f"m/44'/195'/0'/0/{profile.id}"
            if wallet:
                wallet.wallet_type = "TRADING"
                wallet.network = "TRON"
                wallet.deposit_address = address
                wallet.token_contract = settings.usdt_tron_usdt_contract
                wallet.derivation_path = standard_path
                wallet.status = "ACTIVE"
            else:
                wallet = Wallet(customer_id=profile.id, currency="USDT", wallet_type="TRADING",
                                network="TRON", deposit_address=address,
                                token_contract=settings.usdt_tron_usdt_contract,
                                derivation_path=standard_path, status="ACTIVE")
                db.add(wallet)
                await db.flush()
            await db.commit()
        elif not wallet.derivation_path:
            # Legacy wallet address is already the source of truth. The API deliberately
            # cannot reconstruct legacy private-key derivation because no master seed is
            # present in the runtime. Record the legacy path only through an offline
            # custody-recovery procedure. Deposits remain usable because the on-file
            # address itself is sufficient for scanning/crediting.
            wallet.derivation_path = "LEGACY_OFFLINE_RECOVERY_REQUIRED"
            await db.commit()
        balance = customer_balance_api(await customer_balance(db, profile.id, "USDT"))
        if settings.usdt_tron_shared_deposit_mode:
            return {"currency": "USDT", "network": "TRON", "standard": "TRC-20",
                    "deposit_address": settings.usdt_tron_treasury_address,
                    "token_contract": settings.usdt_tron_usdt_contract,
                    "balance": balance["available"], "balance_exact": balance["available_exact"],
                    "balance_minor_units": balance["available_minor_units"], "minor_units_scale": balance["minor_units_scale"],
                    "credit_mode": "MANUAL_REVIEW",
                    "warning": "Shared-address deposits cannot be auto-attributed safely on TRC-20. Do not rely on amount matching; submit the transaction hash for review."}
        return {"currency": "USDT", "network": "TRON", "standard": "TRC-20",
                "deposit_address": wallet.deposit_address,
                "token_contract": wallet.token_contract,
                "treasury_address": settings.usdt_tron_treasury_address,
                "balance": balance["available"], "balance_exact": balance["available_exact"],
                "balance_minor_units": balance["available_minor_units"], "minor_units_scale": balance["minor_units_scale"],
                "credit_mode": "AUTOMATIC",
                "warning": "Send only USDT on TRON (TRC-20) to this customer-specific virtual deposit address. Funds are swept to the Atlas treasury wallet after confirmation."}


@app.get("/api/customer/ledger")
async def customer_ledger(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        balance = customer_balance_api(await customer_balance(db, profile.id, "USDT"))
        entries = await ledger_statement(db, profile.id, "USDT", 100)
        return {"currency": "USDT", "balance": balance, "entries": entries}


_LEDGER_EXPORT_MAX_ROWS = 100_000
_LEDGER_EXPORT_MAX_BYTES = 64 * 1024 * 1024
_LEDGER_EXPORT_MAX_CONCURRENT = 2
_LEDGER_EXPORT_SEMAPHORE = asyncio.Semaphore(_LEDGER_EXPORT_MAX_CONCURRENT)


@app.get("/api/customer/ledger/export.csv")
async def customer_ledger_export_csv(authorization: str | None = Header(default=None)):
    """Build a complete bounded CSV from short, keyset-paginated read sessions."""
    import csv
    import tempfile

    # Authentication/profile creation uses the normal transaction isolation. The
    # export ceiling is captured separately; row and byte caps bound resource use.
    async with SessionLocal() as auth_db:
        profile, _ = await get_customer(authorization, auth_db)
        customer_id = int(profile.id)
        # get_customer may create the first profile and subscription. Persist those
        # identity records before the independent export-bounds session starts.
        await auth_db.commit()

    async with SessionLocal() as bounds_db:
        row_count, max_journal_id = await ledger_statement_export_bounds(
            bounds_db, customer_id, "USDT"
        )

    if row_count > _LEDGER_EXPORT_MAX_ROWS:
        raise HTTPException(
            413,
            f"Ledger export exceeds the {_LEDGER_EXPORT_MAX_ROWS}-row limit; request a narrower statement",
        )

    # Bound active spool files per worker and fail fast rather than accumulating
    # disk usage under concurrent export requests.
    try:
        await asyncio.wait_for(
            _LEDGER_EXPORT_SEMAPHORE.acquire(),
            timeout=2.0,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(429, "Too many concurrent ledger exports; retry shortly") from exc

    output = None
    cleaned = False

    def cleanup_export_resources() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        try:
            if output is not None:
                output.close()
        finally:
            _LEDGER_EXPORT_SEMAPHORE.release()
    try:
        # The spool keeps a small prefix in RAM and has a hard total-size ceiling.
        output = tempfile.SpooledTemporaryFile(
            max_size=1_048_576,
            mode="w+",
            encoding="utf-8",
            newline="",
        )
        writer = csv.writer(output)
        writer.writerow([
            "created_at", "journal_id", "entry_type", "currency",
            "reference_type", "reference_id", "account_code", "debit", "credit",
        ])
        if output.tell() > _LEDGER_EXPORT_MAX_BYTES:
            raise HTTPException(413, "Ledger export exceeds the 64 MiB response limit")

        written = 0
        cursor_journal_id = None
        cursor_line_no = None
        page_size = 1000
        while written < row_count:
            async with SessionLocal() as page_db:
                entries = await ledger_statement(
                    page_db,
                    customer_id,
                    "USDT",
                    limit=page_size,
                    cursor_journal_id=cursor_journal_id,
                    cursor_line_no=cursor_line_no,
                    max_journal_id=max_journal_id,
                )
            if not entries or written + len(entries) > row_count:
                raise RuntimeError("customer ledger changed during export; refusing to return a partial CSV")
            writer.writerows([
                [
                    entry.get("created_at", ""),
                    entry.get("journal_id", ""),
                    entry.get("entry_type", ""),
                    "USDT",
                    entry.get("reference_type", ""),
                    entry.get("reference_id", ""),
                    entry.get("account_code", ""),
                    entry.get("debit", ""),
                    entry.get("credit", ""),
                ]
                for entry in entries
            ])
            if output.tell() > _LEDGER_EXPORT_MAX_BYTES:
                raise HTTPException(413, "Ledger export exceeds the 64 MiB response limit")
            last_entry = entries[-1]
            cursor_journal_id = int(last_entry["journal_id"])
            cursor_line_no = int(last_entry["line_no"])
            written += len(entries)

        async with SessionLocal() as verify_db:
            verified_count, _ = await ledger_statement_export_bounds(
                verify_db,
                customer_id,
                "USDT",
                max_journal_id=max_journal_id,
            )
        if verified_count != row_count or written != row_count:
            raise RuntimeError("customer ledger changed during export; refusing to return a partial CSV")
    except BaseException:
        cleanup_export_resources()
        raise

    output.seek(0)

    async def stream_spooled_file():
        try:
            while True:
                # Keep file I/O off the event loop while ensuring generator cleanup,
                # including semaphore release, runs back on the event-loop thread.
                chunk = await asyncio.to_thread(output.read, 64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            cleanup_export_resources()

    class _LedgerExportStreamingResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            # A response may be cancelled/disconnected before the body generator
            # starts. Always release the spool and permit from the response scope.
            try:
                await super().__call__(scope, receive, send)
            finally:
                cleanup_export_resources()

    return _LedgerExportStreamingResponse(
        stream_spooled_file(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="atlas-customer-ledger-usdt.csv"',
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Atlas-Export-Row-Count": str(row_count),
            "X-Atlas-Export-Truncated": "false",
        },
    )

@app.get("/api/customer/trades/recent")
async def customer_recent_trades(
    limit: int = 20,
    authorization: str | None = Header(default=None),
):
    """Return a bounded, customer-owned view of recent persisted trade orders."""
    bounded_limit = max(1, min(int(limit), 50))
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        rows = (
            await db.execute(
                select(Trade)
                .where(Trade.customer_id == profile.id)
                .order_by(desc(Trade.created_at), desc(Trade.id))
                .limit(bounded_limit)
            )
        ).scalars().all()
        return {
            "scope": "customer_only",
            "trades": [
                {
                    "id": int(trade.id),
                    "symbol": str(trade.symbol or ""),
                    "side": str(trade.side or "").upper(),
                    "mode": str(trade.mode or "").upper(),
                    "status": str(trade.status or "").upper(),
                    "filled_quantity": str(trade.filled_quantity or "0"),
                    "average_fill_price": str(trade.average_fill_price or "0"),
                    "created_at": trade.created_at.isoformat() if trade.created_at else None,
                    "updated_at": trade.updated_at.isoformat() if trade.updated_at else None,
                }
                for trade in rows
            ],
        }


@app.get("/api/customer/trades/{trade_id}/decision")
async def customer_trade_decision(trade_id: int, authorization: str | None = Header(default=None)):
    """Expose only the authenticated owner's persisted trade outcome; do not fabricate a rationale."""
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        trade = (await db.execute(
            select(Trade).where(
                Trade.id == trade_id,
                Trade.customer_id == profile.id,
            )
        )).scalar_one_or_none()
        if trade is None:
            raise HTTPException(404, "Trade not found")
        return {
            "trade_id": trade.id,
            "symbol": trade.symbol,
            "side": trade.side,
            "mode": trade.mode,
            "status": trade.status,
            "signal_id": trade.signal_id,
            "reason": trade.reason or "",
            "error": trade.error or "",
            "created_at": trade.created_at.isoformat() if trade.created_at else None,
            "updated_at": trade.updated_at.isoformat() if trade.updated_at else None,
            "explanation_scope": "stored_trade_record",
            "note": "This explains the persisted trade record only; it does not reconstruct decisions not recorded at execution time.",
        }


@app.get("/api/admin/funding")
async def admin_funding(authorization: str | None = Header(default=None), status: str = "PENDING_REVIEW"):
    claims = await auth(None, authorization)
    await require_role(claims, "FINANCE")
    wanted = str(status or "PENDING_REVIEW").upper()
    async with SessionLocal() as db:
        rows = (await db.execute(select(FundingTransaction).where(FundingTransaction.status == wanted)
                                 .order_by(desc(FundingTransaction.created_at)).limit(200))).scalars().all()
        return [{
            "id": f.id, "customer_id": f.customer_id, "wallet_id": f.wallet_id,
            "provider": f.provider, "provider_reference": f.provider_reference,
            "amount": f.amount, "currency": f.currency, "status": f.status,
            "created_at": f.created_at.isoformat(),
            "confirmed_at": f.confirmed_at.isoformat() if f.confirmed_at else None,
        } for f in rows]


@app.post("/api/admin/funding/{funding_id}/approve")
async def approve_funding(funding_id: int, authorization: str | None = Header(default=None)):
    claims = await auth(None, authorization)
    await require_role(claims, "FINANCE")
    actor_id = str(claims.get("sub") or _audit_actor.get() or "")
    async with SessionLocal() as db:
        funding = (await db.execute(select(FundingTransaction).where(FundingTransaction.id == funding_id)
                                    .with_for_update())).scalar_one_or_none()
        if not funding:
            raise HTTPException(404, "Funding transaction not found")
        if str(funding.status or "").upper() != "PENDING_REVIEW":
            raise HTTPException(409, "Funding transaction is not pending review")
        if str(funding.currency or "").upper() != "USDT":
            raise HTTPException(409, "Only USDT funding is supported by the customer cash ledger")
        # Match the customer-cash lock order used by automatic deposits and withdrawals.
        await get_or_create_ledger(db, funding.customer_id, "USDT")
        wallet = (await db.execute(select(Wallet).where(Wallet.id == funding.wallet_id)
                                   .with_for_update())).scalar_one_or_none()
        if not wallet or wallet.customer_id != funding.customer_id or wallet.currency.upper() != "USDT":
            raise HTTPException(409, "Funding wallet/customer/currency mismatch")
        metadata = json.loads(funding.metadata_json or "{}")
        funding.status = "CONFIRMED"
        funding.confirmed_at = funding.confirmed_at or datetime.now(timezone.utc)
        wallet.status = "ACTIVE"
        await post_deposit(db, customer_id=funding.customer_id, wallet_id=funding.wallet_id,
                            amount=Decimal(str(funding.amount)), provider_reference=funding.provider_reference,
                            provider=funding.provider, metadata=metadata)
        await sync_wallet_from_ledger(db, funding.customer_id, "USDT")
        account = (await db.execute(select(TradingAccount).where(
            TradingAccount.customer_id == funding.customer_id).with_for_update())).scalar_one_or_none()
        if account:
            balance = await customer_balance(db, funding.customer_id, "USDT")
            account.cash_equity = balance["available"] + balance["trading_reserved"]
            account.equity = max(0.0, account.cash_equity + account.realized_pnl + account.unrealized_pnl)
            account.peak_equity = max(account.peak_equity or 0.0, account.equity)
        await db.commit()
        await _audit("FUNDING_APPROVED", {"funding_id": funding.id, "customer_id": funding.customer_id, "amount": funding.amount, "actor_id": actor_id})
        return {"ok": True, "id": funding.id, "status": funding.status, "customer_id": funding.customer_id, "amount": funding.amount}


@app.post("/api/admin/funding/{funding_id}/reject")
async def reject_funding(funding_id: int, authorization: str | None = Header(default=None)):
    claims = await auth(None, authorization)
    await require_role(claims, "FINANCE")
    actor_id = str(claims.get("sub") or _audit_actor.get() or "")
    async with SessionLocal() as db:
        funding = (await db.execute(select(FundingTransaction).where(FundingTransaction.id == funding_id)
                                    .with_for_update())).scalar_one_or_none()
        if not funding:
            raise HTTPException(404, "Funding transaction not found")
        if str(funding.status or "").upper() != "PENDING_REVIEW":
            raise HTTPException(409, "Funding transaction is not pending review")
        funding.status = "REJECTED"
        await db.commit()
        await _audit("FUNDING_REJECTED", {"funding_id": funding.id, "customer_id": funding.customer_id, "amount": funding.amount, "actor_id": actor_id})
        return {"ok": True, "id": funding.id, "status": funding.status}


@app.get("/api/customer/funding")
async def customer_funding(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        rows = (await db.execute(select(FundingTransaction).where(FundingTransaction.customer_id == profile.id)
                                 .order_by(desc(FundingTransaction.created_at)).limit(100))).scalars().all()
        await db.commit()
        return [{"id": f.id, "provider": f.provider, "provider_reference": f.provider_reference,
                 "amount": f.amount, "currency": f.currency, "status": f.status,
                 "created_at": f.created_at.isoformat(), "confirmed_at": f.confirmed_at.isoformat() if f.confirmed_at else None}
                for f in rows]


@app.post("/api/internal/funding/webhook")
async def funding_webhook(
    request: Request,
    x_funding_signature: str | None = Header(default=None),
    x_funding_timestamp: str | None = Header(default=None),
):
    raw = await request.body()
    if not _funding_signature_valid(raw, x_funding_signature, x_funding_timestamp):
        raise HTTPException(401, "Invalid funding webhook signature")
    try:
        payload = FundingWebhook.model_validate(json.loads(raw))
    except ValueError as exc:
        raise HTTPException(422, "Invalid funding webhook payload") from exc
    if payload.currency.strip().upper() != "USDT":
        raise HTTPException(422, "Only USDT funding is supported by the customer trading ledger")
    funding_amount = Decimal(str(payload.amount))
    if not funding_amount.is_finite() or funding_amount <= 0:
        raise HTTPException(422, "Funding amount must be finite and positive")
    if payload.currency.strip().upper() == "USDT" and funding_amount.as_tuple().exponent < -6:
        raise HTTPException(422, "USDT funding amount supports at most 6 decimal places")
    async with SessionLocal() as db:
        customer = (await db.execute(select(CustomerProfile).where(CustomerProfile.auth_user_id == payload.customer_auth_user_id)
                                      .with_for_update())).scalar_one_or_none()
        if not customer:
            raise HTTPException(404, "Customer account not found")
        existing = (await db.execute(select(FundingTransaction).where(
            FundingTransaction.provider == payload.provider,
            FundingTransaction.provider_reference == payload.provider_reference
        ).with_for_update())).scalar_one_or_none()
        if existing:
            # A provider/reference identifies one immutable funding operation. Validate the
            # owner, wallet, currency and exact amount before even accepting an idempotent replay.
            if existing.customer_id != customer.id:
                raise HTTPException(409, "Funding provider reference belongs to a different customer")
            currency = str(existing.currency or "").upper()
            if payload.currency.upper() != currency:
                raise HTTPException(409, "Funding currency does not match the recorded transaction")
            stored_amount = Decimal(str(existing.amount or 0))
            incoming_amount = Decimal(str(payload.amount))
            if stored_amount != incoming_amount:
                await _audit("FUNDING_AMOUNT_MISMATCH", {
                    "id": existing.id, "provider": existing.provider,
                    "stored_amount": str(stored_amount), "payload_amount": str(incoming_amount),
                })
                raise HTTPException(409, "Funding amount mismatch; no credit posted, reconciliation required")
            incoming = payload.status
            current = str(existing.status or "PENDING").upper()
            allowed = {"PENDING": {"CONFIRMED", "FAILED"}, "PENDING_REVIEW": {"CONFIRMED", "REJECTED"}, "FAILED": {"CONFIRMED"}, "CONFIRMED": set()}
            if incoming != current and incoming not in allowed.get(current, set()):
                raise HTTPException(409, f"Invalid funding state transition: {current} -> {incoming}")
            auto_credit = (
                incoming == "CONFIRMED" and current != "CONFIRMED"
                and currency == "USDT" and not settings.funding_manual_review_required
            )
            # Global customer-cash lock order: ledger before wallet, then trading account.
            if auto_credit:
                await get_or_create_ledger(db, customer.id, "USDT")
            wallet = (await db.execute(
                select(Wallet).where(Wallet.id == existing.wallet_id).with_for_update()
            )).scalar_one_or_none()
            if not wallet or wallet.customer_id != existing.customer_id or wallet.currency.upper() != currency:
                raise HTTPException(409, "Funding wallet/customer/currency mismatch; reconciliation required")
            if incoming == current:
                return {"ok": True, "id": existing.id, "status": existing.status, "wallet_id": existing.wallet_id, "idempotent": True}
            existing.metadata_json = json.dumps(payload.metadata, separators=(",", ":"))
            if incoming == "CONFIRMED":
                existing.confirmed_at = existing.confirmed_at or datetime.now(timezone.utc)
                if settings.funding_manual_review_required:
                    existing.status = "PENDING_REVIEW"
                else:
                    existing.status = "CONFIRMED"
                    if currency == "USDT":
                        wallet.status = "ACTIVE"
                        await post_deposit(db, customer_id=customer.id, wallet_id=wallet.id, amount=stored_amount,
                                            provider_reference=payload.provider_reference, metadata=payload.metadata, provider=existing.provider)
                        await sync_wallet_from_ledger(db, customer.id, "USDT")
                        account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer.id).with_for_update())).scalar_one_or_none()
                        if account:
                            bal = await customer_balance(db, customer.id, "USDT")
                            account.cash_equity = bal["available"] + bal["trading_reserved"]
                            account.equity = max(0.0, bal["available"] + bal["trading_reserved"] + account.realized_pnl + account.unrealized_pnl)
                            account.peak_equity = max(account.peak_equity, account.equity)
            else:
                existing.status = incoming
            await db.commit()
            return {"ok": True, "id": existing.id, "status": existing.status, "wallet_id": existing.wallet_id, "idempotent": False, "state_transition": f"{current}->{incoming}"}
        currency = payload.currency.upper()
        requires_review = settings.funding_manual_review_required and payload.status == "CONFIRMED"
        # On the automatic USDT-credit path, acquire the ledger before the wallet lock.
        if currency == "USDT" and payload.status == "CONFIRMED" and not requires_review:
            await get_or_create_ledger(db, customer.id, "USDT")
        wallet = (await db.execute(select(Wallet).where(Wallet.customer_id == customer.id, Wallet.currency == currency)
                                   .with_for_update())).scalar_one_or_none()
        if not wallet and payload.status == "CONFIRMED":
            wallet = Wallet(customer_id=customer.id, currency=currency, wallet_type="INTERNAL_TRADING",
                            status="PENDING" if requires_review else "ACTIVE")
            db.add(wallet)
            await db.flush()
        if not wallet:
            # Pending/manual-review funding does not create a spendable wallet.
            wallet = Wallet(customer_id=customer.id, currency=currency, wallet_type="INTERNAL_TRADING", status="PENDING")
            db.add(wallet)
            await db.flush()
        funding = FundingTransaction(customer_id=customer.id, wallet_id=wallet.id,
            provider=payload.provider, provider_reference=payload.provider_reference,
            amount=funding_amount, currency=currency,
            status=("PENDING_REVIEW" if requires_review else payload.status),
            metadata_json=json.dumps(payload.metadata, separators=(",", ":")))
        if payload.status == "CONFIRMED":
            funding.confirmed_at = datetime.now(timezone.utc)
            if not requires_review:
                wallet.status = "ACTIVE"
                if currency == "USDT":
                    await post_deposit(db, customer_id=customer.id, wallet_id=wallet.id, amount=Decimal(str(payload.amount)),
                                        provider_reference=payload.provider_reference, metadata=payload.metadata, provider=payload.provider)
                    await sync_wallet_from_ledger(db, customer.id, "USDT")
                    account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == customer.id).with_for_update())).scalar_one_or_none()
                    if account:
                        bal = await customer_balance(db, customer.id, "USDT")
                        account.cash_equity = bal["available"] + bal["trading_reserved"]
                        account.equity = max(0.0, account.cash_equity + account.realized_pnl + account.unrealized_pnl)
                        account.peak_equity = max(account.peak_equity, account.equity)
        db.add(funding)
        await db.commit()
        return {"ok": True, "id": funding.id, "status": funding.status,
                "wallet_id": wallet.id, "wallet_created": True}



@app.post("/api/admin/binance/customer-subaccount/plan")
async def admin_binance_customer_subaccount_plan(req: BinanceSubAccountProvisionRequest, authorization: str | None = Header(default=None)):
    """Create a least-privilege Binance Broker provisioning plan.

    This endpoint does not create Binance credentials. Actual provisioning is
    an explicit operator step because Binance applies account/KYC eligibility.
    The returned plan deliberately excludes universal-transfer permission.
    """
    if not settings.binance_customer_subaccounts_enabled:
        raise HTTPException(403, "Binance customer subaccounts are disabled")
    # All production admin APIs must use the centralized Supabase + AAL2 gate.
    claims = await auth(None, authorization)
    await require_role(claims, "OPERATIONS")
    async with SessionLocal() as db:
        existing = (await db.execute(
            select(CustomerBinanceAccount).where(CustomerBinanceAccount.customer_id == req.customer_id)
        )).scalar_one_or_none()
        if existing is None:
            await _enforce_exchange_limit(db, req.customer_id)
    try:
        return build_provision_plan(req.customer_id, req.tag)
    except BinanceSubAccountError as exc:
        raise _safe_http_error(400, exc, "Unable to prepare the Binance subaccount request") from exc




@app.post("/api/customer/broker/oanda/connect")
async def customer_connect_oanda(req: CustomerOandaConnectRequest, authorization: str | None = Header(default=None)):
    if not req.practice:
        raise HTTPException(403, "AtlasRisk supports OANDA practice/demo only; live OANDA accounts are not supported")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        existing = (await db.execute(select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == profile.id))).scalar_one_or_none()
        if existing is None:
            await _enforce_exchange_limit(db, profile.id)
        from .forex_oanda import OandaBroker, OandaConfig, OandaError
        broker = OandaBroker(OandaConfig(req.account_id.strip(), req.api_token.strip(), True, settings.oanda_timeout_seconds))
        try:
            summary = (await asyncio.to_thread(broker.account)).get("account") or {}
            if str(summary.get("id") or "") != req.account_id.strip():
                raise HTTPException(400, "OANDA account identity does not match the supplied account ID")
        except OandaError as exc:
            raise _safe_http_error(400, exc, "OANDA verification failed") from exc
        finally:
            broker.close()
        row = (await db.execute(select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == profile.id).with_for_update())).scalar_one_or_none()
        if row is None:
            row = CustomerOandaAccount(customer_id=profile.id, account_id=req.account_id.strip(), api_token=req.api_token.strip(), practice=True, can_trade=True, scope_status="OANDA_PROVIDER_TOKEN_ACCESS_CONFIRMED", status="VERIFIED", last_verified_at=datetime.now(timezone.utc))
            db.add(row)
        else:
            row.account_id=req.account_id.strip(); row.api_token=req.api_token.strip(); row.practice=True; row.can_trade=True; row.scope_status="OANDA_PROVIDER_TOKEN_ACCESS_CONFIRMED"; row.status="VERIFIED"; row.last_verified_at=datetime.now(timezone.utc)
        await db.commit()
        return {"ok": True, "status": "VERIFIED", "practice": True, "environment": "practice", "execution_authority": "demo-only", "account_id": row.account_id}


@app.post("/api/customer/trading-requirements")
async def customer_trading_requirements(req: TradingRequirementsRequest, authorization: str | None = Header(default=None)):
    """Calculate the minimum balance supported by the selected provider's live constraints.

    This endpoint never submits an order and never enables live execution. It returns
    PROVIDER_QUOTE_REQUIRED/INSUFFICIENT_PROVIDER_DATA when the provider does not expose
    enough evidence to calculate a safe minimum.
    """
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        account = await _get_or_create_customer_trading_account(db, profile)
        if req.venue == "deriv":
            return asdict(deriv_requirement()) | {"customer_balance": float(account.equity or 0)}
        if req.venue == "binance":
            row = (await db.execute(
                select(CustomerBinanceAccount).where(CustomerBinanceAccount.customer_id == profile.id)
            )).scalar_one_or_none()
            try:
                broker = build_customer_binance_broker(row, sandbox=False)
                market = await asyncio.to_thread(broker.market_info, req.symbol)
                ticker = await asyncio.to_thread(broker.ticker, req.symbol)
                price = float(ticker.get("last") or ticker.get("close") or 0)
                if price <= 0:
                    raise ValueError("Binance returned no positive last price")
                result = spot_requirement(
                    venue="binance",
                    symbol=req.symbol,
                    price=price,
                    market=market,
                    stop_loss_price=req.stop_loss_price,
                    risk_per_trade=settings.risk_per_trade,
                    risk_tolerance=settings.discipline_risk_tolerance,
                    currency="USDT",
                )
            except (CustomerBinanceExecutionError, ValueError, KeyError) as exc:
                raise HTTPException(409, f"Binance requirement unavailable: {exc}") from exc
            return asdict(result) | {"customer_balance": float(account.equity or 0)}
        if req.venue == "oanda":
            row = (await db.execute(
                select(CustomerOandaAccount).where(CustomerOandaAccount.customer_id == profile.id)
            )).scalar_one_or_none()
            broker = None
            try:
                broker = build_customer_oanda_broker(row, timeout_seconds=settings.oanda_timeout_seconds)
                info = await asyncio.to_thread(broker.market_info, req.symbol)
                summary = await asyncio.to_thread(broker.account)
                account_info = summary.get("account") or {}
                currency = str(account_info.get("currency") or "USD")
                price_data = await asyncio.to_thread(broker.pricing, req.symbol)
                asks = price_data.get("asks") or []
                bids = price_data.get("bids") or []
                price = float((asks[0] if asks else bids[0]).get("price") or 0)
                if price <= 0:
                    raise ValueError("OANDA returned no executable price")
                result = oanda_requirement(
                    symbol=req.symbol,
                    price=price,
                    minimum_trade_size=float(info.get("minimumTradeSize") or 0),
                    stop_loss_price=req.stop_loss_price,
                    risk_per_trade=settings.risk_per_trade,
                    risk_tolerance=settings.discipline_risk_tolerance,
                    account_currency=currency,
                )
            except Exception as exc:
                raise HTTPException(409, f"OANDA requirement unavailable: {exc}") from exc
            finally:
                if broker is not None:
                    broker.close()
            return asdict(result) | {"customer_balance": float(account.equity or 0)}


@app.get("/api/customer/bot")
async def customer_bot_status(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        rows = (await db.execute(select(AdaptiveTradingBot).where(AdaptiveTradingBot.customer_id == profile.id).order_by(desc(AdaptiveTradingBot.updated_at)).limit(20))).scalars().all()
        return [{"id": r.id, "name": r.name, "asset": r.asset, "symbol": r.symbol, "exchange": r.exchange, "timeframe": r.timeframe, "status": r.status, "mode": r.mode, "interval_seconds": r.interval_seconds, "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None, "next_run_at": r.next_run_at.isoformat() if r.next_run_at else None, "last_decision": r.last_decision, "last_stage": r.last_stage, "last_model_version": r.last_model_version, "last_error": r.last_error} for r in rows]


@app.post("/api/customer/bot/{bot_id}/action")
async def customer_bot_action(bot_id: int, req: BotActionRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        await _require_feature(db, profile.id, "automated_entry_exit")
        row = (await db.execute(select(AdaptiveTradingBot).where(AdaptiveTradingBot.id == bot_id, AdaptiveTradingBot.customer_id == profile.id).with_for_update())).scalar_one_or_none()
        if not row:
            raise HTTPException(404, "Adaptive AI bot not found")
        if req.action == "START":
            if str(row.mode).upper() == "LIVE":
                try:
                    await assert_live_system_enabled(
                        db, asset=row.asset, customer_id=profile.id, exchange=row.exchange,
                        side="buy", quantity=1.0, reduce_only=False,
                    )
                except LiveExecutionBlocked as exc:
                    raise _safe_http_error(403, exc, "Live bot cannot be started") from exc
            row.status = "RUNNING"
            row.next_run_at = datetime.now(timezone.utc)
        else:
            row.status = "STOPPED"
            row.next_run_at = None
        row.updated_at = datetime.now(timezone.utc)
        await db.commit()
        return {"id": row.id, "status": row.status, "mode": row.mode, "next_run_at": row.next_run_at.isoformat() if row.next_run_at else None}


@app.get("/api/customer/bot/model-status")
async def customer_bot_model_status(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
    # Model artifacts are market-specific, not customer-specific; this endpoint reports
    # only the requested default market's model state and never exposes model file paths.
    req = MarketRequest()
    policy = AdaptiveModelPolicy(
        max_age_hours=settings.adaptive_retrain_hours,
        min_sharpe=settings.adaptive_min_sharpe,
        max_drawdown=settings.adaptive_max_drawdown,
        min_trades=settings.adaptive_min_trades,
        min_total_return=settings.adaptive_min_total_return,
    )
    status = adaptive_model_status(model_file(req), policy)
    status.pop("model_path", None)
    status["customer_id"] = profile.id
    return status


@app.post("/api/customer/bot/start")
async def customer_start_bot(req: CustomerBotStartRequest, authorization: str | None = Header(default=None)):
    """Analyze, validate, obtain two independent AI safety approvals, then execute a customer-scoped plan."""
    _assert_established_noncrypto(req)
    if req.asset in {"forex", "commodity"}:
        req.symbol = _normalize_oanda_instrument(req.symbol)
        req.exchange = "oanda"
    if not settings.strategy_engine_enabled:
        raise HTTPException(403, "Strategy engine is disabled")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        plan, subscription = await _subscription_entitlements(db, profile.id)
        if req.asset == "crypto" and settings.adaptive_require_established_crypto:
            established = {x.strip().upper() for x in settings.adaptive_established_symbols.split(",") if x.strip()}
            if req.symbol.upper() not in established:
                raise HTTPException(422, "Adaptive AI trading is limited to Atlas established/liquid crypto markets")
        if not plan.get("live") and not settings.paper_trading:
            raise HTTPException(403, "Your Atlas plan does not include live automation")
        state = await db.get(AppState, 1)
        if not state or state.kill_switch:
            raise HTTPException(409, "Trading is halted by the platform risk state")
        paper_mode = bool(
            settings.paper_trading
            or not settings.live_trading_enabled
            or not state.live_enabled
            or req.asset in {"forex", "commodity"}
        )
        needs_customer_paper = bool(paper_mode and profile.id is not None)
        if needs_customer_paper and "automated_entry_exit" not in plan.get("features", []):
            raise HTTPException(403, "Your current plan does not permit automated paper execution")
        if needs_customer_paper:
            if req.asset != "crypto":
                raise HTTPException(409, "Customer paper automation currently supports verified crypto spot only; no analysis or AI review was run.")
            if not _customer_paper_configuration_ready():
                raise HTTPException(
                    409,
                    "Customer bot execution is unavailable until the isolated paper ledger is enabled and configured; no analysis or AI review was run.",
                )
        customer_paper_account = None
        candidate = None
        if req.strategy_candidate_id is not None:
            candidate = (await db.execute(select(StrategyCandidate).where(StrategyCandidate.id == req.strategy_candidate_id, StrategyCandidate.customer_id == profile.id))).scalar_one_or_none()
            if candidate is None or candidate.status != "VALIDATED" or not candidate.live_approved:
                raise HTTPException(409, "Strategy candidate must pass validation and explicit live approval before autonomous deployment")
            if candidate.asset != req.asset or candidate.symbol != req.symbol or candidate.exchange != req.exchange or candidate.timeframe != req.timeframe:
                raise HTTPException(409, "Strategy candidate does not match the selected market configuration")
        if needs_customer_paper:
            paper_preflight = await _customer_paper_isolation_preflight()
            if str(paper_preflight.get("status") or "").upper() != "PASS":
                raise HTTPException(
                    409,
                    "Customer paper isolation preflight blocked: "
                    + str(paper_preflight.get("reason") or "verification did not pass")
                    + "; no customer order was submitted.",
                )
            paper_currency = str(req.symbol or "").rsplit("/", 1)[-1].strip().upper()
            try:
                customer_paper_account = await ensure_customer_paper_account(profile.id, paper_currency)
            except CustomerPaperFlowBlocked as exc:
                raise HTTPException(409, f"Customer paper ledger cannot be initialized: {exc}") from exc
        account = await _get_or_create_customer_trading_account(db, profile)
        if not paper_mode:
            try:
                await assert_live_system_enabled(
                    db, asset=req.asset, customer_id=profile.id, exchange=req.exchange,
                    side="buy", quantity=1.0, reduce_only=False,
                )
            except LiveExecutionBlocked as exc:
                raise _safe_http_error(403, exc, "Live bot cannot be armed") from exc
        equity = max(
            0.0,
            float(customer_paper_account["paper_cash"] if needs_customer_paper and customer_paper_account else account.equity),
        )
        account_id = account.id
        bot_id = None
        if req.autonomous:
            existing_bot = (await db.execute(select(AdaptiveTradingBot).where(AdaptiveTradingBot.customer_id == profile.id, AdaptiveTradingBot.name == "Atlas Adaptive AI").with_for_update())).scalar_one_or_none()
            if not existing_bot:
                await _enforce_strategy_limit(db, profile.id)
                existing_bot = AdaptiveTradingBot(customer_id=profile.id, trading_account_id=account.id, name="Atlas Adaptive AI", asset=req.asset, symbol=req.symbol, exchange=req.exchange, timeframe=req.timeframe, days=req.days, risk_fraction=req.risk_fraction or settings.risk_per_trade, interval_seconds=req.interval_seconds, strategy_candidate_id=req.strategy_candidate_id, status="RUNNING", mode="LIVE" if not paper_mode else "PAPER")
                db.add(existing_bot)
                await db.flush()
            else:
                existing_bot.trading_account_id = account.id
                existing_bot.asset = req.asset
                existing_bot.symbol = req.symbol
                existing_bot.exchange = req.exchange
                existing_bot.timeframe = req.timeframe
                existing_bot.days = req.days
                existing_bot.risk_fraction = req.risk_fraction or settings.risk_per_trade
                existing_bot.interval_seconds = req.interval_seconds
                existing_bot.strategy_candidate_id = req.strategy_candidate_id
                existing_bot.status = "RUNNING"
                existing_bot.mode = "LIVE" if not paper_mode else "PAPER"
                existing_bot.consecutive_errors = 0
                existing_bot.last_error = ""
                existing_bot.next_run_at = datetime.now(timezone.utc)
            bot_id = existing_bot.id
        await db.commit()

    decision_id = uuid.uuid4().hex
    cycle_started_at = datetime.now(timezone.utc)

    async def _record_customer_decision(result: dict) -> dict:
        await _record_adaptive_decision_memory(
            decision_id=decision_id,
            bot_id=bot_id,
            customer_id=profile.id,
            mode="PAPER" if paper_mode else "LIVE",
            req=req,
            result=result,
            cycle_started_at=cycle_started_at,
        )
        return result

    execution = None
    deterministic = {}
    adaptive = None
    ml_signal = None
    ai_review = None

    async def _record_customer_exception(stage: str, fallback_decision: str, exc: Exception) -> None:
        # If the broker/order path already returned a persisted trade ID, retain the
        # accepted-trade decision instead of misclassifying a later error as NO_TRADE.
        if isinstance(execution, dict) and execution.get("trade_id") is not None:
            result = {
                "decision": "TRADE",
                "stage": "post_execution_exception",
                "mode": execution.get("mode"),
                "analysis": deterministic if isinstance(deterministic, dict) else {},
                "adaptive_model": adaptive if isinstance(adaptive, dict) else {},
                "ml_signal": ml_signal if isinstance(ml_signal, dict) else {},
                "ai_review": ai_review if isinstance(ai_review, dict) else {},
                "execution": execution,
            }
        else:
            result = {
                "decision": fallback_decision,
                "stage": stage,
                "error_type": type(exc).__name__,
            }
        await _record_customer_decision(result)

    try:
        df = await _fetch_customer_oanda_data(profile.id, req) if req.asset in {"forex", "commodity"} else await asyncio.to_thread(market_data, req)
        try:
            router_execution_cost_context, router_execution_cost_audit = await asyncio.to_thread(
                build_research_execution_cost_context,
                df,
                settings=settings,
                taker_bps=_customer_paper_router_taker_bps(
                    needs_customer_paper=needs_customer_paper, asset=req.asset
                ),
                base_slippage_bps=float(settings.research_slippage_bps),
                cost_stress_multiplier=float(settings.research_cost_stress_multiplier),
                asset=req.asset,
                calibration_evidence=getattr(req, "execution_cost_calibration_evidence", None),
            )
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).exception(
                "execution cost context build failed for %s %s", req.asset, req.symbol
            )
            router_execution_cost_context = None
            router_execution_cost_audit = {
                "status": "INCOMPLETE",
                "reason": f"EXECUTION_COST_CONTEXT_BUILD_ERROR:{type(exc).__name__}:{str(exc)[:240]}",
                "execution_cost_model_complete": False,
                "execution_cost_calibration_status": "UNVERIFIED",
                "execution_cost_calibration_evidence_id": None,
            }
        data_safe, data_reasons = (
        _customer_paper_market_data_quality(df, req.timeframe, req.asset)
        if needs_customer_paper else _market_data_quality(df, req.timeframe, req.asset)
    )
        customer_paper_market_context = None
        if needs_customer_paper:
            if not data_safe:
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "customer_paper_data_quality",
                    "reasons": data_reasons, "execution": None,
                })
            customer_paper_market_context = await asyncio.to_thread(_server_paper_market_context, req, df)
            if customer_paper_market_context is None:
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "customer_paper_market_context",
                    "reason": "Verified completed spot candles and a fresh server quote are required",
                    "execution": None,
                })
            spread_bps = float(customer_paper_market_context["spread_bps"])
            if bot_id:
                allowed, confirmed_paper_mode, gate_reason = await _adaptive_bot_runtime_gate(
                    bot_id, profile.id, account_id
                )
                if not allowed or not confirmed_paper_mode:
                    return await _record_customer_decision({
                        "decision": "NO_TRADE", "stage": "customer_paper_runtime_gate",
                        "reason": gate_reason, "execution": None,
                    })
            async with SessionLocal() as guard_db:
                current_profile = await guard_db.get(CustomerProfile, profile.id)
                current_account = await guard_db.get(TradingAccount, account_id)
                current_state = await guard_db.get(AppState, 1)
                latest_plan, _ = await _subscription_entitlements(guard_db, profile.id)
                if (
                    not current_profile or not await _customer_profile_effectively_active(guard_db, current_profile)
                    or not current_account or current_account.status != "ACTIVE"
                    or not current_state or current_state.kill_switch
                    or "automated_entry_exit" not in latest_plan.get("features", [])
                ):
                    return await _record_customer_decision({
                        "decision": "NO_TRADE", "stage": "customer_paper_runtime_gate",
                        "reason": "active customer, account, platform risk, or automation entitlement recheck failed",
                        "execution": None,
                    })
            try:
                recovered = await recover_customer_paper_spot_flow(
                    customer_id=profile.id, req=req, df=df,
                    market_context=customer_paper_market_context,
                    history_loader=lambda start_bar, end_bar: _customer_paper_protective_history(req, start_bar, end_bar),
                    group_mark_price_loader=_customer_paper_group_mark_prices,
                )
            except CustomerPaperFlowBlocked as exc:
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "customer_paper_recovery",
                    "reason": str(exc), "execution": None,
                })
            if recovered is not None:
                pending_stage = await _customer_paper_submission_stage(
                    recovered, customer_id=profile.id, trading_account_id=account_id, req=req,
                )
                if pending_stage:
                    return await _record_customer_decision({
                        **recovered,
                        "stage": pending_stage,
                        "analysis": {"market_timestamp": str(df.index[-1].isoformat()), "data_quality": "PASS"},
                        "autonomous_bot_id": bot_id,
                        "autonomous_status": "RUNNING" if bot_id else "DISABLED",
                    })
                if (
                    str(recovered.get("decision") or "").upper() == "TRADE"
                    and str(((recovered.get("execution") or {}).get("fill") or {}).get("status") or "").upper() == "APPENDED"
                ):
                    recovered_execution = recovered.get("execution") or {}
                    recovered_fill = recovered_execution.get("fill") or {}
                    await _safe_audit("CUSTOMER_BOT_TRADE", {
                        "customer_id": profile.id, "trading_account_id": account_id,
                        "bot_id": bot_id, "symbol": req.symbol, "decision": "TRADE",
                        "mode": "CUSTOMER_PAPER", "stage": "customer_paper_recovery",
                        "order_id": recovered_execution.get("order_id") or recovered_fill.get("order_id"),
                        "fill_id": recovered_fill.get("fill_id"),
                        "fill_status": recovered_fill.get("status") or recovered_execution.get("status"),
                    })
                return await _record_customer_decision({
                    **recovered,
                    "stage": "customer_paper_recovery",
                    "analysis": {"market_timestamp": str(df.index[-1].isoformat()), "data_quality": "PASS"},
                    "autonomous_bot_id": bot_id,
                    "autonomous_status": "RUNNING" if bot_id else "DISABLED",
                })
        else:
            spread_bps = await _customer_oanda_spread_bps(profile.id, req.symbol) if req.asset in {"forex", "commodity"} else await asyncio.to_thread(_current_spread_bps, req)
        if spread_bps is None and not paper_mode:
            data_safe = False
            data_reasons.append("live_spread_unavailable")
        derivatives_context = {"status": "DISABLED"}
        if req.asset == "crypto" and settings.derivatives_risk_enabled:
            try:
                derivatives_context = await fetch_public_derivatives_context(req.exchange, req.symbol)
            except Exception as exc:  # noqa: BLE001
                derivatives_context = {"status": "ERROR", "reason": str(exc)}
            if not paper_mode and settings.derivatives_risk_fail_closed_live and derivatives_context.get("status") in {"ERROR", "UNAVAILABLE", "UNSUPPORTED_EXCHANGE", "SYMBOL_UNAVAILABLE"}:
                data_safe = False
                data_reasons.append("derivatives_context_unavailable")
        cfg = EntryExitConfig()
        base_deterministic = await asyncio.to_thread(start_bot_decision, df, cfg, ai_safe=True, data_safe=data_safe, spread_bps=spread_bps)
        base_deterministic["data_quality"] = {"safe": data_safe, "reasons": data_reasons, "spread_bps": spread_bps, "derivatives_context": derivatives_context}

        # Regime-aware strategy router sits between market-data validation and the
        # existing ML/risk gates. It may replace the fixed entry/exit strategy, but
        # it never bypasses risk, protective-stop or exchange controls.
        router = {"status": "DISABLED"}
        router_cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        deterministic = dict(base_deterministic)
        if settings.adaptive_strategy_router_enabled and req.strategy_candidate_id is None and data_safe and (spread_bps is None or spread_bps <= cfg.max_spread_bps):
            async with SessionLocal() as state_db:
                bot_row = await state_db.get(AdaptiveTradingBot, bot_id) if bot_id else None
                outcomes = []
                if profile.id:
                    outcomes = list((await state_db.execute(
                        select(StrategyOutcome).where(StrategyOutcome.customer_id == profile.id, StrategyOutcome.asset == req.asset, StrategyOutcome.symbol == req.symbol, StrategyOutcome.lifecycle_status == "CLOSED", StrategyOutcome.closing_notional > 0, StrategyOutcome.fee_basis_complete.is_(True))
                        .order_by(desc(StrategyOutcome.created_at)).limit(200)
                    )).scalars().all())
                current_strategy = bot_row.active_strategy if bot_row else None
                last_switched = bot_row.strategy_last_switched_at if bot_row else None
                cooldown_active = bool(last_switched and (datetime.now(timezone.utc) - last_switched).total_seconds() < settings.adaptive_strategy_switch_cooldown_minutes * 60)
                current_regime = str(classify_regime(df, asset=req.asset).iloc[-1]) if len(df) else None
                online_scores = online_strategy_scores(outcomes, current_regime=current_regime, timeframe=req.timeframe, half_life_days=settings.adaptive_strategy_online_half_life_days, min_observations=settings.adaptive_strategy_online_min_observations)
                router = await asyncio.to_thread(
                    select_strategy, df, router_cfg, asset=req.asset, current_strategy=current_strategy,
                    cooldown_active=cooldown_active, min_regime_bars=settings.adaptive_strategy_min_regime_bars,
                    switch_min_advantage=settings.adaptive_strategy_switch_min_advantage,
                    min_trades=settings.adaptive_strategy_min_trades, costs_bps=settings.adaptive_strategy_cost_bps,
                    online_scores=online_scores, online_weight=settings.adaptive_strategy_online_weight,
                    blend_enabled=settings.adaptive_strategy_blend_enabled, blend_top_n=settings.adaptive_strategy_blend_top_n,
                    execution_cost_context=router_execution_cost_context,
                )
                # Validate the router as a whole, not just the component strategies.
                # Cache the expensive walk-forward evidence on the bot and refresh it with
                # the same cadence as model research.
                router_json = json.loads(bot_row.strategy_selection_json or "{}") if bot_row and bot_row.strategy_selection_json else {}
                validated_at = router_json.get("validated_at")
                current_dataset_sha256 = str(
                    (getattr(df, "attrs", {}).get("data_provenance") or {}).get("sha256") or ""
                )
                cached_validation = router_json.get("validation")
                refresh_router = True
                if validated_at:
                    try:
                        dt = datetime.fromisoformat(str(validated_at).replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        refresh_router = (datetime.now(timezone.utc) - dt).total_seconds() > settings.adaptive_retrain_hours * 3600
                    except Exception:
                        refresh_router = True
                if (
                    router_execution_cost_context is not None
                    and not _router_validation_cache_matches_execution_context(
                        cached_validation if isinstance(cached_validation, dict) else {},
                        current_dataset_sha256=current_dataset_sha256,
                        current_execution_cost_context=router_execution_cost_context,
                    )
                ):
                    refresh_router = True
                if refresh_router and len(df) >= settings.adaptive_strategy_router_min_train + 250:
                    router_validation = await asyncio.to_thread(
                        policy_walk_forward_backtest, df, router_cfg, asset=req.asset,
                        costs_bps=settings.adaptive_strategy_cost_bps, folds=settings.adaptive_strategy_router_folds,
                        min_train=settings.adaptive_strategy_router_min_train, min_trades=settings.adaptive_strategy_min_trades,
                        switch_min_advantage=settings.adaptive_strategy_switch_min_advantage,
                        min_regime_bars=settings.adaptive_strategy_min_regime_bars,
                        decision_stride=settings.adaptive_strategy_policy_validation_stride_bars,
                        execution_cost_context=router_execution_cost_context,
                    )
                    router_json = {"validated_at": datetime.now(timezone.utc).isoformat(), "validation": router_validation}
                else:
                    router_validation = router_json.get("validation") or {"status": "NOT_YET_VALIDATED"}
                router_validation_gate = _strategy_router_validation_gate(
                    router_validation,
                    required_folds=settings.adaptive_strategy_router_folds,
                    required_positive_fold_ratio=settings.adaptive_strategy_router_required_positive_fold_ratio,
                    current_dataset_sha256=current_dataset_sha256,
                    current_execution_cost_context=router_execution_cost_context,
                    require_verified_execution_context=_requires_signed_per_bar_router_context(
                        req.asset, df
                    ),
                )
                router["execution_cost_context_audit"] = router_execution_cost_audit
                router["validation"] = router_validation
                router["validation_gate"] = router_validation_gate
                if not router_validation_gate["passed"] and not paper_mode:
                    router = {
                    "status": "VALIDATION_FAILED",
                    "reason": "strategy_router_oos_gate_failed",
                    "validation": router_validation,
                    "validation_gate": router_validation_gate,
                    "execution_cost_context_audit": router_execution_cost_audit,
                }

        if router.get("status") == "OK" and router.get("strategy") not in {"none", ""}:
            execution_strategy = "ensemble" if len(router.get("blend") or []) > 1 else str(router["strategy"])
            router_plan = await asyncio.to_thread(
                strategy_trade_plan, df, execution_strategy, signal=float(router.get("signal", 0.0)),
                atr_multiplier_stop=cfg.stop_atr, reward_r=cfg.target_r, min_reward_risk=cfg.min_reward_risk,
                cfg=router_cfg, asset=req.asset,
            )
            if router_plan is not None:
                plan = router_plan
                deterministic = {
                    "decision": "TRADE", "safe": True, "timestamp": df.index[-1].isoformat(), "reasons": [],
                    "trade_plan": plan, "rules": asdict(cfg), "strategy_router": router,
                    "data_quality": base_deterministic["data_quality"],
                    "ai_role": "safety/context veto only; strategy router selects the validated family",
                }
            else:
                deterministic = dict(base_deterministic)
        if bot_id and router.get("status") == "OK":
            async with SessionLocal() as strategy_state_db:
                strategy_row = await strategy_state_db.get(AdaptiveTradingBot, bot_id, with_for_update=True)
                if strategy_row:
                    selected_strategy = str(router.get("strategy") or "")
                    previous_strategy = str(strategy_row.active_strategy or "")
                    if selected_strategy and selected_strategy != previous_strategy:
                        strategy_row.strategy_switch_count = int(strategy_row.strategy_switch_count or 0) + 1
                        strategy_row.strategy_last_switched_at = datetime.now(timezone.utc)
                    strategy_row.active_strategy = selected_strategy
                    strategy_row.active_regime = str(router.get("regime") or "")
                    strategy_row.strategy_selection_json = json.dumps(router, default=str)[:200000]
                    await strategy_state_db.commit()

        if deterministic["decision"] != "TRADE":
            await _audit("CUSTOMER_BOT_NO_TRADE", {"customer_id": profile.id, "symbol": req.symbol, "reasons": deterministic["reasons"], "strategy_router": router})
            return await _record_customer_decision({"decision": "NO_TRADE", "stage": "strategy_router_or_deterministic_gate", "analysis": deterministic, "strategy_router": router, "execution": None})

        plan = deterministic["trade_plan"]
        adaptive = None
        if settings.adaptive_ai_enabled:
            adaptive_policy = AdaptiveModelPolicy(
                max_age_hours=settings.adaptive_retrain_hours,
                min_sharpe=settings.adaptive_min_sharpe,
                max_drawdown=settings.adaptive_max_drawdown,
                min_trades=settings.adaptive_min_trades,
                min_total_return=settings.adaptive_min_total_return,
            )
            adaptive = await asyncio.to_thread(
                ensure_adaptive_model, df, model_file(req),
                asset=req.asset, min_train=req.min_train if hasattr(req, "min_train") else settings.research_min_train,
                folds=req.folds if hasattr(req, "folds") else settings.research_folds,
                threshold=settings.research_ai_threshold, policy=adaptive_policy,
            )
            await _record_model_experiment(model_file(req), req.asset, adaptive)
            if adaptive.get("status") == "CHALLENGER_REJECTED" and adaptive.get("promotion") == "NO_MODEL":
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "adaptive_model_gate",
                    "analysis": deterministic, "adaptive_model": adaptive, "execution": None,
                })
            if adaptive.get("status") == "CHALLENGER_REJECTED" and adaptive.get("promotion") == "RETAIN_CHAMPION":
                # A stale champion is safer than an unvalidated challenger, but it must
                # be treated as research-only once it exceeds the configured freshness window.
                if not adaptive_model_status(model_file(req), adaptive_policy).get("fresh", False):
                    return await _record_customer_decision({
                        "decision": "NO_TRADE", "stage": "adaptive_model_stale",
                        "analysis": deterministic, "adaptive_model": adaptive, "execution": None,
                    })
            try:
                ml_signal = await asyncio.to_thread(predict_latest, df, model_file(req), settings.research_ai_threshold)
            except Exception as exc:
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "adaptive_model_prediction",
                    "analysis": deterministic, "adaptive_model": adaptive,
                    "ml_error_type": type(exc).__name__, "execution": None,
                })
            deterministic_side = str(plan["side"]) if deterministic.get("trade_plan") else "flat"
            ml_side = "buy" if ml_signal["signal"] > 0 else ("sell" if ml_signal["signal"] < 0 else "flat")
            # The learned model is an independent confirmation layer: disagreement or
            # flat prediction vetoes the deterministic setup instead of overriding risk.
            if deterministic_side != ml_side:
                await _audit("CUSTOMER_BOT_ML_VETO", {"customer_id": profile.id, "symbol": req.symbol, "deterministic_side": deterministic_side, "ml_side": ml_side, "model_version": ml_signal.get("model_version")})
                return await _record_customer_decision({
                    "decision": "NO_TRADE", "stage": "adaptive_model_confirmation",
                    "analysis": deterministic, "adaptive_model": adaptive,
                    "ml_signal": ml_signal, "execution": None,
                })

        packet = {
            "symbol": req.symbol, "asset": req.asset, "exchange": req.exchange, "timeframe": req.timeframe,
            "market_timestamp": deterministic["timestamp"], "trade_plan": plan,
            "deterministic_rules": deterministic["rules"],
            "strategy_router": router,
            "derivatives_context": derivatives_context,
            "price_context": {"latest_close": float(df.close.iloc[-1]), "bars": int(len(df)), "spread_bps": spread_bps, "max_spread_bps": float(settings.max_spread_bps)},
            "data_quality": deterministic["data_quality"],
            "adaptive_model": adaptive or {"status": "DISABLED"},
            "ml_signal": ml_signal if settings.adaptive_ai_enabled else {"status": "DISABLED"},
            "macro_context": await latest_macro_context(),
        }
        try:
            ai_review = await _run_trade_safety_review(packet)
        except asyncio.TimeoutError:
            await _audit("CUSTOMER_BOT_AI_TIMEOUT", {"customer_id": profile.id, "symbol": req.symbol, **_trade_safety_timeout_metadata()})
            return await _record_customer_decision({"decision": "NO_TRADE", "stage": "ai_safety_timeout", "analysis": deterministic, "execution": None})
        if not ai_review["safe"]:
            stage = "ai_safety_not_configured" if not ai_review.get("configured", True) else "ai_safety_gate"
            await _audit("CUSTOMER_BOT_AI_NOT_CONFIGURED" if stage == "ai_safety_not_configured" else "CUSTOMER_BOT_AI_VETO",
                         {"customer_id": profile.id, "symbol": req.symbol, "ai_review": ai_review})
            return await _record_customer_decision({"decision": "NO_TRADE", "stage": stage, "analysis": deterministic, "ai_review": ai_review, "execution": None})

        risk_fraction = req.risk_fraction if req.risk_fraction is not None else settings.risk_per_trade
        risk_cash = equity * risk_fraction
        distance = abs(float(plan["entry_price"]) - float(plan["stop_loss_price"]))
        if distance <= 0:
            raise HTTPException(409, "Invalid risk distance")
        quantity = risk_cash / distance
        quantity = min(quantity, settings.max_notional_usd / max(float(plan["entry_price"]), 1e-12))
        if quantity <= 0:
            raise HTTPException(409, "Calculated quantity is zero")

        signal = {
            "score": float(deterministic.get("trade_plan", {}).get("reward_risk", 0.0)),
            "side": plan["side"],
            "deterministic_gate": deterministic,
            "strategy_router": router,
            "ai_safety_review": ai_review,
            "customer_id": profile.id,
            "trading_account_id": account_id,
            "bot_id": bot_id,
            "regime": str(router.get("regime") or "UNKNOWN"),
            "strategy": str(router.get("strategy") or plan.get("strategy") or "ensemble"),
            "model_version": str((adaptive or {}).get("model_version") or ""),
            "decision_id": decision_id,
            "decision_timestamp": str(deterministic.get("timestamp") or ""),
        }
        if needs_customer_paper:
            fresh_paper_context = await asyncio.to_thread(_server_paper_market_context, req, df)
            if fresh_paper_context is None:
                raise HTTPException(409, "Fresh verified spot market context is unavailable; no customer paper order was submitted")
            if bot_id:
                allowed, confirmed_paper_mode, gate_reason = await _adaptive_bot_runtime_gate(
                    bot_id, profile.id, account_id
                )
                if not allowed or not confirmed_paper_mode:
                    raise HTTPException(409, f"Customer paper runtime recheck blocked execution: {gate_reason}")
            else:
                paper_preflight = await _customer_paper_isolation_preflight()
                if str(paper_preflight.get("status") or "").upper() != "PASS":
                    raise HTTPException(409, "Customer paper isolation preflight no longer passes; no order was submitted")
                async with SessionLocal() as guard_db:
                    current_profile = await guard_db.get(CustomerProfile, profile.id)
                    current_account = await guard_db.get(TradingAccount, account_id)
                    current_state = await guard_db.get(AppState, 1)
                    latest_plan, _ = await _subscription_entitlements(guard_db, profile.id)
                    if (
                        not current_profile or not await _customer_profile_effectively_active(guard_db, current_profile)
                        or not current_account or current_account.status != "ACTIVE"
                        or not current_state or current_state.kill_switch
                        or "automated_entry_exit" not in latest_plan.get("features", [])
                    ):
                        raise HTTPException(409, "Customer paper runtime, risk, or entitlement recheck blocked execution")
            if str(plan.get("side") or "").upper() == "BUY":
                paper_exposure = await _customer_paper_positions_for_exposure(
                    customer_id=profile.id, req=req, market_context=fresh_paper_context
                )
                if not paper_exposure.get("ok"):
                    return await _record_customer_decision({
                        "decision": "NO_TRADE",
                        "stage": paper_exposure.get("stage", "paper_exposure_mark_unavailable"),
                        "reason": paper_exposure.get("reason", "same-group paper exposure could not be valued"),
                        "mode": "CUSTOMER_PAPER",
                        "analysis": deterministic,
                        "execution": None,
                    })
                try:
                    effective_buy_price = conservative_customer_paper_buy_price(fresh_paper_context)
                except Exception as exc:
                    return await _record_customer_decision({
                        "decision": "NO_TRADE",
                        "stage": "paper_exposure_price_unavailable",
                        "reason": f"conservative paper BUY price could not be verified ({type(exc).__name__})",
                        "mode": "CUSTOMER_PAPER",
                        "analysis": deterministic,
                        "execution": None,
                    })
                group_check = adjusted_group_exposure(
                    paper_exposure["positions"],
                    proposed_symbol=req.symbol,
                    proposed_notional=quantity * float(effective_buy_price),
                    cap_usd=settings.correlation_group_cap_usd,
                )
                if not group_check.get("valuation_complete", False):
                    return await _record_customer_decision({
                        "decision": "NO_TRADE",
                        "stage": "paper_exposure_mark_unavailable",
                        "reason": "one or more same-group paper positions could not be valued",
                        "group_exposure": group_check,
                        "mode": "CUSTOMER_PAPER",
                        "analysis": deterministic,
                        "execution": None,
                    })
                if not group_check["allowed"]:
                    headroom = max(
                        0.0,
                        settings.correlation_group_cap_usd - group_check["existing_notional"],
                    )
                    quantity = min(
                        quantity, headroom / max(float(effective_buy_price), 1e-12)
                    )
                if quantity <= 0:
                    await _audit("CUSTOMER_BOT_CORRELATION_CAP", {
                        "customer_id": profile.id,
                        "trading_account_id": account_id,
                        "symbol": req.symbol,
                        "group_exposure": group_check,
                    })
                    return await _record_customer_decision({
                        "decision": "NO_TRADE",
                        "stage": "correlation_group_cap",
                        "group_exposure": group_check,
                        "mode": "CUSTOMER_PAPER",
                        "analysis": deterministic,
                        "execution": None,
                    })

            try:
                execution = await execute_customer_paper_spot_signal(
                    customer_id=profile.id, req=req, df=df,
                    market_context=fresh_paper_context,
                    side=plan["side"], quantity=str(quantity),
                    stop_loss_price=str(plan["stop_loss_price"]),
                    take_profit_price=str(plan["take_profit_price"]),
                    strategy=str(router.get("strategy") or plan.get("strategy") or "atlas-gated-entry-exit-v2"),
                    signal_metadata={
                        "model_version": str((adaptive or {}).get("model_version") or ""),
                        "strategy_candidate_id": req.strategy_candidate_id,
                    },
                    history_loader=lambda start_bar, end_bar: _customer_paper_protective_history(
                        req, start_bar, end_bar
                    ),
                    group_mark_price_loader=_customer_paper_group_mark_prices,
                )
            except CustomerPaperFlowBlocked as exc:
                raise HTTPException(409, f"Customer paper execution blocked: {exc}") from exc
            pending_stage = await _customer_paper_submission_stage(
                execution, customer_id=profile.id, trading_account_id=account_id, req=req,
            )
            if pending_stage:
                return await _record_customer_decision({
                    "decision": "NO_TRADE",
                    "stage": pending_stage,
                    "mode": "CUSTOMER_PAPER",
                    "analysis": deterministic,
                    "adaptive_model": adaptive or {"status": "DISABLED"},
                    "ml_signal": ml_signal if settings.adaptive_ai_enabled else {"status": "DISABLED"},
                    "ai_review": ai_review,
                    "execution": execution,
                    "autonomous_bot_id": bot_id,
                    "autonomous_status": "RUNNING" if bot_id else "DISABLED",
                })
            if execution.get("decision") != "TRADE":
                return await _record_customer_decision({
                    "decision": "NO_TRADE",
                    "stage": "customer_paper_order_gate",
                    "mode": "CUSTOMER_PAPER",
                    "analysis": deterministic,
                    "adaptive_model": adaptive or {"status": "DISABLED"},
                    "ml_signal": ml_signal if settings.adaptive_ai_enabled else {"status": "DISABLED"},
                    "ai_review": ai_review,
                    "execution": execution,
                    "autonomous_bot_id": bot_id,
                    "autonomous_status": "RUNNING" if bot_id else "DISABLED",
                })
        else:
            execution = await execute_signal(
                req.symbol, plan["side"], quantity, float(plan["entry_price"]), signal,
                req.exchange, req.timeframe, deterministic["timestamp"],
                force_paper=paper_mode, stop_loss_price=float(plan["stop_loss_price"]),
                take_profit_price=float(plan["take_profit_price"]), strategy=str(router.get("strategy") or plan.get("strategy") or "atlas-gated-entry-exit-v2"), asset=req.asset,
                customer_id=profile.id,
            )
        await _audit("CUSTOMER_BOT_TRADE", {
            "customer_id": profile.id, "trading_account_id": account_id, "symbol": req.symbol, "decision": "TRADE",
            "mode": execution.get("mode"), "trade_id": execution.get("trade_id"),
            "side": plan["side"], "entry": plan["entry_price"], "stop": plan["stop_loss_price"],
            "target": plan["take_profit_price"], "quantity": quantity,
        })
        if bot_id:
            async with SessionLocal() as state_db:
                row = await state_db.get(AdaptiveTradingBot, bot_id)
                if row and row.status == "RUNNING":
                    now2 = datetime.now(timezone.utc)
                    row.last_run_at = now2
                    row.next_run_at = now2 + timedelta(seconds=max(60, row.interval_seconds))
                    row.last_decision = "TRADE"
                    row.last_stage = "execution"
                    row.last_model_version = str((adaptive or {}).get("model_version", ""))
                    selected_strategy = str(router.get("strategy") or plan.get("strategy") or "")
                    previous_strategy = str(row.active_strategy or "")
                    if selected_strategy and selected_strategy != previous_strategy:
                        row.strategy_switch_count = int(row.strategy_switch_count or 0) + 1
                        row.strategy_last_switched_at = now2
                    row.active_strategy = selected_strategy
                    row.active_regime = str(router.get("regime") or "")
                    row.strategy_selection_json = json.dumps(router, default=str)[:200000]
                    row.last_error = ""
                    row.consecutive_errors = 0
                    await state_db.commit()
        return await _record_customer_decision({
            "decision": execution.get("decision", "TRADE") if needs_customer_paper else "TRADE",
            "mode": execution.get("mode"), "analysis": deterministic,
            "adaptive_model": adaptive or {"status": "DISABLED"},
            "ml_signal": ml_signal if settings.adaptive_ai_enabled else {"status": "DISABLED"},
            "ai_review": ai_review, "strategy_router": router,
            "strategy": str(router.get("strategy") or plan.get("strategy") or "ensemble"),
            "regime": str(router.get("regime") or "UNKNOWN"),
            "trade_plan": {**plan, "quantity": quantity, "risk_cash": risk_cash},
            "execution": execution,
            "autonomous_bot_id": bot_id,
            "autonomous_status": "RUNNING" if bot_id else "DISABLED",
        })
    except RiskBlocked as e:
        await _record_customer_exception("risk_blocked", "NO_TRADE", e)
        raise _safe_http_error(409, e, "Operation could not be completed") from e
    except HTTPException as exc:
        fallback_decision = "NO_TRADE" if int(exc.status_code) in {403, 409, 422} else "ERROR"
        await _record_customer_exception("http_gate", fallback_decision, exc)
        raise
    except Exception as e:
        await _record_customer_exception("customer_bot_exception", "ERROR", e)
        raise _safe_http_error(400, e, "Invalid request") from e


async def _require_feature(db, customer_id: int, feature: str):
    plan, _ = await _subscription_entitlements(db, customer_id)
    if feature not in plan.get("features", []):
        raise HTTPException(403, f"Your Atlas plan does not include {feature}")
    return plan


async def _enforce_exchange_limit(db, customer_id: int):
    plan, sub = await _subscription_entitlements(db, customer_id)
    if sub is not None:
        sub = (await db.execute(select(Subscription).where(Subscription.id == sub.id).with_for_update())).scalar_one()
    limit = int(plan.get("exchanges", 0))
    connected = 0
    for model in (CustomerBinanceAccount, CustomerOandaAccount, CustomerDerivAccount):
        connected += int((await db.execute(select(func.count()).select_from(model).where(model.customer_id == customer_id))).scalar_one())
    if connected >= limit:
        raise HTTPException(403, f"Your Atlas plan allows {limit} exchange connection(s); upgrade to connect another exchange")
    return plan


async def _enforce_strategy_limit(db, customer_id: int):
    plan, sub = await _subscription_entitlements(db, customer_id)
    if sub is not None:
        sub = (await db.execute(select(Subscription).where(Subscription.id == sub.id).with_for_update())).scalar_one()
    limit = int(plan.get("strategies", 0))
    bots = int((await db.execute(select(func.count()).select_from(AdaptiveTradingBot).where(AdaptiveTradingBot.customer_id == customer_id, AdaptiveTradingBot.status.in_(["RUNNING", "PAUSED"])))).scalar_one())
    executors = int((await db.execute(select(func.count()).select_from(TradeExecutor).where(TradeExecutor.customer_id == customer_id, TradeExecutor.status.in_(["ARMED", "RUNNING"])))).scalar_one())
    if bots + executors >= limit:
        raise HTTPException(403, f"Your Atlas plan allows {limit} active strategy/executor(s); stop one or upgrade")
    return plan


async def _consume_ai_credit(db, customer_id: int, action: str):
    """Atomically consume one AI credit after a successful gated AI operation."""
    sub = await _get_active_subscription(db, customer_id)
    if sub is None:
        raise HTTPException(403, "An active Atlas subscription is required for this AI feature")
    sub = (await db.execute(select(Subscription).where(Subscription.id == sub.id).with_for_update())).scalar_one()
    plan = PLAN_DEFINITIONS.get(sub.plan_code, PLAN_DEFINITIONS["free"])
    period_start = sub.current_period_start or datetime.now(timezone.utc)
    if sub.ai_usage_period_start != period_start:
        sub.ai_usage_period_start = period_start
        sub.ai_credits_used = 0
    used = int(sub.ai_credits_used or 0)
    allowance = int(plan.get("ai_credits", 0))
    if used >= allowance:
        raise HTTPException(429, f"Your {plan.get('name', 'Atlas')} AI allowance is exhausted for this billing period")
    sub.ai_credits_used = used + 1
    await db.flush()
    await _audit("CUSTOMER_AI_CREDIT_CONSUMED", {"customer_id": customer_id, "action": action, "credit_number": used + 1, "allowance": allowance}, actor_id=f"customer:{customer_id}")
    return {"used": used + 1, "remaining": allowance - used - 1, "allowance": allowance}


@app.get("/api/customer/subscription/entitlements")
async def customer_subscription_entitlements(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        plan, sub = await _subscription_entitlements(db, profile.id)
        connected = sum(int((await db.execute(select(func.count()).select_from(model).where(model.customer_id == profile.id))).scalar_one()) for model in (CustomerBinanceAccount, CustomerOandaAccount, CustomerDerivAccount))
        active_bots = int((await db.execute(select(func.count()).select_from(AdaptiveTradingBot).where(AdaptiveTradingBot.customer_id == profile.id, AdaptiveTradingBot.status.in_(["RUNNING", "PAUSED"])))).scalar_one())
        active_executors = int((await db.execute(select(func.count()).select_from(TradeExecutor).where(TradeExecutor.customer_id == profile.id, TradeExecutor.status.in_(["ARMED", "RUNNING"])))).scalar_one())
        used = int(sub.ai_credits_used or 0) if sub else 0
        plan_code = next((code for code, definition in PLAN_DEFINITIONS.items() if definition == plan), "free")
        return {"plan": plan["name"], "plan_code": plan_code, "limits": {"ai_credits": int(plan["ai_credits"]), "exchanges": int(plan["exchanges"]), "strategies": int(plan["strategies"])}, "usage": {"ai_credits": used, "exchanges": connected, "strategies": active_bots + active_executors}, "features": list(plan.get("features", [])), "subscription_status": sub.status if sub else "free"}



async def _record_customer_equity_snapshot(
    db,
    *,
    customer_id: int,
    equity: float,
    cash_equity: float | None,
    observed_at: datetime | None = None,
    valuation_source: str = "TRADING_ACCOUNT_EQUITY",
) -> None:
    """Append one verified account-equity observation per customer per 15-minute bucket."""
    equity_value = float(equity)
    cash_value = float(cash_equity) if cash_equity is not None else None
    if not math.isfinite(equity_value) or (
        cash_value is not None and not math.isfinite(cash_value)
    ):
        return

    observed = observed_at or datetime.now(timezone.utc)
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise ValueError("Customer equity observation time must be timezone-aware")
    observed = observed.astimezone(timezone.utc)
    bucket = observed.replace(
        minute=(observed.minute // 15) * 15,
        second=0,
        microsecond=0,
    )
    values = {
        "customer_id": int(customer_id),
        "bucket_at": bucket,
        "observed_at": observed,
        "equity": equity_value,
        "cash_equity": cash_value,
        "currency": "USDT",
        "valuation_source": valuation_source,
    }
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        statement = pg_insert(CustomerEquitySnapshot).values(**values).on_conflict_do_nothing(
            index_elements=[
                CustomerEquitySnapshot.customer_id,
                CustomerEquitySnapshot.bucket_at,
            ]
        )
        await db.execute(statement)
    elif dialect == "sqlite":
        statement = sqlite_insert(CustomerEquitySnapshot).values(**values).on_conflict_do_nothing(
            index_elements=[
                CustomerEquitySnapshot.customer_id,
                CustomerEquitySnapshot.bucket_at,
            ]
        )
        await db.execute(statement)
    else:
        existing = await db.execute(
            select(CustomerEquitySnapshot.id).where(
                CustomerEquitySnapshot.customer_id == int(customer_id),
                CustomerEquitySnapshot.bucket_at == bucket,
            ).limit(1)
        )
        if existing.scalar_one_or_none() is None:
            db.add(CustomerEquitySnapshot(**values))
    await db.commit()


async def _record_customer_equity_snapshot_best_effort(
    *,
    customer_id: int,
    equity: float,
    cash_equity: float | None,
    valuation_source: str = "TRADING_ACCOUNT_EQUITY",
) -> bool:
    """Record chart history in its own session without affecting portfolio reads."""
    try:
        async with SessionLocal() as snapshot_db:
            await _record_customer_equity_snapshot(
                snapshot_db,
                customer_id=customer_id,
                equity=equity,
                cash_equity=cash_equity,
                valuation_source=valuation_source,
            )
        return True
    except Exception:
        logging.getLogger(__name__).exception(
            "Customer portfolio equity snapshot failed; returning portfolio without a new history point"
        )
        return False


@app.get("/api/customer/portfolio")
async def customer_portfolio(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == profile.id))).scalar_one_or_none()
        wallets = (await db.execute(select(Wallet).where(Wallet.customer_id == profile.id))).scalars().all()
        positions = (await db.execute(select(Position).where(Position.customer_id == profile.id, Position.quantity != 0))).scalars().all()
        balance_api = customer_balance_api(await customer_balance(db, profile.id, "USDT"))
        wallet_balances = []
        for wallet in wallets:
            wallet_balance = customer_balance_api(await customer_balance(db, profile.id, wallet.currency))
            wallet_balances.append({
                "currency": wallet.currency,
                "available": wallet_balance["available"],
                "locked": wallet_balance["locked"],
                "trading_reserved": wallet_balance["trading_reserved"],
                "withdrawal_reserved": wallet_balance["withdrawal_reserved"],
                "available_exact": wallet_balance["available_exact"],
                "locked_exact": wallet_balance["locked_exact"],
                "trading_reserved_exact": wallet_balance["trading_reserved_exact"],
                "withdrawal_reserved_exact": wallet_balance["withdrawal_reserved_exact"],
                "available_minor_units": wallet_balance["available_minor_units"],
                "locked_minor_units": wallet_balance["locked_minor_units"],
                "minor_units_scale": wallet_balance["minor_units_scale"],
            })
        # Record the same equity this response displays, including the balance
        # fallback for funded customers who have no trading account yet.
        displayed_equity = float(account.equity) if account else balance_api["total"]
        await _record_customer_equity_snapshot_best_effort(
            customer_id=profile.id,
            equity=float(displayed_equity),
            cash_equity=balance_api["available"],
            valuation_source="TRADING_ACCOUNT_EQUITY" if account is not None else "CUSTOMER_BALANCE_TOTAL",
        )
        return {
            "equity": displayed_equity,
            "cash_equity": balance_api["available"],
            "reserved_margin": balance_api["trading_reserved"],
            "withdrawal_reserved": balance_api["withdrawal_reserved"],
            "cash_equity_exact": balance_api["available_exact"],
            "reserved_margin_exact": balance_api["trading_reserved_exact"],
            "withdrawal_reserved_exact": balance_api["withdrawal_reserved_exact"],
            "total_balance_exact": balance_api["total_exact"],
            "cash_equity_minor_units": balance_api["available_minor_units"],
            "reserved_margin_minor_units": balance_api["trading_reserved_minor_units"],
            "withdrawal_reserved_minor_units": balance_api["withdrawal_reserved_minor_units"],
            "minor_units_scale": balance_api["minor_units_scale"],
            "wallets": wallet_balances,
            "positions": [{"id": p.id, "exchange": p.exchange, "symbol": p.symbol, "quantity": float(p.quantity),
                           "entry": float(p.average_entry_price), "mark": float(p.mark_price),
                           "unrealized_pnl": float(p.unrealized_pnl)} for p in positions],
        }


@app.get("/api/customer/portfolio/equity-history")
async def customer_portfolio_equity_history(
    days: int = 30,
    authorization: str | None = Header(default=None),
):
    """Return observed customer account-equity snapshots; missing intervals stay missing."""
    if days not in {7, 30}:
        raise HTTPException(422, "Equity history window must be 7 or 30 days")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = (
            await db.execute(
                select(CustomerEquitySnapshot)
                .where(
                    CustomerEquitySnapshot.customer_id == profile.id,
                    CustomerEquitySnapshot.observed_at >= since,
                )
                .order_by(desc(CustomerEquitySnapshot.observed_at))
                .limit(3000)
            )
        ).scalars().all()
        rows.reverse()
        points = [
            {
                "observed_at": (
                    row.observed_at.replace(tzinfo=timezone.utc)
                    if row.observed_at.tzinfo is None
                    else row.observed_at
                ).isoformat(),
                "equity": float(row.equity),
                "cash_equity": float(row.cash_equity) if row.cash_equity is not None else None,
                "currency": row.currency,
                "valuation_source": row.valuation_source,
            }
            for row in rows
            if math.isfinite(float(row.equity))
        ]
        return {
            "scope": "customer_only",
            "days": days,
            "points": points,
            "history_available": bool(points),
            "history_complete": False,
            "sampling_interval_minutes": 15,
            "sampling_description": "At most one observed account-equity value per 15-minute bucket while the customer portfolio is refreshed; unobserved intervals are not interpolated.",
        }


_WORKSPACE_BOOLEAN_PREFERENCE_DEFAULTS = {
    "reduce_motion": False,
    "compact_markets": False,
    "touch_feedback": True,
    "mobile_chart_crosshair_enabled": True,
}
_WORKSPACE_INTEGER_PREFERENCE_CHOICES = {
    "mobile_default_timeframe_days": {7, 30},
}
_WORKSPACE_PREFERENCE_FIELDS = {
    **_WORKSPACE_BOOLEAN_PREFERENCE_DEFAULTS,
    "mobile_default_timeframe_days": 30,
}


def _workspace_preferences_payload(row: CustomerWorkspacePreference | None) -> dict:
    return {
        **{
            key: bool(getattr(row, key)) if row is not None else value
            for key, value in _WORKSPACE_BOOLEAN_PREFERENCE_DEFAULTS.items()
        },
        **{
            key: int(getattr(row, key)) if row is not None else 30
            for key in _WORKSPACE_INTEGER_PREFERENCE_CHOICES
        },
    }


@app.get("/api/customer/workspace-preferences")
async def customer_get_workspace_preferences(
    authorization: str | None = Header(default=None),
):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        row = await db.get(CustomerWorkspacePreference, profile.id)
        return {
            "scope": "customer_only",
            "configured": row is not None,
            "preferences": _workspace_preferences_payload(row),
        }


@app.patch("/api/customer/workspace-preferences")
async def customer_update_workspace_preferences(
    req: dict,
    authorization: str | None = Header(default=None),
):
    if not isinstance(req, dict) or not req:
        raise HTTPException(422, "At least one workspace preference is required")
    unknown = set(req) - set(_WORKSPACE_PREFERENCE_FIELDS)
    if unknown:
        raise HTTPException(422, "Only supported display preferences may be changed here")
    for key, value in req.items():
        if key in _WORKSPACE_INTEGER_PREFERENCE_CHOICES:
            if type(value) is not int or value not in _WORKSPACE_INTEGER_PREFERENCE_CHOICES[key]:
                raise HTTPException(422, "Default chart window must be 7 or 30 days")
        elif type(value) is not bool:
            raise HTTPException(422, "Boolean workspace preferences require boolean values")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        updated_at = datetime.now(timezone.utc)
        values = {
            "customer_id": profile.id,
            "updated_at": updated_at,
            **_WORKSPACE_BOOLEAN_PREFERENCE_DEFAULTS,
            "mobile_default_timeframe_days": 30,
            **req,
        }
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            statement = pg_insert(CustomerWorkspacePreference).values(**values).on_conflict_do_update(
                index_elements=[CustomerWorkspacePreference.customer_id],
                set_={**req, "updated_at": updated_at},
            )
            await db.execute(statement)
            await db.commit()
            row = await db.get(CustomerWorkspacePreference, profile.id)
        elif dialect == "sqlite":
            statement = sqlite_insert(CustomerWorkspacePreference).values(**values).on_conflict_do_update(
                index_elements=[CustomerWorkspacePreference.customer_id],
                set_={**req, "updated_at": updated_at},
            )
            await db.execute(statement)
            await db.commit()
            row = await db.get(CustomerWorkspacePreference, profile.id)
        else:
            # Keep a conservative fallback for alternate dialects without native upsert.
            row = await db.get(CustomerWorkspacePreference, profile.id)
            if row is None:
                row = CustomerWorkspacePreference(
                    customer_id=profile.id,
                    reduce_motion=False,
                    compact_markets=False,
                    touch_feedback=True,
                    mobile_default_timeframe_days=30,
                    mobile_chart_crosshair_enabled=True,
                )
                db.add(row)
            for key, value in req.items():
                setattr(row, key, value)
            row.updated_at = updated_at
            await db.commit()
        if row is None:
            raise RuntimeError("Workspace preference upsert completed without a readable row")
        await db.refresh(row)
        return {
            "scope": "customer_only",
            "configured": True,
            "preferences": _workspace_preferences_payload(row),
        }


@app.get("/api/customer/portfolio/analytics")
async def customer_portfolio_analytics(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        await _require_feature(db, profile.id, "portfolio_analytics")
        trades = (await db.execute(select(Trade).where(Trade.customer_id == profile.id).order_by(desc(Trade.created_at)).limit(500))).scalars().all()
        closed = [t for t in trades if str(t.status).upper() in {"CLOSED", "FILLED", "SETTLED"}]
        gross = sum(abs(float(t.notional or 0.0)) for t in closed)
        fees = sum(float(t.fee or 0.0) for t in closed)
        return {"closed_trades": len(closed), "gross_notional": gross, "fees": fees, "scope": "customer_only"}


@app.get("/api/customer/portfolio/risk")
async def customer_portfolio_risk(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        await _require_feature(db, profile.id, "portfolio_risk")
        positions = (await db.execute(select(Position).where(Position.customer_id == profile.id, Position.quantity != 0))).scalars().all()
        notionals = [abs(float(p.quantity or 0.0) * float(p.mark_price or p.average_entry_price or 0.0)) for p in positions]
        total = sum(notionals)
        largest = max(notionals, default=0.0)
        return {"positions": len(positions), "gross_exposure": total, "largest_position": largest, "concentration_ratio": largest / total if total else 0.0, "scope": "customer_only"}


@app.post("/api/customer/smart-trades")
async def create_smart_trade(req: SmartTradeRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        await _require_feature(db, profile.id, "smart_trade")
        account = await _get_or_create_customer_trading_account(db, profile)
        if req.side == "BUY" and not (req.stop_loss_price < req.entry_price < req.take_profit_1):
            raise HTTPException(422, "BUY smart trade requires stop < entry < take-profit")
        if req.side == "SELL" and not (req.take_profit_1 < req.entry_price < req.stop_loss_price):
            raise HTTPException(422, "SELL smart trade requires take-profit < entry < stop")
        risk = abs(req.entry_price - req.stop_loss_price) * req.quantity
        if risk > float(account.equity) * settings.risk_per_trade * 2:
            raise HTTPException(409, "Smart trade risk exceeds the account risk guard")
        row=SmartTrade(customer_id=profile.id,trading_account_id=account.id,exchange=req.exchange,symbol=req.symbol,side=req.side,entry_price=req.entry_price,quantity=req.quantity,stop_loss_price=req.stop_loss_price,take_profit_1=req.take_profit_1,take_profit_2=req.take_profit_2,take_profit_3=req.take_profit_3,trailing_stop_pct=req.trailing_stop_pct,breakeven_at_r=req.breakeven_at_r,status="PAPER",notes=req.notes)
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"risk_cash":risk,"message":"Smart trade plan created in paper mode. A Smart Trade live execution controller is not enabled."}


@app.get("/api/customer/smart-trades")
async def list_smart_trades(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(SmartTrade).where(SmartTrade.customer_id==profile.id).order_by(desc(SmartTrade.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"symbol":r.symbol,"side":r.side,"entry":r.entry_price,"stop":r.stop_loss_price,"tp1":r.take_profit_1,"tp2":r.take_profit_2,"tp3":r.take_profit_3,"status":r.status,"created_at":r.created_at.isoformat()} for r in rows]


@app.post("/api/customer/dca-bots")
async def create_dca_bot(req: DcaBotRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"dca_bot")
        account=await _get_or_create_customer_trading_account(db,profile)
        total=req.initial_quote + sum(req.safety_order_quote*(req.volume_scale**i) for i in range(req.max_safety_orders))
        if total > float(account.equity):
            raise HTTPException(409,"DCA capital allocation exceeds available trading equity")
        row=DcaBot(customer_id=profile.id,trading_account_id=account.id,exchange=req.exchange,symbol=req.symbol,side=req.side,initial_quote=req.initial_quote,safety_order_quote=req.safety_order_quote,max_safety_orders=req.max_safety_orders,deviation_pct=req.deviation_pct,volume_scale=req.volume_scale,step_scale=req.step_scale,take_profit_pct=req.take_profit_pct,stop_loss_pct=req.stop_loss_pct,trailing_take_profit_pct=req.trailing_take_profit_pct,status="STOPPED",mode="PAPER")
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"maximum_planned_capital":total,"mode":row.mode,"message":"DCA configuration created in paper-only mode. Automatic DCA execution is not enabled."}


@app.get("/api/customer/dca-bots")
async def list_dca_bots(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(DcaBot).where(DcaBot.customer_id==profile.id).order_by(desc(DcaBot.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"symbol":r.symbol,"side":r.side,"status":r.status,"mode":r.mode,"max_safety_orders":r.max_safety_orders,"initial_quote":r.initial_quote,"safety_order_quote":r.safety_order_quote,"take_profit_pct":r.take_profit_pct,"stop_loss_pct":r.stop_loss_pct} for r in rows]


@app.post("/api/customer/dca-bots/{bot_id}/action")
async def dca_bot_action(bot_id: int, req: BotActionRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"dca_bot")
        row=(await db.execute(select(DcaBot).where(DcaBot.id==bot_id,DcaBot.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not row: raise HTTPException(404,"DCA bot not found")
        if req.action == "START":
            raise HTTPException(409, "DCA execution controller is not enabled; this configuration is paper-only")
        row.status="STOPPED"
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"mode":row.mode}


@app.post("/api/customer/grid-bots")
async def create_grid_bot(req: GridBotRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"grid_bot")
        account=await _get_or_create_customer_trading_account(db,profile)
        if req.upper_price <= req.lower_price: raise HTTPException(422,"Grid upper price must exceed lower price")
        levels=build_grid(req.lower_price,req.upper_price,req.levels,req.arithmetic)
        planned=req.quote_per_grid*req.levels
        if planned > float(account.equity): raise HTTPException(409,"Grid capital allocation exceeds available trading equity")
        row=GridBot(customer_id=profile.id,trading_account_id=account.id,exchange=req.exchange,symbol=req.symbol,grid_type=req.grid_type,lower_price=req.lower_price,upper_price=req.upper_price,levels=req.levels,arithmetic=req.arithmetic,quote_per_grid=req.quote_per_grid,take_profit_pct=req.take_profit_pct,stop_loss_pct=req.stop_loss_pct,trailing_stop_pct=req.trailing_stop_pct,status="STOPPED",mode="PAPER")
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"mode":row.mode,"planned_capital":planned,"grid_step_pct":grid_profit_pct(req.lower_price,req.upper_price,req.levels,req.arithmetic),"levels":[{"index":x.index,"price":x.price} for x in levels],"message":"Grid created in paper-only mode. Automatic Grid live execution is not enabled."}


@app.get("/api/customer/grid-bots")
async def list_grid_bots(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        await _require_feature(db,profile.id,"grid_bot")
        rows=(await db.execute(select(GridBot).where(GridBot.customer_id==profile.id).order_by(desc(GridBot.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"symbol":r.symbol,"exchange":r.exchange,"grid_type":r.grid_type,"lower_price":r.lower_price,"upper_price":r.upper_price,"levels":r.levels,"status":r.status,"mode":r.mode} for r in rows]


@app.post("/api/customer/grid-bots/{bot_id}/action")
async def grid_bot_action(bot_id:int, req:BotActionRequest, authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"grid_bot")
        row=(await db.execute(select(GridBot).where(GridBot.id==bot_id,GridBot.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not row: raise HTTPException(404,"Grid bot not found")
        if req.action == "START":
            raise HTTPException(409, "Grid execution controller is not enabled; this configuration is paper-only")
        row.status="STOPPED"
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"mode":row.mode}


@app.post("/api/customer/broker/deriv/connect")
async def customer_connect_deriv(req: DerivConnectRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        existing = (await db.execute(select(CustomerDerivAccount).where(CustomerDerivAccount.customer_id == profile.id))).scalar_one_or_none()
        if existing is None:
            await _enforce_exchange_limit(db, profile.id)
    if not settings.deriv_app_id:
        raise HTTPException(503, "Atlas Deriv application is not configured")
    broker = DerivBroker(DerivConfig(settings.deriv_app_id, req.api_token.strip(), req.account_id.strip(), timeout_seconds=settings.deriv_timeout_seconds, live=True))
    try:
        summary = await broker.preflight()
        if str(summary.get("account_id") or "") != req.account_id.strip():
            raise HTTPException(400, "Deriv account identity does not match the supplied account ID")
    except (DerivError, DerivUnknown) as exc:
        raise _safe_http_error(400, exc, "Deriv verification failed") from exc
    async with SessionLocal() as db:
        if not summary.get("trade_scope"):
            raise HTTPException(403, "Deriv credential does not present the required trade scope")
        row = (await db.execute(select(CustomerDerivAccount).where(CustomerDerivAccount.customer_id == profile.id).with_for_update())).scalar_one_or_none()
        if row is None:
            row = CustomerDerivAccount(customer_id=profile.id, account_id=req.account_id.strip(), app_id=settings.deriv_app_id, api_token=req.api_token.strip(), can_trade=True, scope_status="TRADE_SCOPE_CONFIRMED", status="VERIFIED", last_verified_at=datetime.now(timezone.utc))
            db.add(row)
        else:
            row.account_id=req.account_id.strip(); row.app_id=settings.deriv_app_id; row.api_token=req.api_token.strip(); row.can_trade=True; row.scope_status="TRADE_SCOPE_CONFIRMED"; row.status="VERIFIED"; row.last_verified_at=datetime.now(timezone.utc)
        await db.commit()
    return {"ok": True, "status": "VERIFIED", "account_id": req.account_id.strip(), "currency": summary.get("currency"), "live_execution_enabled": False, "usage": "credential_preflight_only"}


@app.post("/api/customer/deriv/preflight")
async def customer_deriv_preflight(req: DerivPreflightRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        await _require_feature(db, profile.id, "automated_entry_exit")
        row = (await db.execute(select(CustomerDerivAccount).where(CustomerDerivAccount.customer_id == profile.id))).scalar_one_or_none()
    if not row or str(row.status).upper() != "VERIFIED" or not row.can_trade:
        raise HTTPException(409, "Customer Deriv account is not connected and verified")
    broker = DerivBroker(DerivConfig(row.app_id, row.api_token, row.account_id, timeout_seconds=settings.deriv_timeout_seconds, live=True))
    try:
        result = await broker.preflight(req.currency)
        result["account_id"] = row.account_id
        result["broker"] = "deriv"
        result["mode"] = "PRECHECK_ONLY"
        result["live_execution_enabled"] = False
        return result
    except (DerivError, DerivUnknown) as exc:
        raise _safe_http_error(502, exc, "The Deriv practice broker could not complete the preflight request") from exc


@app.post("/api/customer/deriv/execute")
async def customer_deriv_execute(req: DerivTradeRequest, authorization: str | None = Header(default=None)):
    # Authenticate the caller even though execution is fail-closed. This prevents the
    # disabled endpoint from becoming an unauthenticated security-boundary exception
    # and keeps future activation contractually behind customer identity checks.
    await customer_claims(authorization, require_aal2=True)
    raise HTTPException(409, "Deriv live execution is disabled until it is integrated into AtlasRisk's unified live execution outbox and ledger path")


@app.post("/api/admin/deriv/execute")
async def admin_deriv_execute(req: DerivTradeRequest, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    raise HTTPException(409, "Deriv live execution is disabled until it is integrated into AtlasRisk's unified live execution outbox and ledger path")


@app.post("/api/admin/arbitrage/binance/live")
async def admin_binance_arbitrage_live(req: BinanceArbitrageLiveRequest, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    raise HTTPException(409, "Binance arbitrage live execution is disabled until its legs use the unified order outbox, ledger and recovery path")


@app.post("/api/customer/arbitrage/paper")
async def arbitrage_paper(req: ArbitragePaperRequest, authorization: str | None = Header(default=None)):
    if not settings.arbitrage_enabled:
        raise HTTPException(503, "Arbitrage research is disabled")
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        await _require_feature(db,profile.id,"arbitrage")
        account=await _get_or_create_customer_trading_account(db,profile)
        if req.start_quote > min(float(account.equity), settings.arbitrage_max_capital_usdt):
            raise HTTPException(409,"Arbitrage capital exceeds the configured paper allocation")
        quotes={x.symbol:TriangleQuote(x.symbol,x.bid,x.ask,x.bid_qty,x.ask_qty) for x in req.legs}
        result=evaluate_triangle(quotes, tuple((x.symbol,x.side,x.base_asset,x.quote_asset) for x in req.legs), req.start_quote, settings.arbitrage_fee_rate, settings.arbitrage_slippage_buffer_pct, settings.arbitrage_safety_buffer_pct, req.start_asset)
        status="PAPER_CANDIDATE" if result.net_edge_pct >= settings.arbitrage_min_net_edge_pct else "NO_TRADE"
        row=ArbitrageOpportunity(customer_id=profile.id,trading_account_id=account.id,exchange=settings.arbitrage_exchange,path_json=json.dumps([x.symbol for x in req.legs]),start_quote=result.start_quote,end_quote=result.end_quote,gross_edge_pct=result.gross_edge_pct,fees_pct=result.fees_pct,slippage_buffer_pct=result.slippage_buffer_pct,safety_buffer_pct=result.safety_buffer_pct,net_edge_pct=result.net_edge_pct,status=status)
        db.add(row); await db.commit()
        # Advisory-only compounding: size the *next* recommended stake off this customer's
        # own trailing simulated PAPER_CANDIDATE history, bounded by the same cap that
        # already gates every request. Never applied automatically -- the customer's next
        # start_quote is still their own choice, checked against the same cap either way.
        prior = (await db.execute(select(ArbitrageOpportunity).where(
            ArbitrageOpportunity.customer_id == profile.id, ArbitrageOpportunity.status == "PAPER_CANDIDATE",
        ).order_by(desc(ArbitrageOpportunity.created_at)).limit(100))).scalars().all()
        cumulative_pct = sum(float(r.net_edge_pct or 0.0) for r in prior)
        stake_cap = min(float(account.equity), settings.arbitrage_max_capital_usdt)
        recommendation = compounded_stake(req.start_quote, cumulative_pct, absolute_cap=stake_cap)
        return {"id":row.id,"exchange":row.exchange,"mode":"PAPER","status":status,"path":list(result.path),"start_quote":result.start_quote,"end_quote":result.end_quote,"gross_edge_pct":result.gross_edge_pct,"fees_pct":result.fees_pct,"slippage_buffer_pct":result.slippage_buffer_pct,"safety_buffer_pct":result.safety_buffer_pct,"net_edge_pct":result.net_edge_pct,"reason":result.reason,"executable":bool(result.executable and status=="PAPER_CANDIDATE"),"live_execution_enabled":False,"recommended_next_stake":{"stake":recommendation.stake,"floor":recommendation.floor,"ceiling":recommendation.ceiling,"cumulative_simulated_edge_pct":recommendation.cumulative_realized_pct,"rationale":recommendation.rationale,"basis":"simulated_paper_history_only"}}




@app.post("/api/customer/execution-plan")
async def customer_execution_plan(req: ExecutionPlanRequest, authorization: str | None = Header(default=None)):
    """Cost-aware execution planning only; never submits an exchange order."""
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        await _require_feature(db, profile.id, "arbitrage")
    try:
        levels = [BookLevel(float(x["price"]), float(x["quantity"])) for x in req.levels]
        plan = build_execution_plan(
            side=req.side, quantity=req.quantity, best_price=req.best_price, levels=levels,
            maker_fee_bps=req.maker_fee_bps, taker_fee_bps=req.taker_fee_bps,
            latency_ms=req.latency_ms, short_term_vol_bps_per_s=req.short_term_vol_bps_per_s,
            max_adverse_bps=req.max_adverse_bps, urgency=req.urgency,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _safe_http_error(400, exc, "Invalid request") from exc
    return {**execution_plan_payload(plan), "execution_authority": False, "mode": "RESEARCH_ONLY"}


@app.get("/api/customer/arbitrage/opportunities")
async def list_arbitrage_opportunities(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        await _require_feature(db,profile.id,"arbitrage")
        rows=(await db.execute(select(ArbitrageOpportunity).where(ArbitrageOpportunity.customer_id==profile.id).order_by(desc(ArbitrageOpportunity.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"exchange":r.exchange,"path":json.loads(r.path_json or "[]"),"gross_edge_pct":r.gross_edge_pct,"fees_pct":r.fees_pct,"net_edge_pct":r.net_edge_pct,"status":r.status,"created_at":r.created_at.isoformat()} for r in rows]


@app.post("/api/customer/webhooks")
async def create_customer_webhook(req:WebhookCreateRequest, authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"webhooks")
        secret=uuid.uuid4().hex+uuid.uuid4().hex
        exists=(await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.customer_id==profile.id,WebhookEndpoint.name==req.name))).scalar_one_or_none()
        if exists: raise HTTPException(409,"Webhook name already exists")
        row=WebhookEndpoint(customer_id=profile.id,name=req.name,secret_hash=hashlib.sha256(secret.encode()).hexdigest(),status="ACTIVE")
        db.add(row); await db.commit()
        return {"id":row.id,"name":row.name,"secret":secret,"warning":"Store this secret now. Atlas never displays it again."}


@app.get("/api/customer/webhooks")
async def list_customer_webhooks(authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        await _require_feature(db,profile.id,"webhooks")
        rows=(await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.customer_id==profile.id).order_by(desc(WebhookEndpoint.created_at)))).scalars().all()
        return [{"id":r.id,"name":r.name,"status":r.status,"created_at":r.created_at.isoformat(),"last_used_at":r.last_used_at.isoformat() if r.last_used_at else None,"url":f"/api/webhooks/{r.id}"} for r in rows]


@app.post("/api/webhooks/{endpoint_id}")
async def receive_customer_webhook(endpoint_id:int, request:Request, x_atlas_webhook_token: str | None = Header(default=None), x_atlas_event_id:str|None=Header(default=None)):
    # Stream the payload and stop at the route-specific limit; never buffer an
    # oversized webhook body before rejecting it.
    raw = await read_limited_body(request, _CUSTOMER_WEBHOOK_MAX_BODY_BYTES)
    async with SessionLocal() as db:
        endpoint=(await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.id==endpoint_id,WebhookEndpoint.status=="ACTIVE"))).scalar_one_or_none()
        if not endpoint: raise HTTPException(404,"Webhook endpoint not found")
        if not x_atlas_webhook_token or not _constant_time_text_equal(hashlib.sha256(x_atlas_webhook_token.encode()).hexdigest(), endpoint.secret_hash):
            raise HTTPException(401,"Invalid webhook credential")
        event_id=(x_atlas_event_id or hashlib.sha256(raw).hexdigest())[:160]
        existing=(await db.execute(select(WebhookEvent).where(WebhookEvent.endpoint_id==endpoint.id,WebhookEvent.event_id==event_id))).scalar_one_or_none()
        if existing: return {"accepted":True,"duplicate":True,"event_id":event_id}
        try: payload=json.loads(raw.decode("utf-8"))
        except Exception: raise HTTPException(400,"Webhook body must be JSON")
        db.add(WebhookEvent(endpoint_id=endpoint.id,event_id=event_id,payload_json=json.dumps(payload,separators=(",",":")),status="RECEIVED"))
        endpoint.last_used_at=datetime.now(timezone.utc)
        try:
            await db.commit()
        except IntegrityError:
            # A parallel delivery of the same event won the unique endpoint/event race.
            await db.rollback()
            raced = (await db.execute(select(WebhookEvent).where(
                WebhookEvent.endpoint_id == endpoint_id,
                WebhookEvent.event_id == event_id,
            ))).scalar_one_or_none()
            if raced is None:
                raise
            return {"accepted": True, "duplicate": True, "event_id": event_id}
        return {"accepted":True,"duplicate":False,"event_id":event_id,"action":"RECEIVED_ONLY"}


@app.get("/api/customer/connectors")
async def customer_connectors(authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(ExchangeConnector).where(ExchangeConnector.enabled==True).order_by(ExchangeConnector.name))).scalars().all()
        return [{"name":r.name,"market_types":r.market_types.split(","),"capabilities":json.loads(r.capabilities_json or "{}") } for r in rows]


def _scanner_metrics(df):
    close=df.close.astype(float); volume=df.volume.astype(float)
    ema20=close.ewm(span=20,adjust=False).mean().iloc[-1]; ema50=close.ewm(span=50,adjust=False).mean().iloc[-1]
    delta=close.diff(); gain=delta.clip(lower=0).rolling(14).mean(); loss=(-delta.clip(upper=0)).rolling(14).mean(); rs=gain/loss.replace(0,pd.NA); rsi=float((100-(100/(1+rs))).iloc[-1]) if pd.notna(rs.iloc[-1]) else 50.0
    atr=(df.high-df.low).rolling(14).mean().iloc[-1]; last=float(close.iloc[-1]); vol_ratio=float(volume.iloc[-1]/max(volume.rolling(20).mean().iloc[-1],1e-12))
    trend=1 if ema20>ema50 else -1
    momentum=1 if last>float(close.iloc[-2]) else -1
    breakout=1 if last>=float(close.iloc[-21:-1].max()) else (-1 if last<=float(close.iloc[-21:-1].min()) else 0)
    score=max(-1,min(1,0.45*trend+0.25*momentum+0.2*breakout+0.1*(1 if 50<=rsi<=70 else -1 if rsi>80 or rsi<30 else 0)))
    return {"price":last,"rsi":rsi,"ema20":float(ema20),"ema50":float(ema50),"atr":float(atr),"volume_ratio":vol_ratio,"score":float(score),"signal":"LONG" if score>=0.35 else "SHORT" if score<=-0.35 else "WATCH"}


# Process-wide bound on concurrent scanner fetch threads (each builds its own CCXT client).
_SCANNER_SEMAPHORE = asyncio.Semaphore(_SCANNER_MAX_CONCURRENT_FETCHES)


@app.get("/api/customer/market-scanner")
async def customer_market_scanner(
    exchange: str = "binance",
    asset_class: str = "crypto",
    symbols: str | None = None,
    authorization: str | None = Header(default=None),
):
    """Read-only customer scanner for crypto, FX, and practice-only commodities."""
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=False)
        await _require_feature(db, profile.id, "market_scanner")

    asset = str(asset_class or "crypto").strip().lower()
    if asset not in {"crypto", "forex", "commodity"}:
        raise HTTPException(422, "Unsupported scanner asset class")
    default_symbols = {
        "crypto": "BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT,XRP/USDT:USDT",
        "forex": "EUR_USD,GBP_USD,USD_JPY,AUD_USD,USD_CAD",
        "commodity": "XAU_USD,XAG_USD,WTICO_USD,BCO_USD,NATGAS_USD",
    }[asset]
    requested = _scanner_normalize_symbols(symbols if symbols is not None else default_symbols)
    if not requested:
        raise HTTPException(422, "At least one valid market symbol is required")

    provider = ""
    if asset == "crypto":
        import ccxt
        if exchange not in ccxt.exchanges:
            raise HTTPException(422, "Unsupported exchange")
        provider = exchange
        fetch = lambda symbol: fetch_crypto(symbol, exchange, "15m", 30, True)
    elif asset == "forex":
        allowed_fx = {
            _normalize_oanda_instrument(symbol)
            for symbol in settings.adaptive_established_fx_symbols.split(",")
            if symbol.strip()
        }
        normalized_symbols = list(dict.fromkeys(
            _normalize_oanda_instrument(symbol) for symbol in requested
        ))
        if not normalized_symbols or any(symbol not in allowed_fx for symbol in normalized_symbols):
            raise HTTPException(422, "FX scanner symbols must belong to the configured major currency universe")
        requested = normalized_symbols
        use_oanda_practice = bool(
            settings.forex_broker == "oanda"
            and settings.oanda_practice
            and settings.oanda_account_id
            and settings.oanda_api_token
        )
        if use_oanda_practice:
            provider = "oanda_practice"
            fetch = lambda symbol: fetch_forex_oanda(symbol, "15m", 30)
        else:
            provider = "yfinance_fx"
            fetch = lambda symbol: fetch_forex(symbol, "15m", 30)
    else:
        use_oanda_practice = bool(
            settings.forex_broker == "oanda"
            and settings.oanda_practice
            and settings.oanda_account_id
            and settings.oanda_api_token
        )
        if not use_oanda_practice:
            raise HTTPException(
                503,
                "Commodity market scanning requires explicitly configured OANDA practice credentials; no live provider is used",
            )
        allowed_commodities = {
            _normalize_oanda_instrument(symbol)
            for symbol in settings.adaptive_established_commodity_symbols.split(",")
            if symbol.strip()
        }
        normalized_symbols = list(dict.fromkeys(
            _normalize_oanda_instrument(symbol) for symbol in requested
        ))
        if not normalized_symbols or any(symbol not in allowed_commodities for symbol in normalized_symbols):
            raise HTTPException(422, "Commodity scanner symbols must belong to the configured established instrument universe")
        requested = normalized_symbols
        provider = "oanda_practice"
        fetch = lambda symbol: fetch_forex_oanda(symbol, "15m", 30)

    results = await _scanner_scan_symbols(
        requested,
        fetch=fetch,
        metrics=_scanner_metrics,
        semaphore=_SCANNER_SEMAPHORE,
        logger=logging.getLogger(__name__),
    )
    for result in results:
        result["asset_class"] = asset
        result["data_source"] = provider
    return {
        "asset_class": asset,
        "exchange": provider,
        "timeframe": "15m",
        "data_source": provider,
        "read_only": True,
        "results": sorted(
            results,
            key=lambda item: abs(float(item.get("score", 0) or 0)),
            reverse=True,
        ),
    }

@app.get("/api/customer/market-intelligence")
async def customer_market_intelligence(authorization: str | None = Header(default=None)):
    """Fresh research context: prices, macro headlines, trend state and risk flags.

    This endpoint is advisory/research-only. It never creates orders or changes risk limits.
    """
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        from .market_intelligence import gather_market_intelligence
        symbols = [s.strip() for s in settings.research_symbols.split(",") if s.strip()]
        intelligence = await gather_market_intelligence(
            symbols=symbols, yahoo_period="1y", alpha_vantage_api_key=settings.alpha_vantage_api_key
        )
        intelligence.pop("histories", None)
        intelligence["customer_id"] = profile.id
        return intelligence


@app.post("/api/customer/alerts")
async def create_alert(req: AlertRequest, authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"alerts")
        row=CustomerAlert(customer_id=profile.id,alert_type=req.alert_type,symbol=req.symbol,threshold=req.threshold,condition=req.condition,channel=req.channel,message=req.message,status="CONFIGURED")
        db.add(row); await db.commit()
        return {"id":row.id,"status":row.status,"message":"Alert configuration saved. Automatic alert evaluation is not currently enabled; external delivery is also unavailable until a notification worker is configured."}


@app.get("/api/customer/alerts")
async def list_alerts(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(CustomerAlert).where(CustomerAlert.customer_id==profile.id).order_by(desc(CustomerAlert.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"type":r.alert_type,"symbol":r.symbol,"threshold":r.threshold,"condition":r.condition,"channel":r.channel,"status":r.status,"message":r.message,"triggered_at":r.triggered_at.isoformat() if r.triggered_at else None} for r in rows]


_BENCHMARK_CAPTURE_RETENTION_DAYS = 90


@app.get("/api/customer/benchmark-captures")
async def customer_benchmark_capture_status(authorization: str | None = Header(default=None)):
    """Return only the signed-in customer's count of unexpired opted-in captures."""
    async with SessionLocal() as db:
        profile, _claims = await get_customer(authorization, db, require_aal2=False)
        from .benchmark_capture import benchmark_capture_permissions
        permissions = await benchmark_capture_permissions(db)
        if not permissions["can_select"]:
            return {
                "status": "UNAVAILABLE",
                "count": None,
                "retention_days": _BENCHMARK_CAPTURE_RETENTION_DAYS,
                "consent_version": "atlas-strategy-benchmark-v1",
                "reason": "benchmark capture storage is unavailable to this read-only runtime",
            }
        now = datetime.now(timezone.utc)
        count = int((await db.execute(
            select(func.count(BenchmarkPromptCapture.id)).where(
                BenchmarkPromptCapture.customer_id == profile.id,
                BenchmarkPromptCapture.expires_at > now,
            )
        )).scalar_one() or 0)
        await db.commit()
        return {
            "status": "AVAILABLE", "count": count,
            "retention_days": _BENCHMARK_CAPTURE_RETENTION_DAYS,
            "consent_version": "atlas-strategy-benchmark-v1",
        }


@app.delete("/api/customer/benchmark-captures")
async def customer_delete_benchmark_captures(authorization: str | None = Header(default=None)):
    """Delete every benchmark submission owned by the authenticated customer."""
    async with SessionLocal() as db:
        profile, _claims = await get_customer(authorization, db, require_aal2=True)
        from .benchmark_capture import benchmark_capture_permissions, lock_customer_benchmark_captures
        permissions = await benchmark_capture_permissions(db)
        if not permissions["can_delete"]:
            raise HTTPException(
                status_code=503,
                detail="Benchmark submissions are unavailable in this read-only runtime",
            )
        async with db.begin_nested():
            await lock_customer_benchmark_captures(db, int(profile.id))
            result = await db.execute(
                delete(BenchmarkPromptCapture).where(
                    BenchmarkPromptCapture.customer_id == profile.id
                )
            )
        await db.commit()
        return {"deleted": int(result.rowcount or 0), "remaining": 0}


@app.post("/api/customer/strategy-lab/candidates")
async def create_strategy_candidate(req: StrategyLabRequest, authorization: str | None = Header(default=None)):
    _assert_established_noncrypto(MarketRequest(asset=req.asset, symbol=req.symbol, exchange=req.exchange, timeframe=req.timeframe or "1h", days=req.days))
    if req.asset in {"forex", "commodity"}:
        req.symbol = _normalize_oanda_instrument(req.symbol); req.exchange = "oanda"
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db, profile.id, "strategy_builder")
        try:
            generated = await generate_strategy_draft(
                prompt=req.prompt,
                name=req.name,
                asset=req.asset,
                symbol=req.symbol,
                timeframe=req.timeframe,
            )
        except NativeAIInputError as exc:
            raise HTTPException(
                422,
                "Invalid strategy market symbol. Use only letters, digits, /, _, :, ., or - (maximum 80 characters).",
            ) from exc
        except AIProviderError as exc:
            raise _safe_http_error(503, exc, "Strategy generation is temporarily unavailable") from exc
        await _consume_ai_credit(db, profile.id, "strategy_builder_generation")
        spec = generated["strategy"]
        candidate_timeframe = req.timeframe or next(
            (
                value for value in spec.get("timeframes", [])
                if isinstance(value, str)
                and value in {"5m", "15m", "30m", "1h", "4h", "1d"}
            ),
            "1h",
        )
        spec["requested_market"] = {
            "asset": req.asset,
            "symbol": req.symbol,
            "exchange": req.exchange,
            "timeframe": candidate_timeframe,
        }
        spec["live_authority"] = False
        spec["ai_provider"] = generated["ai"]
        benchmark_capture = {"status": "NOT_REQUESTED"}
        if req.benchmark_opt_in:
            from .benchmark_capture import capture_strategy_prompt
            benchmark_capture = await capture_strategy_prompt(
                db,
                customer_id=int(profile.id),
                prompt=req.prompt,
                native_output={"strategy": spec, "ai": generated["ai"]},
                asset=req.asset,
                symbol=req.symbol,
                exchange=req.exchange,
                timeframe=candidate_timeframe,
            )
        row=StrategyCandidate(customer_id=profile.id,name=req.name,asset=req.asset,symbol=req.symbol,exchange=req.exchange,timeframe=candidate_timeframe,spec_json=json.dumps(spec,separators=(",",":")))
        db.add(row); await db.commit(); await db.refresh(row)
        return {"id":row.id,"status":row.status,"spec":spec,"next":"RUN_BACKTEST", "benchmark_capture": benchmark_capture}

def _candidate_backtest_config(spec: dict[str, Any]) -> StrategyConfig:
    """Build the backtest config from the candidate's actual supported stop/target parameters."""
    if not isinstance(spec, dict):
        raise ValueError("Strategy candidate specification must be an object")
    try:
        stop_atr = float(spec["stop_loss_atr"])
        target_rr = float(spec["take_profit_rr"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Candidate stop-loss ATR and take-profit reward/risk are required for validation") from exc
    if not math.isfinite(stop_atr) or not 0.1 <= stop_atr <= 10.0:
        raise ValueError("Candidate stop-loss ATR must be finite and within [0.1, 10]")
    if not math.isfinite(target_rr) or not 0.1 <= target_rr <= 10.0:
        raise ValueError("Candidate take-profit reward/risk must be finite and within [0.1, 10]")
    return StrategyConfig(stop_atr=stop_atr, take_profit_atr=stop_atr * target_rr)


@app.post("/api/customer/strategy-lab/candidates/{candidate_id}/validate")
async def validate_strategy_candidate(candidate_id:int, authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        row=(await db.execute(select(StrategyCandidate).where(StrategyCandidate.id==candidate_id,StrategyCandidate.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not row: raise HTTPException(404,"Strategy candidate not found")
        req=CustomerBotStartRequest(asset=row.asset,symbol=row.symbol,exchange=row.exchange,timeframe=row.timeframe,days=365,autonomous=False)
    try:
        df=await _fetch_customer_oanda_data(profile.id,req) if row.asset in {"forex","commodity"} else await asyncio.to_thread(market_data,req)
        spec=json.loads(row.spec_json or "{}")
        candidate_config=_candidate_backtest_config(spec)
        result=await asyncio.to_thread(backtest_all_strategies,df,candidate_config,5.5,2.0,True,row.asset,5,800,settings.research_ai_threshold)
        # Persist every Strategy Lab evaluation in the existing append-only DB
        # trial ledger. This is prospective audit history, not a substitute for
        # the signed comparable-trial archive required by the promotion gate.
        trial_archive_recording = await archive_research_trials(result, req)
        result["trial_archive_recording"] = trial_archive_recording
        rows=result.get("strategies",[])
        family_map={"TREND":"trend","MOMENTUM":"momentum","BREAKOUT":"breakout","MEAN_REVERSION":"mean_reversion","ENSEMBLE":"ensemble"}
        family=str(spec.get("strategy_family") or "ENSEMBLE").upper()
        selected_name=family_map.get(family,"ensemble")
        selected=next((x for x in rows if x.get("strategy")==selected_name),None) or {}
        gate={"strategy_family":family,"validated_component":selected_name,"validated_stop_loss_atr":candidate_config.stop_atr,"validated_take_profit_atr":candidate_config.take_profit_atr,"validated_take_profit_rr":candidate_config.take_profit_atr/candidate_config.stop_atr,"evidence_level":(selected.get("evidence") or {}).get("evidence_level"),"sharpe":float(selected.get("sharpe",0)),"max_drawdown":float(selected.get("max_drawdown",-1)),"trades":int(selected.get("trades",0)),"total_return":float(selected.get("total_return",0))}
        oos=result.get("validation",{}).get("per_strategy_oos",{}).get(selected_name,{})
        folds=oos.get("folds",[]) or []
        positive_ratio=(sum(1 for f in folds if float(f.get("total_return",0))>0)/len(folds)) if folds else 0.0
        gate["oos_total_return"]=float(oos.get("oos_total_return",-1))
        gate["oos_positive_fold_ratio"]=positive_ratio
        oos_gate=oos_promotion_gate(oos,min_dsr=settings.research_min_deflated_sharpe,require_cost_stress=settings.research_require_cost_stress,min_folds=settings.strategy_oos_min_folds,min_total_return=settings.research_min_oos_total_return,min_positive_fold_ratio=settings.research_min_oos_positive_fold_ratio,max_negative_fold_return=settings.strategy_oos_max_negative_fold_return,require_last_fold_positive=settings.strategy_oos_require_last_fold_positive,min_sharpe=settings.strategy_oos_min_sharpe,max_drawdown=settings.strategy_oos_max_drawdown,min_trades=settings.strategy_oos_min_trades)
        gate["oos_gate"]=oos_gate
        archive_recording_ok = trial_archive_recording.get("status") in {"APPENDED", "REPLAYED"}
        validation_unavailable = (
            not archive_recording_ok
            or oos.get("status") != "OK"
            or oos.get("trial_registry_complete") is not True
            or not isinstance(oos.get("deflated_sharpe"), (int, float))
            or not math.isfinite(float(oos.get("deflated_sharpe", float("nan"))))
            or oos.get("financing_cost_model_complete") is not True
            or oos.get("intrabar_stop_target_model_complete") is not True
        )
        gate["validation_available"] = not validation_unavailable
        if not archive_recording_ok:
            gate["validation_unavailable_reason"] = "TRIAL_HISTORY_RECORDING_FAILED"
        elif validation_unavailable:
            gate["validation_unavailable_reason"] = "COMPLETE_COMPARABLE_TRIAL_HISTORY_AND_DEFLATED_SHARPE_REQUIRED"
        gate["robustness_monte_carlo"]=monte_carlo_bootstrap([float(x) for x in (oos.get("oos_return_sample") or [])],trials=500)
        # The selected-on metrics above remain visible for diagnosis only. They
        # never contribute to the promotion decision.
        gate["display_only"] = {
            "in_sample_sharpe": float(selected.get("sharpe", 0.0)),
            "in_sample_max_drawdown": float(selected.get("max_drawdown", -1.0)),
            "in_sample_note": "Selected-on data. Diagnostic only; never a pass criterion.",
        }
        from .strategy_lab_validation import (
            record_validation_unavailable_reason,
            strategy_lab_candidate_passes,
            uncompiled_candidate_safeguards,
        )
        passed, oos_metrics = strategy_lab_candidate_passes(
            oos_gate,
            validation_available=not validation_unavailable,
            min_sharpe=settings.adaptive_min_sharpe,
            max_drawdown=settings.adaptive_max_drawdown,
            min_trades=settings.adaptive_min_trades,
            min_total_return=settings.adaptive_min_total_return,
        )
        gate["oos"] = oos_metrics
        uncompiled_safeguards = uncompiled_candidate_safeguards(spec)
        if uncompiled_safeguards:
            # The current Strategy Lab backtest evaluates the supported family and
            # stop/target configuration only. Do not let descriptive Native AI profile
            # rules appear to have been validated when they were never executed.
            passed = False
            validation_unavailable = True
            gate["validation_available"] = False
            record_validation_unavailable_reason(
                gate, "UNCOMPILED_STRATEGY_SAFEGUARDS"
            )
            gate["uncompiled_safeguards"] = uncompiled_safeguards
            result["strategy_condition_validation"] = {
                "status": "UNCOMPILED",
                "blocked_conditions": uncompiled_safeguards,
                "message": (
                    "The Strategy Lab backtest did not execute these Native AI safeguards; "
                    "this result is diagnostic only and cannot be VALIDATED."
                ),
            }
    except Exception as exc:
        result={"status":"ERROR","error":str(exc)}; gate={"validation_available":False,"validation_unavailable_reason":"RESEARCH_VALIDATION_ERROR"}; passed=False; oos={}; validation_unavailable=True
    async with SessionLocal() as db:
        row=(await db.execute(select(StrategyCandidate).where(StrategyCandidate.id==candidate_id,StrategyCandidate.customer_id==profile.id).with_for_update())).scalar_one()
        row.backtest_json=json.dumps(result,default=str); row.oos_json=json.dumps(oos,default=str)
        status = "VALIDATED" if passed else ("VALIDATION_UNAVAILABLE" if validation_unavailable else "REJECTED")
        row.status=status; row.live_approved=False
        # Keep an immutable history of every attempt; the candidate row only holds the latest.
        prior=(await db.execute(select(func.count(StrategyCandidateRun.id)).where(StrategyCandidateRun.candidate_id==candidate_id))).scalar_one()
        attempt=int(prior or 0)+1
        db.add(StrategyCandidateRun(candidate_id=candidate_id,attempt=attempt,backtest_json=json.dumps(result,default=str),oos_json=json.dumps(oos,default=str),gate_json=json.dumps(gate,default=str),passed=bool(passed)))
        await db.commit()
    return {"candidate_id":candidate_id,"attempt":attempt,"status":status,"gate":gate,"oos":oos,"promotion_requires_explicit_live_approval":True,"validation_scope":"Atlas-supported strategy family only; uncompiled Native AI profile safeguards block VALIDATED status and remain research specifications until the backtester executes them.","real_money_execution":False}

@app.get("/api/customer/strategy-lab/candidates/{candidate_id}/runs")
async def list_strategy_candidate_runs(candidate_id:int, authorization:str|None=Header(default=None)):
    """Validation history for one candidate, newest first, with deltas vs the previous attempt."""
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        owned=(await db.execute(select(StrategyCandidate.id).where(StrategyCandidate.id==candidate_id,StrategyCandidate.customer_id==profile.id))).scalar_one_or_none()
        if owned is None: raise HTTPException(404,"Strategy candidate not found")
        rows=(await db.execute(select(StrategyCandidateRun).where(StrategyCandidateRun.candidate_id==candidate_id).order_by(desc(StrategyCandidateRun.attempt)).limit(50))).scalars().all()
        out=[]
        for r in rows:
            gate=json.loads(r.gate_json or "{}")
            out.append({"attempt":r.attempt,"passed":r.passed,"gate":gate,"created_at":r.created_at.isoformat()})
        for i in range(len(out)-1):
            cur,prev=out[i]["gate"],out[i+1]["gate"]
            out[i]["delta_vs_previous"]={k:round(float(cur.get(k,0))-float(prev.get(k,0)),6) for k in ("sharpe","max_drawdown","total_return","oos_total_return") if k in cur and k in prev}
        return out

@app.post("/api/customer/strategy-lab/candidates/{candidate_id}/approve-live")
async def approve_strategy_candidate(candidate_id:int, authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        row=(await db.execute(select(StrategyCandidate).where(StrategyCandidate.id==candidate_id,StrategyCandidate.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not row: raise HTTPException(404,"Strategy candidate not found")
        if row.status!="VALIDATED": raise HTTPException(409,"Only validated candidates can be approved")
        row.live_approved=True; row.status="VALIDATED"; await db.commit()
        await _audit("STRATEGY_CANDIDATE_LIVE_APPROVED",{"candidate_id":candidate_id,"customer_id":profile.id})
        return {"candidate_id":candidate_id,"live_approved":True,"execution_authority":False,"note":"Approval permits use by an autonomous bot; risk/execution gates remain authoritative."}

@app.get("/api/customer/strategy-lab/candidates")
async def list_strategy_candidates(authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(StrategyCandidate).where(StrategyCandidate.customer_id==profile.id).order_by(desc(StrategyCandidate.created_at)).limit(50))).scalars().all()
        return [{"id":r.id,"name":r.name,"asset":r.asset,"symbol":r.symbol,"exchange":r.exchange,"timeframe":r.timeframe,"status":r.status,"live_approved":r.live_approved,"created_at":r.created_at.isoformat()} for r in rows]

@app.post("/api/customer/executors")
async def create_customer_executor(req:ExecutorCreateRequest, authorization:str|None=Header(default=None)):
    if req.asset in {"forex","commodity"}: req.exchange="oanda"; req.symbol=_normalize_oanda_instrument(req.symbol)
    cfg=ExecutorConfig(kind=req.kind,total_quantity=req.total_quantity,slices=req.slices,interval_seconds=req.interval_seconds,max_slippage_bps=req.max_slippage_bps,stop_loss_price=req.stop_loss_price,take_profit_price=req.take_profit_price)
    try: validate=build_executor_plan(cfg,market_price=1.0)
    except ExecutorValidationError as exc: raise _safe_http_error(422, exc, "Invalid executor configuration") from exc
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True); await _enforce_strategy_limit(db, profile.id); account=await _get_or_create_customer_trading_account(db,profile)
        if req.mode == "LIVE":
            if req.asset in {"forex", "commodity"}:
                raise HTTPException(403, "OANDA customer automation is demo/paper-only; live Forex and commodities are disabled")
            plan,_=await _subscription_entitlements(db,profile.id); state=await db.get(AppState,1)
            if not plan.get("live") or not settings.customer_live_trading_enabled or not state or state.kill_switch or not state.live_enabled or settings.paper_trading:
                raise HTTPException(403,"Live executor is not currently permitted")
            try:
                await assert_live_system_enabled(
                    db, asset=req.asset, customer_id=profile.id, exchange=req.exchange,
                    side=req.side.lower(), quantity=max(0.000001, float(req.total_quantity)), reduce_only=False,
                )
            except LiveExecutionBlocked as exc:
                raise _safe_http_error(403, exc, "Live executor cannot be armed") from exc
        config={**validate,"side":req.side}
        row=TradeExecutor(customer_id=profile.id,trading_account_id=account.id,kind=req.kind,asset=req.asset,exchange=req.exchange,symbol=req.symbol,timeframe=req.timeframe,config_json=json.dumps(config,separators=(",",":")),target_quantity=req.total_quantity,status="ARMED",mode=req.mode,live_approved=(req.mode=="LIVE"),next_run_at=datetime.now(timezone.utc))
        db.add(row); await db.commit(); await db.refresh(row)
        return {"id":row.id,"status":row.status,"kind":row.kind,"plan":config,"execution_authority":bool(row.mode == "LIVE" and row.live_approved)}

@app.get("/api/customer/executors")
async def list_customer_executors(authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(TradeExecutor).where(TradeExecutor.customer_id==profile.id).order_by(desc(TradeExecutor.created_at)).limit(100))).scalars().all()
        return [{"id":r.id,"kind":r.kind,"asset":r.asset,"exchange":r.exchange,"symbol":r.symbol,"status":r.status,"mode":r.mode,"live_approved":r.live_approved,"executed_quantity":r.executed_quantity,"target_quantity":r.target_quantity,"next_run_at":r.next_run_at.isoformat() if r.next_run_at else None,"last_error":r.last_error} for r in rows]

@app.post("/api/customer/executors/{executor_id}/action")
async def customer_executor_action(executor_id:int, req:BotActionRequest, authorization:str|None=Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        row=(await db.execute(select(TradeExecutor).where(TradeExecutor.id==executor_id,TradeExecutor.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not row: raise HTTPException(404,"Executor not found")
        action=req.action.upper()
        if action=="STOP": row.status="STOPPED"; row.next_run_at=None
        elif action=="START":
            if str(row.mode).upper() == "LIVE":
                cfg = json.loads(row.config_json or "{}")
                try:
                    await assert_live_system_enabled(
                        db, asset=row.asset, customer_id=profile.id, exchange=row.exchange,
                        side=str(cfg.get("side", "buy")).lower(), quantity=max(0.000001, float(row.target_quantity or 0)), reduce_only=False,
                    )
                except LiveExecutionBlocked as exc:
                    raise _safe_http_error(403, exc, "Live executor cannot be started") from exc
            row.status="ARMED"; row.next_run_at=datetime.now(timezone.utc); row.last_error=""
        elif action=="APPROVE_LIVE":
            if row.asset in {"forex", "commodity"}:
                raise HTTPException(403, "OANDA customer automation is demo/paper-only; live Forex and commodities are disabled")
            plan,_=await _subscription_entitlements(db,profile.id); state=await db.get(AppState,1)
            if not plan.get("live") or not settings.customer_live_trading_enabled or not state or state.kill_switch or not state.live_enabled or settings.paper_trading:
                raise HTTPException(403,"Live execution is not currently permitted")
            row.mode="LIVE"; row.live_approved=True; row.status="ARMED"; row.next_run_at=datetime.now(timezone.utc)
        else: raise HTTPException(422,"Unsupported executor action")
        await db.commit(); return {"id":row.id,"status":row.status}

@app.post("/api/customer/strategy-builder")
async def strategy_builder(req: StrategyBuilderRequest, authorization: str | None = Header(default=None)):
    """Compatibility alias for Strategy Lab candidate creation.

    This endpoint used to create a StrategyDraft row that had no backtest, validation or
    promotion path at all (a dead end: its own response told the user to "run backtest"
    but nothing accepted a StrategyDraft). It now creates a StrategyCandidate, which has
    the full validate -> approve-live lifecycle. The response keeps the legacy keys.
    """
    # Keep the compatibility route explicitly authenticated at the HTTP boundary rather than
    # relying on create_strategy_candidate() as an implicit security side effect.
    await customer_claims(authorization, require_aal2=True)
    lab_req = StrategyLabRequest(name=req.name, prompt=req.prompt, asset=req.asset, symbol=req.symbol,
                                 exchange=req.exchange, timeframe=req.timeframe,
                                  benchmark_opt_in=req.benchmark_opt_in)
    created = await create_strategy_candidate(lab_req, authorization)
    spec = created["spec"]
    return {
        "id": created["id"],
        "candidate_id": created["id"],
        "name": req.name,
        "strategy": spec,
        "ai": spec.get("ai_provider"),
        "status": created["status"],
        "benchmark_capture": created.get("benchmark_capture", {"status": "NOT_REQUESTED"}),
        "next_step": "POST /api/customer/strategy-lab/candidates/{id}/validate to backtest and walk-forward validate this strategy.".replace("{id}", str(created["id"])),
    }


@app.post("/api/customer/strategy-builder/{draft_id}/promote")
async def promote_strategy_draft(draft_id: int, authorization: str | None = Header(default=None)):
    """Rescue a legacy StrategyDraft by converting it into a validatable StrategyCandidate."""
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=True)
        await _require_feature(db,profile.id,"strategy_builder")
        draft=(await db.execute(select(StrategyDraft).where(StrategyDraft.id==draft_id,StrategyDraft.customer_id==profile.id).with_for_update())).scalar_one_or_none()
        if not draft: raise HTTPException(404,"Strategy draft not found")
        if draft.status=="PROMOTED": raise HTTPException(409,"Draft was already promoted")
        spec=json.loads(draft.strategy_json or "{}")
        market=spec.get("requested_market") or {}
        asset=str(market.get("asset") or "crypto")
        if asset not in {"crypto","forex","commodity"}: asset="crypto"
        timeframe=str(market.get("timeframe") or "1h")
        if timeframe not in {"5m","15m","30m","1h","4h","1d"}: timeframe="1h"
        symbol=str(market.get("symbol") or "BTC/USDT:USDT")[:80]
        exchange=str(market.get("exchange") or ("oanda" if asset!="crypto" else "binance"))[:50]
        spec["requested_market"]={"asset":asset,"symbol":symbol,"exchange":exchange,"timeframe":timeframe}
        spec["live_authority"]=False
        spec["promoted_from_draft_id"]=draft.id
        row=StrategyCandidate(customer_id=profile.id,name=draft.name,asset=asset,symbol=symbol,exchange=exchange,timeframe=timeframe,spec_json=json.dumps(spec,separators=(",",":")))
        draft.status="PROMOTED"
        db.add(row); await db.commit(); await db.refresh(row)
        return {"candidate_id":row.id,"draft_id":draft.id,"status":row.status,"next":"RUN_BACKTEST"}


@app.get("/api/customer/strategy-builder")
async def list_strategy_drafts(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile,_=await get_customer(authorization,db,require_aal2=False)
        rows=(await db.execute(select(StrategyDraft).where(StrategyDraft.customer_id==profile.id).order_by(desc(StrategyDraft.created_at)).limit(50))).scalars().all()
        return [{"id":r.id,"name":r.name,"prompt":r.prompt,"strategy":json.loads(r.strategy_json or "{}"),"status":r.status,"created_at":r.created_at.isoformat()} for r in rows]


@app.post("/api/customer/withdrawals")
async def customer_create_withdrawal(req: CustomerWithdrawalCreate, authorization: str | None = Header(default=None), x_withdrawal_step_up: str | None = Header(default=None), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    if not settings.withdrawals_enabled:
        raise HTTPException(403, "Withdrawals are currently disabled")
    if req.network.upper() != "TRON" or not _tron_base58check_valid(req.destination):
        raise HTTPException(422, "A valid TRON address is required")
    if req.amount > settings.withdrawal_max_amount:
        raise HTTPException(409, "Withdrawal exceeds the configured maximum")
    if req.amount < 1.0:
        raise HTTPException(409, "Minimum USDT withdrawal is 1.0 USDT")
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db, require_aal2=True)
        idem_key = (idempotency_key or "").strip()
        if idem_key and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idem_key):
            raise HTTPException(400, "Idempotency-Key must be 1-128 characters of [A-Za-z0-9._:-]")
        keyed_request_id = ""
        if idem_key:
            # Scope the key to the authenticated customer. Bind it to the complete immutable
            # request payload so the same key cannot be reused to change amount or destination.
            keyed_request_id = f"cust-wd-{profile.id}-idem-{hashlib.sha256(f'{profile.id}:{idem_key}'.encode()).hexdigest()[:32]}"
            keyed_existing = (await db.execute(select(Withdrawal).where(
                Withdrawal.customer_id == profile.id,
                Withdrawal.request_id == keyed_request_id,
            ).with_for_update())).scalar_one_or_none()
            if keyed_existing:
                same_payload = (
                    Decimal(str(keyed_existing.amount)) == Decimal(str(req.amount))
                    and keyed_existing.destination == req.destination.strip()
                    and (keyed_existing.destination_tag or "") == (req.destination_tag or "")
                    and keyed_existing.currency == "USDT"
                    and keyed_existing.network == req.network.upper()
                    and (keyed_existing.provider or settings.payout_provider) == settings.payout_provider
                )
                if not same_payload:
                    raise HTTPException(409, "Idempotency-Key was already used for a different withdrawal payload")
                return {
                    "ok": True, "id": keyed_existing.id, "request_id": keyed_existing.request_id,
                    "status": keyed_existing.status, "amount": keyed_existing.amount,
                    "currency": keyed_existing.currency, "network": keyed_existing.network,
                    "destination_masked": keyed_existing.destination_masked,
                    "required_approvals": keyed_existing.required_approvals, "idempotent": True,
                }
        requested_fp = destination_fingerprint(req.destination.strip(), "USDT", req.network.upper())
        requested_stepup_digest = proposal_digest(request_id="STEPUP", amount=req.amount, currency="USDT", destination=req.destination.strip(), tag=req.destination_tag or "", network=req.network.upper(), provider=settings.payout_provider)
        parsed_stepup = _parse_stepup_token(x_withdrawal_step_up, profile.auth_user_id, "withdrawal", requested_fp, requested_stepup_digest)
        if not parsed_stepup:
            raise HTTPException(403, "Fresh OTP step-up verification is required before withdrawal")
        jti, _, _ = parsed_stepup
        stepup = (await db.execute(select(WithdrawalStepUpToken).where(
            WithdrawalStepUpToken.jti == jti,
            WithdrawalStepUpToken.auth_user_id == profile.auth_user_id,
            WithdrawalStepUpToken.purpose == "withdrawal",
            WithdrawalStepUpToken.destination_fingerprint == requested_fp,
            WithdrawalStepUpToken.proposal_digest == requested_stepup_digest,
            WithdrawalStepUpToken.used_at.is_(None),
            WithdrawalStepUpToken.expires_at >= datetime.now(timezone.utc),
        ).with_for_update())).scalar_one_or_none()
        if not stepup or not _constant_time_text_equal(stepup.token_hash, hashlib.sha256(x_withdrawal_step_up.encode()).hexdigest()):
            raise HTTPException(403, "Fresh OTP step-up verification is required before withdrawal")
        # Canonical customer-cash lock order: ledger -> wallet -> trading account.
        # This matches funding, fills, and trading-account bootstrap.
        await get_or_create_ledger(db, profile.id, "USDT")
        wallet = (await db.execute(select(Wallet).where(
            Wallet.customer_id == profile.id, Wallet.currency == "USDT", Wallet.network == "TRON",
            Wallet.status == "ACTIVE"
        ).with_for_update())).scalar_one_or_none()
        if not wallet:
            raise HTTPException(404, "USDT TRON trading wallet not found")
        if req.destination.strip() == wallet.deposit_address:
            raise HTTPException(409, "Withdrawal destination must be external to your deposit address")
        destination_policy = await register_or_check_destination(
            db, customer_id=profile.id, destination=req.destination.strip(), currency="USDT", network="TRON"
        )
        if not destination_policy["allowed"]:
            await db.commit()
            raise HTTPException(409, f"Withdrawal destination is not yet trusted: {destination_policy['reason']}; ready_at={destination_policy.get('ready_at')}")
        # Build the final canonical proposal before consuming step-up or reserving funds.
        # Retries of the same customer request must resolve to the existing active withdrawal
        # rather than creating a second ledger reservation.
        request_id_seed = f"{profile.id}:{req.destination.strip()}:{req.amount}:{req.destination_tag or ''}:TRON:USDT:{settings.payout_provider}"
        base_request_id = f"cust-wd-{profile.id}-{hashlib.sha256(request_id_seed.encode()).hexdigest()[:24]}"
        if idem_key:
            # The exact key-derived request id remains stable after completion too; replay returns
            # the original result instead of accidentally creating another payout.
            request_id = keyed_request_id
            existing = None
        else:
            # Without a client key, keep active duplicate protection while allowing a genuinely new
            # later withdrawal with the same payload to receive a fresh suffix.
            prior = (await db.execute(select(Withdrawal).where(
                Withdrawal.customer_id == profile.id,
                Withdrawal.request_id.like(base_request_id + "%"),
            ).order_by(Withdrawal.id))).scalars().all()
            active_prior = [p for p in prior if p.status in {"PENDING", "PARTIALLY_APPROVED", "APPROVED", "SUBMITTING", "SUBMITTED", "UNKNOWN"}]
            existing = active_prior[-1] if active_prior else None
            request_id = next_customer_withdrawal_request_id(base_request_id, [p.request_id for p in prior])
        final_digest = proposal_digest(
            request_id=request_id, amount=req.amount, currency="USDT",
            destination=req.destination.strip(), tag=req.destination_tag or "",
            network="TRON", provider=settings.payout_provider,
        )
        if existing:
            return {
                "ok": True, "id": existing.id, "request_id": existing.request_id,
                "status": existing.status, "amount": existing.amount,
                "currency": existing.currency, "network": existing.network,
                "destination_masked": existing.destination_masked,
                "required_approvals": existing.required_approvals, "idempotent": True,
            }
        # Consume the single-use step-up only after the destination gate succeeds.
        # A cooldown response commits the destination registration but must not burn the OTP.
        stepup.used_at = datetime.now(timezone.utc)
        balance = await customer_balance(db, profile.id, "USDT")
        if balance["available"] < req.amount:
            raise HTTPException(409, "Insufficient available USDT balance")
        trading_account = (await db.execute(select(TradingAccount).where(TradingAccount.customer_id == profile.id).with_for_update())).scalar_one_or_none()
        if trading_account:
            open_positions = (await db.execute(select(Position).where(Position.customer_id == profile.id, Position.quantity != 0))).scalars().all()
            if open_positions or trading_account.reserved_margin > 0:
                raise HTTPException(409, "Close open trading positions before withdrawing allocated trading capital")
            # Compare and debit through Decimal so a withdrawal for exactly the available balance
            # can't be wrongly rejected (or a slightly-too-large one wrongly allowed) by float
            # representation error, and so repeated withdrawals don't accumulate float drift in
            # cash_equity/equity/peak_equity/daily_start_equity.
            amount_d = Decimal(str(req.amount))
            if amount_d > Decimal(str(trading_account.cash_equity)):
                raise HTTPException(409, "Withdrawal exceeds unallocated trading-account capital")
            trading_account.cash_equity = quantize_money(Decimal(str(trading_account.cash_equity)) - amount_d)
            trading_account.equity = max(0.0, quantize_money(Decimal(str(trading_account.equity)) - amount_d))
            trading_account.peak_equity = max(trading_account.equity, quantize_money(Decimal(str(trading_account.peak_equity)) - amount_d))
            trading_account.daily_start_equity = max(0.0, quantize_money(Decimal(str(trading_account.daily_start_equity)) - amount_d))
        risk = await score_withdrawal(db, customer_id=profile.id, wallet_balance=balance["available"], amount=req.amount, destination=req.destination, currency="USDT", network="TRON")
        if risk["decision"] == "BLOCK":
            await db.rollback()
            await _audit("CUSTOMER_WITHDRAWAL_BLOCKED", {"customer_id": profile.id, "amount": req.amount, "risk_score": risk["score"], "risk_flags": risk["flags"]})
            raise HTTPException(403, "Withdrawal blocked by the transaction risk engine; contact support")
        w = Withdrawal(
            customer_id=profile.id, wallet_id=wallet.id, request_id=request_id,
            account_ref=str(profile.id), amount=req.amount, currency="USDT",
            destination_masked=req.destination[:6] + "…" + req.destination[-6:],
            destination=req.destination.strip(), destination_tag=req.destination_tag or "", network="TRON",
            provider=settings.payout_provider, status="PENDING", risk_score=risk["score"], risk_flags=json.dumps(risk["flags"], separators=(",", ":")),
            required_approvals=2 if settings.withdrawal_dual_approval else 1,
        )
        w.proposal_digest = final_digest
        try:
            await reserve_withdrawal(db, profile.id, req.amount, reference_id=w.request_id)
        except ValueError as exc:
            # The authoritative ledger is locked/rechecked inside reserve_withdrawal. A concurrent
            # withdrawal can therefore lose after the float pre-check; expose that deterministic
            # business conflict as 409 instead of leaking a 500.
            await db.rollback()
            raise HTTPException(409, "Insufficient available USDT balance") from exc
        await sync_wallet_from_ledger(db, profile.id, "USDT")
        ledger_balance = await customer_balance(db, profile.id, "USDT")
        if trading_account:
            trading_account.cash_equity = ledger_balance["available"] + ledger_balance["trading_reserved"]
            trading_account.equity = max(0.0, trading_account.cash_equity + trading_account.realized_pnl + trading_account.unrealized_pnl)
        db.add(w)
        try:
            await db.commit()
        except IntegrityError:
            # Two identical requests raced to the same request_id. The loser rolls back its reserve,
            # trading-account debit and step-up consumption; the customer can retry safely.
            await db.rollback()
            raise HTTPException(409, "An identical withdrawal request is already being processed; retry shortly")
        await db.refresh(w)
    await _audit("CUSTOMER_WITHDRAWAL_REQUESTED", {"id": w.id, "customer_id": profile.id, "amount": req.amount, "currency": "USDT", "network": "TRON"})
    return {"ok": True, "id": w.id, "request_id": w.request_id, "status": w.status,
            "amount": w.amount, "currency": w.currency, "network": w.network,
            "destination_masked": w.destination_masked, "required_approvals": w.required_approvals}


@app.get("/api/customer/withdrawals")
async def customer_withdrawals(authorization: str | None = Header(default=None)):
    async with SessionLocal() as db:
        profile, _ = await get_customer(authorization, db)
        rows = (await db.execute(select(Withdrawal).where(Withdrawal.customer_id == profile.id)
                                 .order_by(desc(Withdrawal.created_at)).limit(100))).scalars().all()
        return [{"id": w.id, "request_id": w.request_id, "amount": w.amount, "currency": w.currency,
                 "network": w.network, "destination_masked": w.destination_masked, "status": w.status,
                 "approval_count": w.approval_count, "required_approvals": w.required_approvals,
                 "provider_id": w.provider_id, "created_at": w.created_at.isoformat(),
                 "updated_at": w.updated_at.isoformat() if w.updated_at else None,
                 "rejection_reason": w.rejection_reason} for w in rows]


@app.get("/healthz")
async def healthz():
    worker_health = _worker_loop_health_snapshot()
    degraded = any(state.get("status") in {"DEGRADED", "RESTARTING"} for state in worker_health.values())
    return {
        "status": "degraded" if degraded else "ok",
        "release": {"version": settings.release_version or settings.app_version, "sha": settings.release_sha or None, "image_digest": settings.image_digest or None},
        # Expose only coarse status; internal error details stay in protected logs/telemetry.
        "worker_loops": {
            name: {"status": state.get("status"), "restart_count": state.get("restart_count", 0)}
            for name, state in worker_health.items()
        },
    }


_readyz_cache: dict[str, Any] = {"at": 0.0, "payload": None}
_readyz_lock = asyncio.Lock()


@app.get("/readyz")
async def readyz():
    """Cached readiness probe; staging/production failures must be non-2xx."""
    ttl = max(0.0, float(settings.readyz_cache_seconds or 0.0))

    def _fresh():
        cached = _readyz_cache["payload"]
        if ttl and cached is not None and (time.monotonic() - _readyz_cache["at"]) < ttl:
            return cached
        return None

    payload = _fresh()
    if payload is None:
        async with _readyz_lock:
            payload = _fresh()
            if payload is None:
                payload = await _compute_readyz()
                _readyz_cache["payload"] = payload
                _readyz_cache["at"] = time.monotonic()

    enforce = (
        settings.readyz_fail_when_not_ready
        and str(settings.environment).lower() in {"staging", "production"}
    )
    status_code = 503 if enforce and payload.get("ready") is not True else 200
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


async def _compute_readyz() -> dict[str, Any]:
    checks = {}
    try:
        async with SessionLocal() as db:
            await db.get(AppState, 1)
        checks["database"] = True
    except Exception:
        checks["database"] = False

    try:
        await assert_database_migrations_current()
        checks["migrations_current"] = True
    except Exception:
        checks["migrations_current"] = False

    checks["distributed_rate_limiter"] = await check_redis()
    recovery_config_ok = (not settings.require_backup_recovery_config) or bool(settings.backup_recovery_url) or settings.environment != "production"
    checks["recovery_configured"] = recovery_config_ok
    if settings.environment == "development":
        checks["admin_auth"] = True
    else:
        allowed_admins = [x.strip() for x in str(settings.admin_supabase_user_ids or "").split(",") if x.strip()]
        checks["admin_auth"] = bool(allowed_admins)
        if checks["admin_auth"]:
            try:
                checks["admin_auth"] = any(bool(await get_roles(uid)) for uid in allowed_admins)
            except Exception:
                checks["admin_auth"] = False
    checks["secret_configured"] = bool(settings.secret_key) or settings.environment == "development"
    try:
        from .crypto import validate_encryption_config
        validate_encryption_config()
        checks["encryption_configured"] = True
    except Exception:
        checks["encryption_configured"] = False

    # Multi-instance execution is safe only when the persisted fencing control plane exists;
    # a Cloud Run single-process assumption is not a production safety boundary.
    try:
        async with SessionLocal() as db:
            lease_row = await db.get(LiveExecutionLease, 1)
        checks["execution_fencing"] = lease_row is not None
    except Exception:
        checks["execution_fencing"] = False
    checks["single_worker"] = True  # legacy informational field; DB fencing supersedes it.
    live_configured = bool(settings.live_trading_enabled and not settings.paper_trading
                          and not settings.broker_sandbox
                          and settings.exchange_api_key and settings.exchange_api_secret)
    checks["safe_trading_config"] = bool(settings.paper_trading or live_configured)
    checks["sandbox_when_paper"] = (not settings.paper_trading) or settings.broker_sandbox is True

    signer_config_ok = (not settings.external_custody_signer_required) or bool(
        settings.external_custody_signer_url and settings.external_custody_signer_hmac_secret
    )
    checks["custody_signer_configured"] = signer_config_ok
    payout_provider = str(settings.payout_provider or "disabled").lower()
    payout_config_ok = not settings.payout_live_enabled or (
        payout_provider != "disabled" and payout_provider != "ccxt" and signer_config_ok
    )
    checks["payout_boundary"] = payout_config_ok
    checks["external_security_audit"] = (
        settings.external_security_audit_enabled if settings.external_security_audit_required else True
    )

    # Meta-labeling is safe for live use only because the gate now predicts the
    # current, unlabeled bar from models trained strictly on completed labels.
    checks["meta_label_live_safe"] = True
    checks["release_identity"] = bool(settings.release_sha and settings.release_version == settings.app_version and re.fullmatch(r"sha256:[0-9a-f]{64}", str(settings.image_digest or "").lower())) if settings.environment != "development" else True

    return {"ready": all(checks.values()), "checks": checks}


@app.get("/metrics")
async def metrics(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    if settings.metrics_require_admin:
        await auth(x_admin_token, authorization)
    body, content_type = metrics_response()
    return Response(content=body, media_type=content_type)


@app.get("/api/state")
async def state(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        if s is None:
            raise HTTPException(503, "Application state has not been provisioned")
        positions = (await db.execute(select(Position).where(Position.quantity != 0))).scalars().all()
        return {
            "mode": s.mode, "equity": s.equity, "cash_equity": s.cash_equity,
            "peak_equity": s.peak_equity,
            "drawdown": (1 - s.equity / s.peak_equity if s.peak_equity else 0),
            "daily_loss": (1 - s.equity / s.daily_start_equity if s.daily_start_equity else 0),
            "realized_pnl": s.realized_pnl, "unrealized_pnl": s.unrealized_pnl,
            "kill_switch": s.kill_switch, "live_enabled": s.live_enabled,
            "open_positions": [{"symbol": p.symbol, "quantity": p.quantity,
                                "entry": p.average_entry_price, "mark": p.mark_price,
                                "unrealized_pnl": p.unrealized_pnl} for p in positions],
        }


async def _recent_closed_platform_outcome_returns(db):
    """Read the latest closed outcome per platform trade from a bounded sample."""
    candidate = aliased(StrategyOutcome)
    has_newer_lifecycle = exists(
        select(StrategyOutcome.id).where(
            StrategyOutcome.trade_id == candidate.trade_id,
            StrategyOutcome.customer_id.is_(None),
            StrategyOutcome.lifecycle_status == "CLOSED",
            StrategyOutcome.closing_notional > 0,
            StrategyOutcome.fee_basis_complete.is_(True),
            tuple_(StrategyOutcome.created_at, StrategyOutcome.id)
            > tuple_(candidate.created_at, candidate.id),
        )
    )
    return (await db.execute(
        select(candidate.net_return_bps, candidate.created_at)
        .where(
            candidate.customer_id.is_(None),
            candidate.lifecycle_status == "CLOSED",
            candidate.closing_notional > 0,
            candidate.fee_basis_complete.is_(True),
            ~has_newer_lifecycle,
        )
        .order_by(candidate.created_at.desc(), candidate.id.desc())
        .limit(100)
    )).all()


@app.get("/api/risk-dashboard/metrics")
async def risk_dashboard_metrics(
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Real-time portfolio risk telemetry.

    This is privileged operational telemetry. Never expose portfolio equity,
    drawdown, strategy diagnostics or kill-switch state anonymously.
    """
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        equity = float(s.equity) if s and s.equity is not None else 0.0
        peak = float(s.peak_equity) if s and s.peak_equity else equity
        daily_start = float(s.daily_start_equity) if s and s.daily_start_equity else equity
        current_dd = (1.0 - equity / peak) * 100.0 if peak > 0 else 0.0
        daily_loss = (1.0 - equity / daily_start) * 100.0 if daily_start > 0 else 0.0
        realized = float(s.realized_pnl) if s and s.realized_pnl is not None else 0.0
        unrealized = float(s.unrealized_pnl) if s and s.unrealized_pnl is not None else 0.0
        kill = bool(s.kill_switch) if s else True
        worker_health = await _worker_health_snapshot(db)

        # Annualise only from the observed cadence of closed strategy outcomes.
        rows = await _recent_closed_platform_outcome_returns(db)
        usable = [(row[0] / 10000.0, row[1]) for row in rows if row[0] is not None]
        ratios = performance_ratios([row[0] for row in usable], [row[1] for row in usable], current_dd)
        sharpe = ratios["sharpe"]
        calmar = ratios["calmar"]
        sortino = ratios["sortino"]
        edge_decay_z = ratios["edge_decay_z"]

        return {
            "equity": round(equity, 2),
            "peak_equity": round(peak, 2),
            "realized_pnl": round(realized, 2),
            "unrealized_pnl": round(unrealized, 2),
            "current_drawdown_pct": round(max(0.0, current_dd), 2),
            "max_drawdown_limit_pct": round(float(settings.max_drawdown) * 100.0, 1),
            "daily_loss_pct": round(max(0.0, daily_loss), 2),
            "daily_loss_limit_pct": round(float(settings.daily_loss_limit) * 100.0, 1),
            "sharpe_ratio": round(sharpe, 2),
            "calmar_ratio": round(calmar, 2),
            "sortino_ratio": round(sortino, 2),
            "ratios_annualized": ratios["annualized"],
            "ratio_sample_size": ratios["sample_size"],
            "deflated_sharpe_ratio": 0.0,
            "edge_decay_z_score": round(edge_decay_z, 2),
            "regime": "UNKNOWN",
            "regime_description": "Insufficient empirical data for live classification",
            "momentum_weight": 0,
            "mean_rev_weight": 0,
            "session_weight": 0,
            "carry_weight": 0,
            "cost_stress_headroom": 0.0,
            "ai_safety_timeout_seconds": _trade_safety_timeout_metadata()["total_timeout_seconds"],
            "ai_safety_native_veto_reserve_seconds": _trade_safety_timeout_metadata()["native_veto_reserve_seconds"],
            "groq_trade_review_timeout_seconds": _trade_safety_timeout_metadata()["groq_provider_timeout_seconds"],
            "is_halted": kill,
            "stream_type": "HTTP_POLL",
            "worker_health": worker_health,
            "last_updated_epoch_ms": int(time.time() * 1000),
        }


@app.get("/api/risk-dashboard/worker-health")
async def risk_dashboard_worker_health(
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    async with SessionLocal() as db:
        return await _worker_health_snapshot(db)


@app.websocket("/ws/risk-telemetry")
@app.websocket("/ws/equity")
async def websocket_risk_telemetry(websocket: WebSocket, authorization: str | None = Header(default=None)):
    """Authenticated risk telemetry with a per-user concurrent-connection cap."""
    authorization = authorization or websocket.headers.get("authorization")
    try:
        claims = await auth(None, authorization)
        await require_role(claims, "RISK_OFFICER")
    except Exception:
        await websocket.close(code=1008, reason="Authentication required")
        return

    # Derive identity only from validated server-side claims, never client query params.
    user_id = str(
        claims.get("sub") or claims.get("user_id") or claims.get("uid") or ""
    ).strip() if isinstance(claims, dict) else ""
    if not user_id:
        await websocket.close(code=1008, reason="Authenticated identity missing")
        return

    # Distributed per-user handshake throttle complements the per-process active cap.
    try:
        allowed, _ = await allow_rate_limit(
            f"ws-risk:user:{user_id}", _WS_MAX_CONNECTIONS_PER_USER, 60
        )
    except Exception:
        logger.exception("risk websocket rate-limit check failed")
        await websocket.close(code=1013, reason="Telemetry connection limit unavailable")
        return
    if not allowed:
        await websocket.close(code=1013, reason="Telemetry connection rate limit exceeded")
        return

    connection_id = id(websocket)
    if not await _reserve_ws_connection(user_id, connection_id):
        await websocket.close(code=1013, reason="Too many telemetry connections")
        return

    try:
        await websocket.accept()
        last_auth_check = time.monotonic()
        while True:
            # Revocation/role changes take effect on an established socket within 30s.
            if time.monotonic() - last_auth_check >= 30.0:
                try:
                    claims = await auth(None, authorization)
                    await require_role(claims, "RISK_OFFICER")
                except Exception:
                    await websocket.close(code=1008, reason="Authorization expired")
                    return
                last_auth_check = time.monotonic()

            async with SessionLocal() as db:
                s = await db.get(AppState, 1)
                equity = float(s.equity) if s and s.equity is not None else 0.0
                peak = float(s.peak_equity) if s and s.peak_equity else equity
                daily_start = float(s.daily_start_equity) if s and s.daily_start_equity else equity
                current_dd = (1.0 - equity / peak) * 100.0 if peak > 0 else 0.0
                daily_loss = (1.0 - equity / daily_start) * 100.0 if daily_start > 0 else 0.0
                realized = float(s.realized_pnl) if s and s.realized_pnl is not None else 0.0
                unrealized = float(s.unrealized_pnl) if s and s.unrealized_pnl is not None else 0.0
                kill = bool(s.kill_switch) if s else True
                worker_health = await _worker_health_snapshot(db)
                rows = await _recent_closed_platform_outcome_returns(db)
                usable = [(row[0] / 10000.0, row[1]) for row in rows if row[0] is not None]
                ratios = performance_ratios([row[0] for row in usable], [row[1] for row in usable], current_dd)
                sharpe = ratios["sharpe"]
                calmar = ratios["calmar"]
                sortino = ratios["sortino"]
                edge_decay_z = ratios["edge_decay_z"]

            payload = {
                "equity": round(equity, 2),
                "peak_equity": round(peak, 2),
                "realized_pnl": round(realized, 2),
                "unrealized_pnl": round(unrealized, 2),
                "current_drawdown_pct": round(max(0.0, current_dd), 2),
                "max_drawdown_limit_pct": round(float(settings.max_drawdown) * 100.0, 1),
                "daily_loss_pct": round(max(0.0, daily_loss), 2),
                "daily_loss_limit_pct": round(float(settings.daily_loss_limit) * 100.0, 1),
                "sharpe_ratio": round(sharpe, 2),
                "calmar_ratio": round(calmar, 2),
                "sortino_ratio": round(sortino, 2),
                "ratios_annualized": ratios["annualized"],
                "ratio_sample_size": ratios["sample_size"],
                "deflated_sharpe_ratio": 0.0,
                "edge_decay_z_score": round(edge_decay_z, 2),
                "regime": "UNKNOWN",
                "regime_description": "Insufficient empirical data for live classification",
                "momentum_weight": 0,
                "mean_rev_weight": 0,
                "session_weight": 0,
                "carry_weight": 0,
                "cost_stress_headroom": 0.0,
                "ai_safety_timeout_seconds": _trade_safety_timeout_metadata()["total_timeout_seconds"],
                "ai_safety_native_veto_reserve_seconds": _trade_safety_timeout_metadata()["native_veto_reserve_seconds"],
                "groq_trade_review_timeout_seconds": _trade_safety_timeout_metadata()["groq_provider_timeout_seconds"],
                "is_halted": kill,
                "stream_type": "WEBSOCKET_PUSH",
                "worker_health": worker_health,
                "last_updated_epoch_ms": int(time.time() * 1000),
            }
            await websocket.send_json(payload)
            try:
                msg = await asyncio.wait_for(websocket.receive_text(), timeout=2.0)
                if msg == "ping":
                    await websocket.send_text("pong")
            except asyncio.TimeoutError:
                pass
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("risk dashboard websocket failed")
        with contextlib.suppress(Exception):
            await websocket.close(code=1011)
    finally:
        await _release_ws_connection(user_id, connection_id)



@app.get("/api/trades")
async def trades(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    async with SessionLocal() as db:
        rows = (await db.execute(select(Trade).order_by(desc(Trade.created_at)).limit(200))).scalars().all()
        return [{"id": r.id, "signal_id": r.signal_id, "client_order_id": r.client_order_id,
                 "broker_order_id": r.broker_order_id, "exchange": r.exchange, "symbol": r.symbol,
                 "side": r.side, "quantity": r.quantity, "requested_quantity": r.requested_quantity,
                 "filled_quantity": r.filled_quantity, "remaining_quantity": r.remaining_quantity,
                 "requested_price": r.requested_price, "average_fill_price": r.average_fill_price,
                 "fee": r.fee, "notional": r.notional, "mode": r.mode, "status": r.status,
                 "reason": r.reason, "error": r.error, "stop_loss_price": r.stop_loss_price,
                 "take_profit_price": r.take_profit_price, "created_at": r.created_at.isoformat()} for r in rows]


@app.get("/api/admin/withdrawals")
async def list_withdrawals(status: str = "PENDING", x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    if not settings.withdrawals_enabled:
        raise HTTPException(403, "Withdrawal administration is disabled")
    allowed = {"PENDING", "PARTIALLY_APPROVED", "APPROVED", "SUBMITTING", "SUBMITTED", "UNKNOWN", "FAILED", "REJECTED", "RELEASED", "ALL"}
    if status not in allowed:
        raise HTTPException(400, "Invalid withdrawal status")
    async with SessionLocal() as db:
        q = select(Withdrawal).order_by(desc(Withdrawal.created_at)).limit(500)
        if status != "ALL":
            q = q.where(Withdrawal.status == status)
        rows = (await db.execute(q)).scalars().all()
        customer_ids = {r.customer_id for r in rows if r.customer_id}
        profiles = {}
        if customer_ids:
            profiles = {p.id: p for p in (await db.execute(select(CustomerProfile).where(CustomerProfile.id.in_(customer_ids)))).scalars().all()}
        return [{
            "id": r.id, "request_id": r.request_id, "customer_id": r.customer_id,
            "customer_email": profiles.get(r.customer_id).email if r.customer_id in profiles else "",
            "account_ref": r.account_ref,
            "amount": r.amount, "currency": r.currency, "destination_masked": r.destination_masked,
            "status": r.status, "risk_score": r.risk_score,
            "risk_flags": json_loads(r.risk_flags), "required_approvals": r.required_approvals,
            "approval_count": r.approval_count, "first_approved_by": r.first_approved_by,
            "provider": r.provider, "provider_id": r.provider_id, "provider_status": r.provider_status,
            "execution_status": r.status, "proposal_digest": r.proposal_digest, "execution_operator": r.execution_operator,
            "second_approved_by": r.second_approved_by, "rejected_by": r.rejected_by,
            "rejection_reason": r.rejection_reason, "created_at": r.created_at.isoformat(),
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        } for r in rows]


@app.post("/api/admin/withdrawals")
async def create_withdrawal(req: WithdrawalCreate, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    if not settings.withdrawals_enabled:
        raise HTTPException(403, "Withdrawal administration is disabled")
    if req.amount > settings.withdrawal_max_amount:
        raise HTTPException(409, "Withdrawal exceeds configured administrative limit")
    if req.risk_score >= settings.withdrawal_high_risk_threshold:
        raise HTTPException(409, "High-risk withdrawal requires manual risk clearance before approval")
    if req.destination and not destination_allowed(req.destination, req.currency, req.network or ""):
        raise HTTPException(409, "Withdrawal destination is not on the approved whitelist")
    async with SessionLocal() as db:
        existing = await db.execute(select(Withdrawal).where(Withdrawal.request_id == req.request_id))
        if existing.scalar_one_or_none():
            raise HTTPException(409, "Withdrawal request already exists")
        w = Withdrawal(
            request_id=req.request_id, account_ref=req.account_ref, amount=req.amount,
            currency=req.currency.upper(), destination_masked=req.destination_masked,
            risk_score=req.risk_score, risk_flags=json_dumps(req.risk_flags),
            required_approvals=2 if settings.withdrawal_dual_approval else 1,
            provider=req.provider or settings.payout_provider,
            destination=req.destination or "",
            destination_tag=req.destination_tag or "",
            network=req.network or "",
            status="PENDING",
        )
        if req.destination:
            w.proposal_digest = proposal_digest(
                request_id=req.request_id, amount=req.amount, currency=req.currency,
                destination=req.destination, tag=req.destination_tag or "",
                network=req.network or "", provider=req.provider or settings.payout_provider,
            )
        db.add(w)
        await db.commit()
        await db.refresh(w)
    await _audit("WITHDRAWAL_CREATED", {"request_id": req.request_id, "amount": req.amount, "currency": req.currency.upper()})
    return {"ok": True, "id": w.id, "status": w.status, "required_approvals": w.required_approvals}


@app.post("/api/admin/withdrawals/{withdrawal_id}/approve")
async def approve_withdrawal(withdrawal_id: int, req: WithdrawalDecision, x_admin_token: str | None = Header(default=None), x_approver_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    authenticated_approver = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_approver or not _constant_time_text_equal(authenticated_approver, str(req.admin_id or "").strip()):
        raise HTTPException(403, "Approver identity must match the authenticated user")
    approver_auth(req.admin_id, x_approver_token, x_admin_token)
    if not settings.withdrawals_enabled:
        raise HTTPException(403, "Withdrawal administration is disabled")
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        if w.status not in {"PENDING", "PARTIALLY_APPROVED"}:
            raise HTTPException(409, f"Withdrawal is {w.status} and cannot be approved")
        if not w.destination:
            raise HTTPException(409, "Withdrawal destination is required before approval")
        if not destination_allowed(w.destination, w.currency, w.network):
            raise HTTPException(409, "Withdrawal destination is not on the approved whitelist")
        if w.first_approved_by == req.admin_id or w.second_approved_by == req.admin_id:
            raise HTTPException(409, "A different administrator is required for the next approval")
        now = datetime.now(timezone.utc)
        if w.approval_count == 0:
            w.first_approved_by = req.admin_id
            w.first_approved_at = now
            w.approval_count = 1
        elif w.approval_count == 1:
            w.second_approved_by = req.admin_id
            w.second_approved_at = now
            w.approval_count = 2
        else:
            raise HTTPException(409, "Withdrawal already fully approved")
        if w.approval_count >= w.required_approvals:
            w.status = "APPROVED"
        else:
            w.status = "PARTIALLY_APPROVED"
        w.proposal_digest = proposal_digest(
            request_id=w.request_id, amount=w.amount, currency=w.currency,
            destination=w.destination, tag=w.destination_tag, network=w.network,
            provider=w.provider or settings.payout_provider,
        )
        await db.commit()
        result = {"id": w.id, "request_id": w.request_id, "status": w.status, "approval_count": w.approval_count,
                  "required_approvals": w.required_approvals}
    await _audit("WITHDRAWAL_APPROVED", {**result, "admin_id": req.admin_id, "reason": req.reason})
    return {"ok": True, **result, "execution_required": result["status"] == "APPROVED", "message": "Final approval recorded; a release operator must execute the payout." if result["status"] == "APPROVED" else "Second approval required."}


def _withdrawal_release_ref(request_id: str) -> str:
    """Single canonical ledger reference for every path that frees a withdrawal reserve.

    Separate per-path references let two racing paths each pass the ledger idempotency
    check and free the customer's reserve twice.
    """
    return f"{request_id}:release"


async def _mark_withdrawal_unknown(withdrawal_id: int, provider_name: str, detail: str, provider_id: str = "") -> None:
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if w is None or w.status not in {"SUBMITTING", "UNKNOWN"}:
            return
        w.status = "UNKNOWN"
        w.provider = provider_name
        if provider_id and not w.provider_id:
            w.provider_id = provider_id
        w.provider_error = str(detail)[:1000]
        await db.commit()


@app.post("/api/admin/withdrawals/{withdrawal_id}/release")
async def release_withdrawal(withdrawal_id: int, req: WithdrawalExecuteRequest, x_admin_token: str | None = Header(default=None), x_release_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    """Execute an approved withdrawal through a separately authenticated release operator."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    authenticated_operator = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_operator or not _constant_time_text_equal(authenticated_operator, str(req.operator_id or "").strip()):
        raise HTTPException(403, "Release operator identity must match the authenticated user")
    if not verify_release_operator(req.operator_id, x_release_token):
        raise HTTPException(401, "Separate release-operator authentication required")
    if not settings.withdrawals_enabled or not settings.payout_live_enabled:
        raise HTTPException(403, "Payout execution is disabled")
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        if w.status != "APPROVED":
            raise HTTPException(409, f"Withdrawal is {w.status}; only APPROVED withdrawals can be released")
        if w.risk_score >= settings.withdrawal_review_score and not w.risk_reviewed_by:
            raise HTTPException(409, "High-risk withdrawal requires explicit risk review before release")
        separation = release_separation_violation(req.operator_id, x_release_token, [w.first_approved_by, w.second_approved_by])
        if separation:
            raise HTTPException(409, separation)
        if not w.destination:
            raise HTTPException(409, "Withdrawal has no executable destination")
        if not destination_allowed(w.destination, w.currency, w.network):
            raise HTTPException(409, "Withdrawal destination is not on the approved whitelist")
        provider_name = w.provider or settings.payout_provider
        expected_digest = proposal_digest(request_id=w.request_id, amount=w.amount, currency=w.currency, destination=w.destination, tag=w.destination_tag, network=w.network, provider=provider_name)
        if not w.proposal_digest:
            raise HTTPException(409, "Withdrawal proposal digest is missing; re-approval is required")
        if not _constant_time_text_equal(w.proposal_digest, expected_digest):
            raise HTTPException(409, "Withdrawal proposal changed after approval; re-approval required")
        if settings.local_signing_enabled:
            if not verify_local_signature(req.signature or "", expected_digest):
                raise HTTPException(401, "Valid local signing signature is required")
            w.local_signature = req.signature or ""
        try:
            provider = get_payout_provider(provider_name)
        except PayoutError as e:
            raise _safe_http_error(503, e, "Service temporarily unavailable") from e
        idempotency_key = f"withdrawal:{w.request_id}"
        w.status = "SUBMITTING"
        w.execution_operator = req.operator_id
        w.execution_started_at = datetime.now(timezone.utc)
        await db.commit()
        try:
            result = await provider.send(currency=w.currency, amount=w.amount, destination=w.destination,
                                         tag=w.destination_tag, network=w.network,
                                         idempotency_key=idempotency_key,
                                         metadata={"withdrawal_id": w.id, "account_ref": w.account_ref})
        except PayoutUnknown as e:
            await _mark_withdrawal_unknown(withdrawal_id, provider_name, str(e))
            await _audit("WITHDRAWAL_UNKNOWN", {"id": withdrawal_id, "provider": provider_name, "error": str(e)})
            raise HTTPException(502, "Provider outcome is unknown; reconcile before retrying")
        except PayoutError as e:
            async with SessionLocal() as db2:
                w2 = (await db2.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one()
                if w2.status != "SUBMITTING":
                    # Another operator path (reconcile) already resolved this withdrawal; never release twice.
                    raise HTTPException(409, f"Withdrawal is {w2.status}; release outcome was already resolved elsewhere")
                w2.status = "FAILED"
                w2.provider = provider_name
                w2.provider_error = str(e)[:1000]
                try:
                    await ledger_release_withdrawal(db2, w2.customer_id, w2.amount, reference_id=_withdrawal_release_ref(w2.request_id))
                except WithdrawalReplayMismatch as mismatch:
                    # Persist the confirmed FAILED outcome and HIGH replay incident together
                    # in this transaction; the helper uses a SAVEPOINT for duplicate-key races.
                    await persist_withdrawal_replay_mismatch(db2, mismatch)
                    await db2.commit()
                    await _audit("WITHDRAWAL_LEDGER_REPLAY_MISMATCH", {
                        "id": withdrawal_id, "status": w2.status,
                        "action": "release", "reason": str(mismatch),
                    })
                    raise HTTPException(
                        409,
                        "Provider failure was recorded; withdrawal ledger mismatch requires reconciliation",
                    ) from mismatch
                await sync_wallet_from_ledger(db2, w2.customer_id, "USDT")
                await db2.commit()
            await _audit("WITHDRAWAL_FAILED", {"id": withdrawal_id, "provider": provider_name, "error": str(e)})
            raise _safe_http_error(502, e, "Upstream provider request failed") from e
        except asyncio.CancelledError:
            # Client disconnect/shutdown mid-send: the payout may exist. Record UNKNOWN, never leave SUBMITTING.
            await asyncio.shield(_mark_withdrawal_unknown(withdrawal_id, provider_name, "request cancelled during provider send"))
            raise
        except Exception as e:
            await _mark_withdrawal_unknown(withdrawal_id, provider_name, f"unclassified provider exception: {type(e).__name__}")
            await _audit("WITHDRAWAL_UNKNOWN", {"id": withdrawal_id, "provider": provider_name, "error": type(e).__name__})
            raise _safe_http_error(502, e, "Provider outcome is unknown; reconcile before retrying") from e
        try:
            async with SessionLocal() as db3:
                w3 = (await db3.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one()
                if w3.status not in {"SUBMITTING", "UNKNOWN", "SUBMITTED"}:
                    # Reconcile already settled/released this withdrawal while the send was in flight.
                    await _audit("WITHDRAWAL_RELEASE_RACE_SKIPPED", {"id": withdrawal_id, "status": w3.status, "provider_status": result.status})
                    return {"ok": True, "id": withdrawal_id, "status": w3.status, "provider": result.provider,
                            "provider_id": result.provider_id, "reconcile_required": settings.payout_require_reconciliation}
                if result.status == "COMPLETED":
                    w3.status = "RELEASED"
                elif result.status == "FAILED":
                    w3.status = "FAILED"
                else:
                    w3.status = "SUBMITTED"
                w3.provider = result.provider
                w3.provider_id = result.provider_id
                w3.provider_status = result.raw_status or result.status
                w3.provider_error = ""
                try:
                    if result.status == "COMPLETED":
                        await settle_withdrawal(db3, w3.customer_id, w3.amount, reference_id=w3.request_id)
                        await sync_wallet_from_ledger(db3, w3.customer_id, "USDT")
                    elif result.status == "FAILED":
                        await ledger_release_withdrawal(db3, w3.customer_id, w3.amount, reference_id=_withdrawal_release_ref(w3.request_id))
                        await sync_wallet_from_ledger(db3, w3.customer_id, "USDT")
                except WithdrawalReplayMismatch as mismatch:
                    # The confirmed provider outcome and replay incident are committed together
                    # so an incident-store failure cannot strand an unrepairable terminal withdrawal.
                    await persist_withdrawal_replay_mismatch(db3, mismatch)
                    await db3.commit()
                    await _audit("WITHDRAWAL_LEDGER_REPLAY_MISMATCH", {
                        "id": withdrawal_id, "status": w3.status,
                        "provider_id": w3.provider_id, "action": result.status,
                        "reason": str(mismatch),
                    })
                    raise HTTPException(
                        409,
                        "Provider outcome was recorded; withdrawal ledger mismatch requires reconciliation",
                    ) from mismatch
                await db3.commit()
        except HTTPException:
            raise
        except Exception as e:
            # The payout was already sent. Persist the provider id and force reconciliation instead of
            # leaving SUBMITTING with the only record of the payout in process memory.
            try:
                await _mark_withdrawal_unknown(withdrawal_id, provider_name, f"post-send persistence failed: {type(e).__name__}", provider_id=result.provider_id)
            except Exception:
                logger.critical("withdrawal_post_send_state_lost id=%s provider_id=%s", withdrawal_id, result.provider_id, exc_info=True)
            raise _safe_http_error(502, e, "Payout was sent but local settlement failed; reconcile required") from e
        await _audit("WITHDRAWAL_RELEASED", {"id": withdrawal_id, "provider": result.provider,
                                               "provider_id": result.provider_id, "status": result.status})
        return {"ok": True, "id": withdrawal_id, "status": result.status,
                "provider": result.provider, "provider_id": result.provider_id,
                "reconcile_required": settings.payout_require_reconciliation}


@app.post("/api/admin/withdrawals/{withdrawal_id}/risk-review")
async def review_withdrawal_risk(withdrawal_id: int, req: WithdrawalDecision, x_admin_token: str | None = Header(default=None), x_approver_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    authenticated_reviewer = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_reviewer or not _constant_time_text_equal(authenticated_reviewer, str(req.admin_id or "").strip()):
        raise HTTPException(403, "Risk reviewer identity must match the authenticated user")
    approver_auth(req.admin_id, x_approver_token, x_admin_token)
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        if w.status not in {"PENDING", "PARTIALLY_APPROVED", "APPROVED"}:
            raise HTTPException(409, f"Withdrawal is {w.status} and cannot receive risk review")
        w.risk_reviewed_by = req.admin_id
        w.risk_reviewed_at = datetime.now(timezone.utc)
        await db.commit()
    await _audit("WITHDRAWAL_RISK_REVIEWED", {"id": withdrawal_id, "admin_id": req.admin_id, "risk_score": w.risk_score, "risk_flags": json_loads(w.risk_flags)})
    return {"ok": True, "id": withdrawal_id, "risk_reviewed_by": req.admin_id, "risk_score": w.risk_score, "risk_flags": json_loads(w.risk_flags)}


@app.post("/api/admin/withdrawals/{withdrawal_id}/proposal")
async def withdrawal_proposal(withdrawal_id: int, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    async with SessionLocal() as db:
        w = await db.get(Withdrawal, withdrawal_id)
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        if w.status != "APPROVED":
            raise HTTPException(409, "Withdrawal must be fully approved before proposal generation")
        if not w.destination:
            raise HTTPException(409, "Withdrawal has no executable destination")
        digest = proposal_digest(request_id=w.request_id, amount=w.amount, currency=w.currency, destination=w.destination, tag=w.destination_tag, network=w.network, provider=w.provider or settings.payout_provider)
        w.proposal_digest = digest
        await db.commit()
        return {"request_id": w.request_id, "digest": digest, "algorithm": "SHA-256 canonical withdrawal proposal", "payload": {"request_id": w.request_id, "amount": w.amount, "currency": w.currency, "destination": w.destination, "tag": w.destination_tag, "network": w.network, "provider": w.provider or settings.payout_provider}}


@app.post("/api/admin/withdrawals/{withdrawal_id}/reconcile")
async def reconcile_withdrawal(withdrawal_id: int, req: WithdrawalReconcileRequest, x_admin_token: str | None = Header(default=None), x_release_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    # Bind the release operator in the audit/body to the authenticated principal;
    # a separate release token alone must not authorize a different named operator.
    authenticated_operator = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_operator or not _constant_time_text_equal(authenticated_operator, str(req.operator_id or "").strip()):
        raise HTTPException(403, "Release operator identity must match the authenticated user")
    if not verify_release_operator(req.operator_id, x_release_token):
        raise HTTPException(401, "Separate release-operator authentication required")
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        separation = release_separation_violation(req.operator_id, x_release_token, [w.first_approved_by, w.second_approved_by])
        if separation:
            raise HTTPException(409, separation)
        if w.status not in {"SUBMITTING", "SUBMITTED", "UNKNOWN"}:
            raise HTTPException(409, f"Withdrawal is {w.status} and cannot be reconciled")
        provider = get_payout_provider(w.provider or settings.payout_provider)
        try:
            if w.provider_id:
                result = await provider.status(w.provider_id, currency=w.currency)
            else:
                recover = getattr(provider, "recover", None)
                if recover is None:
                    raise HTTPException(409, "Provider transaction ID is unavailable and this provider does not support idempotency recovery")
                result = await recover(f"withdrawal:{w.request_id}", currency=w.currency)
                if not result.provider_id:
                    raise HTTPException(409, "Provider could not recover a transaction ID; manual provider lookup is required")
                w.provider_id = result.provider_id
        except PayoutUnknown as e:
            raise _safe_http_error(502, e, "Provider reconciliation is currently unresolved") from e
        except PayoutError as e:
            raise _safe_http_error(502, e, "Provider reconciliation failed; retry reconciliation") from e
        w.provider_status = result.raw_status or result.status
        w.status = "RELEASED" if result.status == "COMPLETED" else ("FAILED" if result.status == "FAILED" else "SUBMITTED")
        try:
            if result.status == "COMPLETED":
                w.reconciled_at = datetime.now(timezone.utc)
                await settle_withdrawal(db, w.customer_id, w.amount, reference_id=w.request_id)
                await sync_wallet_from_ledger(db, w.customer_id, "USDT")
            elif result.status == "FAILED":
                await ledger_release_withdrawal(db, w.customer_id, w.amount, reference_id=_withdrawal_release_ref(w.request_id))
                await sync_wallet_from_ledger(db, w.customer_id, "USDT")
        except WithdrawalReplayMismatch as mismatch:
            await persist_withdrawal_replay_mismatch(db, mismatch)
            await db.commit()
            await _audit("WITHDRAWAL_LEDGER_REPLAY_MISMATCH", {
                "id": w.id, "status": w.status, "provider_id": w.provider_id,
                "action": result.status, "reason": str(mismatch),
            })
            raise HTTPException(
                409,
                "Provider outcome was recorded; withdrawal ledger mismatch requires reconciliation",
            ) from mismatch
        await db.commit()
    await _audit("WITHDRAWAL_RECONCILED", {"id": withdrawal_id, "provider_id": w.provider_id, "status": w.status, "operator_id": req.operator_id})
    return {"ok": True, "id": withdrawal_id, "status": w.status, "provider_status": w.provider_status, "provider_id": w.provider_id}


@app.post("/api/admin/withdrawals/{withdrawal_id}/mark-not-sent")
async def mark_withdrawal_not_sent(
    withdrawal_id: int,
    req: WithdrawalNotSentRequest,
    x_admin_token: str | None = Header(default=None),
    x_approver_token: str | None = Header(default=None),
    x_release_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Release a reserved withdrawal only after dual control and provider recovery prove no payout exists."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    authenticated_operator = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_operator or not _constant_time_text_equal(authenticated_operator, str(req.operator_id or "").strip()):
        raise HTTPException(403, "Release operator identity must match the authenticated user")
    approver_auth(req.admin_id, x_approver_token, x_admin_token)
    if req.admin_id.strip().casefold() == req.operator_id.strip().casefold():
        raise HTTPException(403, "Approver and release operator must be different people")
    if not verify_release_operator(req.operator_id, x_release_token):
        raise HTTPException(401, "Separate release-operator authentication required")
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        separation = release_separation_violation(req.operator_id, x_release_token, [w.first_approved_by, w.second_approved_by])
        if separation:
            raise HTTPException(409, separation)
        if w.status == "SUBMITTING":
            started = w.execution_started_at
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            stale_after = timedelta(minutes=max(1, int(settings.withdrawal_stale_submitting_minutes)))
            if started is None or datetime.now(timezone.utc) - started < stale_after:
                raise HTTPException(409, "Withdrawal is SUBMITTING and not yet stale; a send may still be in flight")
        elif w.status != "UNKNOWN":
            raise HTTPException(409, f"Withdrawal is {w.status}; only UNKNOWN or stale SUBMITTING withdrawals can be marked not sent")
        if w.provider_id:
            raise HTTPException(409, "Provider transaction ID exists; use reconcile instead")
        provider = get_payout_provider(w.provider or settings.payout_provider)
        try:
            recover = getattr(provider, "recover", None)
            if recover is None:
                raise HTTPException(409, "Provider does not support recovery; use reconcile instead")
            result = await recover(f"withdrawal:{w.request_id}", currency=w.currency)
            if not result or not str(getattr(result, "provider_id", "") or "").strip():
                raise HTTPException(409, "Provider recovery did not definitively prove absence; withdrawal reserve remains held")
            raise HTTPException(409, "Provider payout found; use reconcile instead")
        except PayoutNotFound:
            pass
        except PayoutUnknown as e:
            raise _safe_http_error(409, e, "Provider outcome remains unresolved; use reconcile instead") from e
        except PayoutError as e:
            raise _safe_http_error(409, e, "Provider recovery failed; use reconcile instead") from e
        w.status = "FAILED"
        w.provider_status = "NOT_SENT"
        w.provider_error = req.evidence.strip()[:1000]
        w.reconciled_at = datetime.now(timezone.utc)
        try:
            await ledger_release_withdrawal(db, w.customer_id, w.amount, reference_id=_withdrawal_release_ref(w.request_id))
            await sync_wallet_from_ledger(db, w.customer_id, "USDT")
        except WithdrawalReplayMismatch as mismatch:
            # The provider lookup proved no payout exists. Persist its terminal
            # state and replay incident together in this transaction.
            await persist_withdrawal_replay_mismatch(db, mismatch)
            await db.commit()
            await _audit("WITHDRAWAL_LEDGER_REPLAY_MISMATCH", {
                "id": w.id, "status": w.status, "provider_status": w.provider_status,
                "action": "release", "reason": str(mismatch),
            })
            raise HTTPException(
                409,
                "No-send outcome was recorded; withdrawal ledger mismatch requires reconciliation",
            ) from mismatch
        await db.commit()
        result = {"id": w.id, "request_id": w.request_id, "status": w.status, "provider_status": w.provider_status}
    await _audit("WITHDRAWAL_MARKED_NOT_SENT", {**result, "admin_id": req.admin_id, "operator_id": req.operator_id, "evidence": req.evidence.strip()})
    return {"ok": True, **result}


@app.post("/api/admin/withdrawals/{withdrawal_id}/reject")
async def reject_withdrawal(withdrawal_id: int, req: WithdrawalDecision, x_admin_token: str | None = Header(default=None), x_approver_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    authenticated_approver = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_approver or not _constant_time_text_equal(authenticated_approver, str(req.admin_id or "").strip()):
        raise HTTPException(403, "Approver identity must match the authenticated user")
    approver_auth(req.admin_id, x_approver_token, x_admin_token)
    if not settings.withdrawals_enabled:
        raise HTTPException(403, "Withdrawal administration is disabled")
    if not req.reason.strip():
        raise HTTPException(400, "A rejection reason is required")
    async with SessionLocal() as db:
        w = (await db.execute(select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update())).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        if w.status not in {"PENDING", "PARTIALLY_APPROVED", "APPROVED"}:
            raise HTTPException(409, f"Withdrawal is {w.status} and cannot be rejected")
        w.status = "REJECTED"
        w.rejected_by = req.admin_id
        w.rejected_at = datetime.now(timezone.utc)
        w.rejection_reason = req.reason.strip()
        try:
            await ledger_release_withdrawal(db, w.customer_id, w.amount, reference_id=_withdrawal_release_ref(w.request_id))
            await sync_wallet_from_ledger(db, w.customer_id, "USDT")
        except WithdrawalReplayMismatch as mismatch:
            await persist_withdrawal_replay_mismatch(db, mismatch)
            await db.commit()
            await _audit("WITHDRAWAL_LEDGER_REPLAY_MISMATCH", {
                "id": w.id, "status": w.status, "action": "release",
                "reason": str(mismatch),
            })
            raise HTTPException(
                409,
                "Rejection was recorded; withdrawal ledger mismatch requires reconciliation",
            ) from mismatch
        await db.commit()
        result = {"id": w.id, "request_id": w.request_id, "status": w.status}
    await _audit("WITHDRAWAL_REJECTED", {**result, "admin_id": req.admin_id, "reason": req.reason.strip()})
    return {"ok": True, **result}


@app.post("/api/admin/withdrawals/{withdrawal_id}/repair-ledger")
async def repair_withdrawal_ledger(
    withdrawal_id: int,
    req: WithdrawalLedgerRepairRequest,
    x_admin_token: str | None = Header(default=None),
    x_approver_token: str | None = Header(default=None),
    x_release_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Confirm an out-of-band ledger repair after independent outcome verification.

    This route never submits a payout or posts a corrective journal. It requires
    separate Treasury operator and approver identities, a configured release
    credential, a matching OPEN HIGH replay incident, and a verified provider
    terminal state (or a recorded pre-execution rejection). An operator must first
    complete the ledger correction through the approved accounting process. This
    endpoint only resolves the incident after the original journal, LedgerEntry,
    and complete journal line shape pass the replay-integrity validator.
    """
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    authenticated_operator = str(claims.get("sub") or claims.get("user_id") or "").strip()
    if not authenticated_operator or not _constant_time_text_equal(
        authenticated_operator, str(req.operator_id or "").strip()
    ):
        raise HTTPException(403, "Repair operator identity must match the authenticated user")
    approver_auth(req.admin_id, x_approver_token, x_admin_token)
    if req.admin_id.strip().casefold() == req.operator_id.strip().casefold():
        raise HTTPException(403, "Approver and repair operator must be different people")
    if not verify_release_operator(req.operator_id, x_release_token):
        raise HTTPException(401, "Separate release-operator authentication required")

    async with SessionLocal() as db:
        w = (
            await db.execute(
                select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update()
            )
        ).scalar_one_or_none()
        if not w:
            raise HTTPException(404, "Withdrawal not found")
        separation = release_separation_violation(
            req.operator_id, x_release_token, [w.first_approved_by, w.second_approved_by]
        )
        if separation:
            raise HTTPException(409, separation)
        if w.customer_id is None:
            raise HTTPException(409, "Withdrawal has no customer ledger identity")
        if w.status not in {"FAILED", "RELEASED", "REJECTED"}:
            raise HTTPException(
                409, f"Withdrawal is {w.status}; only terminal replay-conflicted withdrawals can be repaired"
            )

        action = "release"
        reference_id = _withdrawal_release_ref(w.request_id)
        confirmed_provider_status = ""
        if w.status == "REJECTED":
            # Rejection is only a valid no-send proof when it happened before a
            # provider execution could start and no provider identity was saved.
            if (
                not w.rejected_by
                or w.rejected_at is None
                or not str(w.rejection_reason or "").strip()
                or w.provider_id
                or str(w.provider_status or "").strip()
                or w.execution_started_at is not None
            ):
                raise HTTPException(
                    409, "Recorded rejection does not prove that provider execution never started"
                )
        elif w.status == "RELEASED":
            if not w.provider_id:
                raise HTTPException(409, "Completed withdrawal has no provider transaction ID")
            provider = get_payout_provider(w.provider or settings.payout_provider)
            try:
                provider_result = await provider.status(w.provider_id, currency=w.currency)
            except PayoutUnknown as exc:
                raise _safe_http_error(409, exc, "Provider completion remains unresolved") from exc
            except PayoutError as exc:
                raise _safe_http_error(502, exc, "Provider status verification failed") from exc
            if provider_result.status != "COMPLETED":
                raise HTTPException(
                    409, "Provider no longer confirms completion; ledger repair was not applied"
                )
            action = "settle"
            reference_id = w.request_id
            confirmed_provider_status = provider_result.raw_status or provider_result.status
            w.provider_status = confirmed_provider_status
        else:  # FAILED
            if w.provider_id:
                provider = get_payout_provider(w.provider or settings.payout_provider)
                try:
                    provider_result = await provider.status(w.provider_id, currency=w.currency)
                except PayoutUnknown as exc:
                    raise _safe_http_error(409, exc, "Provider failure remains unresolved") from exc
                except PayoutError as exc:
                    raise _safe_http_error(502, exc, "Provider status verification failed") from exc
                if provider_result.status != "FAILED":
                    raise HTTPException(
                        409, "Provider does not confirm the recorded FAILED outcome; ledger repair was not applied"
                    )
                confirmed_provider_status = provider_result.raw_status or provider_result.status
                w.provider_status = confirmed_provider_status
            else:
                # For a failure without a provider transaction ID, require a
                # provider idempotency lookup proving that no payout exists.
                provider = get_payout_provider(w.provider or settings.payout_provider)
                recover = getattr(provider, "recover", None)
                if recover is None:
                    raise HTTPException(
                        409, "Provider cannot verify the terminal outcome; reserve remains held"
                    )
                try:
                    recovered = await recover(
                        f"withdrawal:{w.request_id}", currency=w.currency
                    )
                except PayoutNotFound:
                    confirmed_provider_status = "NOT_SENT"
                    w.provider_status = "NOT_SENT"
                except PayoutUnknown as exc:
                    raise _safe_http_error(409, exc, "Provider outcome remains unresolved") from exc
                except PayoutError as exc:
                    raise _safe_http_error(502, exc, "Provider recovery verification failed") from exc
                else:
                    recovered_id = str(getattr(recovered, "provider_id", "") or "").strip()
                    if not recovered_id:
                        raise HTTPException(
                            409, "Provider recovery did not prove a terminal outcome; reserve remains held"
                        )
                    try:
                        provider_result = await provider.status(recovered_id, currency=w.currency)
                    except PayoutUnknown as exc:
                        raise _safe_http_error(409, exc, "Recovered provider outcome remains unresolved") from exc
                    except PayoutError as exc:
                        raise _safe_http_error(502, exc, "Recovered provider status verification failed") from exc
                    if provider_result.status != "FAILED":
                        raise HTTPException(
                            409, "Recovered provider transaction is not FAILED; ledger repair was not applied"
                        )
                    w.provider_id = recovered_id
                    confirmed_provider_status = provider_result.raw_status or provider_result.status
                    w.provider_status = confirmed_provider_status

        incident_key = (
            f"WITHDRAWAL_REPLAY_MISMATCH:withdrawal-settlement:{reference_id}"
            if action == "settle"
            else f"WITHDRAWAL_REPLAY_MISMATCH:withdrawal-release:{reference_id}"
        )
        incident = (
            await db.execute(
                select(Incident).where(Incident.incident_key == incident_key).with_for_update()
            )
        ).scalar_one_or_none()
        if (
            incident is None
            or str(incident.severity).upper() != "HIGH"
            or str(incident.status).upper() not in {"OPEN", "ACKNOWLEDGED"}
        ):
            raise HTTPException(409, "No open HIGH withdrawal replay incident authorizes this repair")
        try:
            incident_detail = json.loads(incident.detail_json or "{}")
        except (TypeError, ValueError):
            raise HTTPException(409, "Replay incident evidence is unreadable; manual investigation is required")
        if not isinstance(incident_detail, dict):
            raise HTTPException(409, "Replay incident evidence is not a valid identity record")
        expected_action = "settle" if action == "settle" else "release"
        try:
            incident_amount = Decimal(str(incident_detail.get("requested_amount")))
            incident_customer_id = int(incident_detail.get("customer_id", -1))
        except (TypeError, ValueError, ArithmeticError):
            raise HTTPException(409, "Replay incident identity fields are invalid")
        if (
            incident_detail.get("action") != expected_action
            or incident_detail.get("reference_id") != reference_id
            or incident_customer_id != int(w.customer_id)
            or incident_amount != Decimal(str(w.amount))
        ):
            raise HTTPException(409, "Replay incident identity does not match this withdrawal")

        try:
            await verify_existing_withdrawal_action_replay(
                db,
                w.customer_id,
                w.amount,
                reference_id=reference_id,
                action=action,
            )
            await verify_customer_ledger_balances_match_journals(
                db, w.customer_id, w.currency or "USDT"
            )
        except WithdrawalReplayMismatch as mismatch:
            raise HTTPException(
                409,
                "The original withdrawal journal is still inconsistent; complete the manual ledger repair before resolving this incident",
            ) from mismatch
        except ValueError as exc:
            raise HTTPException(
                409,
                "The original journal and customer ledger balances must both reconcile; keep the reserve held until the manual balance correction is complete",
            ) from exc

        # The ledger correction is already present and validated. Refresh only the
        # legacy wallet mirror; never call the failed release/settlement posting again.
        await sync_wallet_from_ledger(db, w.customer_id, "USDT")

        incident.status = "RESOLVED"
        incident.resolved_at = datetime.now(timezone.utc)
        incident.resolved_by = req.operator_id
        incident.detail_json = json.dumps(
            {
                **incident_detail,
                "repair": {
                    "method": "verified_preexisting_manual_ledger_repair",
                    "operator_id": req.operator_id,
                    "approver_id": req.admin_id,
                    "evidence": req.evidence.strip(),
                    "action": action,
                    "provider_status": confirmed_provider_status,
                    "repaired_at": datetime.now(timezone.utc).isoformat(),
                },
            },
            default=str,
        )
        await db.commit()

    await _audit("WITHDRAWAL_LEDGER_REPAIRED", {
        "id": withdrawal_id, "action": action, "status": w.status,
        "operator_id": req.operator_id, "approver_id": req.admin_id,
        "provider_status": confirmed_provider_status, "evidence": req.evidence.strip(),
    })
    return {
        "ok": True, "id": withdrawal_id, "status": w.status,
        "ledger_action": action, "incident_status": "RESOLVED",
        "provider_status": confirmed_provider_status,
        "provider_send_attempted": False,
    }


@app.get("/api/admin/withdrawals/summary")
async def withdrawal_summary(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "TREASURY")
    pending_statuses = ("PENDING", "PARTIALLY_APPROVED")
    in_flight_statuses = ("SUBMITTING", "SUBMITTED", "UNKNOWN")
    precise_amount = cast(Withdrawal.amount, Numeric(38, 18))
    async with SessionLocal() as db:
        # Aggregate at the database instead of materializing the entire withdrawal
        # history into API memory. Numeric casts keep SQL SUM exact until serialization.
        summary = (await db.execute(select(
            func.count(case((Withdrawal.status.in_(pending_statuses), 1))).label("pending_count"),
            func.coalesce(func.sum(case(
                (Withdrawal.status.in_(pending_statuses), precise_amount), else_=None
            )), Decimal("0")).label("pending_amount"),
            func.count(case((Withdrawal.status == "APPROVED", 1))).label("approved_count"),
            func.coalesce(func.sum(case(
                (Withdrawal.status == "APPROVED", precise_amount), else_=None
            )), Decimal("0")).label("approved_amount"),
            func.count(case((Withdrawal.status.in_(in_flight_statuses), 1))).label("in_flight_count"),
            func.count(case((Withdrawal.status == "REJECTED", 1))).label("rejected_count"),
        ))).one()
    return {
        "pending_count": int(summary.pending_count),
        "pending_amount": float(summary.pending_amount),
        "pending_amount_exact": format(Decimal(str(summary.pending_amount)), "f"),
        "approved_count": int(summary.approved_count),
        "approved_amount": float(summary.approved_amount),
        "approved_amount_exact": format(Decimal(str(summary.approved_amount)), "f"),
        "in_flight_count": int(summary.in_flight_count),
        "rejected_count": int(summary.rejected_count),
        "requires_dual_approval": settings.withdrawal_dual_approval,
    }


@app.get("/api/forex/account")
async def forex_account(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    if settings.forex_broker != "oanda":
        raise HTTPException(409, "Forex broker is not configured as OANDA")
    if not settings.oanda_practice:
        raise HTTPException(403, "OANDA live mode is disabled; practice/demo is required")
    if not settings.oanda_account_id or not settings.oanda_api_token:
        raise HTTPException(503, "OANDA demo credentials are not configured")
    from .forex_oanda import OandaBroker, OandaConfig
    broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, True, settings.oanda_timeout_seconds))
    try:
        data = await asyncio.to_thread(broker.account)
        return {"environment": "practice",
                "account_id": data.get("account", {}).get("id"),
                "balance": data.get("account", {}).get("balance"),
                "NAV": data.get("account", {}).get("NAV"),
                "marginAvailable": data.get("account", {}).get("marginAvailable"),
                "unrealizedPL": data.get("account", {}).get("unrealizedPL")}
    finally:
        broker.close()

@app.get("/api/forex/demo/preflight")
async def forex_demo_preflight(instrument: str = "EUR_USD", x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if not settings.oanda_practice:
        raise HTTPException(403, "OANDA practice mode is required for demo validation")
    if not settings.oanda_account_id or not settings.oanda_api_token:
        raise HTTPException(503, "OANDA practice credentials are not configured")
    from .forex_oanda import OandaBroker, OandaConfig, OandaError
    broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, True, settings.oanda_timeout_seconds))
    try:
        account, quote = await asyncio.gather(
            asyncio.to_thread(broker.account),
            asyncio.to_thread(broker.validate_practice_quote, instrument, settings.oanda_demo_max_quote_age_seconds),
        )
        acct = account.get("account", {})
        return {"ok": True, "environment": "practice", "instrument": instrument,
                "account_id": acct.get("id"), "currency": acct.get("currency"),
                "balance": acct.get("balance"), "NAV": acct.get("NAV"),
                "marginAvailable": acct.get("marginAvailable"), "quote": quote,
                "live_orders_allowed": False, "execution_authority": "demo-only"}
    except OandaError as e:
        raise _safe_http_error(502, e, "Upstream provider request failed") from e
    finally:
        broker.close()

@app.get("/api/forex/demo/price")
async def forex_demo_price(instrument: str = "EUR_USD", x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if not settings.oanda_practice:
        raise HTTPException(403, "OANDA practice mode is required")
    if not settings.oanda_account_id or not settings.oanda_api_token:
        raise HTTPException(503, "OANDA practice credentials are not configured")
    from .forex_oanda import OandaBroker, OandaConfig, OandaError
    broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, True, settings.oanda_timeout_seconds))
    try:
        return await asyncio.to_thread(broker.validate_practice_quote, instrument, settings.oanda_demo_max_quote_age_seconds)
    except OandaError as e:
        raise _safe_http_error(502, e, "Upstream provider request failed") from e
    finally:
        broker.close()

@app.post("/api/forex/demo/enable")
async def enable_forex_demo(body: LiveEnableRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    if not settings.oanda_practice:
        raise HTTPException(403, "OANDA practice mode is required for demo enablement")
    if body.confirmation != "ENABLE_FOREX_DEMO":
        raise HTTPException(403, "Demo confirmation text did not match")
    if not settings.oanda_account_id or not settings.oanda_api_token:
        raise HTTPException(503, "OANDA practice credentials are not configured")
    from .forex_oanda import OandaBroker, OandaConfig
    broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, True, settings.oanda_timeout_seconds))
    try:
        # Capture the authoritative transaction cursor before closing the client.
        account_snapshot = await asyncio.to_thread(broker.account)
        last_tx = str(account_snapshot.get("lastTransactionID") or account_snapshot.get("account", {}).get("lastTransactionID") or "")
    finally:
        broker.close()
    async with SessionLocal() as db:
        state = await db.get(AppState, 1)
        if not state:
            state = AppState(id=1)
            db.add(state)
        state.forex_demo_enabled = True
        state.mode = "FOREX_DEMO"
        cursor = (await db.execute(select(OandaReconciliationState).where(
            OandaReconciliationState.account_id == settings.oanda_account_id
        ).with_for_update())).scalar_one_or_none()
        if not cursor:
            cursor = OandaReconciliationState(account_id=settings.oanda_account_id)
            db.add(cursor)
        cursor.last_transaction_id = last_tx
        cursor.environment = "practice"
        cursor.status = "READY"
        cursor.last_error = ""
        cursor.last_sync_at = datetime.now(timezone.utc)
        await db.commit()
    return {"enabled": True, "mode": "FOREX_DEMO", "broker": "oanda", "environment": "practice",
            "last_transaction_id": last_tx, "reconciliation": "initialized"}

@app.post("/api/forex/demo/execute")
async def execute_forex_demo(req: ExecuteRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    if req.asset != "forex":
        raise HTTPException(400, "This endpoint only accepts Forex requests")
    if not settings.oanda_practice:
        raise HTTPException(403, "OANDA practice mode is required for Forex demo trading")
    async with SessionLocal() as db:
        state = await db.get(AppState, 1)
        if not state or not state.forex_demo_enabled:
            raise HTTPException(403, "Forex demo trading is not enabled; enable it first")
    if req.quantity > settings.oanda_demo_max_units:
        raise HTTPException(422, f"Demo quantity exceeds configured cap of {settings.oanda_demo_max_units:g} units")
    if not req.signal_timestamp and settings.require_signal_timestamp_for_live:
        raise HTTPException(422, "signal_timestamp is required for broker-demo execution")
    from .forex_oanda import OandaBroker, OandaConfig, OandaError
    broker = OandaBroker(OandaConfig(settings.oanda_account_id, settings.oanda_api_token, True, settings.oanda_timeout_seconds))
    try:
        quote_check = await asyncio.to_thread(broker.validate_practice_quote, req.symbol, settings.oanda_demo_max_quote_age_seconds)
        live_quote = quote_check["ask"] if req.side == "buy" else quote_check["bid"]
        if req.price > 0:
            reference_slip_bps = abs(live_quote / req.price - 1.0) * 10000.0
            if reference_slip_bps > settings.max_slippage_bps:
                raise HTTPException(409, "Reference price is too far from the current OANDA practice quote")
    except OandaError as e:
        raise _safe_http_error(502, e, "Upstream provider request failed") from e
    finally:
        broker.close()
    try:
        return await execute_signal(req.symbol, req.side, req.quantity, req.price,
                                    {"score": req.score, "long_probability": req.long_probability,
                                     "short_probability": req.short_probability, "flat_probability": req.flat_probability},
                                    "oanda", req.timeframe, req.signal_timestamp or datetime.now(timezone.utc).isoformat(),
                                    False, req.stop_loss_price, req.take_profit_price, req.strategy, "forex", True)
    except RiskBlocked as e:
        raise _safe_http_error(409, e, "Operation could not be completed") from e
    except Exception as e:
        raise _safe_http_error(502, e, "Forex demo execution failed; reconcile OANDA before retrying") from e

@app.post("/api/train")
async def train(req: TrainRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    if str(settings.environment).lower() in {"staging", "production"} and str(settings.process_role).lower() != "worker":
        raise HTTPException(409, "Model training and promotion run only in the Atlas worker process")
    path = model_file(req)
    try:
        df = await asyncio.to_thread(market_data, req)
        result = await asyncio.to_thread(train_model, df, path, req.min_train, req.folds, req.asset)
        await _audit("MODEL_TRAINED", {"model": path, **result})
        return {"ok": True, "model": path, **result}
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/backtest")
async def backtest(req: TrainRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    try:
        df = await asyncio.to_thread(market_data, req)
        result = await asyncio.to_thread(ai_walk_forward_backtest, df, req.asset, req.folds, req.min_train, settings.min_signal_score)
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/signal")
async def signal(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    path = model_file(req)
    try:
        df = await asyncio.to_thread(market_data, req)
        result = await asyncio.to_thread(predict_latest, df, path)
        result["exchange"] = req.exchange
        result["symbol"] = req.symbol
        result["timeframe"] = req.timeframe
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/strategy/signal")
async def strategy_signal_api(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if not settings.strategy_engine_enabled:
        raise HTTPException(403, "Strategy engine is disabled")
    try:
        df = await asyncio.to_thread(market_data, req)
        _require_strategy_market_data_quality(df, req)
        cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        result = await asyncio.to_thread(strategy_signal, df, cfg, req.asset)
        result.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.get("/api/research/trial-ledger/status")
async def research_trial_ledger_status(
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Return chain-integrity metadata without exposing signing material."""
    await auth(x_admin_token, authorization)
    from .research_trial_archive import verify_research_trial_ledger
    return await verify_research_trial_ledger()


@app.post("/api/research/decision-outcomes/holdout-once")
async def research_decision_outcomes_holdout_once(
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Consume the single global decision-outcome chronological holdout exactly once."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    from .decision_outcome_research import (
        DecisionOutcomeHistoryIntegrityError,
        DecisionOutcomeHistoryResourceLimit,
        decision_outcome_holdout_status,
        evaluate_decision_outcome_labels_once,
        load_all_decision_outcome_labels,
    )
    from .decision_outcomes import (
        MAX_DECISION_OUTCOME_LABEL_BYTES,
        MAX_DECISION_OUTCOME_LABEL_RECORDS,
    )
    existing = await decision_outcome_holdout_status()
    if existing.get("consumed") is True:
        return {
            **existing,
            "report": None,
            "reason": "one_time_holdout_is_global_and_cannot_be_reopened",
        }
    try:
        records = await load_all_decision_outcome_labels(
            batch_size=2000,
            max_records=MAX_DECISION_OUTCOME_LABEL_RECORDS,
            max_decoded_bytes=MAX_DECISION_OUTCOME_LABEL_BYTES,
        )
    except (DecisionOutcomeHistoryResourceLimit, DecisionOutcomeHistoryIntegrityError) as exc:
        raise HTTPException(
            503,
            "Complete decision-label history failed integrity or resource validation; no holdout was consumed",
        ) from exc
    return await evaluate_decision_outcome_labels_once(records)


@app.post("/api/research/backtest-all")
async def research_backtest_all(req: ResearchMarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    try:
        df = await asyncio.to_thread(market_data, req)
        df = _attach_research_evidence(df, req)
        cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        result = await asyncio.to_thread(backtest_all_strategies, df, cfg, include_ai=True, asset=req.asset, folds=req.folds, min_train=req.min_train)
        result.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        result["trial_archive_write"] = await archive_research_trials(result, req)
        await _audit("RESEARCH_BACKTEST_ALL", {"symbol": req.symbol, "asset": req.asset, "strategy_count": result["strategy_count"]})
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/research/paper-signals")
async def research_paper_signals(req: ResearchMarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    try:
        df = await asyncio.to_thread(market_data, req)
        df = _attach_research_evidence(df, req)
        cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        research = await asyncio.to_thread(backtest_all_strategies, df, cfg, include_ai=True, asset=req.asset, folds=req.folds, min_train=req.min_train)
        research.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        trial_archive_write = await archive_research_trials(research, req)
        candidates = paper_candidates(research)
        names = [x["strategy"] for x in candidates]
        signals = await asyncio.to_thread(live_strategy_signals, df, names, cfg, req.asset)
        return {
            "mode": "PAPER_SHADOW_ONLY",
            "promotion_gate": {"min_sharpe": 0.50, "max_drawdown": -0.25, "min_trades": 20},
            "candidates": names,
            "signals": signals,
            "real_money_execution": False,
            "trial_archive_write": trial_archive_write,
            "message": "Strategies must remain in paper/shadow mode until separate production risk and deployment gates are passed.",
        }
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/research/review")
async def research_review(req: ResearchMarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    try:
        df = await asyncio.to_thread(market_data, req)
        _require_strategy_market_data_quality(df, req)
        df = _attach_research_evidence(df, req)
        cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        research = await asyncio.to_thread(backtest_all_strategies, df, cfg, include_ai=True, asset=req.asset, folds=req.folds, min_train=req.min_train)
        research.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        trial_archive_write = await archive_research_trials(research, req)
        live = await asyncio.to_thread(strategy_signal, df, cfg, req.asset)
        review = await asyncio.to_thread(ai_market_review, research, live)
        review.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        review["trial_archive_write"] = trial_archive_write
        return review
    except HTTPException:
        raise
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/research/fx-model")
async def research_fx_model(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if req.asset != "forex":
        raise HTTPException(400, "FX model requires asset=forex")
    try:
        df = await asyncio.to_thread(market_data, req)
        cfg = FXModelConfig()
        signal = await asyncio.to_thread(fx_model_signal, df, cfg)
        wf = await asyncio.to_thread(fx_walk_forward_score, df, cfg) if len(df) >= 400 else {
            "status": "INSUFFICIENT_HISTORY", "mode": "RESEARCH_ONLY", "execution_authority": False
        }
        return {"symbol": req.symbol, "timeframe": req.timeframe, "exchange": req.exchange,
                "signal": signal, "walk_forward": wf,
                "promotion_status": "PAPER_RESEARCH_ONLY"}
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/research/run-daily")
async def research_run_daily(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    if not settings.daily_research_enabled:
        raise HTTPException(403, "Daily research is disabled")
    result = await run_daily_research()
    await _audit("RESEARCH_DAILY_RUN", {"status": result.get("status"), "symbols": result.get("symbols_requested", [])})
    return result


@app.get("/api/research/runs")
async def research_runs_history(
    symbol: str | None = None, limit: int = 30,
    x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None),
):
    """Bounded daily research history with Groq review status; full commentary is on the detail route."""
    await auth(x_admin_token, authorization)
    limit = max(1, min(int(limit), 200))
    async with SessionLocal() as db:
        q = select(ResearchRun).order_by(desc(ResearchRun.created_at)).limit(limit)
        if symbol:
            q = select(ResearchRun).where(ResearchRun.symbol == symbol).order_by(desc(ResearchRun.created_at)).limit(limit)
        rows = (await db.execute(q)).scalars().all()
        result = []
        for row in rows:
            try:
                stored_review = json.loads(row.review_json or "{}")
            except (TypeError, ValueError):
                stored_review = {}
            if not isinstance(stored_review, dict):
                stored_review = {}
            groq = stored_review.get("groq_research_review")
            if not isinstance(groq, dict):
                groq = {"status": "NOT_RECORDED"}
            groq_review = groq.get("review") if isinstance(groq.get("review"), dict) else {}
            try:
                drift = json.loads(row.regime_drift_json or "{}")
            except (TypeError, ValueError):
                drift = {}
            if not isinstance(drift, dict):
                drift = {}
            result.append({
                "id": row.id, "symbol": row.symbol, "run_at": row.run_at.isoformat(),
                "regime": row.regime_assessment, "top_strategy": row.top_strategy,
                "sharpe": row.sharpe, "max_drawdown": row.max_drawdown,
                "total_return": row.total_return, "drift": drift,
                "groq_review_status": groq.get("status", "NOT_RECORDED"),
                "groq_review_confidence": groq_review.get("confidence"),
                "groq_input_truncated": groq.get("input_truncated"),
            })
        return result


@app.get("/api/research/runs/{run_id}")
async def research_run_detail(
    run_id: int, x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Return one authenticated research run with its bounded review and audit record."""
    claims = await auth(x_admin_token, authorization)
    # Full stored research and reviewer commentary is limited to roles that need
    # research/audit access. Finance and Treasury do not get broad strategy research
    # access merely because they are authenticated administrators.
    await require_role(claims, "READ_ONLY", "OPERATIONS", "RISK_OFFICER", "COMPLIANCE")
    async with SessionLocal() as db:
        row = (await db.execute(select(ResearchRun).where(ResearchRun.id == run_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Research run not found")
    try:
        stored_review = json.loads(row.review_json or "{}")
        stored_research = json.loads(row.research_json or "{}")
        drift = json.loads(row.regime_drift_json or "{}")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Stored research audit record is malformed") from exc
    if not isinstance(stored_review, dict) or not isinstance(stored_research, dict) or not isinstance(drift, dict):
        raise HTTPException(status_code=500, detail="Stored research audit record has an invalid shape")
    groq = stored_review.get("groq_research_review")
    if not isinstance(groq, dict):
        groq = {"status": "NOT_RECORDED", "execution_authority": False}
    return {
        "id": row.id, "symbol": row.symbol, "run_at": row.run_at.isoformat(),
        "regime": row.regime_assessment, "top_strategy": row.top_strategy,
        "sharpe": row.sharpe, "max_drawdown": row.max_drawdown,
        "total_return": row.total_return, "drift": drift,
        "research": stored_research, "review": stored_review,
        "groq_research_review": groq,
    }


@app.get("/api/admin/model-experiments")
async def model_experiments_history(model_path: str | None = None, status: str | None = None, limit: int = 50, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    """Adaptive-model retrain history (promotions, rejections, drift alerts), newest first."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    limit = max(1, min(int(limit), 200))
    async with SessionLocal() as db:
        q = select(ModelExperiment)
        if model_path:
            q = q.where(ModelExperiment.model_path == model_path)
        if status:
            q = q.where(ModelExperiment.status == status)
        rows = (await db.execute(q.order_by(desc(ModelExperiment.created_at)).limit(limit))).scalars().all()
        out = []
        for r in rows:
            drift = json.loads(r.feature_drift_json or "{}")
            out.append({"id": r.id, "model_path": r.model_path, "asset": r.asset, "status": r.status,
                        "model_sha256": r.model_sha256, "gate": json.loads(r.gate_json or "{}"),
                        "feature_drift_status": drift.get("status"), "feature_drift_mean_psi": drift.get("mean_psi"),
                        "feature_drift_top_feature": drift.get("max_psi_feature"), "created_at": r.created_at.isoformat()})
        return out


def _learning_episode_accounting_fields(episode, *, fee_basis_verified: bool = False):
    """Expose fee-adjusted results only when all linked closing fees are authoritative."""
    status = str(getattr(episode, "status", "") or "").upper()
    verified = status == "COMPLETED" and bool(fee_basis_verified)
    if verified:
        fee_basis_status = "VERIFIED"
    elif status == "FEE_PENDING" or status == "COMPLETED":
        fee_basis_status = "PENDING_RECONCILIATION"
    else:
        fee_basis_status = "NOT_FINAL"
    return {
        "fee_basis_status": fee_basis_status,
        "total_fees": episode.total_fees if verified else None,
        "net_pnl": episode.net_pnl if verified else None,
        "return_bps": episode.return_bps if verified else None,
    }


@app.get("/api/admin/learning/episodes")
async def admin_learning_episodes(limit: int = 50, status: str | None = None, replay_status: str | None = None, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    """Operator view of Atlas trade memory and post-trade replay evidence."""
    claims = await admin_claims(authorization, require_aal2=settings.admin_totp_required) if authorization else await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY", "OPERATIONS", "RISK_OFFICER", "ADMINISTRATOR")
    limit = max(1, min(int(limit), 200))
    async with SessionLocal() as db:
        q = select(TradeLearningEpisode)
        if status:
            q = q.where(TradeLearningEpisode.status == status)
        if replay_status:
            q = q.where(TradeLearningEpisode.replay_status == replay_status)
        rows = (await db.execute(q.order_by(desc(TradeLearningEpisode.created_at)).limit(limit))).scalars().all()
        entry_ids = [int(row.entry_trade_id) for row in rows]
        fee_rows = (await db.execute(
            select(StrategyOutcome.trade_id, StrategyOutcome.fee_basis_complete).where(
                StrategyOutcome.trade_id.in_(entry_ids),
                StrategyOutcome.closing_trade_id.is_not(None),
            )
        )).all() if entry_ids else []
        fee_complete_by_entry: dict[int, bool] = {}
        for trade_id, fee_complete in fee_rows:
            key = int(trade_id)
            fee_complete_by_entry[key] = fee_complete_by_entry.get(key, True) and bool(fee_complete)
        out = []
        for r in rows:
            accounting = _learning_episode_accounting_fields(
                r, fee_basis_verified=fee_complete_by_entry.get(int(r.entry_trade_id), False)
            )
            outcome_verified = accounting["fee_basis_status"] == "VERIFIED"
            out.append({
                "id": r.id, "entry_trade_id": r.entry_trade_id, "closing_trade_id": r.closing_trade_id,
                "customer_id": r.customer_id, "bot_id": r.bot_id, "symbol": r.symbol, "exchange": r.exchange,
                "timeframe": r.timeframe, "strategy": r.strategy, "regime": r.regime, "side": r.side,
                "status": r.status, "replay_status": r.replay_status, "replay_version": r.replay_version,
                "entry_price": r.entry_price, "exit_price": r.exit_price, "gross_pnl": r.gross_pnl,
                **accounting,
                "bars_held": r.bars_held, "mfe_bps": r.mfe_bps, "mae_bps": r.mae_bps,
                "market_flow": json.loads(r.market_flow_json or "{}") if outcome_verified else {},
                "memory": json.loads(r.learning_memory_json or "{}") if outcome_verified else {},
                "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat(),
            })
        return out


@app.get("/api/admin/learning/episodes/{episode_id}")
async def admin_learning_episode_detail(episode_id: int, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await admin_claims(authorization, require_aal2=settings.admin_totp_required) if authorization else await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY", "OPERATIONS", "RISK_OFFICER", "ADMINISTRATOR")
    async with SessionLocal() as db:
        ep = await db.get(TradeLearningEpisode, int(episode_id))
        if not ep:
            raise HTTPException(404, "Learning episode not found")
        fee_rows = (await db.execute(
            select(StrategyOutcome.fee_basis_complete).where(
                StrategyOutcome.trade_id == int(ep.entry_trade_id),
                StrategyOutcome.closing_trade_id.is_not(None),
            )
        )).scalars().all()
        accounting = _learning_episode_accounting_fields(
            ep, fee_basis_verified=bool(fee_rows) and all(bool(value) for value in fee_rows)
        )
        outcome_verified = accounting["fee_basis_status"] == "VERIFIED"
        replays = (await db.execute(select(TradeReplayResult).where(TradeReplayResult.episode_id == ep.id).order_by(TradeReplayResult.strategy))).scalars().all()
        return {
            "id": ep.id, "entry_trade_id": ep.entry_trade_id, "closing_trade_id": ep.closing_trade_id,
            "strategy": ep.strategy, "regime": ep.regime, "symbol": ep.symbol, "timeframe": ep.timeframe,
            "status": ep.status, "replay_status": ep.replay_status, "replay_error": ep.replay_error,
            "gross_pnl": ep.gross_pnl, **accounting,
            "mfe_bps": ep.mfe_bps, "mae_bps": ep.mae_bps,
            "market_flow": json.loads(ep.market_flow_json or "{}") if outcome_verified else {},
            "memory": json.loads(ep.learning_memory_json or "{}") if outcome_verified else {},
            "replays": (
                [{"strategy": x.strategy, "entry_signal": x.entry_signal, "entry_side": x.entry_side,
                  "entry_decision_return_bps": x.entry_decision_return_bps,
                  "policy_window_return_bps": x.policy_window_return_bps, "confidence": x.confidence,
                  "comparison_scope": x.comparison_scope} for x in replays]
                if outcome_verified else []
            ),
        }


@app.post("/api/strategy/backtest-gated")
async def strategy_backtest_gated_api(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if not settings.strategy_engine_enabled:
        raise HTTPException(403, "Strategy engine is disabled")
    try:
        df = await asyncio.to_thread(market_data, req)
        result = await asyncio.to_thread(gated_entry_exit_backtest, df, EntryExitConfig())
        result.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        await _audit("RESEARCH_BACKTEST_GATED_ENTRY_EXIT", {"symbol": req.symbol, "asset": req.asset, "trades": result["trades"], "total_return": result["total_return"], "max_drawdown": result["max_drawdown"]})
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/strategy/backtest")
async def strategy_backtest_api(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    await auth(x_admin_token, authorization)
    if not settings.strategy_engine_enabled:
        raise HTTPException(403, "Strategy engine is disabled")
    try:
        df = await asyncio.to_thread(market_data, req)
        cfg = StrategyConfig(
            signal_threshold=settings.strategy_signal_threshold,
            target_vol_annual=settings.strategy_target_vol_annual,
            max_leverage=settings.strategy_max_leverage,
            stop_atr=settings.strategy_stop_atr,
            take_profit_atr=settings.strategy_take_profit_atr,
        )
        result = await asyncio.to_thread(strategy_backtest, df, cfg, 5.5, 2.0, req.asset)
        result.update({"exchange": req.exchange, "symbol": req.symbol, "timeframe": req.timeframe})
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/paper/step")
async def paper_step(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    path = model_file(req)
    try:
        df = await asyncio.to_thread(market_data, req.model_copy(update={"days": 5}))
        price = float(df.close.iloc[-1])
        calibration_configured = configured_paper_execution_settings(settings)
        paper_market_context = (
            await asyncio.to_thread(_server_paper_market_context, req, df)
            if calibration_configured is not None
            else None
        )
        if calibration_configured is not None and paper_market_context is None:
            return {
                "mode": "PAPER",
                "status": "WAITING_FOR_EXECUTION_CONTEXT",
                "decision": "NO_TRADE",
                "reason": "Fresh server-verified spot quote context is unavailable; no order attempt was consumed.",
            }
        paper_processing = await advance_platform_paper_orders(
            df,
            exchange=req.exchange,
            symbol=req.symbol,
            timeframe=req.timeframe,
            asset=req.asset,
            market_context=paper_market_context,
        )
        if paper_processing.get("status") == "WAITING_FOR_EXECUTION_CONTEXT":
            return {
                "mode": "PAPER",
                "status": "WAITING_FOR_EXECUTION_CONTEXT",
                "decision": "NO_TRADE",
                "paper_order_processing": paper_processing,
            }
        if paper_processing.get("status") in {"STALE_BAR", "BAR_NOT_COMPLETE", "DATA_PROVENANCE_INVALID", "BAR_PROVENANCE_CONFLICT", "INVALID_BAR_PRICE"}:
            raise RiskBlocked("Paper execution refused stale, incomplete, or unverified market data")
        if int(paper_processing.get("protective_exit_orders_pending") or 0) > 0:
            # Do not submit additional entries while any protective exit is pending or on
            # the same bar that triggered one. The exit is eligible only on a later bar.
            equity_state = await mark_paper_equity({req.symbol: price})
            return {"mode": "PAPER", "side": "protective_exit_triggered", "price": price,
                    "paper_order_processing": paper_processing, "equity": equity_state}
        sig = await asyncio.to_thread(predict_latest, df, path)
        ts = sig["signal_timestamp"]
        if sig["signal"] == 0:
            equity_state = await mark_paper_equity({req.symbol: price})
            return {"mode": "PAPER", "side": "flat", "price": price, **sig,
                    "paper_order_processing": paper_processing, "equity": equity_state}
        side = "buy" if sig["signal"] > 0 else "sell"
        async with SessionLocal() as db:
            s = await db.get(AppState, 1)
            equity = max(0.0, s.equity)
        target_notional = min(equity * settings.risk_per_trade, settings.max_notional_usd)
        qty = target_notional / price
        stop = price * (1 - settings.stop_loss_pct) if side == "buy" else price * (1 + settings.stop_loss_pct)
        tp = price * (1 + settings.take_profit_pct) if side == "buy" else price * (1 - settings.take_profit_pct)
        submission_signal = dict(sig)
        provenance = dict(df.attrs.get("data_provenance") or {})
        submission_signal["_paper_execution_context"] = {
            "bar_timestamp": df.index[-1].isoformat(),
            "data_provenance": provenance,
            "asset": req.asset,
            "symbol": req.symbol,
            "exchange": req.exchange,
            "timeframe": req.timeframe,
        }
        result = await execute_signal(req.symbol, side, qty, price, submission_signal, req.exchange, req.timeframe, ts,
                                      force_paper=True, stop_loss_price=stop, take_profit_price=tp, asset=req.asset)
        equity_state = await mark_paper_equity({req.symbol: price})
        return {"mode": "PAPER", "side": side, "price": price, "quantity": qty, **sig,
                "execution": result, "paper_order_processing": paper_processing, "equity": equity_state}
    except RiskBlocked as e:
        raise _safe_http_error(409, e, "Operation could not be completed") from e
    except Exception as e:
        raise _safe_http_error(400, e, "Invalid request") from e


@app.post("/api/research/meta-label")
async def meta_label_research_api(
    req: MarketRequest,
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Expose chronological OOS meta-filter diagnostics; this endpoint never authorizes execution."""
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    try:
        df = await asyncio.to_thread(market_data, req)
        result = await asyncio.to_thread(
            meta_label_walk_forward,
            df,
            horizon=3,
            min_edge_bps=10.0,
            folds=5,
            threshold=0.55,
        )
        result["asset_class"] = req.asset
        result["symbol"] = req.symbol
        result["exchange"] = req.exchange
        result["timeframe"] = req.timeframe
        result["data_provenance"] = dict(getattr(df, "attrs", {}).get("data_provenance") or {})
        result["execution_authority"] = False
        result["evidence_note"] = (
            "Out-of-sample meta-label metrics are diagnostic only. They do not bypass the "
            "comparable-trial DSR, financing, execution-cost, or live-release gates."
        )
        await _audit("RESEARCH_META_LABEL_OOS", {
            "asset": req.asset,
            "symbol": req.symbol,
            "exchange": req.exchange,
            "timeframe": req.timeframe,
            "status": result.get("status"),
            "oos_observations": result.get("oos_observations", 0),
            "execution_authority": False,
        })
        return result
    except Exception as e:
        raise _safe_http_error(400, e, "Meta-label research could not be completed") from e


@app.post("/api/execute")
async def execute(req: ExecuteRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    if not req.signal_timestamp and settings.require_signal_timestamp_for_live and (not req.force_paper or req.demo_forex):
        raise HTTPException(422, "signal_timestamp is required for live or broker-demo execution")
    signal_timestamp = req.signal_timestamp or datetime.now(timezone.utc).isoformat()
    sig = {"score": req.score, "long_probability": req.long_probability,
           "short_probability": req.short_probability, "flat_probability": req.flat_probability}
    if req.request_id:
        sig["request_id"] = req.request_id
    try:
        return await execute_signal(req.symbol, req.side, req.quantity, req.price, sig, req.exchange,
                                    req.timeframe, signal_timestamp, req.force_paper,
                                    req.stop_loss_price, req.take_profit_price, req.strategy, req.asset, req.demo_forex)
    except RiskBlocked as e:
        raise _safe_http_error(409, e, "Operation could not be completed") from e
    except Exception as e:
        raise _safe_http_error(502, e, "Execution failed; reconcile before retrying") from e


@app.post("/api/reconcile")
async def reconcile_api(req: MarketRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "OPERATIONS")
    try:
        return await reconcile(req.exchange, req.symbol)
    except Exception as e:
        raise _safe_http_error(502, e, "Upstream provider request failed") from e


@app.post("/api/admin/customers/{customer_id}/pilot")
async def manage_customer_pilot(
    customer_id: int,
    body: CustomerPilotRequest,
    authorization: str | None = Header(default=None),
):
    claims = await auth(None, authorization)
    await require_role(claims, "RISK_OFFICER")
    actor_id = str(claims.get("sub") or _audit_actor.get() or "")
    now = datetime.now(timezone.utc)
    if body.action == "REQUEST":
        if (
            body.expires_at is None
            or body.max_position_notional_usd is None
            or body.max_total_exposure_usd is None
            or body.max_open_positions is None
            or body.max_leverage is None
            or body.daily_loss_limit is None
        ):
            raise HTTPException(400, "Pilot request requires expiry and all risk caps")
        expires_at = body.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            raise HTTPException(400, "Pilot expiry must be in the future")
        if body.max_total_exposure_usd < body.max_position_notional_usd:
            raise HTTPException(400, "Pilot total exposure cap must cover the position cap")
    async with SessionLocal() as db:
        account = (
            await db.execute(
                select(TradingAccount)
                .where(TradingAccount.customer_id == customer_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not account:
            raise HTTPException(404, "Customer trading account is unavailable")

        if body.action == "REQUEST":
            account.pilot_status = "PENDING"
            account.pilot_stage = body.stage
            account.pilot_requested_by = actor_id
            account.pilot_requested_at = now
            account.pilot_approved_by = ""
            account.pilot_approved_at = None
            account.pilot_expires_at = expires_at
            account.pilot_max_position_notional_usd = body.max_position_notional_usd
            account.pilot_max_total_exposure_usd = body.max_total_exposure_usd
            account.pilot_max_open_positions = body.max_open_positions
            account.pilot_max_leverage = body.max_leverage
            account.pilot_daily_loss_limit = body.daily_loss_limit
            await db.commit()
            await _audit("CUSTOMER_PILOT_REQUESTED", {"customer_id": customer_id, "stage": body.stage, "actor_id": actor_id})
            return {"ok": True, "customer_id": customer_id, "status": "PENDING"}

        if body.action == "APPROVE":
            if str(account.pilot_status or "NONE").upper() != "PENDING":
                raise HTTPException(409, "Customer pilot is not pending approval")
            if account.pilot_requested_by == actor_id:
                raise HTTPException(409, "A different RISK_OFFICER must approve the customer pilot")
            if not account.pilot_expires_at or account.pilot_expires_at <= now:
                raise HTTPException(409, "Customer pilot expiry is missing or expired")
            if min(
                float(account.pilot_max_position_notional_usd or 0),
                float(account.pilot_max_total_exposure_usd or 0),
                float(account.pilot_max_leverage or 0),
                float(account.pilot_daily_loss_limit or 0),
            ) <= 0 or int(account.pilot_max_open_positions or 0) <= 0:
                raise HTTPException(409, "Customer pilot risk caps are incomplete")
            account.pilot_status = "APPROVED"
            account.pilot_approved_by = actor_id
            account.pilot_approved_at = now
            await db.commit()
            await _audit("CUSTOMER_PILOT_APPROVED", {"customer_id": customer_id, "stage": account.pilot_stage, "requested_by": account.pilot_requested_by, "approved_by": actor_id})
            return {"ok": True, "customer_id": customer_id, "status": "APPROVED", "stage": account.pilot_stage}

        account.pilot_status = "SUSPENDED"
        account.pilot_approved_by = ""
        account.pilot_approved_at = None
        await db.commit()
        await _audit("CUSTOMER_PILOT_SUSPENDED", {"customer_id": customer_id, "actor_id": actor_id})
        return {"ok": True, "customer_id": customer_id, "status": "SUSPENDED"}


def _live_request_expired(requested_at, now) -> bool:
    if requested_at is None:
        return True
    if requested_at.tzinfo is None:
        requested_at = requested_at.replace(tzinfo=timezone.utc)
    return now - requested_at > timedelta(minutes=max(1, int(settings.live_enable_request_ttl_minutes)))


@app.post("/api/live/enable")
async def enable_live(body: LiveEnableRequest, x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    actor_id = str(claims.get("sub") or _audit_actor.get() or "")
    action = str(body.action or "REQUEST").upper()

    if settings.paper_trading or not settings.live_trading_enabled:
        raise HTTPException(403, "Live trading is feature-locked")
    if settings.broker_sandbox:
        raise HTTPException(403, "Broker sandbox mode is enabled; disable sandbox explicitly before live trading")
    if body.confirmation != settings.live_confirmation_text:
        raise HTTPException(403, "Live confirmation text did not match")
    if action not in {"REQUEST", "APPROVE"}:
        raise HTTPException(400, "Live enable action must be REQUEST or APPROVE")

    now = datetime.now(timezone.utc)
    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        if not s:
            raise HTTPException(503, "Risk state is unavailable")
        if s.kill_switch:
            raise HTTPException(409, "Kill switch is active; reset it before enabling live mode")

        if action == "REQUEST":
            s.live_enabled = False
            s.mode = "PAPER"
            s.live_enable_requested_by = actor_id
            s.live_enable_requested_at = now
            s.live_enable_approved_by = ""
            s.live_enable_approved_at = None
            await db.commit()
            await _audit("LIVE_ENABLE_REQUESTED", {"at": now.isoformat(), "actor_id": actor_id})
            return {"ok": True, "mode": "PAPER", "status": "PENDING_SECOND_APPROVAL"}

        if not s.live_enable_requested_by or not s.live_enable_requested_at:
            raise HTTPException(409, "No pending live-trading enablement request exists")
        if s.live_enable_requested_by == actor_id:
            raise HTTPException(409, "A different RISK_OFFICER must approve the live-trading request")
        if _live_request_expired(s.live_enable_requested_at, now):
            raise HTTPException(409, "The live-trading enablement request has expired; submit a new REQUEST")

    if settings.require_single_worker_for_live and int(os.getenv("WEB_CONCURRENCY", "1")) != 1:
        raise HTTPException(409, "Live trading requires exactly one active execution worker")
    if not settings.exchange_api_key or not settings.exchange_api_secret:
        raise HTTPException(403, "Broker credentials are not configured")
    try:
        from .broker import Broker, BrokerConfig
        b = Broker.get(BrokerConfig(settings.default_exchange, settings.exchange_api_key, settings.exchange_api_secret,
                                    settings.exchange_password, False, settings.default_market_type, settings.exchange_timeout_ms))
        await asyncio.to_thread(b.market_info, settings.default_symbol)
        if settings.require_protective_stop_for_live:
            supported = await asyncio.to_thread(b.feature_value, settings.default_symbol, "stopLoss")
            if not supported:
                raise RuntimeError("Exchange does not advertise unified attached stopLoss support for the default symbol")
    except Exception as e:
        raise _safe_http_error(502, e, "Broker preflight failed") from e

    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        if not s or s.kill_switch:
            raise HTTPException(409, "Risk state changed; live trading was not enabled")
        if s.live_enable_requested_by == actor_id or not s.live_enable_requested_by:
            raise HTTPException(409, "A distinct RISK_OFFICER approval is required")
        if _live_request_expired(s.live_enable_requested_at, now):
            raise HTTPException(409, "The live-trading enablement request expired during broker preflight; submit a new REQUEST")
        s.live_enable_approved_by = actor_id
        s.live_enable_approved_at = now
        s.live_enabled = True
        s.mode = "LIVE"
        await db.commit()
    await _audit("LIVE_ENABLED", {"at": now.isoformat(), "requested_by": s.live_enable_requested_by, "approved_by": actor_id})
    return {"ok": True, "mode": "LIVE", "status": "ENABLED"}

@app.post("/api/live/disable")
async def disable_live(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        s.live_enabled = False
        s.mode = "PAPER"
        s.live_enable_requested_by = ""
        s.live_enable_requested_at = None
        s.live_enable_approved_by = ""
        s.live_enable_approved_at = None
        await db.commit()
    await _audit("LIVE_DISABLED", {})
    return {"ok": True, "mode": "PAPER"}


@app.post("/api/risk/kill")
async def kill(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    actor_id = str(claims.get("sub") or _audit_actor.get() or "risk-officer")
    try:
        result = await emergency_stop(
            settings.default_exchange if settings.exchange_api_key and settings.exchange_api_secret else None
        )
    except Exception as e:
        raise _safe_http_error(502, e, "Emergency stop state set but broker cancellation failed") from e
    # Never let the mobile client infer success from its local UI state. Return
    # the persisted platform state so the client can reconcile against the server.
    async with SessionLocal() as db:
        state = await db.get(AppState, 1)
        if not state or not state.kill_switch:
            raise HTTPException(503, "Emergency halt was not persisted")
        broker_halt_confirmed = bool(result.get("broker_halt_confirmed") is True)
        response = {
            "ok": broker_halt_confirmed,
            "kill_switch": bool(state.kill_switch),
            "live_enabled": bool(state.live_enabled),
            "mode": str(state.mode or "PAPER"),
            "confirmed_at": datetime.now(timezone.utc).isoformat() if broker_halt_confirmed else None,
            "actor_id": actor_id,
            "broker_halt_confirmed": broker_halt_confirmed,
            "broker_result": result,
        }
    if not response["broker_halt_confirmed"]:
        return JSONResponse(response, status_code=503)
    return response


@app.post("/api/risk/reset")
async def reset(x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    async with SessionLocal() as db:
        s = await db.get(AppState, 1)
        if not s:
            raise HTTPException(503, "Risk state is unavailable")
        unresolved = (await db.execute(
            select(Incident).where(
                Incident.resolved_at.is_(None),
                Incident.severity.in_(["CRITICAL", "HIGH"]),
                Incident.category.in_([
                    "CUSTODY", "UNIFIED_CUSTODY", "WITHDRAWAL_RECOVERY",
                    "EXECUTION_PROTECTION", "LIVE_EXECUTION", "LEDGER",
                ]),
            ).order_by(Incident.created_at.desc()).limit(25)
        )).scalars().all()
        if unresolved:
            raise HTTPException(
                409,
                "Risk reset is blocked while critical financial-safety incidents remain unresolved",
            )
        s.kill_switch = False
        s.live_enabled = False
        s.mode = "PAPER"
        s.live_enable_requested_by = ""
        s.live_enable_requested_at = None
        s.live_enable_approved_by = ""
        s.live_enable_approved_at = None
        await db.commit()
        await db.refresh(s)
        if s.kill_switch or s.live_enabled or str(s.mode).upper() != "PAPER":
            raise HTTPException(503, "Risk reset was not persisted")
    await _audit("KILL_SWITCH_RESET", {})
    return {"ok": True, "kill_switch": False, "mode": "PAPER", "live_enabled": False}


async def _audit(event: str, detail: dict, actor_id: str | None = None):
    actor = str(actor_id or _audit_actor.get() or "system")
    async with SessionLocal() as db:
        row = await append_audit(db, event=event, detail=detail, actor_id=actor)
    safe_detail = {k: v for k, v in (detail or {}).items() if k not in {"token", "secret", "api_token", "api_secret", "authorization", "destination"}}
    # The database audit is the transactional record; the external copy is defense-in-depth.
    # A sink outage must not turn a completed money movement into an ambiguous 5xx response
    # that could trigger client retries. Critical sink failures are visible in service logs.
    emit_security_audit(event=event, actor_id=actor, detail=safe_detail, event_hash=row.event_hash)


async def _safe_audit(event: str, detail: dict, actor_id: str | None = None) -> None:
    """Best-effort error-path audit that never kills the worker handling the original failure."""
    try:
        await _audit(event, detail, actor_id=actor_id)
    except Exception:
        logger.exception("worker_error_audit_failed event=%s", event)


def json_loads(v):
    """Decode persisted JSON without masking corruption as an empty list.

    Null/empty columns retain the legacy empty-list default. Malformed non-empty
    values are logged and raised so callers cannot mistake corrupt risk/audit data
    for a valid absence of flags or events.
    """
    import json
    if v is None or v == "":
        return []
    try:
        return json.loads(v)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        logging.getLogger(__name__).error(
            "invalid_json_column refusing_default value_type=%s error_type=%s",
            type(v).__name__, type(exc).__name__,
        )
        raise ValueError("Stored JSON column is malformed; refusing unsafe default") from exc

def json_dumps(v):
    import json
    return json.dumps(v, default=str)


def _safe_http_error(status_code: int, exc: Exception, message: str = "Request could not be completed") -> HTTPException:
    logger.warning("request_operation_failed: status=%s error_type=%s", status_code, type(exc).__name__)
    return HTTPException(status_code, message)

@app.post("/api/admin/models/rollback")
async def admin_model_rollback(req: ModelRollbackRequest, authorization: str | None = Header(default=None), x_admin_token: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "RISK_OFFICER")
    if not settings.model_rollback_enabled:
        raise HTTPException(409, "Model rollback is disabled")
    market = MarketRequest(asset=req.asset, symbol=req.symbol, exchange=req.exchange, timeframe=req.timeframe, days=365)
    path = model_file(market)
    if not rollback_champion(path):
        raise HTTPException(404, "No previous champion artifact is available for rollback")
    await _audit("MODEL_ROLLBACK", {"asset":req.asset,"symbol":req.symbol,"exchange":req.exchange,"timeframe":req.timeframe,"model_path":str(path)})
    return {"ok":True,"status":"ROLLED_BACK","asset":req.asset,"symbol":req.symbol,"model_path":str(path)}


@app.post("/api/research/fx-execution-tca")
async def research_fx_execution_tca(req: dict[str, object], x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    """Research-only FX transaction-cost analysis; never sends or modifies an order."""
    from .fx_tca import FXExecutionObservation, evaluate_fx_execution
    try:
        obs = FXExecutionObservation(
            provider=str(req.get("provider") or ""),
            symbol=str(req.get("symbol") or "").upper(),
            side=str(req.get("side") or "").lower(),
            quantity=float(req.get("quantity") or 0),
            arrival_mid=float(req.get("arrival_mid") or 0),
            execution_price=float(req.get("execution_price") or 0),
            executed_quantity=float(req.get("executed_quantity") or 0),
            arrival_timestamp_ms=int(req.get("arrival_timestamp_ms") or 0),
            execution_timestamp_ms=int(req.get("execution_timestamp_ms") or 0),
            fee_bps=float(req.get("fee_bps") or 0),
            mid_after_1s=None if req.get("mid_after_1s") is None else float(req.get("mid_after_1s")),
            mid_after_5s=None if req.get("mid_after_5s") is None else float(req.get("mid_after_5s")),
        )
        result = evaluate_fx_execution(obs)
        return {"tca": asdict(result), "execution_authority": False, "mode": "RESEARCH_ONLY"}
    except (TypeError, ValueError) as exc:
        raise _safe_http_error(400, exc, "Invalid request") from exc

@app.post("/api/research/fx-execution-route")
async def research_fx_execution_route(req: dict[str, object], x_admin_token: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    claims = await auth(x_admin_token, authorization)
    await require_role(claims, "READ_ONLY")
    """Research-only FX liquidity-provider route comparison; never sends an order."""
    from .fx_execution_router import FXQuote, route_fx_quotes
    try:
        symbol = str(req.get("symbol") or "").upper()
        side = str(req.get("side") or "").lower()
        quantity = float(req.get("quantity") or 0)
        quotes = [FXQuote(**q) for q in (req.get("quotes") or [])]
        plan = route_fx_quotes(
            symbol=symbol,
            side=side,
            quantity=quantity,
            quotes=quotes,
            now_ms=req.get("now_ms"),
            max_quote_age_ms=int(req.get("max_quote_age_ms") or 1500),
            max_latency_ms=float(req.get("max_latency_ms") or 500),
            short_term_vol_bps_per_s=float(req.get("short_term_vol_bps_per_s") or 0),
            max_total_cost_bps=float(req.get("max_total_cost_bps") or 3),
        )
        return {"plan": asdict(plan), "execution_authority": False, "mode": "RESEARCH_ONLY"}
    except (TypeError, ValueError) as exc:
        raise _safe_http_error(400, exc, "Invalid request") from exc

# Authorized release diagnostics. The gateway key is read only from server configuration.
_RELEASE_SECRET_PATTERNS = [
    re.compile(
        r"""(?ix)(authorization\s*[:=]\s*)(?:(?:bearer|basic|token|digest|negotiate)\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)|(?!(?:http|status)\s+(?:code\s+)?(?:401|403|404|429)\b)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+))"""
    ),
    re.compile(
        r"""(?i)((?:"|')?(?:authorization|api[_-]?key|anon[_-]?key|service[_-]?role[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret(?:[_-]?key)?|private[_-]?key|client[_-]?secret|signing[_-]?key|encryption[_-]?key|credential|token)(?:"|')?\s*[:=]\s*)(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)'|([^\s,;]+))"""
    ),
    re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----)"),
]


def _redact_release_diagnostic_text(value: str) -> str:
    text_value = str(value or "")
    # Support JSON/YAML-style quoted keys and values as well as KEY=value text.
    text_value = _RELEASE_SECRET_PATTERNS[0].sub(r"\1[REDACTED]", text_value)

    def redact_named_secret(match: re.Match[str]) -> str:
        prefix = match.group(1)
        if match.group(2) is not None:
            replacement_value = '"[REDACTED]"'
        elif match.group(3) is not None:
            replacement_value = "'[REDACTED]'"
        else:
            replacement_value = "[REDACTED]"
        return prefix + replacement_value

    text_value = _RELEASE_SECRET_PATTERNS[1].sub(redact_named_secret, text_value)
    text_value = _RELEASE_SECRET_PATTERNS[2].sub(r"\1[REDACTED]\2", text_value)
    return text_value


def _bounded_release_evidence(line: str, markers: tuple[str, ...], limit: int = 240) -> str:
    """Keep a bounded excerpt around the failure marker so the evidence retains its cause."""
    lowered_line = line.lower()
    positions = [lowered_line.find(marker.lower()) for marker in markers]
    positions = [position for position in positions if position >= 0]
    if not positions:
        return line.strip()[:limit]
    marker_position = min(positions)
    start = max(0, marker_position - limit // 3)
    end = min(len(line), start + limit)
    excerpt = line[start:end].strip()
    if start > 0:
        excerpt = "…" + excerpt
    if end < len(line):
        excerpt += "…"
    return excerpt


def _release_diagnostic_report(safe_logs: str, safe_config: str) -> str:
    """Generate bounded, deterministic build hints without external inference or network calls."""
    combined = "\n".join(part for part in (safe_logs.strip(), safe_config.strip()) if part)
    lowered = combined.lower()
    rules = (
        (
            "Gradle dependency failure",
            ("could not resolve", "could not find", "could not download", "dependency resolution failed", "failed to resolve", "could not get", "could not head"),
            "Check the exact dependency coordinates, repository configuration, version catalogs, and repository authentication. Retry only after verifying the named artifact and repository.",
        ),
        (
            "Kotlin or Java compilation failure",
            ("unresolved reference", "compilation error", "compilation failed", "cannot find symbol", "type mismatch", "incompatible types"),
            "Fix the first compiler error and rerun the same compile task. Do not suppress compiler checks or skip tests.",
        ),
        (
            "Android resource-linking failure",
            ("android resource linking failed", "resource linking failed", "aapt: error", "aapt2 error", "error: resource ", "resource processing failed", "failed to process resources"),
            "Inspect the first Android resource-linking error, confirm referenced drawable, layout, and string resources exist, and correct resource names or XML without bypassing the build.",
        ),
        (
            "Android manifest or SDK configuration failure",
            ("manifest merger failed", "min sdk version is lower", "minsdkversion error", "sdk location not found", "cmdline-tools component is missing", "cmdline-tools not found", "failed to find build tools revision", "namespace not specified", "google-services.json is missing", "google-services.json was not found", "failed to process google-services.json", "no matching client found for package name"),
            "Verify the Android SDK installation, namespace, manifest declarations, and required non-secret build configuration.",
        ),
        (
            "Signing configuration failure",
            ("keystore was tampered", "failed to read key", "no key with alias", "validate signing", "keystore file does not exist", "keystore file not found", "failed to load keystore", "signing configuration is incomplete"),
            "Verify the expected keystore, alias, and protected signing configuration. Never expose keystore data or bypass the signed-release gate.",
        ),
        (
            "Test failure",
            ("tests failed", "test failures", "there were failing tests", "assertionerror", "failed tests", "pytest failed", "tests are failing"),
            "Inspect the first failing test and its assertion, fix the underlying regression, and rerun the full suite including mandatory PostgreSQL tests.",
        ),
        (
            "Repository access or network failure",
            ("http 401", "http 403", "http 404", "http 429", "status code 401", "status code 403", "connection timed out", "certificate verify failed", "pkix path building failed"),
            "Verify the named repository URL, access policy, certificate chain, and non-secret credential configuration. Do not paste credentials into logs.",
        ),
    )
    findings = []
    for blocker, markers, targeted_fix in rules:
        if not any(marker in lowered for marker in markers):
            continue
        matched_lines = [
            _bounded_release_evidence(line, markers)
            for line in combined.splitlines()
            if line.strip() and any(marker in line.lower() for marker in markers)
        ][:5]
        findings.append({
            "blocker": blocker,
            "evidence": matched_lines,
            "targeted_fix": targeted_fix,
        })
    if not findings:
        findings.append({
            "blocker": "No known failure signature matched the supplied text",
            "evidence": [],
            "targeted_fix": "Review the surrounding build output and the first failing task. Keep signing, security, and test gates enabled; rerun verification after correcting the identified cause.",
        })
    return json.dumps({
        "analysis_mode": "deterministic_local_rules",
        "likely_blockers": [item["blocker"] for item in findings],
        "findings": findings,
        "uncertainty": [
            "These rules match known log signatures only; they do not execute a build or prove that a fix works.",
            "Review the original CI result and rerun required checks before treating a release as ready.",
        ],
    }, indent=2)


@app.post("/api/admin/release-diagnostics")
async def admin_release_diagnostics(
    payload: dict,
    authorization: str | None = Header(default=None),
):
    """Analyze redacted Android build logs with local rules; does not call an external model."""
    run_id = uuid.uuid4().hex
    actor_id = ""
    outcome = "failed"
    try:
        claims = await admin_claims(authorization, require_aal2=True)
        if claims.get("auth_method") == "legacy_admin_token":
            raise HTTPException(403, "Supabase administrator sign-in with MFA is required")
        await require_role(claims, "OPERATIONS", "RISK_OFFICER", "TREASURY", "COMPLIANCE", "FINANCE", "ADMINISTRATOR")
        actor_id = str(claims.get("sub") or "")
        allowed, _ = await allow_rate_limit(f"release-diagnostics:admin:{actor_id}", 10)
        if not allowed:
            raise HTTPException(429, "Release diagnostics rate limit reached; retry later")
        logs = str(payload.get("logs") or "")
        config_snippet = str(payload.get("configuration") or "")
        if not logs.strip() and not config_snippet.strip():
            raise HTTPException(400, "Provide Android build logs or a configuration snippet")
        if len(logs) > 60_000 or len(config_snippet) > 20_000:
            raise HTTPException(413, "Input too large: logs are limited to 60000 characters and configuration to 20000")
        safe_logs = _redact_release_diagnostic_text(logs)
        safe_config = _redact_release_diagnostic_text(config_snippet)
        diagnostics = _release_diagnostic_report(safe_logs, safe_config)
        outcome = "succeeded"
        return {
            "run_id": run_id,
            "status": outcome,
            "model": "deterministic-local-rules-v1",
            "diagnostics": diagnostics,
        }
    except HTTPException as exc:
        outcome = f"blocked_http_{exc.status_code}"
        raise
    finally:
        # Persist only metadata; never log or persist supplied logs, configuration, or secrets.
        await _audit("ADMIN_RELEASE_DIAGNOSTICS", {
            "run_id": run_id,
            "outcome": outcome,
            "log_characters": len(str(payload.get("logs") or "")),
            "configuration_characters": len(str(payload.get("configuration") or "")),
        }, actor_id=actor_id)


# Customer-authenticated spot paper orders write only to the isolated customer_paper schema.
# The autonomous customer-bot route remains blocked until its strategy cycle is separately
# integrated and validated through this same durable order/fill/recovery path.
app.include_router(build_customer_paper_router(
    get_customer=get_customer,
    market_data=market_data,
    market_request_type=CustomerPaperMarketRequest,
    group_mark_price_loader=_customer_paper_group_mark_prices,
))

