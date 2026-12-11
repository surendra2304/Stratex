"""TASK-P22-903 — BinanceFuturesAdapter.get_realized_pnl must not use a
startTime-bounded userTrades read.

LEDGER-001 proved a startTime-bounded /fapi/v1/userTrades call silently
misses recent fills on demo-fapi; the daemon's SL/TP reconciler then
booked the close at gross 0.0 (8 zero-gross FORWARD_TEST bookings,
Dec 3-5, missing closes 3 -> 11). The adapter now fetches without
startTime — the same read the STR-044 reconciler uses — and applies the
since_ms floor client-side, so a venue-side miss can no longer come back
as a zero-fill zeros dict.

No venue, no keys, no network: the adapter is built without __init__
and get_user_trades is stubbed.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from exchanges.binance_futures_adapter import BinanceFuturesAdapter  # noqa: E402


def _adapter_with_trades(trades, calls):
    adapter = object.__new__(BinanceFuturesAdapter)

    def fake_user_trades(symbol, start_ms=None, limit=100):
        calls.append({"symbol": symbol, "start_ms": start_ms, "limit": limit})
        return [dict(t) for t in trades]

    adapter.get_user_trades = fake_user_trades
    return adapter


def test_get_realized_pnl_reads_without_start_time():
    calls = []
    trades = [
        {"id": 1, "time": 1_000, "realizedPnl": "5.0",
         "commission": "0.1", "price": "100", "qty": "1"},
        {"id": 2, "time": 2_000, "realizedPnl": "-2.0",
         "commission": "0.2", "price": "101", "qty": "1"},
        {"id": 3, "time": 3_000, "realizedPnl": "7.0",
         "commission": "0.1", "price": "102", "qty": "1"},
    ]
    adapter = _adapter_with_trades(trades, calls)

    result = adapter.get_realized_pnl("BTCUSDT", since_ms=2_000)

    assert len(calls) == 1
    assert calls[0]["start_ms"] is None, "no startTime is sent to the venue"
    assert calls[0]["limit"] == 1000
    # Only fills at/after the floor are summed (id 1 is before it).
    assert result["trades"] == 2
    assert result["gross"] == pytest.approx(5.0)
    assert result["fees"] == pytest.approx(0.3)
    assert result["net"] == pytest.approx(4.7)
    assert result["last_price"] == pytest.approx(102.0)
    assert result["last_time"] == 3_000


def test_get_realized_pnl_empty_read_returns_zeros():
    calls = []
    adapter = _adapter_with_trades([], calls)

    result = adapter.get_realized_pnl("BTCUSDT", since_ms=2_000)

    assert result["trades"] == 0
    assert result["gross"] == 0.0
    assert result["net"] == 0.0
    assert result["last_price"] == 0.0
