"""Live fills must charge the customer ledger the broker fee exactly once, as a delta of the cumulative order fee.

Authored without sqlalchemy/aiosqlite available locally -> run in CI. Uses real async SQLite like the repo's other ledger tests.
"""
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import execution
from app.config import settings
from app.db import Base, CustomerLedgerAccount, Incident, LedgerJournal, Position, StrategyOutcome, Trade, TradeLearningEpisode
from app.live_fees import fee_quality_is_verified, UNVERIFIED


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setattr(settings, "app_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "app_encryption_keys_json", "")
    monkeypatch.setattr(settings, "app_encryption_active_key_id", "v1")


async def with_database(check):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await check(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


def _trade(**kw):
    base = dict(customer_id=1, signal_id="s1", client_order_id="c1", exchange="binance", symbol="BTC/USDT", side="buy",
                quantity=0.2, requested_quantity=0.2, mode="LIVE", status="PARTIAL")
    base.update(kw)
    return Trade(**base)


def test_partial_then_full_fill_charges_fee_delta_once_and_replay_is_noop():
    async def check(sessions):
        async with sessions() as db:
            db.add(CustomerLedgerAccount(customer_id=1, available=Decimal("1000")))
            t = _trade()
            db.add(t)
            await db.commit()
            # 1) partial fill: cumulative fee 3.0
            d1, c1, q1, n1 = execution._prepare_live_fee(t, {"fee": {"currency": "USDT", "cost": 3.0}}, 0.1, 60000)
            await execution._post_live_fee(db, t, d1, c1, q1, n1)
            # 2) full fill: cumulative fee 6.0 -> only 3.0 more
            d2, c2, q2, n2 = execution._prepare_live_fee(t, {"fee": {"currency": "USDT", "cost": 6.0}}, 0.2, 60000)
            await execution._post_live_fee(db, t, d2, c2, q2, n2)
            # 3) same snapshot replayed (reconcile loop) -> nothing more
            d3, c3, q3, n3 = execution._prepare_live_fee(t, {"fee": {"currency": "USDT", "cost": 6.0}}, 0.2, 60000)
            await execution._post_live_fee(db, t, d3, c3, q3, n3)
            await db.commit()
            assert (d1, d2, d3) == (pytest.approx(3.0), pytest.approx(3.0), 0.0)
            ledger = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert ledger.available == Decimal("994")
            assert len((await db.execute(select(LedgerJournal))).scalars().all()) == 2
            assert t.fee == pytest.approx(6.0)
    asyncio.run(with_database(check))


def test_missing_fee_data_is_estimated_but_withheld_until_authoritative_true_up():
    async def check(sessions):
        async with sessions() as db:
            db.add(CustomerLedgerAccount(customer_id=1, available=Decimal("1000")))
            t = _trade()
            db.add(t)
            await db.flush()
            estimated, cumulative, quality, note = execution._prepare_live_fee(
                t, {}, 0.1, 60000
            )
            assert estimated == Decimal("0")
            assert cumulative == Decimal("0")
            assert quality == "estimated"
            assert t.fee_reconciliation_pending is True
            await execution._post_live_fee(
                db, t, estimated, cumulative, quality, note
            )
            await db.commit()

            balance = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert balance.available == Decimal("1000")
            assert not (await db.execute(select(LedgerJournal))).scalars().all()
            flagged = (await db.execute(
                select(Incident).where(
                    Incident.incident_key == f"LIVE_FEE_ESTIMATED:{t.id}"
                )
            )).scalar_one()
            assert flagged.severity == "HIGH"

            exact, final_total, final_quality, final_note = execution._prepare_live_fee(
                t,
                {"fee": {"currency": "USDT", "cost": "3.30"}, "_atlas_fee_history_complete": True},
                0.1,
                60000,
            )
            assert exact == Decimal("3.300000")
            assert final_total == Decimal("3.300000")
            assert final_quality == "exact"
            assert t.fee_reconciliation_pending is False
            await execution._post_live_fee(
                db, t, exact, final_total, final_quality, final_note
            )
            await db.commit()

            balance = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert balance.available == Decimal("996.700000")
            assert len((await db.execute(select(LedgerJournal))).scalars().all()) == 1
            flagged = (await db.execute(
                select(Incident).where(
                    Incident.incident_key == f"LIVE_FEE_ESTIMATED:{t.id}"
                )
            )).scalar_one()
            assert flagged.status == "RESOLVED"
    asyncio.run(with_database(check))


def test_fee_never_decreases_automatically():
    async def check(sessions):
        async with sessions():
            t = _trade(fee=5.0)
            d, c, _, _ = execution._prepare_live_fee(t, {"fee": {"currency": "USDT", "cost": 4.0}}, 0.1, 60000)
            assert d == 0.0 and c == 5.0 and t.fee == 5.0
    asyncio.run(with_database(check))



def test_fee_without_currency_cannot_create_fee_complete_outcome():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                signal_id="fee-denomination-entry",
                client_order_id="fee-denomination-entry",
                customer_id=None,
                side="buy",
                fee=0.0,
            )
            db.add(entry)
            await db.flush()
            entry_delta, _entry_cumulative, entry_quality, _entry_note = execution._prepare_live_fee(
                entry,
                {"fee": {"currency": "USDT", "cost": "0.10"}},
                0.2,
                100.0,
            )
            await execution._apply_fill_to_position(
                db,
                entry,
                0.2,
                100.0,
                current_fill_fee=entry_delta,
                current_fill_fee_verified=fee_quality_is_verified(entry_quality),
            )
            await db.flush()

            closing = _trade(
                signal_id="fee-denomination-close",
                client_order_id="fee-denomination-close",
                customer_id=None,
                side="sell",
                fee=0.0,
            )
            db.add(closing)
            await db.flush()
            close_delta, _close_cumulative, close_quality, close_note = execution._prepare_live_fee(
                closing,
                {"fee": {"cost": "0.25"}},
                0.2,
                110.0,
            )
            assert close_quality == UNVERIFIED
            assert close_delta == Decimal("0")
            assert not fee_quality_is_verified(close_quality)
            assert "customer charge withheld" in close_note
            await execution._apply_fill_to_position(
                db,
                closing,
                0.2,
                110.0,
                current_fill_fee=close_delta,
                current_fill_fee_verified=fee_quality_is_verified(close_quality),
            )
            await db.commit()

            outcome = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.closing_trade_id == closing.id
                )
            )).scalar_one()
            assert outcome.lifecycle_status == "CLOSED"
            assert outcome.fee_basis_complete is False

    asyncio.run(with_database(check))



def test_unknown_fee_currency_is_withheld_then_authoritative_snapshot_settles_exact_delta():
    async def check(sessions):
        async with sessions() as db:
            db.add(CustomerLedgerAccount(customer_id=1, available=Decimal("1000")))
            trade = _trade()
            db.add(trade)
            await db.flush()

            withheld, cumulative, quality, note = execution._prepare_live_fee(
                trade, {"fee": {"cost": "0.25"}}, 0.1, 60000
            )
            assert withheld == Decimal("0")
            assert cumulative == Decimal("0")
            assert quality == UNVERIFIED
            await execution._post_live_fee(db, trade, withheld, cumulative, quality, note)
            await db.commit()

            balance = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert balance.available == Decimal("1000")
            incident = (await db.execute(
                select(Incident).where(
                    Incident.incident_key == f"LIVE_FEE_UNVERIFIED:{trade.id}"
                )
            )).scalar_one()
            assert incident.severity == "HIGH"

            corrected, final_total, final_quality, final_note = execution._prepare_live_fee(
                trade, {"fee": {"currency": "USDT", "cost": "0.25"}, "_atlas_fee_history_complete": True}, 0.1, 60000
            )
            assert corrected == Decimal("0.25")
            assert final_total == Decimal("0.25")
            assert final_quality == "exact"
            await execution._post_live_fee(
                db, trade, corrected, final_total, final_quality, final_note
            )
            await db.commit()

            balance = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert balance.available == Decimal("999.75")
            assert trade.fee_reconciliation_pending is False
            incident = (await db.execute(
                select(Incident).where(
                    Incident.incident_key == f"LIVE_FEE_UNVERIFIED:{trade.id}"
                )
            )).scalar_one()
            assert incident.status == "RESOLVED"

    asyncio.run(with_database(check))


def test_zero_fill_snapshot_does_not_clear_pending_fee_or_close_incident():
    async def check(sessions):
        async with sessions() as db:
            db.add(CustomerLedgerAccount(customer_id=1, available=Decimal("1000")))
            trade = _trade()
            db.add(trade)
            await db.flush()
            withheld, cumulative, quality, note = execution._prepare_live_fee(
                trade, {"fee": {"cost": "0.25"}}, 0.1, 60000
            )
            assert quality == UNVERIFIED
            assert trade.fee_reconciliation_pending is True
            await execution._post_live_fee(
                db, trade, withheld, cumulative, quality, note
            )
            await db.commit()

            zero_delta, zero_total, zero_quality, zero_note = execution._prepare_live_fee(
                trade,
                {"fee": {"currency": "USDT", "cost": "0"}},
                0,
                60000,
            )
            assert zero_delta == Decimal("0")
            assert zero_quality == UNVERIFIED
            assert trade.fee_reconciliation_pending is True
            await execution._post_live_fee(
                db, trade, zero_delta, zero_total, zero_quality, zero_note
            )
            await db.commit()
            incident = (await db.execute(
                select(Incident).where(
                    Incident.incident_key == f"LIVE_FEE_UNVERIFIED:{trade.id}"
                )
            )).scalar_one()
            assert incident.status not in {"RESOLVED", "CLOSED"}
            balance = (await db.execute(select(CustomerLedgerAccount))).scalar_one()
            assert balance.available == Decimal("1000")

    asyncio.run(with_database(check))




