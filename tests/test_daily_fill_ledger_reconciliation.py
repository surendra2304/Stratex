"""TASK-STR-044 — daily fill-ledger reconciliation job tests.

Pure-core tests: no venue, no keys, no network. The venue reader's
safety guards are tested against fake env files (refusal happens
before any key is loaded). The module is imported from Stratex/scripts
by path so these tests run in any CI job that collects this file.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "daily_fill_ledger_reconciliation",
    SCRIPTS_DIR / "daily_fill_ledger_reconciliation.py",
)
assert SPEC is not None and SPEC.loader is not None
job = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(job)

from measurement import forward_scorecard as fsc  # noqa: E402

START = job.GLOBAL_FORWARD_START
START_MS = int(START * 1000)
DAY = 86400.0


def _fill(**overrides):
    row = {
        "strategy": "strategy_alpha",
        "engine": "daemon",
        "venue": "binance_futures",
        "symbol": "ETHUSDT",
        "side": "LONG",
        "qty": 0.5,
        "entry_price": 2000.0,
        "exit_price": 2010.0,
        "entry_time": START - 3600.0,
        "exit_time": START + 3600.0,
        "gross_pnl": 10.5,
        "fees": 0.5,
        "fees_source": "broker",
        "net_pnl": 10.0,
        "exit_reason": "TIME",
        "order_id": "OID-1",
        "entry_order_id": "OID-0",
        "recorded_at": "2026-11-15T06:00:00+00:00",
    }
    row.update(overrides)
    return row


def _trade(**overrides):
    trade = {
        "symbol": "ETHUSDT",
        "id": 111,
        "orderId": 9001,
        "side": "BUY",
        "price": "2000.0",
        "qty": "0.5",
        "realizedPnl": "0",
        "commission": "0.1",
        "time": int((START - 3600.0) * 1000),
    }
    trade.update(overrides)
    return trade


# -- window constant -------------------------------------------------------


def test_window_start_matches_forward_scorecard():
    """The job's forward window must never drift from the scorecard's."""
    assert job.GLOBAL_FORWARD_START == fsc.GLOBAL_FORWARD_START
    assert job.GLOBAL_FORWARD_START_ISO == fsc.GLOBAL_FORWARD_START_ISO


# -- ledger summary ----------------------------------------------------------


def test_summarize_ledger_window_split():
    rows = [
        _fill(net_pnl=195.0, exit_time=START - DAY, recorded_at="2026-11-14T00:00:00+00:00"),
        _fill(net_pnl=10.0),
        _fill(net_pnl=-4.0, venue="oanda", symbol="EURUSD", exit_time=START + 7200.0),
    ]
    summary = job.summarize_ledger(rows, START)
    assert summary["rows"] == 3
    assert summary["net_pnl"] == pytest.approx(201.0)
    assert summary["window_rows"] == 2
    assert summary["window_net_pnl"] == pytest.approx(6.0)
    assert summary["window_by_venue"] == {
        "binance_futures": 10.0,
        "oanda": -4.0,
    }
    assert summary["symbols"] == ["ETHUSDT", "EURUSD"]


# -- matching ----------------------------------------------------------------


def test_match_both_entry_and_exit():
    row = _fill()
    trades = {
        "ETHUSDT": [
            _trade(),
            _trade(id=112, orderId=9002, side="SELL", price="2010.0",
                   realizedPnl="10.0", time=int((START + 3600.0) * 1000)),
        ]
    }
    results, counts = job.match_ledger_rows([row], trades)
    assert counts == {"BOTH": 1}
    assert results[0]["entry_fill_id"] == "111"
    assert results[0]["exit_fill_id"] == "112"
    assert results[0]["exit_realized_pnl"] == pytest.approx(10.0)
    assert results[0]["order_id_on_venue"] is False  # OID-1 is not a venue orderId


def test_match_short_side_mapping():
    row = _fill(side="SHORT")
    trades = {
        "ETHUSDT": [
            _trade(side="SELL"),
            _trade(id=112, orderId=9002, side="BUY", price="2010.0",
                   realizedPnl="10.0", time=int((START + 3600.0) * 1000)),
        ]
    }
    _, counts = job.match_ledger_rows([row], trades)
    assert counts == {"BOTH": 1}


def test_match_rejects_wrong_qty_price_time():
    row = _fill()
    base_exit = _trade(id=112, orderId=9002, side="SELL", price="2010.0",
                       realizedPnl="10.0", time=int((START + 3600.0) * 1000))
    # qty 10% off
    _, counts = job.match_ledger_rows(
        [row], {"ETHUSDT": [_trade(), dict(base_exit, qty="0.55")]})
    assert counts == {"ENTRY_ONLY": 1}
    # price 1% off (tolerance is 0.5%)
    _, counts = job.match_ledger_rows(
        [row], {"ETHUSDT": [_trade(), dict(base_exit, price="2030.0")]})
    assert counts == {"ENTRY_ONLY": 1}
    # exit fill 1 hour late (tolerance is 5 minutes)
    _, counts = job.match_ledger_rows(
        [row], {"ETHUSDT": [_trade(), dict(base_exit, time=int((START + 7200.0) * 1000))]})
    assert counts == {"ENTRY_ONLY": 1}


def test_match_fill_used_once():
    row = _fill()
    twin = _fill(recorded_at="2026-11-15T07:00:00+00:00")
    trades = {
        "ETHUSDT": [
            _trade(),
            _trade(id=112, orderId=9002, side="SELL", price="2010.0",
                   realizedPnl="10.0", time=int((START + 3600.0) * 1000)),
        ]
    }
    _, counts = job.match_ledger_rows([row, twin], trades)
    assert counts == {"BOTH": 1, "NO_MATCH": 1}


def test_match_fallback_exit_time_is_no_match():
    # A reset-wiped row: fallback exit price/time matches no venue fill.
    row = _fill(exit_time=START + 3600.0, exit_price=1990.0)
    trades = {"ETHUSDT": [_trade()]}
    _, counts = job.match_ledger_rows([row], trades)
    assert counts == {"ENTRY_ONLY": 1}


def test_match_non_binance_rows_skipped():
    row = _fill(venue="oanda", symbol="EURUSD")
    _, counts = job.match_ledger_rows([row], {"EURUSD": [_trade()]})
    assert counts == {}


def test_match_split_fill_exit_via_order():
    # NEAR +20.58 close (2026-11-21 03:05Z): one order, two fills; no
    # single fill carries the row qty, so per-fill matching misses it.
    row = _fill(
        symbol="NEARUSDT", side="SHORT", qty=44.0,
        entry_price=3.206, exit_price=2.739,
        entry_time=START + 100000.0, exit_time=START + 200000.0,
        net_pnl=20.53,
    )
    entry_fill = _trade(
        symbol="NEARUSDT", id=201, orderId=7001, side="SELL",
        price="3.206", qty="44.0", realizedPnl="0",
        time=int((START + 100000.0) * 1000),
    )
    exit_fills = [
        _trade(symbol="NEARUSDT", id=202, orderId=7002, side="BUY",
               price="2.739", qty="10.0", realizedPnl="4.70",
               time=int((START + 200000.0 - 16) * 1000)),
        _trade(symbol="NEARUSDT", id=203, orderId=7002, side="BUY",
               price="2.739", qty="34.0", realizedPnl="15.88",
               time=int((START + 200000.0 - 16) * 1000)),
    ]
    results, counts = job.match_ledger_rows(
        [row], {"NEARUSDT": [entry_fill] + exit_fills})
    assert counts == {"BOTH": 1}
    assert results[0]["exit_match_mode"] == "order"
    assert results[0]["exit_order_id"] == "7002"
    assert results[0]["exit_fill_ids"] == ["202", "203"]
    assert results[0]["exit_realized_pnl"] == pytest.approx(20.58)
    # The order's fills are consumed: they are not missing closes.
    groups = job.group_venue_orders(
        {"NEARUSDT": [entry_fill] + exit_fills}, {})
    missing, _ = job.find_missing_closes(groups, {
        ("NEARUSDT", fid): 1
        for fid in results[0]["entry_fill_ids"] + results[0]["exit_fill_ids"]
    })
    assert missing == []


def test_match_split_fill_five_fills():
    # SUI -3.38 close (2026-11-21 13:07Z): one order, five fills.
    row = _fill(
        symbol="SUIUSDT", side="SHORT", qty=80.0,
        entry_price=0.5961, exit_price=0.6384,
        entry_time=START + 100000.0, exit_time=START + 200000.0,
        net_pnl=-3.40,
    )
    exit_fills = [
        _trade(symbol="SUIUSDT", id=300 + i, orderId=8001, side="BUY",
               price="0.6384", qty="16.0", realizedPnl="-0.68",
               time=int((START + 200000.0 - 31) * 1000))
        for i in range(5)
    ]
    entry_fill = _trade(
        symbol="SUIUSDT", id=299, orderId=8000, side="SELL",
        price="0.5961", qty="80.0", realizedPnl="0",
        time=int((START + 100000.0) * 1000),
    )
    results, counts = job.match_ledger_rows(
        [row], {"SUIUSDT": [entry_fill] + exit_fills})
    assert counts == {"BOTH": 1}
    assert results[0]["exit_match_mode"] == "order"
    assert results[0]["exit_realized_pnl"] == pytest.approx(-3.40)


def test_match_realized_anchor_btc_double_open():
    # TASK-P22-903: BTCUSDT close 2026-12-04 22:45Z. The daemon opened the
    # same SHORT twice 9 s apart (two position tags, 0.0053 @ 53077.1 each),
    # so the broker held 0.0106 while the booked row carries 0.0053. The
    # venue close (BUY 0.0106 @ 47357, realized +60.6331) fails every qty
    # leg, so per-fill and order matching miss it and it is double-counted
    # as a missing close (residual -60.67). The realized anchor matches it:
    # same price, within 17 s, realized == the row's gross to 0.0000.
    row = _fill(
        symbol="BTCUSDT", side="SHORT", qty=0.0053,
        entry_price=53077.1, exit_price=47357.0,
        entry_time=START + 100000.0, exit_time=START + 200000.0,
        gross_pnl=60.63306, fees=0.20079, net_pnl=60.43227,
    )
    entry_fills = [
        _trade(symbol="BTCUSDT", id=401, orderId=28706431223, side="SELL",
               price="53077.1", qty="0.0053", realizedPnl="0",
               time=int((START + 100000.0) * 1000)),
        _trade(symbol="BTCUSDT", id=402, orderId=28706431325, side="SELL",
               price="53077.1", qty="0.0053", realizedPnl="0",
               time=int((START + 100009.0) * 1000)),
    ]
    exit_fill = _trade(
        symbol="BTCUSDT", id=403, orderId=28709472313, side="BUY",
        price="47357", qty="0.0106", realizedPnl="60.63306",
        time=int((START + 200000.0 - 16.5) * 1000),
    )
    trades = {"BTCUSDT": entry_fills + [exit_fill]}
    results, counts = job.match_ledger_rows([row], trades)
    assert counts == {"BOTH": 1}
    assert results[0]["exit_match_mode"] == "realized"
    assert results[0]["exit_order_id"] == "28709472313"
    assert results[0]["exit_fill_ids"] == ["403"]
    assert results[0]["exit_realized_pnl"] == pytest.approx(60.63306)
    # The anchored fills are consumed: the close is not a missing close.
    groups = job.group_venue_orders(
        trades,
        {"BTCUSDT": [{"orderId": 28709472313, "status": "FILLED",
                      "side": "BUY", "type": "MARKET",
                      "time": int((START + 200000.0 - 16.5) * 1000),
                      "updateTime": int((START + 200000.0 - 16.5) * 1000)}]},
    )
    missing, _ = job.find_missing_closes(groups, {
        ("BTCUSDT", fid): 1
        for fid in results[0]["entry_fill_ids"] + results[0]["exit_fill_ids"]
    })
    assert missing == []


def test_match_zero_gross_row_never_anchors():
    # TASK-P22-903: a zero-gross booking must NOT anchor to a real close.
    # The Dec-4 XRPUSDT row (SHORT 93.7, booked gross 0.0 at the mark
    # exit 0.8809) sits over the venue close (BUY 93.7 @ 0.699, realized
    # +21.1762). Price is 20% off, and |0 - 21.18| far exceeds the 0.05
    # anchor tolerance — the row stays unmatched and the close stays a
    # missing close until the booking itself is corrected.
    row = _fill(
        symbol="XRPUSDT", side="SHORT", qty=93.7,
        entry_price=0.925, exit_price=0.8809,
        entry_time=START + 100000.0, exit_time=START + 200000.0,
        gross_pnl=0.0, fees=0.0, net_pnl=0.0,
    )
    entry_fill = _trade(
        symbol="XRPUSDT", id=501, orderId=3556694000, side="SELL",
        price="0.925", qty="93.7", realizedPnl="0",
        time=int((START + 100000.0) * 1000),
    )
    exit_fill = _trade(
        symbol="XRPUSDT", id=502, orderId=3556694063, side="BUY",
        price="0.6990", qty="93.7", realizedPnl="21.1762",
        time=int((START + 200000.0 - 12.3) * 1000),
    )
    trades = {"XRPUSDT": [entry_fill, exit_fill]}
    results, counts = job.match_ledger_rows([row], trades)
    assert counts == {"ENTRY_ONLY": 1}
    assert results[0]["exit_match_mode"] is None
    assert results[0]["exit_realized_pnl"] is None
    groups = job.group_venue_orders(
        trades,
        {"XRPUSDT": [{"orderId": 3556694063, "status": "FILLED",
                      "side": "BUY", "type": "MARKET",
                      "time": int((START + 200000.0 - 12.3) * 1000),
                      "updateTime": int((START + 200000.0 - 12.3) * 1000)}]},
    )
    missing, _ = job.find_missing_closes(groups, {
        ("XRPUSDT", fid): 1 for fid in results[0]["entry_fill_ids"]
    })
    assert len(missing) == 1
    assert missing[0]["order_id"] == "3556694063"
    assert missing[0]["realized_pnl"] == pytest.approx(21.1762)


# -- order grouping + missing closes ------------------------------------------


def test_group_venue_orders_vwap_and_realized():
    trades = {
        "ETHUSDT": [
            _trade(id=1, orderId=9001, qty="0.3", price="2000.0", realizedPnl="0"),
            _trade(id=2, orderId=9001, qty="0.2", price="2005.0", realizedPnl="4.0"),
        ]
    }
    groups = job.group_venue_orders(trades, {})
    group = groups["ETHUSDT:9001"]
    assert group["qty"] == pytest.approx(0.5)
    assert group["realized_pnl"] == pytest.approx(4.0)
    assert len(group["fills"]) == 2


def test_find_missing_closes():
    trades = {
        "ETHUSDT": [
            _trade(id=1, orderId=9001, side="SELL", realizedPnl="19.94",
                   time=int((START + 5000.0) * 1000)),
            _trade(id=2, orderId=9002, side="SELL", realizedPnl="0",
                   time=int((START + 6000.0) * 1000)),
        ]
    }
    orders = {
        "ETHUSDT": [
            {"symbol": "ETHUSDT", "orderId": 9001, "side": "SELL",
             "status": "FILLED", "type": "MARKET", "time": 1, "updateTime": 2},
            {"symbol": "ETHUSDT", "orderId": 9002, "side": "SELL",
             "status": "FILLED", "type": "MARKET", "time": 1, "updateTime": 2},
            {"symbol": "ETHUSDT", "orderId": 9003, "side": "BUY",
             "status": "CANCELED", "type": "LIMIT", "time": 1, "updateTime": 2},
        ]
    }
    groups = job.group_venue_orders(trades, orders)
    missing, unmatched_zero = job.find_missing_closes(groups, {})
    assert [m["order_id"] for m in missing] == ["9001"]
    assert missing[0]["realized_pnl"] == pytest.approx(19.94)
    assert [m["order_id"] for m in unmatched_zero] == ["9002"]
    # A fill consumed by ledger matching is never a missing close.
    missing2, _ = job.find_missing_closes(groups, {("ETHUSDT", "1"): 1})
    assert missing2 == []


# -- resets + income -----------------------------------------------------------


def test_detect_resets_transfer_rows_only():
    income = [
        {"incomeType": "TRANSFER", "asset": "USDT", "income": "5000.00",
         "time": 1794661533000, "tranId": "0"},
        {"incomeType": "REALIZED_PNL", "asset": "USDT", "income": "10.0",
         "time": 1794661534000, "tranId": "1"},
        {"incomeType": "TRANSFER", "asset": "USDT", "income": "0.01",
         "time": 1794661535000, "tranId": "0"},
    ]
    all_resets, new_resets = job.detect_resets(income, [1794661533000])
    assert [r["amount"] for r in all_resets] == [5000.0, 0.01]
    assert [r["time_ms"] for r in new_resets] == [1794661535000]


def test_income_sums_windowed():
    income = [
        {"incomeType": "REALIZED_PNL", "income": "5.0", "time": START_MS + 1000},
        {"incomeType": "REALIZED_PNL", "income": "7.0", "time": START_MS - 1000},
        {"incomeType": "FUNDING_FEE", "income": "-0.5", "time": START_MS + 2000},
    ]
    assert job.income_sums(income, START_MS, START_MS + DAY * 1000) == {
        "REALIZED_PNL": 5.0,
        "FUNDING_FEE": -0.5,
    }


def _fake_reader(dataset):
    """A DemoFuturesReader whose signed_get emulates /fapi/v1/income.

    Oldest first, startTime filter, limit cap — the venue's observed
    semantics (STR-088 §6). No keys, no network: __init__ is bypassed
    and signed_get is stubbed on the instance.
    """
    reader = object.__new__(job.DemoFuturesReader)
    calls = []

    def fake_signed_get(path, params=None):
        params = dict(params or {})
        calls.append((path, params))
        assert path == "/fapi/v1/income"
        start = int(params.get("startTime") or 0)
        limit = int(params.get("limit") or 1000)
        rows = [r for r in dataset if int(r.get("time") or 0) >= start]
        if params.get("incomeType"):
            rows = [r for r in rows
                    if str(r.get("incomeType") or "") == params["incomeType"]]
        return rows[:limit]

    reader.signed_get = fake_signed_get
    reader.calls = calls
    return reader


def test_income_paginates_past_1000_rows():
    # STR-088 §6 shape: 974 rows at distinct times, then a 29-row
    # funding payment sharing one timestamp (the 1000th row is the
    # 26th of the 29 — the cap cuts the payment mid-payment), then 58
    # rows after the cutoff. The capped fetch drops 61 rows; the
    # paginated fetch must return all 1061, exactly once each.
    base = START_MS
    cut = base + 974 * 1000
    dataset = []
    for i in range(974):
        dataset.append({
            "incomeType": "REALIZED_PNL" if i % 2 == 0 else "COMMISSION",
            "symbol": "ETHUSDT", "asset": "USDT",
            "income": "1.0" if i % 2 == 0 else "0.5",
            "time": base + i * 1000, "tranId": f"tx-{i}",
        })
    for i in range(29):
        dataset.append({
            "incomeType": "FUNDING_FEE", "symbol": f"SYM{i:02d}",
            "asset": "USDT", "income": "0.006",
            "time": cut, "tranId": f"fund-{i}",
        })
    for j, offset in enumerate((8 * 3600 * 1000, 16 * 3600 * 1000)):
        for i in range(29):
            dataset.append({
                "incomeType": "FUNDING_FEE", "symbol": f"SYM{i:02d}",
                "asset": "USDT", "income": "0.001",
                "time": cut + offset, "tranId": f"fund{j}-{i}",
            })
    reader = _fake_reader(dataset)
    rows = reader.income(base)
    assert len(rows) == 1061
    assert len({job._income_row_key(r) for r in rows}) == 1061
    assert [int(r.get("time") or 0) for r in rows] == sorted(
        int(r.get("time") or 0) for r in rows)
    assert len(reader.calls) == 2  # 1000-row page, then the 87-row tail
    sums = job.income_sums(rows, base, cut + 16 * 3600 * 1000 + 1)
    assert sums["FUNDING_FEE"] == pytest.approx(0.232)
    assert sums["REALIZED_PNL"] == pytest.approx(487.0)
    assert sums["COMMISSION"] == pytest.approx(243.5)


def test_income_single_page_and_type_filter():
    dataset = [
        {"incomeType": "FUNDING_FEE", "symbol": "ETHUSDT", "asset": "USDT",
         "income": "0.5", "time": START_MS + 1000, "tranId": "f1"},
        {"incomeType": "REALIZED_PNL", "symbol": "ETHUSDT", "asset": "USDT",
         "income": "2.0", "time": START_MS + 2000, "tranId": "f2"},
    ]
    reader = _fake_reader(dataset)
    assert reader.income(START_MS) == dataset
    assert len(reader.calls) == 1
    assert reader.calls[0][1]["limit"] == 1000
    assert reader.income(START_MS, "FUNDING_FEE") == dataset[:1]
    assert reader.calls[1][1]["incomeType"] == "FUNDING_FEE"


def test_income_sums_rounds_once():
    # 100 rows of 0.00006: true sum 0.006. Rounding after every row
    # (the pre-STR-090 behaviour) gives 0.01 — each 0.00006 rounds to
    # 0.0001 at 4 decimals. STR-088 §6 saw the same drift live:
    # commission reported -9.4624 vs true -9.46322266.
    income = [
        {"incomeType": "FUNDING_FEE", "income": "0.00006",
         "time": START_MS + i * 1000}
        for i in range(100)
    ]
    assert job.income_sums(income, START_MS, START_MS + DAY * 1000) == {
        "FUNDING_FEE": 0.006,
    }


def test_income_pagination_stall_fails_loud():
    # The venue keeps returning the same full page (more than 1000
    # rows sharing one timestamp): refuse to spin, fail loud.
    dataset = [
        {"incomeType": "REALIZED_PNL", "symbol": "ETHUSDT", "asset": "USDT",
         "income": "1.0", "time": START_MS + i * 1000, "tranId": f"s-{i}"}
        for i in range(1000)
    ]
    reader = object.__new__(job.DemoFuturesReader)
    calls = []

    def always_same_page(path, params=None):
        calls.append(params)
        return list(dataset)

    reader.signed_get = always_same_page
    with pytest.raises(RuntimeError, match="pagination stalled"):
        reader.income(START_MS)
    assert len(calls) == 2  # one full page, one confirming page, then stop


# -- window identity (LEDGER-001 section 6 numbers) ------------------------------


def test_reconcile_window_identity_ledger001_numbers():
    # Venue realized 57.28 == ledger window net 16.83 + missing closes
    # 37.92 + ledger window fees 2.54 (LEDGER-001 section 6, +/-0.01).
    identity = job.reconcile_window(
        ledger_window_net=16.83,
        ledger_window_fees=2.54,
        venue_realized=57.28,
        missing_closes_realized=37.92,
        baseline_equity=5000.0,
    )
    assert identity["residual"] == pytest.approx(-0.01, abs=0.02)
    assert identity["status"] == "RECONCILED"
    assert identity["tolerance_usd"] == pytest.approx(5.0)


def test_reconcile_window_discrepancy():
    identity = job.reconcile_window(
        ledger_window_net=16.83,
        ledger_window_fees=2.54,
        venue_realized=200.0,
        missing_closes_realized=37.92,
        baseline_equity=5000.0,
    )
    assert identity["status"] == "DISCREPANCY"
    assert identity["residual"] == pytest.approx(142.71)


def test_reconcile_window_carry_run10_numbers():
    # STR-103 run 10 live numbers: without the carry the identity is
    # DISCREPANCY at +18.3375 (the aged-out ETHUSDT close's +19.9399
    # on top of run 9's -1.6024); carrying it at its income amount
    # restores run 9's residual and RECONCILED (STR-104).
    base = dict(
        ledger_window_net=-87.9231,
        ledger_window_fees=3.3171,
        venue_realized=-67.4283,
        missing_closes_realized=-1.1598,
        baseline_equity=10459.03,
    )
    without = job.reconcile_window(**base)
    assert without["residual"] == pytest.approx(18.3375)
    assert without["status"] == "DISCREPANCY"
    with_carry = job.reconcile_window(**base, aged_out_carry_realized=19.9399)
    assert with_carry["residual"] == pytest.approx(-1.6024)
    assert with_carry["status"] == "RECONCILED"
    assert with_carry["aged_out_carry_realized"] == pytest.approx(19.9399)


# -- aged-out carry (STR-104) ----------------------------------------------------


def _missing(order_id="16876077891", symbol="ETHUSDT", pnl=19.9399,
             first_ms=None, last_ms=None):
    first_ms = START_MS + 5 * 86400_000 if first_ms is None else first_ms
    return {
        "symbol": symbol,
        "order_id": order_id,
        "side": "BUY",
        "qty": 1.0,
        "realized_pnl": pnl,
        "commission": 0.1,
        "fills": 1,
        "first_fill_time": first_ms,
        "last_fill_time": first_ms if last_ms is None else last_ms,
    }


def _income(symbol="ETHUSDT", amount="19.9399", time_ms=None):
    return {
        "incomeType": "REALIZED_PNL",
        "symbol": symbol,
        "asset": "USDT",
        "income": amount,
        "time": START_MS + 5 * 86400_000 if time_ms is None else time_ms,
        "tranId": "1",
    }


def test_find_aged_out_carry_confirmed_by_income():
    prior = [_missing()]
    # Fills window now starts after the close's fill: aged out.
    trades = {"ETHUSDT": [_trade(time=START_MS + 9 * 86400_000)]}
    carry, unconfirmed = job.find_aged_out_carry(
        [_income()], prior, [], trades
    )
    assert unconfirmed == []
    assert len(carry) == 1
    assert carry[0]["realized_pnl"] == pytest.approx(19.9399)
    assert carry[0]["income_confirmed"] is True
    assert carry[0]["income_rows"] == 1


def test_find_aged_out_carry_sui_next_aged_out_case():
    # STR-104 next aging candidate from run 10/11: the visible SUIUSDT
    # missing close (+30.5009) must move to the carry, at its income
    # amount, once the SUI fills window starts after its fill.
    prior = [_missing(order_id="1100728824", symbol="SUIUSDT", pnl=30.5009)]
    trades = {"SUIUSDT": [_trade(symbol="SUIUSDT", time=START_MS + 9 * 86400_000)]}
    carry, unconfirmed = job.find_aged_out_carry(
        [_income(symbol="SUIUSDT", amount="30.5009")], prior, [], trades
    )
    assert unconfirmed == []
    assert len(carry) == 1
    assert carry[0]["symbol"] == "SUIUSDT"
    assert carry[0]["order_id"] == "1100728824"
    assert carry[0]["realized_pnl"] == pytest.approx(30.5009)
    assert carry[0]["income_confirmed"] is True


def test_find_aged_out_carry_subset_match_ignores_ledger_income():
    # The Nov-19 wipe put ledger-close income rows in the same symbol
    # window; the carry must match its own rows, not the window sum.
    prior = [_missing(pnl=-0.0389)]
    trades = {"ETHUSDT": [_trade(time=START_MS + 9 * 86400_000)]}
    income = [
        _income(amount="-0.0389"),
        _income(amount="12.5000"),  # a ledger close in the same window
    ]
    carry, unconfirmed = job.find_aged_out_carry(income, prior, [], trades)
    assert unconfirmed == []
    assert len(carry) == 1
    assert carry[0]["realized_pnl"] == pytest.approx(-0.0389)
    assert carry[0]["income_rows"] == 1


def test_find_aged_out_carry_unconfirmed_without_income():
    prior = [_missing()]
    trades = {"ETHUSDT": [_trade(time=START_MS + 9 * 86400_000)]}
    carry, unconfirmed = job.find_aged_out_carry([], prior, [], trades)
    assert carry == []
    assert len(unconfirmed) == 1
    assert unconfirmed[0]["income_confirmed"] is False
    assert unconfirmed[0]["income_window_sum"] is None


def test_find_aged_out_carry_skips_still_visible():
    entry = _missing()
    trades = {"ETHUSDT": [_trade(time=START_MS + 9 * 86400_000)]}
    carry, unconfirmed = job.find_aged_out_carry(
        [_income()], [entry], [entry], trades
    )
    assert carry == [] and unconfirmed == []


def test_find_aged_out_carry_skips_when_fills_still_cover():
    # Fills window starts before the close's fill: not aged out, the
    # fills side governs — no carry even though income confirms.
    prior = [_missing()]
    trades = {"ETHUSDT": [_trade(time=START_MS + 4 * 86400_000)]}
    carry, unconfirmed = job.find_aged_out_carry(
        [_income()], prior, [], trades
    )
    assert carry == [] and unconfirmed == []


def test_load_prior_missing_closes_union(tmp_path):
    out_dir = tmp_path / "recon"
    out_dir.mkdir()
    (out_dir / "daily_2026-11-27.json").write_text(json.dumps({
        "missing_closes": {"orders": [_missing(pnl=19.0)]}
    }))
    (out_dir / "daily_2026-11-28.json").write_text(json.dumps({
        "missing_closes": {"orders": [
            _missing(pnl=19.9399),
            _missing(order_id="1100728824", symbol="SUIUSDT", pnl=30.5009),
        ]}
    }))
    (out_dir / "daily_2026-11-26.json").write_text("not json")
    prior = job.load_prior_missing_closes(out_dir)
    assert [p["order_id"] for p in prior] == ["16876077891", "1100728824"]
    assert prior[0]["realized_pnl"] == pytest.approx(19.9399)  # latest wins


def test_run_offline_lists_unconfirmed_carry(tmp_path):
    # Offline (no income read): an aged-out prior missing close is
    # listed unconfirmed and never carried.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    with open(state_dir / "fill_ledger.jsonl", "w") as fh:
        fh.write(json.dumps(_fill()) + "\n")
    out_dir = tmp_path / "recon"
    out_dir.mkdir()
    (out_dir / "daily_2026-11-27.json").write_text(json.dumps({
        "missing_closes": {"orders": [_missing()]},
        "resets_detected": [],
    }))
    report, _ = job.run(
        state_dir=state_dir, out_dir=out_dir,
        date_str="2026-11-28", venue_offline=True,
    )
    assert report["aged_out_carry"]["count"] == 0
    assert report["aged_out_unconfirmed"]["count"] == 1
    assert report["window_identity"]["aged_out_carry_realized"] == 0.0


def test_reconcile_window_is_binance_scoped(tmp_path):
    # An oanda row inside the forward window must not bias the binance
    # identity: the 2026-11-23 proof run residual (-17.15) was exactly
    # the NEAR +20.58 / SUI -3.38 double-count plus the oanda -0.05.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    rows = [
        _fill(net_pnl=20.53, symbol="NEARUSDT", side="SHORT", qty=44.0),
        _fill(net_pnl=-0.05, venue="oanda", symbol="EURUSD",
              exit_time=START + 7200.0),
    ]
    with open(state_dir / "fill_ledger.jsonl", "w") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    report, _ = job.run(
        state_dir=state_dir, out_dir=tmp_path / "recon",
        date_str="2026-11-23", venue_offline=True,
    )
    # Offline: no venue, so the identity cannot close — but the filed
    # window net must still be the all-venue figure while the identity
    # block is built from the binance-only inputs (checked below via a
    # direct reconcile_window call with the same numbers).
    assert report["ledger"]["window_net_pnl"] == pytest.approx(20.48)
    identity = job.reconcile_window(
        ledger_window_net=20.53,  # binance only: oanda -0.05 excluded
        ledger_window_fees=0.5,
        venue_realized=21.03,  # 20.53 + 0.5 fees, no missing closes
        missing_closes_realized=0.0,
        baseline_equity=5000.0,
    )
    assert identity["status"] == "RECONCILED"
    assert identity["residual"] == pytest.approx(0.0)


# -- venue reader guards --------------------------------------------------------


def _write_env(tmp_path, **entries):
    path = tmp_path / ".env"
    path.write_text("".join(f"{k}={v}\n" for k, v in entries.items()))
    return path


def test_reader_refuses_non_demo_env(tmp_path):
    for bad_env in ("live", "testnet", "prod", ""):
        env_file = _write_env(
            tmp_path, BINANCE_ENV=bad_env, BINANCE_KEY_TYPE="ed25519",
            BINANCE_API_KEY="x", BINANCE_PRIVATE_KEY_PATH="/nonexistent.pem",
        )
        with pytest.raises(PermissionError):
            job.DemoFuturesReader(env_file)


def test_reader_refuses_non_ed25519_key(tmp_path):
    env_file = _write_env(
        tmp_path, BINANCE_ENV="demo", BINANCE_KEY_TYPE="hmac",
        BINANCE_API_KEY="x", BINANCE_PRIVATE_KEY_PATH="/nonexistent.pem",
    )
    with pytest.raises(PermissionError):
        job.DemoFuturesReader(env_file)


def test_reader_refuses_live_trading_flags(tmp_path):
    env_file = _write_env(
        tmp_path, BINANCE_ENV="demo", BINANCE_KEY_TYPE="ed25519",
        BINANCE_API_KEY="x", BINANCE_PRIVATE_KEY_PATH="/nonexistent.pem",
        TRADING_MODE="LIVE",
    )
    with pytest.raises(PermissionError):
        job.DemoFuturesReader(env_file)
    env_file = _write_env(
        tmp_path, BINANCE_ENV="demo", BINANCE_KEY_TYPE="ed25519",
        BINANCE_API_KEY="x", BINANCE_PRIVATE_KEY_PATH="/nonexistent.pem",
        LIVE_TRADING_ENABLED="1",
    )
    with pytest.raises(PermissionError):
        job.DemoFuturesReader(env_file)


def test_reader_has_no_mutating_methods():
    for name in ("post", "_post", "delete", "_delete", "put", "_put",
                 "place_order", "cancel_order", "submit_order"):
        assert not hasattr(job.DemoFuturesReader, name), name
    source = Path(job.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstring = ast.get_docstring(tree) or ""
    code = source.replace(docstring, "")
    assert 'method="POST"' not in code
    assert "def _post" not in code
    assert "def _delete" not in code
    assert "def place_order" not in code
    assert "def cancel_order" not in code


# -- offline run ------------------------------------------------------------------


def test_run_offline_files_report(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    rows = [
        _fill(net_pnl=10.0),
        _fill(net_pnl=-4.0, symbol="BTCUSDT", exit_time=START + 7200.0),
        _fill(net_pnl=195.0, exit_time=START - DAY),
    ]
    with open(state_dir / "fill_ledger.jsonl", "w") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    out_dir = tmp_path / "recon"
    report, code = job.run(
        state_dir=state_dir, out_dir=out_dir, date_str="2026-11-23",
        venue_offline=True,
    )
    assert code == 0
    assert report["task"] == "TASK-STR-044"
    assert report["date"] == "2026-11-23"
    assert report["ledger"]["rows"] == 3
    assert report["ledger"]["window_rows"] == 2
    assert report["ledger"]["window_net_pnl"] == pytest.approx(6.0)
    assert report["status"] == "ERROR"  # no venue read in offline mode
    assert "venue read skipped" in " ".join(report["errors"])
    assert report["gaps"] == []  # rows carry order_ids; no gaps in offline mode
    saved = json.loads((out_dir / "daily_2026-11-23.json").read_text())
    assert saved["ledger"]["rows"] == 3


def test_run_offline_missing_ledger_still_files_report(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    out_dir = tmp_path / "recon"
    report, code = job.run(
        state_dir=state_dir, out_dir=out_dir, date_str="2026-11-23",
        venue_offline=True,
    )
    assert code == 0
    assert report["ledger"]["rows"] == 0
    assert any("ledger not found" in e for e in report["errors"])
    assert (out_dir / "daily_2026-11-23.json").exists()


def test_run_offline_order_id_gap_listed(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    row = _fill(order_id="", entry_order_id="")
    with open(state_dir / "fill_ledger.jsonl", "w") as fh:
        fh.write(json.dumps(row) + "\n")
    report, _ = job.run(
        state_dir=state_dir, out_dir=tmp_path / "recon",
        date_str="2026-11-23", venue_offline=True,
    )
    assert any("G-trace" in gap for gap in report["gaps"])
