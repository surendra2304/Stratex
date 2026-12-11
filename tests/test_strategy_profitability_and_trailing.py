"""
tests/test_strategy_profitability_and_trailing.py
Verifies:
1. (REMOVED post-cleanup 020ea57b: supertrend module deleted; the
   OBSERVE_ONLY-registry test asserted a pre-cleanup registry state.)
2. (REMOVED post-cleanup 020ea57b: factory_winner_1..5 deleted; the
   VALIDATED-registry test asserted a pre-cleanup registry state.)
3. Surviving strategies enforce asymmetric Risk/Reward (>= 2.0:1) and
   protective stop losses (>= 1.5x ATR) — bb_reversion (restored).
4. Trailing stop engine accepts trades with state='PROTECTED' or status='OPEN'.
5. Breakeven moves SL to cover entry + fee buffer at R >= 1.0.
6. Dynamic trailing stop trails behind market price at R >= 1.5.
"""

import pandas as pd
import pytest
import config
from config_strategy import PRODUCTION_STRATEGY_REGISTRY
from testnet_engine.service import governance_filter_strategies
from testnet_engine.trailing import compute_trail_target, stage_for_r_multiple, trailing_cycle
import strategy_bb_reversion  # restored post-cleanup; supertrend/factory_winners deleted 020ea57b


def test_active_strategies_asymmetric_risk_reward():
    """Verify all active strategies enforce asymmetric RR >= 2.0 and SL >= 1.5x ATR."""
    assert strategy_bb_reversion._RR_RATIO >= 2.0
    assert strategy_bb_reversion._SL_ATR >= 1.5


def test_trailing_stages_and_targets():
    """Verify breakeven and trailing stage transitions and target prices.

    Batch-2 spec: break-even lock moves to +1.0R (was 0.4R) so winners get
    room to breathe before the scratch lock; ATR trailing arms at +1.5R,
    strictly after the breakeven lock.
    """
    assert stage_for_r_multiple(0.3) is None
    assert stage_for_r_multiple(0.4) is None, "0.4R no longer arms breakeven (batch-2: BE at 1.0R)"
    assert stage_for_r_multiple(0.9) is None
    assert stage_for_r_multiple(1.0) == "BREAKEVEN"
    assert stage_for_r_multiple(1.2) == "BREAKEVEN", "1.0R-1.5R band locks breakeven before trailing arms"
    assert stage_for_r_multiple(1.5) == "TRAILING"

    # BUY trade: entry 100, SL 98 (risk = 2.0), TP 102
    # Price reaches 102.0 (+1.0R -> BREAKEVEN)
    be_sl, stage = compute_trail_target("BUY", 100.0, 102.0, 98.0, 104.0, 2.0, "BREAKEVEN")
    assert stage == "BREAKEVEN"
    assert be_sl > 100.0, "Breakeven SL must be above entry price to cover fee buffer"
    assert be_sl < 102.0, "Breakeven SL must be below current price"

    # Price reaches 103.2 (+1.6R -> TRAILING with ATR=0.5, past the 1.5R arm)
    trail_sl, t_stage = compute_trail_target("BUY", 100.0, 103.2, be_sl, 106.0, 2.0, "TRAILING", 0.5)
    assert t_stage == "TRAILING"
    assert trail_sl > be_sl, "Trailing SL must ratchet upward"
    assert trail_sl < 103.2


def test_trailing_cycle_accepts_protected_state(monkeypatch):
    """Verify trailing_cycle processes trades where state='PROTECTED' and status is not set."""
    mock_trade = {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "entry_price": 50000.0,
        "sl_price": 49000.0,
        "tp_price": 53000.0,
        "quantity": 0.01,
        "state": "PROTECTED",
        "is_futures": True,
        "last_trail_time": 0,
    }

    trades_saved = []
    def mock_load():
        return [mock_trade]
    def mock_save(trades):
        trades_saved.extend(trades)

    monkeypatch.setattr("execution._load_active_trades", mock_load)
    monkeypatch.setattr("execution._save_active_trades", mock_save)

    class MockClient:
        def futures_symbol_ticker(self, symbol):
            return {"price": "51500.0"}
        def futures_cancel_order(self, **kwargs):
            pass

    class MockService:
        client = MockClient()
        def get_atr(self, sym):
            return 500.0

    mock_service = MockService()

    def mock_rebuild(client, symbol, side, qty, entry_price, new_sl, tp_price):
        return {"tp_order_id": 999, "sl_order_id": 888}

    monkeypatch.setattr("testnet_engine.trailing._rebuild_futures_protection", mock_rebuild)

    trailing_cycle(mock_service)

    assert len(trades_saved) == 1
    updated = trades_saved[0]
    assert updated["sl_price"] > 50000.0, "SL should have been trailed above entry price"
    assert updated["trail_stage"] in ["BREAKEVEN", "TRAILING"]