def test_unverified_fee_state_survives_later_malformed_fee_records():
    # Exercise both orderings for malformed numeric and non-finite fee entries.
    # Once any fee component is unpriceable, later bad records must not downgrade
    # the withholding decision to ESTIMATED (which could allow a fallback debit).
    fee_permutations = (
        (
            {"currency": "BNB", "cost": "0.01"},
            {"currency": "USDT", "cost": "not-a-number"},
        ),
        (
            {"currency": "USDT", "cost": "not-a-number"},
            {"currency": "BNB", "cost": "0.01"},
        ),
        (
            {"currency": "BNB", "cost": "0.01"},
            {"currency": "USDT", "cost": "NaN"},
        ),
        (
            {"currency": "USDT", "cost": "NaN"},
            {"currency": "BNB", "cost": "0.01"},
        ),
    )

    for index, fee_entries in enumerate(fee_permutations, start=1):
        trade = SimpleNamespace(
            id=7800 + index,
            customer_id=100 + index,
            symbol="BTC/USDT",
            fee=Decimal("0"),
            fee_reconciliation_pending=True,
        )
        delta, cumulative, quality, note = execution._prepare_live_fee(
            trade,
            {"fees": list(fee_entries)},
            filled=0.1,
            fill_price=100,
            taker_bps=5.5,
        )

        assert quality == UNVERIFIED, (index, quality, note)
        assert delta == Decimal("0")
        assert cumulative == Decimal("0.000000")
        assert trade.fee == Decimal("0")
        assert trade.fee_reconciliation_pending is True

def test_terminal_fee_reconciliation_is_included_in_customer_scheduler_query():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    scheduler = source[
        source.index("async def reconcile_customers"):
        source.index("# Always run the crypto scope", source.index("async def reconcile_customers"))
    ]
    assert "Trade.fee_reconciliation_pending.is_(True)" in scheduler
    assert 'Trade.status.in_(["PENDING", "OPEN", "PARTIAL", "UNKNOWN"])' in scheduler
    assert "or_(" in scheduler


def test_reconciled_fee_updates_each_partial_fill_and_final_aggregate_once():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, side="buy", quantity=0.2,
                requested_quantity=0.2, filled_quantity=0.2, fee=0.1,
                status="FILLED",
            )
            closing = _trade(
                customer_id=None, signal_id="aggregate-close",
                client_order_id="aggregate-close", side="sell", quantity=0.2,
                requested_quantity=0.2, filled_quantity=0.2, fee=0,
                status="FILLED", fee_reconciliation_pending=False,
            )
            db.add_all([entry, closing])
            await db.flush()
            db.add(Position(
                customer_id=None, exchange="binance", symbol="BTC/USDT",
                quantity=0, average_entry_price=100, entry_trade_id=entry.id,
                entry_fee=0, entry_fee_basis_known=True,
            ))
            db.add(TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=0.2,
                entry_price=100, gross_pnl=3, total_fees=0.1,
                net_pnl=2.9, status="COMPLETED",
                replay_status="COMPLETE", replay_version="old-version",
                replay_error="old fee-basis replay",
                learning_memory_json='{"net_pnl":2.9,"source":"pre-reconciliation"}',
            ))
            first = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=closing.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=1, fee=0.05, return_bps=909.0909,
                net_pnl=0.95, net_return_bps=863.6363,
                closing_quantity=0.1, closing_notional=11,
                fee_basis_complete=False, lifecycle_status="PARTIAL_CLOSED",
                sequence=1,
                metadata_json='{"allocated_entry_fee":"0.05","closing_fee":"0","entry_fee_order_verified":true,"closing_fee_order_verified":false,"fee_basis_complete":false}',
            )
            final = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=closing.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=3, fee=0.1, return_bps=1304.3478,
                net_pnl=2.9, net_return_bps=1260.8695,
                closing_quantity=0.2, closing_notional=23,
                fee_basis_complete=False, lifecycle_status="CLOSED",
                sequence=2,
                metadata_json=(
                    '{"allocated_entry_fee":"0.05","closing_fee":"0","entry_fee_order_verified":true,"closing_fee_order_verified":false,"fee_basis_complete":false,'
                    '"aggregate_fill_count":2,"final_fill_closing_quantity":"0.1",'
                    '"final_fill_closing_notional":"12","total_closing_notional":"23"}'
                ),
            )
            db.add_all([first, final])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, closing, Decimal("0.2")
            )
            await db.commit()
            await db.refresh(first)
            await db.refresh(final)
            episode = (await db.execute(
                select(TradeLearningEpisode).where(
                    TradeLearningEpisode.entry_trade_id == entry.id
                )
            )).scalar_one()

            assert first.fee == pytest.approx(0.15)
            assert final.fee == pytest.approx(0.30)
            assert first.net_pnl == pytest.approx(0.85)
            assert final.net_pnl == pytest.approx(2.70)
            assert final.closing_quantity == pytest.approx(0.2)
            assert final.closing_notional == pytest.approx(23.0)
            assert final.net_return_bps == pytest.approx(2.7 / 23 * 10000)
            assert episode.total_fees == pytest.approx(0.30)
            assert episode.net_pnl == pytest.approx(2.70)
            assert episode.status == "COMPLETED"
            assert episode.replay_status == "PENDING"
            assert episode.replay_version == ""
            assert episode.replay_error == ""
            assert episode.learning_memory_json == "{}"

    asyncio.run(with_database(check))


def test_reversal_order_fee_true_up_accounts_for_closed_opposite_leg():
    async def check(sessions):
        async with sessions() as db:
            old_entry = _trade(
                customer_id=None, signal_id="reversal-old-entry",
                client_order_id="reversal-old-entry", side="buy", quantity=1,
                requested_quantity=1, filled_quantity=1, fee=0,
                status="FILLED",
            )
            reversal = _trade(
                customer_id=None, signal_id="reversal-order",
                client_order_id="reversal-order", side="sell", quantity=1.5,
                requested_quantity=1.5, filled_quantity=1.5, fee=0,
                status="FILLED", fee_reconciliation_pending=False,
            )
            short_close = _trade(
                customer_id=None, signal_id="reversal-short-close",
                client_order_id="reversal-short-close", side="buy", quantity=0.5,
                requested_quantity=0.5, filled_quantity=0.5, fee=0,
                status="FILLED",
            )
            db.add_all([old_entry, reversal, short_close])
            await db.flush()
            db.add_all([
                TradeLearningEpisode(
                    entry_trade_id=old_entry.id, customer_id=None,
                    exchange="binance", symbol="BTC/USDT", side="buy",
                    entry_quantity=1, entry_price=100, gross_pnl=0,
                    status="COMPLETED",
                ),
                TradeLearningEpisode(
                    entry_trade_id=reversal.id, customer_id=None,
                    exchange="binance", symbol="BTC/USDT", side="sell",
                    entry_quantity=0.5, entry_price=100, gross_pnl=2.5,
                    status="COMPLETED",
                ),
            ])
            db.add_all([
                StrategyOutcome(
                    trade_id=old_entry.id, closing_trade_id=reversal.id,
                    customer_id=None, strategy="test", regime="UNKNOWN",
                    asset="crypto", symbol="BTC/USDT", side="buy",
                    realized_pnl=0, fee=0, return_bps=0, net_pnl=0,
                    net_return_bps=0, closing_quantity=1,
                    closing_notional=100, fee_basis_complete=False,
                    lifecycle_status="CLOSED", sequence=1,
                    metadata_json='{"allocated_entry_fee":"0","closing_fee":"0","entry_fee_order_verified":true,"closing_fee_order_verified":false,"fee_basis_complete":false}',
                ),
                StrategyOutcome(
                    trade_id=reversal.id, closing_trade_id=short_close.id,
                    customer_id=None, strategy="test", regime="UNKNOWN",
                    asset="crypto", symbol="BTC/USDT", side="sell",
                    realized_pnl=2.5, fee=0, return_bps=454.5454,
                    net_pnl=2.5, net_return_bps=454.5454,
                    closing_quantity=0.5, closing_notional=55,
                    fee_basis_complete=False, lifecycle_status="CLOSED",
                    sequence=1,
                    metadata_json='{"allocated_entry_fee":"0","closing_fee":"0","entry_fee_order_verified":false,"closing_fee_order_verified":true,"fee_basis_complete":false}',
                ),
            ])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, reversal, Decimal("0.15")
            )
            await db.commit()

            old_row = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == old_entry.id
                )
            )).scalar_one()
            new_row = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == reversal.id
                )
            )).scalar_one()
            old_episode = (await db.execute(
                select(TradeLearningEpisode).where(
                    TradeLearningEpisode.entry_trade_id == old_entry.id
                )
            )).scalar_one()
            new_episode = (await db.execute(
                select(TradeLearningEpisode).where(
                    TradeLearningEpisode.entry_trade_id == reversal.id
                )
            )).scalar_one()

            assert old_row.fee == pytest.approx(0.10)
            assert new_row.fee == pytest.approx(0.05)
            assert old_episode.total_fees == pytest.approx(0.10)
            assert new_episode.total_fees == pytest.approx(0.05)
            assert new_episode.net_pnl == pytest.approx(2.45)

    asyncio.run(with_database(check))


