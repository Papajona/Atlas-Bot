"""Native AI veto/composer hardening. Pure-Python: no network, no app settings."""
from datetime import datetime, timedelta, timezone

import pytest

from app.native_ai import (
    NativeAIError,
    NativeAIInputError,
    compose_strategy_spec,
    evaluate_native_trade_packet,
    native_ai_health_check,
)


def _good():
    return {
        "symbol": "BTC/USDT", "asset": "crypto", "exchange": "binance", "timeframe": "1h",
        "market_timestamp": datetime.now(timezone.utc).isoformat(),
        "trade_plan": {"side": "buy", "entry_price": 100.0, "stop_loss_price": 98.0, "take_profit_price": 104.0},
        "deterministic_rules": {"entry": "confirmed"},
        "price_context": {"latest_close": 100.0, "bars": 300, "spread_bps": 2.0, "max_spread_bps": 100.0},
        "data_quality": {"safe": True, "reasons": []},
        "adaptive_model": {"status": "OK"}, "ml_signal": {"signal": 0.4},
    }


def _reasons(mutate):
    packet = _good()
    mutate(packet)
    result = evaluate_native_trade_packet(packet)
    return result["safe"], result["reasons"]


def test_baseline_packet_is_safe():
    assert _reasons(lambda p: None) == (True, ["all_native_safety_checks_passed"])


def test_real_world_timestamp_formats_are_accepted():
    for stamp in ("2026-11-18T10:00:00.123456789+00:00", "2026-11-18 10:00:00+00:00",
                  "2026-11-18T10:00:00", "2026-11-18T10:00:00Z", 1763460000000, 1763460000):
        assert _reasons(lambda p, s=stamp: p.update(market_timestamp=s))[0] is True, stamp


def test_bad_timestamps_are_vetoed():
    assert "invalid_market_timestamp" in _reasons(lambda p: p.update(market_timestamp="banana"))[1]
    assert "market_timestamp_in_future" in _reasons(lambda p: p.update(market_timestamp="2999-01-01T00:00:00Z"))[1]


def test_daily_candle_future_timestamp_within_one_timeframe_is_vetoed():
    future = datetime.now(timezone.utc) + timedelta(hours=12)
    packet = _good()
    packet["timeframe"] = "1d"
    packet["market_timestamp"] = future.isoformat()
    result = evaluate_native_trade_packet(packet)
    assert result["safe"] is False
    assert "market_timestamp_in_future" in result["reasons"]


def test_spread_limit_can_only_be_tightened():
    assert "spread_exceeds_limit" in _reasons(lambda p: p["price_context"].update(spread_bps=150))[1]
    assert "spread_exceeds_limit" in _reasons(lambda p: p["price_context"].update(spread_bps=5000))[1]
    assert "spread_exceeds_limit" in _reasons(lambda p: p["price_context"].update(spread_bps=400, max_spread_bps=10_000))[1]

    def no_limit(p):
        p["price_context"].pop("max_spread_bps")
        p["price_context"]["spread_bps"] = 150

    assert _reasons(no_limit)[0] is True


def test_inconsistent_or_extreme_plans_are_vetoed():
    far = lambda p: p["trade_plan"].update(entry_price=140, stop_loss_price=137, take_profit_price=146)
    assert "entry_price_far_from_latest_close" in _reasons(far)[1]
    wide = lambda p: p["trade_plan"].update(stop_loss_price=40, take_profit_price=190)
    assert "stop_distance_extreme" in _reasons(wide)[1]
    tiny = lambda p: p["trade_plan"].update(stop_loss_price=99.99, take_profit_price=100.02)
    assert "stop_distance_not_above_spread" in _reasons(tiny)[1]


def test_booleans_and_empty_evidence_are_not_accepted():
    assert _reasons(lambda p: p["ml_signal"].update(signal=True))[0] is False
    assert _reasons(lambda p: p["trade_plan"].update(entry_price=True))[0] is False
    assert "deterministic_rules_missing" in _reasons(lambda p: p.update(deterministic_rules={}))[1]


def test_short_trade_still_passes():
    def short(p):
        p["trade_plan"].update(side="sell", entry_price=100, stop_loss_price=102, take_profit_price=96)
        p["ml_signal"].update(signal=-0.3)

    assert _reasons(short)[0] is True


def test_negated_direction_is_not_misread():
    assert compose_strategy_spec(prompt="do not short BTC, buy the dip on 1h", name="n")["direction"] == "LONG"
    assert compose_strategy_spec(prompt="Never go long BTC, short only on 1h", name="n")["direction"] == "SHORT"
    assert compose_strategy_spec(prompt="Do not go long BTC on 1h", name="n")["direction"] == "AUTO"
    assert compose_strategy_spec(prompt="Don’t short BTC, buy dips on 1h", name="n")["direction"] == "LONG"
    spec = compose_strategy_spec(prompt="never go long EUR/USD, avoid buying", name="n")
    assert any("Negated direction" in w for w in spec["validation_warnings"])
    assert any("AUTO" in w for w in spec["validation_warnings"])


def test_indicator_period_wording_is_not_a_direction():
    assert compose_strategy_spec(prompt="buy BTC when 20 ema crosses long ema", name="n")["direction"] == "LONG"