def test_trailing_cycle_short_profit_harvest(monkeypatch):
    """Batch-2: profit harvest is OFF by default (winners run to TP/trail);
    a SHORT with +2.0% profit is NOT market-closed under the default 0.0
    config, but still harvests when PROFIT_HARVEST_PCT is explicitly set.
    """
    import config as stratex_config

    mock_trade = {
        "symbol": "INJUSDT",
        "side": "SHORT",
        "entry_price": 10.0,
        "sl_price": 10.5,
        "tp_price": 9.0,
        "quantity": 10.0,
        "state": "PROTECTED",
        "is_futures": True,
        "last_trail_time": 0,
    }

    trades_saved = []
    def mock_load():
        return [mock_trade]
    def mock_save(trades):
        trades_saved.clear()
        trades_saved.extend(trades)

    monkeypatch.setattr("execution._load_active_trades", mock_load)
    monkeypatch.setattr("execution._save_active_trades", mock_save)

    closed_calls = []
    def mock_close(client, symbol, side, qty):
        closed_calls.append((symbol, side, qty))
        return {"orderId": 999888}

    monkeypatch.setattr("testnet_engine.protection.emergency_futures_market_close", mock_close)
    monkeypatch.setattr("testnet_engine.trailing._cancel_futures_order", lambda *a, **k: None)
    monkeypatch.setattr("testnet_engine.trailing._record_harvest_win_in_ledger", lambda *a, **k: None)

    class MockClient:
        def futures_symbol_ticker(self, symbol):
            # Price fell from 10.0 to 9.80 -> +2.0% profit for short.
            return {"price": "9.80"}

    class MockService:
        client = MockClient()
        scanner = None

    service = MockService()

    # 1) Default config: harvest disabled (0.0) -> no market close, and the
    #    zero-guard must NOT fire `profit >= 0` on every position either.
    monkeypatch.setattr(stratex_config, "PROFIT_HARVEST_PCT", 0.0, raising=False)
    trailing_cycle(service)
    assert closed_calls == [], "harvest must be disabled at PROFIT_HARVEST_PCT=0.0"

    # 2) Explicitly enabled at 1.5% -> the +2.0% SHORT harvests exactly once.
    monkeypatch.setattr(stratex_config, "PROFIT_HARVEST_PCT", 0.015, raising=False)
    trailing_cycle(service)
    assert len(closed_calls) == 1, "SHORT trade with >1.5% profit should be harvested when enabled"
    sym, s, q = closed_calls[0]
    assert sym == "INJUSDT"
    assert s == "SHORT"
    assert len(trades_saved) == 1
    assert trades_saved[0]["status"] == "CLOSED"
    assert trades_saved[0]["exit_reason"] == "PROFIT_HARVEST_WIN"


def test_degradation_check_logic(tmp_path, monkeypatch):
    """Verify _check_degradation respects net PnL, ignores RECOVERED trades, and auto-recovers."""
    import json
    from testnet_engine.service import TestnetService

    ledger_path = tmp_path / "test_ledger.json"
    trades = []
    # Create 20 scratch/administrative recovered trades with tiny negative pnl
    for i in range(20):
        trades.append({
            "action": "CLOSE_POSITION",
            "strategy": "RECOVERED",
            "exit_reason": "RECOVERED_CLOSE",
            "pnl": -0.05
        })
    # And 5 real trades with positive pnl
    for i in range(5):
        trades.append({
            "action": "CLOSE_POSITION",
            "strategy": "supertrend",
            "exit_reason": "PROFIT_HARVEST",
            "pnl": 5.0
        })

    with open(ledger_path, "w", encoding="utf-8") as f:
        for t in trades:
            f.write(json.dumps(t) + "\n")

    service = TestnetService.__new__(TestnetService)
    service.ledger_file = str(ledger_path)
    service.observe_only = True
    service.observe_only_since = 0

    monkeypatch.setattr(config, "DEGRADATION_WINDOW", 20)
    monkeypatch.setattr(config, "MIN_WIN_RATE_THRESHOLD", 0.30)
    monkeypatch.setattr(config, "DEGRADATION_GUARD_ENABLED", True)
    monkeypatch.setattr(service, "_strategy_performance_gate", lambda: None)

    service._check_degradation()

    # Administrative trades excluded -> only 5 strategy trades (< window 20) -> should auto-recover!
    assert service.observe_only is False, "Should auto-recover from OBSERVE-ONLY when insufficient strategy trades"