def test_open_add_on_fee_true_up_updates_aggregate_position_and_learning_episode():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, side="buy", quantity=1.0,
                requested_quantity=1.0, filled_quantity=1.0, fee=0.10,
                status="FILLED",
            )
            add_on = _trade(
                customer_id=None, signal_id="open-position-add-on",
                client_order_id="open-position-add-on", side="buy", quantity=0.5,
                requested_quantity=0.5, filled_quantity=0.5, fee=0,
                status="FILLED", fee_reconciliation_pending=False,
            )
            db.add_all([entry, add_on])
            await db.flush()
            position = Position(
                customer_id=None, exchange="binance", symbol="BTC/USDT",
                quantity=1.5, average_entry_price=100, entry_trade_id=entry.id,
                entry_fee=Decimal("0.10"), entry_fee_basis_known=False,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=1.5,
                entry_price=100, gross_pnl=0, total_fees=Decimal("0.10"),
                net_pnl=Decimal("-0.10"), status="OPEN",
            )
            db.add_all([position, episode])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, add_on, Decimal("0.05")
            )
            await db.commit()
            await db.refresh(position)
            await db.refresh(episode)

            assert position.entry_trade_id == entry.id
            assert position.entry_fee == pytest.approx(0.15)
            assert position.entry_fee_basis_known is True
            assert episode.total_fees == pytest.approx(0.15)
            assert episode.net_pnl == pytest.approx(-0.15)

    asyncio.run(with_database(check))


def test_corrected_add_on_fee_survives_the_later_completed_close():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="entry-with-add-on",
                client_order_id="entry-with-add-on", side="buy",
                quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0.10"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            add_on = _trade(
                customer_id=None, signal_id="corrected-add-on",
                client_order_id="corrected-add-on", side="buy",
                quantity=0.5, requested_quantity=0.5,
                filled_quantity=0.5, fee=Decimal("0"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            closing = _trade(
                customer_id=None, signal_id="close-after-add-on-correction",
                client_order_id="close-after-add-on-correction", side="sell",
                quantity=1.5, requested_quantity=1.5,
                filled_quantity=0, fee=Decimal("0.02"),
                fee_reconciliation_pending=False, status="OPEN",
            )
            db.add_all([entry, add_on, closing])
            await db.flush()
            position = Position(
                customer_id=None, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("1.5"), average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0.10"),
                # The original entry fee is known; an earlier unknown add-on
                # fee made the aggregate basis incomplete until this true-up.
                entry_fee_basis_known=False,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=Decimal("1.5"),
                entry_price=100, gross_pnl=0, total_fees=Decimal("0.10"),
                net_pnl=Decimal("-0.10"), status="OPEN",
            )
            db.add_all([position, episode])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, add_on, Decimal("0.05")
            )
            assert position.entry_fee_basis_known is True
            assert Decimal(str(position.entry_fee)) == Decimal("0.15")

            await execution._apply_fill_to_position(
                db,
                closing,
                1.5,
                110.0,
                current_fill_fee=Decimal("0.02"),
                current_fill_fee_verified=True,
            )
            await db.commit()
            await db.refresh(episode)

            outcome = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == entry.id,
                    StrategyOutcome.lifecycle_status == "CLOSED",
                )
            )).scalar_one()
            metadata = __import__("json").loads(outcome.metadata_json or "{}")
            assert outcome.fee_basis_complete is True
            assert outcome.fee == pytest.approx(0.17)
            assert metadata["allocated_entry_fee"] == "0.15"
            assert metadata["closing_fee"] == "0.02"
            assert episode.total_fees == pytest.approx(0.17)
            assert episode.net_pnl == pytest.approx(14.83)

    asyncio.run(with_database(check))

def test_reused_partial_entry_order_episode_fees_exclude_prior_lifecycles():
    async def check(sessions):
        async with sessions() as db:
            # This entry order has already closed one position and then continued
            # filling. Its prior CLOSED outcome must not enter the new episode.
            entry = _trade(
                customer_id=None, signal_id="reused-partial-entry",
                client_order_id="reused-partial-entry", side="buy",
                quantity=2.0, requested_quantity=2.0, filled_quantity=1.5,
                fee=Decimal("0.10"), fee_reconciliation_pending=False,
                status="PARTIAL",
            )
            prior_close = _trade(
                customer_id=None, signal_id="prior-lifecycle-close",
                client_order_id="prior-lifecycle-close", side="sell",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.80"), status="FILLED",
            )
            current_partial_close = _trade(
                customer_id=None, signal_id="current-lifecycle-partial-close",
                client_order_id="current-lifecycle-partial-close", side="sell",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0.5,
                fee=Decimal("0.05"), status="FILLED",
            )
            current_final_close = _trade(
                customer_id=None, signal_id="current-lifecycle-final-close",
                client_order_id="current-lifecycle-final-close", side="sell",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="OPEN",
            )
            db.add_all([
                entry, prior_close, current_partial_close, current_final_close
            ])
            await db.flush()

            position = Position(
                customer_id=None, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("0.5"), average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0.05"),
                entry_fee_basis_known=True,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=Decimal("1.0"),
                entry_price=100, gross_pnl=Decimal("5"),
                total_fees=Decimal("0.15"), net_pnl=Decimal("4.85"),
                status="OPEN",
            )
            prior_lifecycle = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=prior_close.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("10"), fee=Decimal("0.90"),
                return_bps=1000.0, net_pnl=Decimal("9.10"),
                net_return_bps=910.0, closing_quantity=Decimal("1.0"),
                closing_notional=Decimal("100"), fee_basis_complete=True,
                lifecycle_status="CLOSED", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0.10","closing_fee":"0.80",'
                    '"fee_basis_complete":true}'
                ),
            )
            current_lifecycle_partial = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=current_partial_close.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("5"), fee=Decimal("0.10"),
                return_bps=1000.0, net_pnl=Decimal("4.90"),
                net_return_bps=980.0, closing_quantity=Decimal("0.5"),
                closing_notional=Decimal("50"), fee_basis_complete=True,
                lifecycle_status="OPEN", sequence=2,
                metadata_json=(
                    '{"allocated_entry_fee":"0.05","closing_fee":"0.05",'
                    '"fee_basis_complete":true}'
                ),
            )
            db.add_all([position, episode, prior_lifecycle, current_lifecycle_partial])
            await db.commit()

            await execution._apply_fill_to_position(
                db,
                current_final_close,
                0.5,
                110.0,
                current_fill_fee=Decimal("0.02"),
                current_fill_fee_verified=True,
            )
            await db.commit()
            await db.refresh(episode)

            current_final = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == entry.id,
                    StrategyOutcome.sequence == 3,
                )
            )).scalar_one()
            await db.refresh(prior_lifecycle)

            # Only current-lifecycle fees count: entry 0.10, prior current
            # close 0.05, and this final close 0.02. The older 0.90 is excluded.
            assert episode.total_fees == pytest.approx(0.17)
            assert episode.net_pnl == pytest.approx(9.83)
            assert current_final.fee == pytest.approx(0.17)
            assert current_final.net_pnl == pytest.approx(9.83)
            assert current_final.lifecycle_status == "CLOSED"
            assert prior_lifecycle.fee == pytest.approx(0.90)
            assert prior_lifecycle.lifecycle_status == "CLOSED"

    asyncio.run(with_database(check))


def test_entry_fee_true_up_does_not_mark_basis_complete_while_add_on_fee_is_pending():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=1, signal_id="entry-fee-pending-addon",
                client_order_id="entry-fee-pending-addon", side="buy",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0"), fee_reconciliation_pending=False,
                status="PARTIAL",
            )
            add_on = _trade(
                customer_id=1, signal_id="pending-addon-fee",
                client_order_id="pending-addon-fee", side="buy",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0.5,
                fee=Decimal("0"), fee_reconciliation_pending=True,
                status="FILLED",
            )
            closing = _trade(
                customer_id=1, signal_id="partial-close-with-pending-addon",
                client_order_id="partial-close-with-pending-addon", side="sell",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0.5,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            db.add_all([entry, add_on, closing])
            await db.flush()

            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=0.5, average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0"),
                entry_fee_basis_known=False,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=1.0, entry_price=100,
                gross_pnl=Decimal("0.5"), total_fees=Decimal("0"),
                net_pnl=Decimal("0.5"), status="OPEN",
            )
            outcome = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=closing.id,
                customer_id=1, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("0.5"), fee=Decimal("0"),
                return_bps=100.0, net_pnl=Decimal("0.5"),
                net_return_bps=100.0, closing_quantity=Decimal("0.5"),
                closing_notional=Decimal("50"), fee_basis_complete=False,
                lifecycle_status="OPEN", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0","closing_fee":"0","entry_fee_order_verified":false,"closing_fee_order_verified":true,'
                    '"fee_basis_complete":false}'
                ),
            )
            db.add_all([position, episode, outcome])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, entry, Decimal("0.10")
            )
            await db.commit()
            await db.refresh(position)
            await db.refresh(outcome)
            await db.refresh(episode)

            # The opening fee is now known, but the add-on is still unresolved.
            # Neither the position nor its partial outcome is net-fee complete.
            assert position.entry_fee == pytest.approx(0.05)
            assert position.entry_fee_basis_known is False
            assert outcome.fee_basis_complete is False
            assert outcome.net_pnl is None
            assert outcome.net_return_bps is None
            assert episode.total_fees == pytest.approx(0)
            assert episode.net_pnl == pytest.approx(0.5)

    asyncio.run(with_database(check))