def test_symbol_must_be_clean():
    for ok in ("BTC/USDT", "BTC/USDT:USDT", "EUR_USD", "BTC-USD", "BTCUSDT"):
        assert compose_strategy_spec(prompt="BTC trend long", name="n", symbol=ok)["symbols"] == [ok]
    for bad in ("<script>alert(1)</script>", "BTC USDT", "a" * 81, "'; DROP TABLE x;--"):
        try:
            compose_strategy_spec(prompt="BTC trend long", name="n", symbol=bad)
        except NativeAIInputError:
            continue
        except NativeAIError as exc:
            raise AssertionError(f"invalid symbol raised an engine error instead of an input error: {exc}") from exc
        raise AssertionError(f"symbol accepted: {bad!r}")


def test_boolean_risk_cap_falls_back_to_default():
    assert compose_strategy_spec(prompt="BTC trend long", name="n", max_risk_per_trade=True)["risk_per_trade"] == 0.005


def test_health_check_exercises_pass_and_fail_paths():
    report = native_ai_health_check()
    assert report["status"] == "PASS" and report["network_calls"] == 0
    assert all(report["checks"].values())


def test_benchmark_dataset_loader_rejects_invalid_expected_label_domains(tmp_path):
    import json

    from scripts.eval_native_ai import _load_dataset

    invalid_expectations = [
        {"asset": "equity"},
        {"direction": "SIDEWAYS"},
        {"strategy_family": "SCALPING"},
        {"timeframes": [""]},
        {"timeframes": ["2h"]},
        {"timeframes": ["8h"]},
        {"timeframes": ["two hours"]},
        {"timeframes": [1]},
        {"timeframes": ["1h", "1h"]},
        {"risk_per_trade": True},
        {"risk_per_trade": 0.5},
        {"risk_per_trade": float("nan")},
        {"stop_loss_atr": 0},
        {"take_profit_rr": 11},
        {"risk_per_trade": 10 ** 400},
        {"stop_loss_atr": 10 ** 400},
        {"symbol": "BTC USDT"},
        {"sessions": [""]},
        {"sessions": ["ASIA"] * 9},
    ]
    for index, expectation in enumerate(invalid_expectations):
        path = tmp_path / f"invalid-{index}.json"
        path.write_text(json.dumps([{
            "id": f"case-{index}",
            "prompt": "BTC trend on 1h",
            "expect": expectation,
        }]), encoding="utf-8")
        with pytest.raises(ValueError, match="invalid|invalid.*labels|label"):
            _load_dataset(path)


def test_benchmark_dataset_loader_accepts_only_supported_timeframe_labels(tmp_path):
    import json

    from scripts.eval_native_ai import _load_dataset

    path = tmp_path / "valid-labels.json"
    path.write_text(json.dumps([{
        "id": "valid-case",
        "prompt": "BTC trend on 1h",
        "expect": {
            "asset": "crypto",
            "symbol": "BTC/USDT",
            "direction": "LONG",
            "strategy_family": "TREND",
            "timeframes": ["5m", "4h"],
            "risk_per_trade": 0.005,
            "stop_loss_atr": None,
            "take_profit_rr": 3,
            "sessions": ["LONDON", "NEW_YORK"],
        },
    }]), encoding="utf-8")
    cases, metadata, fingerprint = _load_dataset(path)
    assert len(cases) == 1
    assert metadata["dataset_type"] == "user_supplied_unverified"
    assert len(fingerprint) == 64
    assert cases[0]["expect"]["timeframes"] == ["5m", "4h"]


def test_benchmark_numeric_comparison_rejects_huge_values_without_overflow():
    from scripts.eval_native_ai import _close

    huge = 10 ** 400
    assert _close(0.005, 0.005)
    assert not _close(huge, 0.005)
    assert not _close(0.005, huge)


def test_benchmark_timeframe_validation_uses_the_application_contract():
    from app.strategy_ai import ALLOWED_TIMEFRAMES
    from scripts.eval_native_ai import _validate_expected_labels

    for timeframe in ALLOWED_TIMEFRAMES:
        _validate_expected_labels("supported", {"timeframes": [timeframe]})

    for timeframe in ("2h", "8h"):
        with pytest.raises(ValueError, match="timeframe"):
            _validate_expected_labels("unsupported", {"timeframes": [timeframe]})


def test_benchmark_loader_wraps_python_huge_integer_json_parse_limit(tmp_path):
    from scripts.eval_native_ai import _load_dataset

    path = tmp_path / "oversized-integer.json"
    huge_integer = "9" * 5000
    path.write_text(
        '[{"id":"case-1","prompt":"test","expect":{"risk_per_trade":'
        + huge_integer
        + "}}]",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Dataset must be valid UTF-8 JSON"):
        _load_dataset(path)


def test_benchmark_scoring_rejects_huge_integer_without_overflow():
    from scripts.eval_native_ai import _score_case

    checks, failures = _score_case(
        {"id": "huge-label", "expect": {"risk_per_trade": 10 ** 400}},
        {"risk_per_trade": 0.005},
        check_contract=False,
    )

    assert checks == [{"field": "risk_per_trade", "passed": False}]
    assert failures == ["field mismatch: risk_per_trade"]

def test_documented_benchmark_command_runs_from_repository_root_without_pythonpath():
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "scripts/eval_native_ai.py", "--json"],
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["network_calls"] == 0
    assert report["cases"] > 0
    assert report["dataset"]["source"] == "repository_fixture"

