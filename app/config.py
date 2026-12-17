import ipaddress
import math
import os
from urllib.parse import parse_qsl, urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_VALID_ENVIRONMENTS = {"development", "staging", "production", "test"}


def _is_loopback_host(hostname: str) -> bool:
    """Return true only for localhost names and loopback IP addresses."""
    normalized = str(hostname or "").strip().rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _is_loopback_host_override(value: str) -> bool:
    """Validate SQLAlchemy host/hostaddr query overrides without accepting remote targets."""
    raw = str(value or "").strip()
    if not raw:
        return False

    # Some drivers accept a comma-separated host list. Every candidate must
    # be loopback; accepting one local member must not mask a remote fallback.
    candidates = [part.strip() for part in raw.split(",")]
    if not candidates or any(not part for part in candidates):
        return False

    for candidate in candidates:
        # hostaddr may be a bare IPv4/IPv6 address (including unbracketed IPv6).
        address_candidate = candidate[1:-1] if candidate.startswith("[") and candidate.endswith("]") else candidate
        try:
            address = ipaddress.ip_address(address_candidate)
        except ValueError:
            address = None
        if address is not None:
            if not address.is_loopback:
                return False
            continue

        try:
            endpoint = urlsplit(f"//{candidate}")
            hostname = endpoint.hostname
            # Query overrides must be a bare host with an optional port, not
            # an authority carrying credentials, paths, or a second query.
            if (
                endpoint.username is not None
                or endpoint.password is not None
                or endpoint.path
                or endpoint.query
                or endpoint.fragment
            ):
                return False
            _ = endpoint.port  # Force validation of malformed/out-of-range ports.
        except ValueError:
            return False
        if not hostname or not _is_loopback_host(hostname):
            return False

    return True


def _is_alembic_migration_context_active() -> bool:
    """Return true only while Alembic has installed its active EnvironmentContext."""
    try:
        from alembic import context as alembic_context

        # Alembic's context module is a proxy. Accessing .config outside an
        # EnvironmentContext raises NameError; during env.py execution it resolves
        # to the active migration Config object.
        _ = alembic_context.config
    except (AttributeError, ImportError, NameError, RuntimeError):
        return False
    return True


def _is_local_database_url(database_url: str) -> bool:
    """Return true only when every effective database host is loopback-local."""
    value = str(database_url or "").strip()
    if not value:
        return False
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.partition("+")[0].lower()
        if scheme == "sqlite":
            return True
        hostname = parsed.hostname
        # SQLAlchemy forwards URL query parameters to the PostgreSQL driver.
        # Its host/hostaddr options can override the authority hostname, so
        # validate every supplied override rather than trusting parsed.hostname.
        host_overrides = [
            item_value
            for item_key, item_value in parse_qsl(parsed.query, keep_blank_values=True)
            if item_key.lower() in {"host", "hostaddr"}
        ]
    except ValueError:
        return False

    if not hostname or not _is_loopback_host(hostname):
        return False
    return all(_is_loopback_host_override(item) for item in host_overrides)