def test_reconciled_partial_close_restores_remaining_entry_fee_basis_for_later_close():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=1, signal_id="entry-close-basis-restore",
                client_order_id="entry-close-basis-restore", side="buy",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.10"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            first_close = _trade(
                customer_id=1, signal_id="first-partial-close",
                client_order_id="first-partial-close", side="sell",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0.5,
                fee=Decimal("0.01"), fee_reconciliation_pending=True,
                status="FILLED",
            )
            reconciled_close = _trade(
                customer_id=1, signal_id="reconciled-partial-close",
                client_order_id="reconciled-partial-close", side="sell",
                quantity=0.25, requested_quantity=0.25, filled_quantity=0.25,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            later_close = _trade(
                customer_id=1, signal_id="later-final-close",
                client_order_id="later-final-close", side="sell",
                quantity=0.25, requested_quantity=0.25, filled_quantity=0,
                fee=Decimal("0"), fee_reconciliation_pending=False,
                status="OPEN",
            )
            db.add_all([entry, first_close, reconciled_close, later_close])
            await db.flush()

            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=0.25, average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0.05"),
                # Reproduce the stale false flag left by an earlier pending close.
                entry_fee_basis_known=False,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=1.0, entry_price=100, gross_pnl=Decimal("5"),
                total_fees=Decimal("0.10"), net_pnl=Decimal("4.90"),
                status="OPEN",
            )
            outcome = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=reconciled_close.id,
                customer_id=1, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("2.5"), fee=Decimal("0.02"),
                return_bps=1000.0, net_pnl=None, net_return_bps=None,
                closing_quantity=Decimal("0.25"), closing_notional=Decimal("25"),
                fee_basis_complete=False, lifecycle_status="OPEN", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0","closing_fee":"0","entry_fee_order_verified":true,"closing_fee_order_verified":false,'
                    '"fee_basis_complete":false}'
                ),
            )
            db.add_all([position, episode, outcome])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, reconciled_close, Decimal("0.02")
            )
            await db.commit()
            await db.refresh(position)
            await db.refresh(outcome)

            assert position.entry_fee_basis_known is True
            assert outcome.fee_basis_complete is True

            await execution._apply_fill_to_position(
                db,
                later_close,
                0.25,
                110.0,
                current_fill_fee=Decimal("0.01"),
                current_fill_fee_verified=True,
            )
            await db.commit()

            later_outcome = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == entry.id,
                    StrategyOutcome.closing_trade_id == later_close.id,
                )
            )).scalar_one()
            metadata = __import__("json").loads(later_outcome.metadata_json or "{}")
            # The remaining position's entry fee is allocated to the later close,
            # rather than silently omitted because an earlier close had an unknown fee.
            assert metadata["allocated_entry_fee"] == "0.05"
            assert later_outcome.fee_basis_complete is True

    asyncio.run(with_database(check))


def test_old_completed_return_ignores_pending_fee_from_newer_independent_position():
    async def check(sessions):
        async with sessions() as db:
            old_entry = _trade(
                customer_id=1, signal_id="old-completed-entry",
                client_order_id="old-completed-entry", side="buy",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            old_close = _trade(
                customer_id=1, signal_id="old-completed-close",
                client_order_id="old-completed-close", side="sell",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            new_entry = _trade(
                customer_id=1, signal_id="new-independent-entry",
                client_order_id="new-independent-entry", side="buy",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0.5,
                fee=Decimal("0"), fee_reconciliation_pending=True,
                status="FILLED",
            )
            db.add_all([old_entry, old_close, new_entry])
            await db.flush()

            current_position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=0.5, average_entry_price=120,
                entry_trade_id=new_entry.id, entry_fee=Decimal("0"),
                entry_fee_basis_known=False,
            )
            old_episode = TradeLearningEpisode(
                entry_trade_id=old_entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=1.0, entry_price=100, gross_pnl=Decimal("10"),
                total_fees=Decimal("0.02"), net_pnl=Decimal("9.98"),
                status="COMPLETED",
            )
            old_outcome = StrategyOutcome(
                trade_id=old_entry.id, closing_trade_id=old_close.id,
                customer_id=1, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("10"), fee=Decimal("0.02"),
                return_bps=1000.0, net_pnl=Decimal("9.98"),
                net_return_bps=998.0, closing_quantity=Decimal("1"),
                closing_notional=Decimal("100"), fee_basis_complete=False,
                lifecycle_status="CLOSED", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0","closing_fee":"0.02","entry_fee_order_verified":false,"closing_fee_order_verified":true,"fee_basis_complete":false,'
                    '"fee_basis_complete":true}'
                ),
            )
            db.add_all([current_position, old_episode, old_outcome])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, old_entry, Decimal("0.10")
            )
            await db.commit()
            await db.refresh(old_outcome)

            assert old_outcome.fee_basis_complete is True
            assert Decimal(str(old_outcome.net_pnl)) == Decimal("9.88")
            assert old_outcome.net_return_bps == pytest.approx(988.0)

    asyncio.run(with_database(check))



def test_recovered_entry_fee_settles_before_first_close_outcome_exists():
    async def check(sessions):
        async with sessions() as db:
            account = CustomerLedgerAccount(
                customer_id=1, available=Decimal("1000")
            )
            entry = _trade(
                signal_id="entry-fee-before-first-close",
                client_order_id="entry-fee-before-first-close",
                side="buy", quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="FILLED",
            )
            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("1"), average_entry_price=100,
                entry_trade_id=None, entry_fee=Decimal("0"),
                entry_fee_basis_known=False,
            )
            db.add_all([account, entry])
            await db.flush()
            position.entry_trade_id = entry.id
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("1"), entry_price=100,
                gross_pnl=Decimal("0"), total_fees=Decimal("0"),
                net_pnl=Decimal("0"), status="OPEN",
            )
            db.add_all([position, episode])
            await db.commit()

            delta, cumulative, quality, note = execution._prepare_live_fee(
                entry,
                {"fee": {"currency": "USDT", "cost": "0.10"}, "_atlas_fee_history_complete": True},
                1.0,
                100.0,
            )
            assert delta == Decimal("0.100000")
            assert quality == "exact"
            await execution._apply_reconciled_live_fee_basis(db, entry, delta)
            await execution._post_live_fee(
                db, entry, delta, cumulative, quality, note
            )
            await db.commit()

            await db.refresh(position)
            await db.refresh(episode)
            await db.refresh(account)
            assert position.entry_fee == pytest.approx(0.10)
            assert position.entry_fee_basis_known is True
            assert episode.total_fees == pytest.approx(0.10)
            assert episode.net_pnl == pytest.approx(-0.10)
            assert account.available == Decimal("999.900000")
            assert len((await db.execute(select(LedgerJournal))).scalars().all()) == 1

    asyncio.run(with_database(check))


def test_pending_add_on_filled_after_close_order_creation_keeps_closed_return_unverified():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                signal_id="entry-before-out-of-order-close",
                client_order_id="entry-before-out-of-order-close",
                side="buy", quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0.10"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            closing = _trade(
                signal_id="close-created-before-addon",
                client_order_id="close-created-before-addon",
                side="sell", quantity=1.5, requested_quantity=1.5,
                filled_quantity=0.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="OPEN",
            )
            add_on = _trade(
                signal_id="addon-created-after-close",
                client_order_id="addon-created-after-close",
                side="buy", quantity=0.5, requested_quantity=0.5,
                filled_quantity=0.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="OPEN",
            )
            db.add_all([entry, closing, add_on])
            await db.flush()
            assert add_on.id > closing.id

            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("1"), average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0.10"),
                entry_fee_basis_known=True,
            )
            entry_episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("1"), entry_price=100,
                gross_pnl=Decimal("0"), total_fees=Decimal("0.10"),
                net_pnl=Decimal("-0.10"), status="OPEN",
            )
            add_on_episode = TradeLearningEpisode(
                entry_trade_id=add_on.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("0"), entry_price=100,
                gross_pnl=Decimal("0"), total_fees=Decimal("0"),
                net_pnl=Decimal("0"), status="PENDING",
            )
            db.add_all([position, entry_episode, add_on_episode])
            await db.commit()

            # The close order received its database ID first, but the add-on
            # actually filled first and joined the entry position's fee basis.
            await execution._apply_fill_to_position(
                db, add_on, 0.5, 100.0,
                current_fill_fee=Decimal("0"),
                current_fill_fee_verified=False,
            )
            await db.flush()
            context = __import__("json").loads(add_on.reason or "{}")
            assert context["fee_basis_lifecycle_entry_trade_ids"] == [entry.id]
            assert position.entry_fee_basis_known is False

            # The closing fill then completes the lifecycle with an unresolved
            # close fee. Its later authoritative fee reconciliation must still
            # see the pending add-on despite the add-on's larger Trade.id.
            await execution._apply_fill_to_position(
                db, closing, 1.5, 110.0,
                current_fill_fee=Decimal("0"),
                current_fill_fee_verified=False,
            )
            await db.commit()

            outcome = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == entry.id,
                    StrategyOutcome.closing_trade_id == closing.id,
                    StrategyOutcome.lifecycle_status == "CLOSED",
                )
            )).scalar_one()
            assert outcome.fee_basis_complete is False

            close_delta, cumulative, quality, note = execution._prepare_live_fee(
                closing,
                {"fee": {"currency": "USDT", "cost": "0.02"}, "_atlas_fee_history_complete": True},
                1.5,
                110.0,
            )
            assert close_delta == Decimal("0.020000")
            assert quality == "exact"
            await execution._apply_reconciled_live_fee_basis(
                db, closing, close_delta
            )
            await db.commit()
            await db.refresh(outcome)

            assert outcome.fee_basis_complete is False
            assert outcome.net_pnl is None
            assert outcome.net_return_bps is None
            assert closing.fee_reconciliation_pending is False
            assert add_on.fee_reconciliation_pending is True

    asyncio.run(with_database(check))



