"""Regression tests for fail-closed notional sizing in live execution."""

from math import inf, nan

import pytest

from execution.live_execution_engine import LiveExecutionEngine, OrderRequest


@pytest.mark.parametrize("price", [0, -1])
def test_risk_check_rejects_missing_or_nonpositive_reference_price(price):
    engine = LiveExecutionEngine()
    engine.set_account_balance(10_000)

    result = engine.check_risk(OrderRequest(
        symbol="BTC/USDT", side="buy", type="market", quantity=1_000,
        price=price,
    ))

    assert result.passed is False
    assert "A finite positive reference price is required for risk sizing" in result.reasons


@pytest.mark.parametrize(
    ("quantity", "price", "expected_reason"),
    [
        (1, nan, "A finite positive reference price is required for risk sizing"),
        (nan, 10, "Order quantity must be finite and positive"),
        (inf, 10, "Order quantity must be finite and positive"),
    ],
)
def test_risk_check_rejects_nonfinite_order_values(quantity, price, expected_reason):
    engine = LiveExecutionEngine()
    engine.set_account_balance(10_000)

    result = engine.check_risk(
        OrderRequest(
            symbol="BTC/USDT",
            side="buy",
            type="market",
            quantity=quantity,
            price=price,
        )
    )

    assert result.passed is False
    assert expected_reason in result.reasons


def test_risk_check_applies_position_cap_with_reference_price():
    engine = LiveExecutionEngine()
    engine.set_account_balance(10_000)

    result = engine.check_risk(OrderRequest(
        symbol="BTC/USDT", side="buy", type="market", quantity=2,
        price=1_000,
    ))

    assert result.passed is False
    assert any("Position size exceeds limit" in reason for reason in result.reasons)


def test_demo_position_gate_blocks_venue_submission():
    from autonomy.multi_venue_engine import MultiVenueEngine

    class Venue:
        def place_order(self, **kwargs):
            pytest.fail("venue submission must be blocked")

    engine = MultiVenueEngine.__new__(MultiVenueEngine)
    engine.venues = {"binance": Venue()}
    engine.can_open_position = lambda venue: (False, "venue position limit (5/5)")

    assert engine.place_order("binance", "BTCUSDT", "BUY", "MARKET", 0.01) is None