class Settings(BaseSettings):
    app_name: str = "AI Trading Console"
    app_version: str = "3.10.47"
    # No default: the previous default of "development" silently matched the also-default
    # SQLite/plaintext-fallback posture, so a deployment that simply forgot to set ENVIRONMENT
    # got the insecure combination with no warning. Requiring an explicit value means a missing
    # or misconfigured ENVIRONMENT fails app startup instead of failing open. Local/dev workflows
    # already set this via `.env` (see .env.example); CI sets it explicitly too.
    environment: str
    database_url: str = "sqlite+aiosqlite:///./data/trading.db"
    secret_key: str = ""
    app_encryption_key: str = ""  # legacy/default Fernet key; production value belongs in Secret Manager
    # Versioned encryption keys. JSON object: {"v1":"<fernet>","v2":"<fernet>"};
    # active key is used for new writes while older ciphertext remains decryptable.
    app_encryption_keys_json: str = ""
    app_encryption_active_key_id: str = "v1"
    admin_token: str = ""
    docs_enabled: bool = False
    # Maximum accepted HTTP request body size in bytes. Zero disables the cap only in dev/test.
    max_request_body_bytes: int = 2_097_152
    # Streaming upload timeouts are configurable for slower mobile networks.
    request_body_idle_timeout_seconds: float = 5.0
    request_body_total_timeout_seconds: float = 60.0

    # Customer authentication and funding. Supabase Auth is authoritative for customer identity.
    supabase_url: str = ""
    supabase_anon_key: str = ""
    # Optional server-only Auth Admin API key for encrypted-profile email lookups.
    supabase_auth_admin_key: str = ""
    supabase_jwks_url: str = ""
    supabase_auth_audience: str = "authenticated"
    funding_webhook_secret: str = ""
    funding_webhook_max_skew_seconds: int = 300

    customer_deficit_limit_usdt: float = 100.0  # USDT; threshold marker for deficit escalation (any deficit halts live trading)
    # Keep LightGBM/OpenMP within the two-CPU Cloud Run API/worker allocation by default.
    ml_threads: int = max(1, min(2, os.cpu_count() or 1))

    # /readyz cache is process-local; zero disables caching for explicit diagnostics.
    readyz_cache_seconds: float = 5.0
    # A failed readiness result must fail deployment probes in staging/production.
    readyz_fail_when_not_ready: bool = True

    @field_validator("ml_threads")
    @classmethod
    def _validate_ml_threads(cls, value: int) -> int:
        if value < 1 or value > 2:
            raise ValueError("ML_THREADS must be between 1 and 2 for the deployed CPU budget")
        return value

    @field_validator("readyz_cache_seconds")
    @classmethod
    def _validate_readyz_cache_seconds(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            raise ValueError("READYZ_CACHE_SECONDS must be finite and non-negative")
        return parsed

    @field_validator("paper_fill_latency_bars", "paper_order_ttl_bars")
    @classmethod
    def _validate_paper_bar_counts(cls, value: int) -> int:
        if value < 1 or value > 10000:
            raise ValueError("paper fill latency and order TTL must be between 1 and 10000 bars")
        return value

    @field_validator("paper_max_bar_volume_participation", "paper_queue_fill_probability", "paper_rejection_probability")
    @classmethod
    def _validate_paper_probabilities(cls, value: float) -> float:
        if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
            raise ValueError("paper participation and probabilities must be finite values between 0 and 1")
        return float(value)

    @field_validator("max_slippage_bps", "max_spread_bps")
    @classmethod
    def _validate_market_quality_limits(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            raise ValueError(
                "MAX_SLIPPAGE_BPS and MAX_SPREAD_BPS must be finite and non-negative"
            )
        return parsed

    @field_validator("initial_equity")
    @classmethod
    def _validate_initial_equity(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0.0:
            raise ValueError("INITIAL_EQUITY must be finite and positive")
        return parsed

    @field_validator("max_leverage", "risk_per_trade")
    @classmethod
    def _validate_position_sizing_limits(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            raise ValueError("MAX_LEVERAGE and RISK_PER_TRADE must be finite and non-negative")
        return parsed

    @field_validator("max_drawdown", "daily_loss_limit")
    @classmethod
    def _validate_loss_limits(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or not 0.0 <= parsed < 1.0:
            raise ValueError("MAX_DRAWDOWN and DAILY_LOSS_LIMIT must be finite fractions in [0, 1)")
        return parsed

    @field_validator(
        "max_notional_usd",
        "max_position_notional_usd",
        "max_total_exposure_usd",
    )
    @classmethod
    def _validate_exposure_limits(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            raise ValueError("exposure limits must be finite and non-negative")
        return parsed

    @field_validator("max_open_positions")
    @classmethod
    def _validate_max_open_positions(cls, value: int) -> int:
        if value < 0:
            raise ValueError("MAX_OPEN_POSITIONS must be non-negative")
        return value

    @field_validator("discipline_risk_tolerance")
    @classmethod
    def _validate_discipline_risk_tolerance(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or not 0.0 <= parsed <= 0.10:
            raise ValueError("DISCIPLINE_RISK_TOLERANCE must be finite and between 0 and 0.10")
        return parsed

    @field_validator("paper_market_impact_coefficient", "paper_max_market_impact_bps")
    @classmethod
    def _validate_paper_impact(cls, value: float) -> float:
        if not math.isfinite(float(value)) or float(value) < 0.0:
            raise ValueError("paper market impact settings must be finite and non-negative")
        return float(value)

    @field_validator("customer_paper_spot_taker_bps")
    @classmethod
    def _validate_customer_paper_spot_taker_bps(cls, value: float) -> float:
        if not math.isfinite(float(value)) or float(value) < 0:
            raise ValueError("CUSTOMER_PAPER_SPOT_TAKER_BPS must be finite and non-negative")
        return float(value)

    @field_validator("request_body_idle_timeout_seconds", "request_body_total_timeout_seconds")
    @classmethod
    def _validate_request_body_timeouts(cls, value: float) -> float:
        if not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError("request body timeouts must be finite and greater than zero")
        return float(value)

    @field_validator("customer_paper_initial_balance")
    @classmethod
    def _validate_customer_paper_initial_balance(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0 or parsed > 1_000_000_000_000:
            raise ValueError("CUSTOMER_PAPER_INITIAL_BALANCE must be finite, positive, and no greater than 1e12")
        return parsed

    @field_validator("customer_paper_initial_currency")
    @classmethod
    def _validate_customer_paper_initial_currency(cls, value: str) -> str:
        normalized = str(value or "").strip().upper()
        if normalized != "USDT":
            raise ValueError("CUSTOMER_PAPER_INITIAL_CURRENCY must be USDT until other quote currencies are explicitly supported")
        return normalized

    @field_validator("research_carry_bps_per_bar")
    @classmethod
    def _validate_research_carry(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(float(value)) or float(value) < 0):
            raise ValueError("RESEARCH_CARRY_BPS_PER_BAR must be finite and non-negative when configured")
        return None if value is None else float(value)

    @field_validator("research_cost_max_spread_mae_bps", "research_cost_max_slippage_mae_bps")
    @classmethod
    def _validate_research_cost_calibration_tolerance(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(float(value)) or float(value) < 0):
            raise ValueError("research cost calibration tolerances must be finite and non-negative")
        return None if value is None else float(value)

    # Real USDT funding (TRON / TRC-20). Production API receives only a public
    # account-level extended public key (xpub) for new deposit-address derivation.
    # Private seeds never belong in the API runtime.
    usdt_tron_enabled: bool = False
    usdt_tron_network: str = "mainnet"
    usdt_tron_account_xpub: str = ""
    usdt_trongrid_base_url: str = "https://api.trongrid.io"
    usdt_trongrid_api_key: str = ""
    usdt_tron_usdt_contract: str = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    # Public treasury/collection address. Customer attribution uses unique virtual deposit addresses;
    # this address is for controlled sweeps/treasury accounting, not direct customer attribution.
    usdt_tron_treasury_address: str = "TWFuigmmGbb5gsTS4KUtY5v2FmA1rJ3yC5"
    # Ownership is not inferable from an address string. Unknown blocks custody claims and sweeps.
    usdt_tron_treasury_address_role: str = "unknown"  # unknown | atlas_controlled | binance_deposit
    usdt_tron_shared_deposit_mode: bool = False  # never guess customer from amount on a shared TRC-20 address
    customer_cash_only_trading: bool = True
    usdt_tron_poll_seconds: int = 60
    usdt_tron_min_confirmations: int = 19
    usdt_tron_scan_pages: int = 10
    usdt_tron_cursor_overlap_seconds: int = 120
    usdt_tron_verify_receipt: bool = True
    usdt_tron_scan_concurrency: int = 4
    usdt_tron_max_qps: float = 10.0
    usdt_tron_sweep_enabled: bool = False
    usdt_tron_sweep_min_confirmations: int = 19
    usdt_tron_sweep_min_amount: float = 1.0
    usdt_tron_sweep_keep_trx: float = 5.0

    default_asset: str = "crypto"
    default_symbol: str = "BTC/USDT:USDT"
    default_exchange: str = "bybit"
    default_timeframe: str = "1h"
    default_market_type: str = "swap"

    # Forex / learning broker (OANDA v20). OANDA is permanently DEMO/PRACTICE-ONLY in AtlasRisk.
    # Live OANDA trading is intentionally not supported; forex_live_enabled is retained only for
    # backward-compatible configuration parsing and is rejected at startup if enabled.
    forex_broker: str = "oanda"
    oanda_account_id: str = ""
    oanda_api_token: str = ""
    oanda_practice: bool = True
    forex_demo_enabled: bool = False
    forex_live_enabled: bool = False
    oanda_timeout_seconds: float = 10.0
    oanda_demo_max_units: float = 100000.0
    oanda_demo_max_quote_age_seconds: float = 3.0
    # Deriv v3 real-account adapter. Token belongs in Secret Manager; live is fail-closed.
    deriv_app_id: int = 0
    deriv_api_token: str = ""
    deriv_account_id: str = ""
    deriv_live_enabled: bool = False
    deriv_timeout_seconds: float = 10.0


    # Live execution is fail-closed by default.
    paper_trading: bool = True
    live_trading_enabled: bool = False
    customer_live_trading_enabled: bool = False  # Startup rejects true until platform-owned Binance allocation is implemented and verified.
    # Customer-live execution is deliberately fixed to Binance Spot; research venue defaults are separate.
    customer_live_exchange: str = "binance"
    customer_live_market_type: str = "spot"
    # Atlas does not provision Binance subaccounts by default; customer live trading remains disabled until the approved platform-account allocation model is implemented and verified.
    binance_customer_subaccounts_enabled: bool = False
    binance_customer_universal_transfer_allowed: bool = False
    broker_sandbox: bool = True
    require_live_confirmation: bool = True
    # Pilot funding control: blockchain-confirmed deposits remain pending until an authorized admin approves them.
    funding_manual_review_required: bool = True
    live_confirmation_text: str = "ENABLE_LIVE_TRADING"
    live_enable_request_ttl_minutes: int = 15
    require_single_worker_for_live: bool = True
    # Daily autonomous market intelligence + research cycle.
    daily_research_enabled: bool = True
    daily_research_hour_utc: int = 1
    daily_research_minute_utc: int = 30
    daily_research_lock_seconds: int = 3600
    research_symbols: str = "SPY,QQQ,BTC-USD,ETH-USD,EURUSD=X,GC=F,CL=F"
    research_yahoo_period: str = "3y"
    research_taker_bps: float = 5.5
    research_slippage_bps: float = 2.0
    # Customer paper is spot-only; keep its default fee separate from derivatives research.
    # This is an unverified assumption, not a venue-specific calibration.
    customer_paper_spot_taker_bps: float = 10.0
    # Optional immediate-fill cost model inputs are retained for the standalone
    # estimator/tests; the active executor remains bar-driven and does not use them.
    paper_impact_max_participation_rate: float | None = None
    paper_impact_coefficient: float | None = None
    paper_execution_rejection_probability: float | None = None
    paper_execution_latency_min_ms: float | None = None
    paper_execution_latency_median_ms: float | None = None
    paper_execution_latency_p95_ms: float | None = None
    paper_execution_latency_max_ms: float | None = None
    paper_latency_impact_coefficient: float | None = None
    paper_execution_evidence_source: str = ""
    paper_execution_evidence_path: str = ""
    paper_execution_evidence_id: str = ""
    # Fixed USD order size used to translate research exposure into spot base units.
    # Required before per-bar participation costs can be verified; deliberately no default.
    research_order_notional_usd: float | None = None
    # No default: calibration must meet independently configured, venue-reviewed error bounds.
    research_cost_max_spread_mae_bps: float | None = None
    research_cost_max_slippage_mae_bps: float | None = None
    # No default: a missing instrument/venue financing assumption blocks research promotion.
    research_carry_bps_per_bar: float | None = None
    research_carry_evidence_source: str = ""
    research_carry_evidence_id: str = ""
    # Production research must identify the evidence behind the fee assumption; the
    # development default is intentionally not accepted as customer-execution evidence.
    research_fee_source: str = ""
    research_fee_evidence_id: str = ""
    # Public trust roots for signed, externally sourced research evidence.
    # JSON object maps key IDs to base64-encoded raw 32-byte Ed25519 public keys.
    research_evidence_public_keys_json: str = ""
    # Customer simulation remains unavailable until separate-DB or opt-in shared-schema ACL/RLS preflight passes.
    customer_paper_ledger_enabled: bool = False
    customer_paper_database_url: str = ""
    # Public scanner data is opt-in for the isolated paper-staging ASGI service only.
    paper_staging_market_scanner_enabled: bool = False
    # Opt-in for free single-project deployments; this is schema/ACL isolation, not a separate DB failure domain.
    customer_paper_shared_database_enabled: bool = False
    # Simulated starting capital only. It is credited solely to the isolated paper ledger.
    customer_paper_initial_balance: float = 10000.0
    customer_paper_initial_currency: str = "USDT"
    research_folds: int = 5
    research_min_train: int = 800
    research_ai_threshold: float = 0.05
    # Adaptive AI bot: models retrain automatically but only become champion after OOS gates.
    adaptive_ai_enabled: bool = True
    adaptive_retrain_hours: float = 24.0
    adaptive_min_sharpe: float = 0.50
    adaptive_max_drawdown: float = -0.20
    adaptive_min_trades: int = 100
    adaptive_min_total_return: float = 0.0
    research_min_oos_total_return: float = 0.0
    # Fail-closed DSR floor; production startup additionally rejects values below 0.95.
    research_min_deflated_sharpe: float = 0.95
    # Promotion requires a positive net edge even when ALL costs are multiplied by this factor (live costs usually exceed backtest assumptions).
    research_require_cost_stress: bool = True
    research_cost_stress_multiplier: float = 2.0
    # Deprecated diagnostic only; this ratio is not an enforced promotion gate.
    research_min_oos_positive_fold_ratio: float = 0.50
    adaptive_min_quote_volume_24h_usd: float = 5_000_000.0
    adaptive_require_established_crypto: bool = True
    adaptive_bot_controller_enabled: bool = True
    adaptive_bot_poll_seconds: int = 30
    adaptive_bot_default_interval_seconds: int = 900
    adaptive_established_symbols: str = "BTC/USDT:USDT,ETH/USDT:USDT,BNB/USDT:USDT,SOL/USDT:USDT,XRP/USDT:USDT,ADA/USDT:USDT,DOGE/USDT:USDT"
    adaptive_established_fx_symbols: str = "EUR_USD,GBP_USD,USD_JPY,USD_CHF,AUD_USD,USD_CAD,NZD_USD"
    adaptive_established_commodity_symbols: str = "XAU_USD,XAG_USD,WTICO_USD,BCO_USD,NATGAS_USD"
    adaptive_require_established_noncrypto: bool = True
    adaptive_strategy_router_enabled: bool = True
    adaptive_strategy_switch_min_advantage: float = 0.15
    adaptive_strategy_switch_cooldown_minutes: int = 180
    adaptive_strategy_min_regime_bars: int = 3
    adaptive_strategy_min_trades: int = 20
    adaptive_strategy_online_weight: float = 0.25
    adaptive_strategy_online_min_observations: int = 10
    adaptive_strategy_online_half_life_days: float = 14.0
    adaptive_strategy_blend_enabled: bool = True
    adaptive_strategy_blend_top_n: int = 3
    adaptive_strategy_cost_bps: float = 7.5
    adaptive_strategy_router_folds: int = 5
    adaptive_strategy_router_min_train: int = 800
    adaptive_strategy_router_required_positive_fold_ratio: float = 0.50
    adaptive_strategy_policy_validation_stride_bars: int = 4
    # Post-trade market memory / counterfactual replay. These jobs are research-only and
    # never grant live execution authority. Completed episodes are replayed against future
    # bars only after the real trade has closed.
    trade_learning_enabled: bool = True
    trade_learning_poll_seconds: int = 120
    trade_learning_max_episodes_per_cycle: int = 10
    trade_learning_lookback_days: int = 365
    alpha_vantage_api_key: str = ""
    market_intelligence_enabled: bool = True
    market_intelligence_timeout_seconds: float = 8.0
    market_intelligence_max_news_items: int = 60
    # Strategy drafts remain local to Atlas Native AI. Groq is an optional research-only reviewer;
    # its output is advisory, cannot alter a trade plan, and never has execution authority.
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"
    groq_max_completion_tokens: int = 2048
    groq_timeout_seconds: float = 20.0
    # Separate external trade-review budget; Native AI receives its own veto window afterwards.
    groq_trade_review_timeout_seconds: float = 5.0
    # Scheduled research can use Groq when a key is configured. Trade-time review is
    # separately opt-in so the default empty Groq key never blocks otherwise eligible trades.
    groq_research_review_enabled: bool = True
    groq_trade_review_enabled: bool = False

    # Withdrawal approval/execution controls. Fund release is fail-closed unless explicitly configured.
    withdrawals_enabled: bool = False
    withdrawal_dual_approval: bool = True
    # A payout left in SUBMITTING longer than this with no provider id may be resolved via mark-not-sent
    # (still dual-control + provider recovery). Shorter windows risk racing an in-flight send.
    withdrawal_stale_submitting_minutes: int = 15
    # Name of the exchange-native client/withdraw-order-id parameter, verified on that exchange's testnet
    # (e.g. set only after confirming the exchange stores and returns it). Empty = recovery can never
    # prove a payout was NOT sent, so mark-not-sent is refused for the ccxt provider.
    payout_client_id_param: str = ""
    payout_recovery_lookback_hours: int = 72
    withdrawal_max_amount: float = 5000.0
    withdrawal_high_risk_threshold: float = 0.75
    # Comma-separated id:token pairs, e.g. "finance-01:secret,finance-02:secret".
    withdrawal_approver_tokens: str = ""
    payout_provider: str = "disabled"  # disabled | external_signer | bank_http | ccxt (ccxt is non-production only)
    payout_live_enabled: bool = False
    payout_require_reconciliation: bool = True
    withdrawal_release_tokens: str = ""  # release-operator id:token pairs
    withdrawal_whitelist_enabled: bool = True
    withdrawal_destination_fingerprints: str = ""  # sha256(currency|network|destination), comma-separated
    local_signing_enabled: bool = False
    local_signing_public_key: str = ""  # Ed25519 public key PEM; private key never belongs on the server
    bank_payout_url: str = ""
    bank_status_url_template: str = ""
    bank_status_by_idempotency_url_template: str = ""
    bank_payout_hmac_secret: str = ""
    bank_payout_timeout_seconds: int = 15

    # Risk controls.
    initial_equity: float = 10_000.0
    max_drawdown: float = 0.15
    daily_loss_limit: float = 0.03
    max_leverage: float = 3.0
    risk_per_trade: float = 0.005
    max_notional_usd: float = 10_000.0
    max_position_notional_usd: float = 10_000.0
    max_total_exposure_usd: float = 20_000.0
    max_open_positions: int = 3
    max_slippage_bps: float = 30.0
    max_spread_bps: float = 100.0
    # Edge-decay halt: block NEW entries when the last N closed-trade net returns are significantly below zero.
    edge_decay_halt_enabled: bool = True
    edge_decay_window_trades: int = 100
    edge_decay_min_trades: int = 60
    edge_decay_z_halt: float = 2.0
    stale_data_minutes: int = 180
    max_signal_age_seconds: int = 7_200
    stop_loss_pct: float = 0.01
    take_profit_pct: float = 0.02
    require_protective_stop_for_live: bool = True
    # Trading-discipline controls. These are deliberately deterministic and apply
    # before an order is created; they are not predictions and cannot be overridden by AI.
    discipline_enabled: bool = True
    discipline_max_entries_per_day: int = 20
    discipline_entry_cooldown_seconds: int = 900
    discipline_enforce_risk_per_trade: bool = True
    discipline_risk_tolerance: float = 0.10

    # Automatic execution-health circuit breakers. These are independent of strategy
    # quality and fail closed before a new live entry is submitted.
    max_consecutive_losses: int = 3
    max_order_latency_ms_p95: int = 2_000
    max_order_error_rate_5m: float = 0.05
    execution_health_window_orders: int = 20
    continuous_risk_check_interval_seconds: int = 5

    # Platform-only paper execution. Fill controls are assumptions, never venue-calibrated facts.
    paper_fill_latency_bars: int = 1
    paper_order_ttl_bars: int = 24
    paper_max_bar_volume_participation: float = 0.10
    paper_queue_fill_probability: float = 0.80
    paper_rejection_probability: float = 0.01
    paper_market_impact_coefficient: float = 0.10
    paper_max_market_impact_bps: float = 250.0

    # Research-backed multi-strategy engine. Paper-first and independently testable.
    strategy_engine_enabled: bool = True
    strategy_signal_threshold: float = 0.20
    strategy_target_vol_annual: float = 0.15
    strategy_max_leverage: float = 1.5
    strategy_stop_atr: float = 2.5
    strategy_take_profit_atr: float = 4.0

    # Market-data quality controls.
    min_signal_score: float = 0.05
    min_bars: int = 250
    max_data_gap_bars: int = 3
    # Research protections inspired by robust forward-testing practice.
    strategy_drawdown_halt: float = 0.10
    strategy_daily_loss_halt: float = 0.03
    strategy_stoploss_guard_trades: int = 3
    strategy_stoploss_guard_bars: int = 24
    strategy_volatility_cap_annual: float = 1.50

    exchange_api_key: str = ""
    exchange_api_secret: str = ""
    exchange_password: str = ""
    exchange_timeout_ms: int = 10_000
    emergency_stop_concurrency: int = 8

    log_level: str = "INFO"
    metrics_enabled: bool = True
    background_reconciliation_enabled: bool = True
    reconciliation_interval_seconds: int = 60
    # Continuous solvency reconciliation across customer ledger liabilities and configured TRON custody.
    custody_reconciliation_enabled: bool = True
    custody_reconciliation_interval_seconds: int = 300
    custody_solvency_min_ratio: float = 1.0
    # Fail-closed custody gate: fresh external exchange observations are required whenever
    # unified custody solvency is evaluated. Missing/stale observations produce UNKNOWN and
    # disable live execution; they are never treated as zero or as a passing balance.
    binance_custody_reconciliation_enabled: bool = True
    custody_observation_max_age_seconds: int = 300
    api_rate_limit_per_minute: int = 120
    auth_rate_limit_per_minute: int = 10
    otp_rate_limit_per_minute: int = 5
    withdrawal_step_up_minutes: int = 3
    ai_strategy_provider_timeout_seconds: float = 1.5
    # Total Groq + Native AI budget; default reserves 5s for Groq and 1.5s for Native AI.
    ai_trade_decision_total_timeout_seconds: float = 6.5
    # Fail closed for live/broker-demo execution if the originating signal time is missing.
    # Paper execution may default missing timestamps to request time for simulation only.
    require_signal_timestamp_for_live: bool = True
    # Customer TOTP MFA. Uses Supabase Auth native TOTP (Google Authenticator compatible).
    customer_totp_required: bool = True
    # Admin authentication uses Supabase Auth with mandatory TOTP (Google Authenticator compatible).
    admin_totp_required: bool = True
    admin_supabase_user_ids: str = ""  # comma-separated Supabase auth user UUIDs allowed to access admin APIs
    # Server-side admin RBAC. Format: user_uuid:ROLE,user_uuid:ROLE. Database assignments take precedence.
    admin_role_assignments: str = ""
    auto_kill_on_loss_limit: bool = True
    alert_webhook_url: str = ""
    alert_webhook_timeout_seconds: float = 3.0
    alert_min_severity: str = "HIGH"
    process_role: str = "api"  # api | worker | job
    withdrawal_address_cooling_off_hours: int = 24
    withdrawal_new_address_requires_verification: bool = True
    expensive_api_rate_limit_per_minute: int = 12
    metrics_require_admin: bool = True
    # Immutable build identity injected by CI/deployment; required in production.
    release_sha: str = ""
    release_version: str = ""
    image_digest: str = ""

    # Commercial plans / subscriptions / referrals. Payment provider secrets belong in Secret Manager.
    billing_enabled: bool = True
    billing_currency: str = "USD"
    billing_trial_days: int = 7
    billing_referral_discount_pct: float = 5.0
    billing_referral_commission_pct: float = 1.0
    billing_referral_payout_delay_days: int = 45
    billing_referral_min_payout: float = 25.0

    # 3.4 distributed controls. Redis is required in production for cross-instance rate limiting.
    redis_url: str = ""
    distributed_rate_limit_required: bool = True
    withdrawal_velocity_24h: float = 10000.0
    withdrawal_velocity_7d: float = 25000.0
    withdrawal_balance_ratio_review: float = 0.50
    withdrawal_balance_ratio_block: float = 0.90
    withdrawal_review_score: float = 0.55
    withdrawal_block_score: float = 0.85
    withdrawal_max_unknown_24h: int = 2
    recovery_poll_seconds: int = 30
    # Re-verify customer exchange-key permissions against the exchange (0 disables). Needs background_reconciliation_enabled.
    customer_key_audit_interval_seconds: int = 900
    heartbeat_interval_seconds: int = 15
    stale_instance_seconds: int = 60
    require_backup_recovery_config: bool = True
    backup_recovery_url: str = ""
    # External security-audit copy. Cloud Run/Compute Engine should route stdout to a
    # locked Cloud Logging bucket with retention; this flag makes the application emit
    # a second structured security-audit record outside PostgreSQL.
    external_security_audit_enabled: bool = True
    external_security_audit_required: bool = True
    # Model safety / promotion controls.
    model_drift_alert_blocks_live: bool = True
    model_require_feature_baseline_for_live: bool = True
    model_integrity_required_for_live: bool = True
    model_rollback_enabled: bool = True
    strategy_oos_min_folds: int = 5
    strategy_oos_max_negative_fold_return: float = -0.20
    strategy_oos_require_last_fold_positive: bool = True
    strategy_oos_min_sharpe: float = 0.50
    strategy_oos_max_drawdown: float = -0.25
    strategy_oos_min_trades: int = 20
    meta_labeling_enabled: bool = True
    meta_label_probability_threshold: float = 0.55
    meta_label_horizon_bars: int = 3
    meta_label_min_edge_bps: float = 10.0
    derivatives_risk_enabled: bool = True
    derivatives_risk_fail_closed_live: bool = True
    derivatives_elevated_size_multiplier: float = 0.50
    # Portfolio correlation/concentration safety. These are conservative beta buckets,
    # not claimed statistical correlations; real correlation can be supplied by the
    # research layer when available.
    correlation_risk_enabled: bool = True
    correlation_group_cap_usd: float = 12000.0
    # Custody signer boundary. If enabled, local/API exchange withdrawal signing is blocked
    # unless an external signer integration is explicitly configured.
    external_custody_signer_required: bool = True
    external_custody_signer_url: str = ""
    external_custody_signer_hmac_secret: str = ""

    model_dir: str = "models"
    model_staging_dir: str = "model-staging"
    model_signing_key: str = ""  # legacy HMAC signing key; compatibility only, do not use for new deployments
    model_signing_private_key: str = ""  # Ed25519 PEM; worker/promotion process only
    model_signing_public_key: str = ""   # Ed25519 PEM; API verification only
    forwarded_allow_ips: str = ""

    # Arbitrage research/paper engine; live execution remains disabled.
    arbitrage_enabled: bool = True
    arbitrage_exchange: str = "binance"
    arbitrage_fee_rate: float = 0.001
    arbitrage_min_net_edge_pct: float = 0.10
    arbitrage_slippage_buffer_pct: float = 0.05
    arbitrage_safety_buffer_pct: float = 0.05
    arbitrage_max_capital_usdt: float = 1000.0
    # Binance triangular arbitrage live adapter. Non-atomic by nature; keep disabled until operational controls are proven.
    binance_arbitrage_live_enabled: bool = False
    binance_arbitrage_sandbox: bool = True
    binance_arbitrage_max_quote_age_ms: int = 750
    binance_arbitrage_min_net_edge_pct: float = 0.10



    @field_validator("usdt_tron_treasury_address_role")
    @classmethod
    def _validate_usdt_tron_treasury_address_role(cls, value: str) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in {"unknown", "atlas_controlled", "binance_deposit"}:
            raise ValueError("USDT_TRON_TREASURY_ADDRESS_ROLE must be unknown, atlas_controlled, or binance_deposit")
        return normalized

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _validate_forwarded_allow_ips(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return value
        import ipaddress
        items = [x.strip() for x in value.split(",") if x.strip()]
        if "*" in items:
            raise ValueError("FORWARDED_ALLOW_IPS must never use '*'")
        for item in items:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid FORWARDED_ALLOW_IPS entry: {item!r}") from exc
        return ",".join(items)

    @field_validator("usdt_tron_account_xpub")
    @classmethod
    def _normalize_tron_account_xpub(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("withdrawal_step_up_minutes")
    @classmethod
    def _validate_withdrawal_step_up_minutes(cls, value: int) -> int:
        value = int(value)
        if not 1 <= value <= 3:
            raise ValueError("WITHDRAWAL_STEP_UP_MINUTES must be between 1 and 3 minutes")
        return value

    @field_validator("alert_webhook_url")
    @classmethod
    def _validate_alert_webhook_url(cls, value: str) -> str:
        value = str(value or "").strip()
        if value and not value.lower().startswith("https://"):
            raise ValueError("ALERT_WEBHOOK_URL must be an https:// URL")
        return value

    @field_validator("environment")
    @classmethod
    def _validate_environment(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in _VALID_ENVIRONMENTS:
            raise ValueError(
                f"ENVIRONMENT must be one of {sorted(_VALID_ENVIRONMENTS)}, got {value!r}. "
                "A typo here would otherwise silently skip production hardening checks."
            )
        return normalized

    @model_validator(mode="after")
    def _production_security_requirements(self):
        if self.environment == "development" and not _is_local_database_url(self.database_url):
            if str(self.admin_token or "").strip():
                raise ValueError(
                    "legacy ADMIN_TOKEN is not allowed against a remote database"
                )
            # Alembic imports app.db to load metadata. Permit a remote recovery
            # URL only while Alembic's own EnvironmentContext is active; a plain
            # environment variable must never grant this exception to an app process.
            if not _is_alembic_migration_context_active():
                raise ValueError(
                    "development environment may not point at a remote database"
                )
        if (
            self.environment == "development"
            and str(self.customer_paper_database_url or "").strip()
            and not _is_local_database_url(self.customer_paper_database_url)
        ):
            raise ValueError(
                "development environment may not point at a remote customer paper database"
            )
        if self.paper_staging_market_scanner_enabled and self.environment != "staging":
            raise ValueError(
                "PAPER_STAGING_MARKET_SCANNER_ENABLED may only be true in staging"
            )
        if self.live_enable_request_ttl_minutes < 1:
            raise ValueError("LIVE_ENABLE_REQUEST_TTL_MINUTES must be >= 1")
        if self.environment == "production" and not self.admin_totp_required:
            raise ValueError("ADMIN_TOTP_REQUIRED must remain true in production")
        if self.environment == "production" and not self.customer_totp_required:
            raise ValueError("CUSTOMER_TOTP_REQUIRED must remain true in production")
        if self.environment == "production" and not self.metrics_require_admin:
            raise ValueError("METRICS_REQUIRE_ADMIN must remain true in production")
        if self.environment == "production" and self.docs_enabled:
            raise ValueError("DOCS_ENABLED must remain false in production")
        if self.max_request_body_bytes < 0:
            raise ValueError("MAX_REQUEST_BODY_BYTES must be >= 0")
        if self.request_body_total_timeout_seconds < self.request_body_idle_timeout_seconds:
            raise ValueError("REQUEST_BODY_TOTAL_TIMEOUT_SECONDS must be >= REQUEST_BODY_IDLE_TIMEOUT_SECONDS")
        if self.environment in {"staging", "production"} and self.max_request_body_bytes == 0:
            raise ValueError("MAX_REQUEST_BODY_BYTES must be > 0 in staging and production")
        if self.binance_customer_subaccounts_enabled:
            raise ValueError(
                "Binance customer subaccounts are disabled by Atlas operating policy; "
                "use the approved platform-owned account model instead."
            )
        if self.customer_live_trading_enabled:
            raise ValueError(
                "Customer live trading is blocked: the current execution path uses customer-specific "
                "Binance credentials, not the approved platform-owned account allocation model. "
                "Keep CUSTOMER_LIVE_TRADING_ENABLED=false until that model is implemented and verified."
            )
        if self.environment in {"staging", "production"}:
            if self.live_trading_enabled or self.customer_live_trading_enabled:
                required = {"DISCIPLINE_ENABLED": self.discipline_enabled, "DISCIPLINE_ENFORCE_RISK_PER_TRADE": self.discipline_enforce_risk_per_trade, "EDGE_DECAY_HALT_ENABLED": self.edge_decay_halt_enabled, "REQUIRE_PROTECTIVE_STOP_FOR_LIVE": self.require_protective_stop_for_live}
                disabled = [name for name, enabled in required.items() if not enabled]
                if disabled:
                    raise ValueError("Live trading requires enabled risk controls: " + ", ".join(disabled))
                if not (0 < self.risk_per_trade <= 0.02):
                    raise ValueError("RISK_PER_TRADE must be > 0 and <= 0.02 for live trading")
                if not (0 < self.max_drawdown < 1) or not (0 < self.daily_loss_limit < 1):
                    raise ValueError("MAX_DRAWDOWN and DAILY_LOSS_LIMIT must be > 0 and < 1 for live trading")
                if self.discipline_max_entries_per_day <= 0 or self.discipline_entry_cooldown_seconds <= 0:
                    raise ValueError("Live trading requires positive entry and cooldown limits")
            if self.usdt_tron_enabled and not self.usdt_tron_account_xpub:
                raise ValueError("USDT_TRON_ACCOUNT_XPUB is required when TRON deposits are enabled")
            if self.process_role == "api":
                if not self.supabase_url or not self.supabase_anon_key:
                    raise ValueError("SUPABASE_URL and SUPABASE_ANON_KEY are required for the API in staging/production")
                if not self.funding_webhook_secret:
                    raise ValueError("FUNDING_WEBHOOK_SECRET is required for the API in staging/production")
            if self.model_integrity_required_for_live and self.adaptive_ai_enabled:
                if not self.model_signing_public_key:
                    raise ValueError("MODEL_SIGNING_PUBLIC_KEY is required for model integrity in staging/production")
                if self.process_role == "worker" and not self.model_signing_private_key:
                    raise ValueError("MODEL_SIGNING_PRIVATE_KEY is required for adaptive worker model promotion")
            if self.process_role == "api" and not self.forwarded_allow_ips:
                raise ValueError("FORWARDED_ALLOW_IPS must be explicitly configured for the API in staging/production")
            # Production adaptive-model promotion must not silently run with the
            # development/off DSR floor. The deployment example already recommends
            # 0.95; enforce that floor at the production configuration boundary.
            if self.environment == "production" and self.adaptive_ai_enabled and self.research_taker_bps <= 0:
                raise ValueError("RESEARCH_TAKER_BPS must be > 0 in production")
            if self.environment == "production" and self.adaptive_ai_enabled and (not self.research_fee_source.strip() or not self.research_fee_evidence_id.strip()):
                raise ValueError(
                    "RESEARCH_FEE_SOURCE and RESEARCH_FEE_EVIDENCE_ID are required in production "
                    "so research costs cannot silently rely on an unverified default"
                )
            if self.environment == "production" and self.adaptive_ai_enabled and self.research_min_deflated_sharpe < 0.95:
                raise ValueError(
                    "RESEARCH_MIN_DEFLATED_SHARPE must be >= 0.95 in production "
                    "when adaptive AI promotion is enabled"
                )
        if not (0 < self.customer_deficit_limit_usdt < float("inf")):
            raise ValueError("CUSTOMER_DEFICIT_LIMIT_USDT must be finite and > 0")
        if self.max_consecutive_losses < 0:
            raise ValueError("MAX_CONSECUTIVE_LOSSES must be >= 0")
        if self.max_order_latency_ms_p95 < 0:
            raise ValueError("MAX_ORDER_LATENCY_MS_P95 must be >= 0")
        if not 0 <= self.max_order_error_rate_5m <= 1:
            raise ValueError("MAX_ORDER_ERROR_RATE_5M must be between 0 and 1")
        if self.execution_health_window_orders < 1:
            raise ValueError("EXECUTION_HEALTH_WINDOW_ORDERS must be >= 1")
        if self.continuous_risk_check_interval_seconds < 1:
            raise ValueError("CONTINUOUS_RISK_CHECK_INTERVAL_SECONDS must be >= 1")
        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()