def test_recovered_add_on_fee_uses_lifecycle_anchor_when_order_id_precedes_entry():
    async def check(sessions):
        async with sessions() as db:
            # This add-on order was submitted first, but the entry order filled
            # first and established the open position. IDs therefore run opposite
            # to the order in which fills joined the position.
            add_on = _trade(
                signal_id="early-created-late-filled-addon",
                client_order_id="early-created-late-filled-addon",
                side="buy", quantity=0.5, requested_quantity=0.5,
                filled_quantity=0.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="OPEN",
            )
            entry = _trade(
                signal_id="later-created-earlier-filled-entry",
                client_order_id="later-created-earlier-filled-entry",
                side="buy", quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0.10"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            db.add_all([add_on, entry])
            await db.flush()
            assert add_on.id < entry.id
            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("1"), average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0.10"),
                entry_fee_basis_known=True,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("1"), entry_price=100,
                gross_pnl=Decimal("0"), total_fees=Decimal("0.10"),
                net_pnl=Decimal("-0.10"), status="OPEN",
            )
            db.add_all([position, episode])
            await db.commit()

            await execution._apply_fill_to_position(
                db, add_on, 0.5, 100.0,
                current_fill_fee=Decimal("0"),
                current_fill_fee_verified=False,
            )
            context = __import__("json").loads(add_on.reason or "{}")
            assert context["fee_basis_lifecycle_entry_trade_ids"] == [entry.id]
            assert position.entry_fee_basis_known is False
            await db.commit()

            delta, cumulative, quality, note = execution._prepare_live_fee(
                add_on,
                {"fee": {"currency": "USDT", "cost": "0.05"}, "_atlas_fee_history_complete": True},
                0.5,
                100.0,
            )
            assert delta == Decimal("0.050000")
            assert quality == "exact"
            await execution._apply_reconciled_live_fee_basis(db, add_on, delta)
            await db.commit()
            await db.refresh(position)
            await db.refresh(episode)

            assert add_on.fee_reconciliation_pending is False
            assert position.entry_fee == pytest.approx(0.15)
            assert position.entry_fee_basis_known is True
            assert episode.total_fees == pytest.approx(0.15)
            assert episode.net_pnl == pytest.approx(-0.15)

    asyncio.run(with_database(check))


def test_pending_order_anchored_to_new_lifecycle_does_not_invalidate_old_closed_return():
    async def check(sessions):
        async with sessions() as db:
            old_entry = _trade(
                signal_id="old-lifecycle-entry-before-new-order",
                client_order_id="old-lifecycle-entry-before-new-order",
                side="buy", quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0.10"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            new_entry = _trade(
                signal_id="new-lifecycle-order-created-before-old-close",
                client_order_id="new-lifecycle-order-created-before-old-close",
                side="buy", quantity=0.5, requested_quantity=0.5,
                filled_quantity=0.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="OPEN",
            )
            old_close = _trade(
                signal_id="old-lifecycle-close-created-after-new-order",
                client_order_id="old-lifecycle-close-created-after-new-order",
                side="sell", quantity=1.0, requested_quantity=1.0,
                filled_quantity=0.0, fee=Decimal("0"),
                fee_reconciliation_pending=True, status="OPEN",
            )
            db.add_all([old_entry, new_entry, old_close])
            await db.flush()
            assert old_entry.id < new_entry.id < old_close.id

            position = Position(
                customer_id=1, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("1"), average_entry_price=100,
                entry_trade_id=old_entry.id, entry_fee=Decimal("0.10"),
                entry_fee_basis_known=True,
            )
            old_episode = TradeLearningEpisode(
                entry_trade_id=old_entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("1"), entry_price=100,
                gross_pnl=Decimal("10"), total_fees=Decimal("0.10"),
                net_pnl=Decimal("9.90"), status="OPEN",
            )
            new_episode = TradeLearningEpisode(
                entry_trade_id=new_entry.id, customer_id=1,
                exchange="binance", symbol="BTC/USDT", side="buy",
                entry_quantity=Decimal("0"), entry_price=100,
                gross_pnl=Decimal("0"), total_fees=Decimal("0"),
                net_pnl=Decimal("0"), status="PENDING",
            )
            db.add_all([position, old_episode, new_episode])
            await db.commit()

            # The old close fills first and flattens the original lifecycle.
            await execution._apply_fill_to_position(
                db, old_close, 1.0, 110.0,
                current_fill_fee=Decimal("0"),
                current_fill_fee_verified=False,
            )
            await db.flush()
            old_outcome = (await db.execute(
                select(StrategyOutcome).where(
                    StrategyOutcome.trade_id == old_entry.id,
                    StrategyOutcome.closing_trade_id == old_close.id,
                    StrategyOutcome.lifecycle_status == "CLOSED",
                )
            )).scalar_one()
            assert old_outcome.fee_basis_complete is False

            # The new order was created before the close, but fills only after
            # the old lifecycle ended. It must anchor to itself, not the old entry.
            await execution._apply_fill_to_position(
                db, new_entry, 0.5, 120.0,
                current_fill_fee=Decimal("0"),
                current_fill_fee_verified=False,
            )
            new_context = __import__("json").loads(new_entry.reason or "{}")
            assert new_context["fee_basis_lifecycle_entry_trade_ids"] == [new_entry.id]
            await db.commit()

            delta, cumulative, quality, note = execution._prepare_live_fee(
                old_close,
                {"fee": {"currency": "USDT", "cost": "0.02"}, "_atlas_fee_history_complete": True},
                1.0,
                110.0,
            )
            assert delta == Decimal("0.020000")
            assert quality == "exact"
            await execution._apply_reconciled_live_fee_basis(
                db, old_close, delta
            )
            await db.commit()
            await db.refresh(old_outcome)

            # The pending fee belongs to the new entry, not the already-closed
            # lifecycle. Its unresolved state must not erase the old verified return.
            assert new_entry.fee_reconciliation_pending is True
            assert old_close.fee_reconciliation_pending is False
            assert old_outcome.fee_basis_complete is True
            assert old_outcome.net_pnl == pytest.approx(9.88)
            # Returns are basis points on closing notional: 9.88 / 110.00 * 10,000.
            assert old_outcome.net_return_bps == pytest.approx(9.88 / 110.0 * 10_000)

    asyncio.run(with_database(check))


def test_zero_fee_authoritative_snapshot_restores_open_position_basis():
    async def check(sessions):
        async with sessions() as db:
            trade = _trade(
                customer_id=None,
                filled_quantity=0,
                remaining_quantity=0.2,
                requested_quantity=0.2,
                quantity=0.2,
                status="OPEN",
                fee=0,
                fee_reconciliation_pending=False,
            )
            db.add(trade)
            await db.flush()

            await execution._apply_broker_snapshot(
                db,
                trade,
                {
                    "id": "zero-fee-order",
                    "status": "open",
                    "filled": 0.1,
                    "remaining": 0.1,
                    "average": 100,
                    "fee": {"cost": "0"},
                },
            )
            await db.commit()
            assert trade.fee_reconciliation_pending is True
            position = (await db.execute(select(Position))).scalar_one()
            assert position.entry_fee_basis_known is False

            await execution._apply_broker_snapshot(
                db,
                trade,
                {
                    "id": "zero-fee-order",
                    "status": "closed",
                    "filled": 0.2,
                    "remaining": 0,
                    "average": 100,
                    "fee": {"currency": "USDT", "cost": "0"},
                    "_atlas_fee_history_complete": True,
                },
            )
            await db.commit()
            await db.refresh(position)
            await db.refresh(trade)

            assert trade.fee_reconciliation_pending is False
            assert trade.fee == Decimal("0")
            assert position.entry_fee == Decimal("0")
            assert position.entry_fee_basis_known is True

    asyncio.run(with_database(check))


def test_unfilled_legacy_pending_order_does_not_quarantine_a_position():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="known-entry", client_order_id="known-entry",
                filled_quantity=1.0, fee_reconciliation_pending=False, status="FILLED",
            )
            close_order = _trade(
                customer_id=None, signal_id="known-close", client_order_id="known-close",
                side="sell", filled_quantity=0.0, fee_reconciliation_pending=False,
                status="OPEN",
            )
            unfilled = _trade(
                customer_id=None, signal_id="later-unfilled", client_order_id="later-unfilled",
                filled_quantity=0.0, fee_reconciliation_pending=True, status="OPEN",
            )
            db.add_all([entry, close_order, unfilled])
            await db.flush()
            assert entry.id < close_order.id < unfilled.id

            pending = await execution._position_has_pending_fee_order(
                db, entry, exclude_trade_id=close_order.id
            )
            assert pending is False

            # A genuinely filled legacy add-on still conservatively quarantines
            # the entry lifecycle when it has no explicit anchor metadata.
            filled_add_on = _trade(
                customer_id=None, signal_id="legacy-filled-addon",
                client_order_id="legacy-filled-addon", filled_quantity=0.1,
                fee_reconciliation_pending=True, status="PARTIAL",
            )
            db.add(filled_add_on)
            await db.flush()
            pending_filled = await execution._position_has_pending_fee_order(
                db, entry, exclude_trade_id=close_order.id
            )
            assert pending_filled is True

    asyncio.run(with_database(check))


def test_filled_pending_add_on_anchor_survives_zero_fill_snapshot():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="zeroed-entry", client_order_id="zeroed-entry",
                side="buy", quantity=1.0, requested_quantity=1.0,
                filled_quantity=1.0, fee=Decimal("0.01"),
                fee_reconciliation_pending=False, status="FILLED",
            )
            close_order = _trade(
                customer_id=None, signal_id="zeroed-close", client_order_id="zeroed-close",
                side="sell", quantity=1.0, requested_quantity=1.0,
                filled_quantity=0.0, fee_reconciliation_pending=False, status="OPEN",
            )
            filled_add_on = _trade(
                customer_id=None, signal_id="zeroed-addon", client_order_id="zeroed-addon",
                side="buy", quantity=0.5, requested_quantity=0.5,
                filled_quantity=0.0, fee_reconciliation_pending=True, status="OPEN",
                reason='{"fee_basis_lifecycle_entry_trade_ids":[]}',
            )
            db.add_all([entry, close_order, filled_add_on])
            await db.flush()
            # The add-on joined the lifecycle before a later broker poll reported
            # filled=0. Its persisted lifecycle anchor is the durable fill evidence.
            filled_add_on.reason = json.dumps({
                "fee_basis_lifecycle_entry_trade_ids": [entry.id]
            })

            pending = await execution._position_has_pending_fee_order(
                db, entry, exclude_trade_id=close_order.id
            )
            assert pending is True

    asyncio.run(with_database(check))


def test_unfilled_zero_quantity_without_lifecycle_anchor_stays_ignored():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="valid-entry-no-addon",
                client_order_id="valid-entry-no-addon", side="buy",
                filled_quantity=1.0, fee_reconciliation_pending=False,
                status="FILLED",
            )
            close_order = _trade(
                customer_id=None, signal_id="valid-close-no-addon",
                client_order_id="valid-close-no-addon", side="sell",
                filled_quantity=0.0, fee_reconciliation_pending=False,
                status="OPEN",
            )
            unfilled = _trade(
                customer_id=None, signal_id="never-filled-addon",
                client_order_id="never-filled-addon", side="buy",
                filled_quantity=0.0, fee_reconciliation_pending=True,
                status="OPEN", reason="{}",
            )
            db.add_all([entry, close_order, unfilled])
            await db.flush()

            pending = await execution._position_has_pending_fee_order(
                db, entry, exclude_trade_id=close_order.id
            )
            assert pending is False

    asyncio.run(with_database(check))


def test_zero_filled_snapshot_does_not_hide_anchored_pending_order_from_outcome_reconciliation():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="outcome-anchor-entry",
                client_order_id="outcome-anchor-entry", side="buy",
                quantity=1, requested_quantity=1, filled_quantity=1,
                fee=Decimal("0.01"), status="FILLED",
                fee_reconciliation_pending=False,
            )
            closing = _trade(
                customer_id=None, signal_id="outcome-anchor-close",
                client_order_id="outcome-anchor-close", side="sell",
                quantity=1, requested_quantity=1, filled_quantity=1,
                fee=Decimal("0.02"), status="FILLED",
                fee_reconciliation_pending=False,
            )
            add_on = _trade(
                customer_id=None, signal_id="outcome-anchor-addon",
                client_order_id="outcome-anchor-addon", side="buy",
                quantity=0.5, requested_quantity=0.5, filled_quantity=0,
                fee=0, status="OPEN", fee_reconciliation_pending=True,
            )
            db.add_all([entry, closing, add_on])
            await db.flush()
            add_on.reason = json.dumps({
                "fee_basis_lifecycle_entry_trade_ids": [entry.id]
            })
            outcome = StrategyOutcome(
                trade_id=entry.id,
                closing_trade_id=closing.id,
                customer_id=None,
                strategy="fee-basis-regression",
                regime="UNKNOWN",
                asset="crypto",
                symbol="BTC/USDT",
                side="buy",
                realized_pnl=Decimal("1"),
                fee=Decimal("0.03"),
                return_bps=100.0,
                net_pnl=Decimal("0.97"),
                net_return_bps=9700.0,
                closing_quantity=Decimal("1"),
                closing_notional=Decimal("100"),
                fee_basis_complete=False,
                lifecycle_status="CLOSED",
                sequence=1,
                metadata_json=json.dumps({
                    "allocated_entry_fee": "0.01",
                    "closing_fee": "0.02",
                    "entry_fee_order_verified": True,
                    "closing_fee_order_verified": False,
                    "fee_basis_complete": False,
                }),
            )
            db.add(outcome)
            await db.flush()

            # The latest zero-filled order snapshot has overwritten its mutable
            # filled_quantity. The persisted lifecycle anchor proves it did fill
            # into this position and its unresolved fee must keep returns blocked.
            assert add_on.filled_quantity == 0
            await execution._apply_reconciled_live_fee_basis(
                db, closing, Decimal("0")
            )
            await db.commit()
            await db.refresh(outcome)

            assert add_on.fee_reconciliation_pending is True
            assert outcome.fee_basis_complete is False
            assert outcome.net_pnl is None
            assert outcome.net_return_bps is None
            assert json.loads(outcome.metadata_json)["closing_fee_order_verified"] is True

    asyncio.run(with_database(check))


def test_terminal_fee_reconciliation_is_bounded_fair_and_keeps_active_orders_eligible(
    monkeypatch,
):
    from datetime import datetime, timedelta, timezone

    batch_size = execution.TERMINAL_FEE_RECONCILIATION_BATCH_SIZE
    pending_count = batch_size + 5
    calls = []

    class FailingBroker:
        def fetch_order(self, broker_order_id, symbol):
            calls.append(broker_order_id)
            raise RuntimeError("temporary broker lookup failure")

    broker = FailingBroker()

    async def fake_audit(*args, **kwargs):
        return None

    async def check(sessions):
        now = datetime.now(timezone.utc)
        async with sessions() as db:
            pending = []
            for index in range(pending_count):
                pending.append(
                    _trade(
                        customer_id=None,
                        signal_id=f"terminal-fee-{index}",
                        client_order_id=f"terminal-fee-client-{index}",
                        broker_order_id=f"terminal-fee-order-{index}",
                        quantity=1.0,
                        requested_quantity=1.0,
                        filled_quantity=1.0,
                        remaining_quantity=0.0,
                        status="FILLED",
                        fee=Decimal("0"),
                        fee_reconciliation_pending=True,
                        updated_at=now - timedelta(seconds=pending_count - index),
                    )
                )
            active = _trade(
                customer_id=None,
                signal_id="active-fee-order",
                client_order_id="active-fee-client",
                broker_order_id="active-fee-order",
                quantity=0.2,
                requested_quantity=0.2,
                filled_quantity=0.1,
                remaining_quantity=0.1,
                status="OPEN",
                fee=Decimal("0"),
                fee_reconciliation_pending=True,
                updated_at=now - timedelta(days=1),
            )
            db.add_all([*pending, active])
            await db.commit()
            pending_order_ids = {
                f"terminal-fee-order-{index}" for index in range(pending_count)
            }
            active_order_id = "active-fee-order"

        monkeypatch.setattr(execution, "SessionLocal", sessions)
        monkeypatch.setattr(execution.Broker, "get", lambda _cfg: broker)
        monkeypatch.setattr(execution, "audit", fake_audit)
        monkeypatch.setattr(settings, "paper_trading", True)
        monkeypatch.setattr(settings, "live_trading_enabled", False)

        await execution.reconcile("binance")
        first_cycle = set(calls)
        assert active_order_id in first_cycle
        assert len(first_cycle & pending_order_ids) == batch_size
        assert len(first_cycle) == batch_size + 1

        calls.clear()
        await execution.reconcile("binance")
        second_cycle = set(calls)
        assert active_order_id in second_cycle
        assert len(second_cycle) == batch_size + 1
        # Failed attempts advance the FIFO retry timestamp, so the remaining
        # five terminal orders are reached on the next cycle rather than being
        # starved by the first batch.
        assert pending_order_ids <= first_cycle | second_cycle

    asyncio.run(with_database(check))



def test_reused_entry_order_fee_true_up_is_scoped_to_current_position_lifecycle():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="reused-entry-across-lifecycles",
                client_order_id="reused-entry-across-lifecycles", side="buy",
                quantity=1.5, requested_quantity=1.5, filled_quantity=1.5,
                fee=Decimal("0"), fee_reconciliation_pending=True,
                status="PARTIAL",
            )
            prior_close = _trade(
                customer_id=None, signal_id="prior-lifecycle-close-true-up",
                client_order_id="prior-lifecycle-close-true-up", side="sell",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            db.add_all([entry, prior_close])
            await db.flush()

            prior_outcome = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=prior_close.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("10"), fee=Decimal("0.02"),
                return_bps=1000.0, net_pnl=None, net_return_bps=None,
                closing_quantity=Decimal("1.0"), closing_notional=Decimal("100"),
                fee_basis_complete=False, lifecycle_status="CLOSED", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0","closing_fee":"0.02",'
                    '"entry_fee_order_verified":false,'
                    '"closing_fee_order_verified":true,"fee_basis_complete":false}'
                ),
            )
            position = Position(
                customer_id=None, exchange="binance", symbol="BTC/USDT",
                quantity=Decimal("0.5"), average_entry_price=100,
                entry_trade_id=entry.id, entry_fee=Decimal("0"),
                entry_fee_basis_known=False,
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=Decimal("0.5"),
                entry_price=100, gross_pnl=Decimal("5"),
                total_fees=Decimal("0"), net_pnl=Decimal("5"), status="OPEN",
            )
            db.add_all([prior_outcome, position, episode])
            await db.commit()

            await execution._apply_reconciled_live_fee_basis(
                db, entry, Decimal("0.15")
            )
            await db.commit()
            await db.refresh(prior_outcome)
            await db.refresh(position)

            metadata = __import__("json").loads(prior_outcome.metadata_json or "{}")
            assert Decimal(metadata["allocated_entry_fee"]) == Decimal("0.10")
            assert Decimal(str(position.entry_fee)) == Decimal("0.05")
            assert prior_outcome.fee_basis_complete is False

    asyncio.run(with_database(check))


def test_broker_snapshot_reconciles_verified_fee_increase_without_new_fill():
    async def check(sessions):
        async with sessions() as db:
            entry = _trade(
                customer_id=None, signal_id="verified-entry-fee-increase",
                client_order_id="verified-entry-fee-increase", side="buy",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.10"), fee_reconciliation_pending=True,
                status="FILLED",
            )
            closing = _trade(
                customer_id=None, signal_id="verified-entry-fee-increase-close",
                client_order_id="verified-entry-fee-increase-close", side="sell",
                quantity=1.0, requested_quantity=1.0, filled_quantity=1.0,
                fee=Decimal("0.02"), fee_reconciliation_pending=False,
                status="FILLED",
            )
            db.add_all([entry, closing])
            await db.flush()

            outcome = StrategyOutcome(
                trade_id=entry.id, closing_trade_id=closing.id,
                customer_id=None, strategy="test", regime="UNKNOWN",
                asset="crypto", symbol="BTC/USDT", side="buy",
                realized_pnl=Decimal("10"), fee=Decimal("0.12"),
                return_bps=1000.0, net_pnl=Decimal("9.88"),
                net_return_bps=988.0, closing_quantity=Decimal("1.0"),
                closing_notional=Decimal("100"), fee_basis_complete=True,
                lifecycle_status="CLOSED", sequence=1,
                metadata_json=(
                    '{"allocated_entry_fee":"0.10","closing_fee":"0.02",'
                    '"entry_fee_order_verified":true,'
                    '"closing_fee_order_verified":true,"fee_basis_complete":true}'
                ),
            )
            episode = TradeLearningEpisode(
                entry_trade_id=entry.id, customer_id=None, exchange="binance",
                symbol="BTC/USDT", side="buy", entry_quantity=Decimal("1.0"),
                entry_price=100, gross_pnl=Decimal("10"),
                total_fees=Decimal("0.12"), net_pnl=Decimal("9.88"),
                status="COMPLETED",
            )
            db.add_all([outcome, episode])
            await db.commit()

            await execution._apply_broker_snapshot(
                db,
                entry,
                {
                    "status": "open",
                    "filled": 1.0,
                    "remaining": 0.0,
                    "average": 100.0,
                    "fee": {"currency": "USDT", "cost": "0.15"},
                    "_atlas_fee_history_complete": True,
                },
                verified_trade_history_fee=True,
            )
            await db.commit()
            await db.refresh(outcome)
            await db.refresh(episode)

            metadata = __import__("json").loads(outcome.metadata_json or "{}")
            assert Decimal(metadata["allocated_entry_fee"]) == Decimal("0.15")
            assert Decimal(metadata["closing_fee"]) == Decimal("0.02")
            assert Decimal(str(outcome.fee)) == Decimal("0.17")
            assert Decimal(str(outcome.net_pnl)) == Decimal("9.83")
            assert Decimal(str(episode.total_fees)) == Decimal("0.17")
            assert Decimal(str(episode.net_pnl)) == Decimal("9.83")
            assert Decimal(str(entry.fee)) == Decimal("0.15")
            assert entry.fee_reconciliation_pending is False
            assert entry.status == "FILLED"
            assert Decimal(str(entry.filled_quantity)) == Decimal("1.0")

    asyncio.run(with_database(check))


def test_trade_history_fee_requires_complete_order_matched_fills_in_one_currency():
    order = {"id": "broker-42", "filled": "0.3", "symbol": "BTC/USDT"}
    history = [
        {
            "id": "fill-1",
            "order": "broker-42",
            "amount": "0.1",
            "fee": {"cost": "0.02", "currency": "USDT"},
        },
        {
            "id": "fill-2",
            "info": {"orderId": "broker-42", "qty": "0.2"},
            "fee": {"cost": "0.04", "currency": "USDT"},
        },
        {
            "id": "other-order-fill",
            "order": "broker-99",
            "amount": "9",
            "fee": {"cost": "5", "currency": "USDT"},
        },
    ]

    enriched = execution._merge_authoritative_trade_history_fee(
        order, history, expected_order_id="broker-42"
    )
    assert enriched is not None
    assert enriched["fees"] == [{"cost": "0.06", "currency": "USDT"}]
    assert "fee" not in enriched

    incomplete = execution._merge_authoritative_trade_history_fee(
        order, history[:1], expected_order_id="broker-42"
    )
    assert incomplete is None

    mixed_currency = execution._merge_authoritative_trade_history_fee(
        order,
        [
            history[0],
            {
                **history[1],
                "fee": {"cost": "0.04", "currency": "BNB"},
            },
        ],
        expected_order_id="broker-42",
    )
    assert mixed_currency is None


def test_unidentified_trade_history_fill_cannot_be_marked_complete():
    from types import SimpleNamespace

    order = {"id": "missing-fill-id-order", "filled": "0.3", "symbol": "BTC/USDT"}
    history = [{
        "order": "missing-fill-id-order",
        "amount": "0.3",
        "fee": {"cost": "0.06", "currency": "USDT"},
    }]

    assert execution._merge_authoritative_trade_history_fee(
        order, history, expected_order_id="missing-fill-id-order"
    ) is None

    class FakeBroker:
        cfg = SimpleNamespace(exchange_id="bybit")

        def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
            return history

    result = asyncio.run(
        execution._order_with_verified_trade_history_fee(
            FakeBroker(),
            order,
            symbol="BTC/USDT",
            expected_order_id="missing-fill-id-order",
            stored_filled_quantity="0.3",
            page_limit=100,
            max_pages=2,
        )
    )
    assert result is order
    assert "_atlas_fee_history_complete" not in result


def test_trade_history_base_fees_are_valued_at_each_fill_price():
    order = {"id": "broker-77", "filled": "0.3", "symbol": "BTC/USDT"}
    history = [
        {
            "id": "fill-a",
            "order": "broker-77",
            "amount": "0.1",
            "price": "100",
            "fee": {"cost": "0.001", "currency": "BTC"},
        },
        {
            "id": "fill-b",
            "order": "broker-77",
            "amount": "0.2",
            "price": "200",
            "fee": {"cost": "0.001", "currency": "BTC"},
        },
    ]

    enriched = execution._merge_authoritative_trade_history_fee(
        order, history, expected_order_id="broker-77", symbol="BTC/USDT"
    )
    assert enriched is not None
    # 0.001 BTC at 100 plus 0.001 BTC at 200 is 0.3 USDT.
    assert enriched["fees"] == [{"cost": "0.300", "currency": "USDT"}]

    missing_price = execution._merge_authoritative_trade_history_fee(
        order,
        [{k: v for k, v in history[0].items() if k != "price"}, history[1]],
        expected_order_id="broker-77",
        symbol="BTC/USDT",
    )
    assert missing_price is None


def test_fee_history_pages_from_order_time_until_full_order_quantity_is_covered():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    calls = []

    class FakeBroker:
        cfg = SimpleNamespace(exchange_id="bybit")

        def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
            calls.append((symbol, since, limit, params))
            if len(calls) == 1:
                return [
                    {
                        "id": "old-order-fill-1",
                        "order": "old-order",
                        "timestamp": 100_000,
                        "amount": "0.1",
                        "fee": {"cost": "0.02", "currency": "USDT"},
                    },
                    {
                        "id": "other-order-fill",
                        "order": "different-order",
                        "timestamp": 101_000,
                        "amount": "0.5",
                        "fee": {"cost": "9", "currency": "USDT"},
                    },
                ]
            return [
                {
                    "id": "old-order-fill-2",
                    "order": "old-order",
                    "timestamp": 102_000,
                    "amount": "0.2",
                    "fee": {"cost": "0.04", "currency": "USDT"},
                }
            ]

    async def run():
        result = await execution._order_with_verified_trade_history_fee(
            FakeBroker(),
            {"id": "old-order", "timestamp": 100_000, "filled": "0.3"},
            symbol="BTC/USDT",
            expected_order_id="old-order",
            stored_filled_quantity="0.3",
            created_at=datetime.fromtimestamp(90, tz=timezone.utc),
            page_limit=2,
            max_pages=3,
        )
        assert result["fees"] == [{"cost": "0.06", "currency": "USDT"}]
        assert len(calls) == 2
        assert calls[0] == ("BTC/USDT", 40_000, 2, {})
        assert calls[1] == ("BTC/USDT", 101_000, 2, {})

    asyncio.run(run())


def test_fee_history_uses_binance_trade_id_cursor_for_same_millisecond_pages():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    calls = []
    pages = [
        [
            {"id": "1001", "order": "same-ms-order", "timestamp": 100_000,
             "amount": "0.1", "fee": {"cost": "0.01", "currency": "USDT"}},
            {"id": "1002", "order": "same-ms-order", "timestamp": 100_000,
             "amount": "0.1", "fee": {"cost": "0.01", "currency": "USDT"}},
        ],
        [
            {"id": "1003", "order": "same-ms-order", "timestamp": 100_000,
             "amount": "0.1", "fee": {"cost": "0.01", "currency": "USDT"}},
            {"id": "1004", "order": "same-ms-order", "timestamp": 100_000,
             "amount": "0.1", "fee": {"cost": "0.01", "currency": "USDT"}},
        ],
    ]

    class FakeBroker:
        cfg = SimpleNamespace(exchange_id="binance")

        def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
            calls.append((symbol, since, limit, params))
            return pages.pop(0) if pages else []

    result = asyncio.run(
        execution._order_with_verified_trade_history_fee(
            FakeBroker(),
            {"id": "same-ms-order", "timestamp": 100_000, "filled": "0.4"},
            symbol="BTC/USDT",
            expected_order_id="same-ms-order",
            stored_filled_quantity="0.4",
            created_at=datetime.fromtimestamp(90, tz=timezone.utc),
            page_limit=2,
            max_pages=3,
        )
    )

    assert result["fees"] == [{"cost": "0.04", "currency": "USDT"}]
    assert len(calls) == 2
    assert calls[0] == ("BTC/USDT", None, 2, {"orderId": "same-ms-order"})
    assert calls[1] == (
        "BTC/USDT", None, 2,
        {"orderId": "same-ms-order", "fromId": "1003"},
    )



def test_binance_order_filter_falls_back_to_time_history_without_mixed_filters():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    calls = []

    class FakeBroker:
        cfg = SimpleNamespace(exchange_id="binance")

        def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
            calls.append((symbol, since, limit, params))
            if params == {"orderId": "fallback-order"}:
                raise RuntimeError("adapter does not support orderId filter")
            return [{
                "id": "77",
                "order": "fallback-order",
                "timestamp": 100_000,
                "amount": "0.2",
                "fee": {"cost": "0.03", "currency": "USDT"},
            }]

    result = asyncio.run(
        execution._order_with_verified_trade_history_fee(
            FakeBroker(),
            {"id": "fallback-order", "timestamp": 100_000, "filled": "0.2"},
            symbol="BTC/USDT",
            expected_order_id="fallback-order",
            stored_filled_quantity="0.2",
            created_at=datetime.fromtimestamp(90, tz=timezone.utc),
            page_limit=2,
            max_pages=3,
        )
    )

    assert result["fees"] == [{"cost": "0.03", "currency": "USDT"}]
    assert calls == [
        ("BTC/USDT", None, 2, {"orderId": "fallback-order"}),
        ("BTC/USDT", 40_000, 2, {}),
    ]


def test_terminal_trade_rejects_stale_snapshot_but_accepts_verified_fee_history():
    async def check(sessions):
        async with sessions() as db:
            trade = _trade(
                customer_id=None,
                status="FILLED",
                filled_quantity=Decimal("0.2"),
                remaining_quantity=Decimal("0"),
                requested_quantity=Decimal("0.2"),
                quantity=Decimal("0.2"),
                average_fill_price=Decimal("100"),
                fee=Decimal("0"),
                fee_reconciliation_pending=True,
            )
            db.add(trade)
            await db.flush()
            position = Position(
                customer_id=None,
                exchange="binance",
                symbol="BTC/USDT",
                quantity=Decimal("0.2"),
                average_entry_price=Decimal("100"),
                entry_trade_id=trade.id,
                entry_fee=Decimal("0"),
                entry_fee_basis_known=False,
            )
            db.add(position)
            await db.flush()

            stale_order = {
                "id": "terminal-order",
                "status": "open",
                "filled": "0.1",
                "remaining": "0.1",
                "average": "100",
                "fee": {"currency": "USDT", "cost": "0.02"},
            }
            await execution._apply_broker_snapshot(db, trade, stale_order)
            await db.commit()
            await db.refresh(trade)

            assert trade.status == "FILLED"
            assert Decimal(str(trade.filled_quantity)) == Decimal("0.2")
            assert Decimal(str(trade.fee)) == Decimal("0")
            assert trade.fee_reconciliation_pending is True

            class FakeBroker:
                cfg = SimpleNamespace(exchange_id="binance")

                def fetch_my_trades(self, symbol, since=None, limit=None, params=None):
                    assert since is None
                    assert params == {"orderId": "terminal-order"}
                    return [
                        {
                            "id": "1001",
                            "order": "terminal-order",
                            "amount": "0.1",
                            "fee": {"cost": "0.02", "currency": "USDT"},
                        },
                        {
                            "id": "1002",
                            "order": "terminal-order",
                            "amount": "0.1",
                            "fee": {"cost": "0.02", "currency": "USDT"},
                        },
                    ]

            verified_order = await execution._order_with_verified_trade_history_fee(
                FakeBroker(),
                stale_order,
                symbol="BTC/USDT",
                expected_order_id="terminal-order",
                stored_filled_quantity="0.2",
                page_limit=10,
                max_pages=2,
            )
            assert verified_order is not stale_order
            assert verified_order["fees"] == [
                {"cost": "0.04", "currency": "USDT"}
            ]

            await execution._apply_broker_snapshot(
                db,
                trade,
                verified_order,
                verified_trade_history_fee=True,
            )
            await db.commit()
            await db.refresh(trade)

            assert trade.status == "FILLED"
            assert Decimal(str(trade.filled_quantity)) == Decimal("0.2")
            assert Decimal(str(trade.fee)) == Decimal("0.04")
            assert trade.fee_reconciliation_pending is False
            assert Decimal(str(position.entry_fee)) == Decimal("0.04")
            assert position.entry_fee_basis_known is True

    asyncio.run(with_database(check))


def test_verified_order_snapshot_cannot_clear_prior_unknown_fee_without_full_history():
    trade = _trade(fee=Decimal("0"), fee_reconciliation_pending=True)

    delta, cumulative, quality, note = execution._prepare_live_fee(
        trade,
        {"fee": {"cost": "0.02", "currency": "USDT"}, "id": "order-1"},
        0.2,
        60000,
    )

    assert delta == 0
    assert cumulative == Decimal("0")
    assert quality == UNVERIFIED
    assert "complete broker trade history" in note
    assert trade.fee_reconciliation_pending is True
    provenance = json.loads(trade.fee_reconciliation_provenance_json)
    assert provenance["status"] == "PENDING"
    assert provenance["unresolved_observations"][0]["fee_entries"] == [
        {"currency": "USDT", "cost": "0.02"}
    ]


def test_complete_trade_history_is_required_to_resolve_fee_provenance():
    trade = _trade(fee=Decimal("0"), fee_reconciliation_pending=True)

    delta, cumulative, quality, _note = execution._prepare_live_fee(
        trade,
        {
            "fee": {"cost": "0.02", "currency": "USDT"},
            "_atlas_fee_history_complete": True,
            "id": "order-1",
        },
        0.2,
        60000,
    )

    assert delta == Decimal("0.02")
    assert cumulative == Decimal("0.02")
    assert fee_quality_is_verified(quality)
    assert trade.fee_reconciliation_pending is False
    provenance = json.loads(trade.fee_reconciliation_provenance_json)
    assert provenance["status"] == "RESOLVED"
    assert provenance["resolution"]["source"] == "complete_broker_trade_history"


def test_verified_zero_fee_snapshot_reconciles_unchanged_fill(monkeypatch):
    calls = []

    async def capture(_db, trade, fee, *, include_verified_components):
        calls.append((trade, fee, include_verified_components))

    monkeypatch.setattr(execution, "_apply_reconciled_live_fee_basis", capture)
    trade = _trade(
        filled_quantity=0.2,
        requested_quantity=0.2,
        quantity=0.2,
        fee=Decimal("0"),
        status="FILLED",
    )

    asyncio.run(
        execution._apply_fill_to_position(
            object(),
            trade,
            0.2,
            60000,
            current_fill_fee=Decimal("0"),
            current_fill_fee_verified=True,
        )
    )

    assert len(calls) == 1
    assert calls[0][1:] == (Decimal("0"), True)
