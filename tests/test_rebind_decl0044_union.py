"""Stratex forward-runner rebind — decl_0044 union (trial 4023).

Pins, in the FWD-018/019 equivalence pattern:

1. UNION SEMANTICS: the combo fires exactly where the members fire —
   LONG if either longs and neither shorts, SHORT if either shorts and
   neither longs, conflict -> no signal, neither -> no signal — checked
   bar-by-bar against the members' own entries_for_frame on the shared
   fwd002 1d fixtures.
2. BRACKET PRESERVATION: each member keeps its own judged bracket
   (bollinger BR24 SL 2.0 / TP 4.0, donchian BR26 SL 2.0 / TP 6.0 x
   ATR(14)), re-anchored to the entry price; a bar where both agree
   uses the donchian bracket (higher judged PF 1.6502 vs 1.1474).
3. RUNNER SHAPE: get_signal returns the object the runner consumes
   (.side/.sl/.tp as absolute prices, .confidence None,
   .strategy_type RULE_BASED, .win_rate_prior 0.351613) and
   _get_active_signal loads it by the FROZEN_STRATEGY constant.
4. FROZEN CONSTANTS: panel == canonical CRYPTO30, timeframe 1d,
   strategy name + decl_0044 record match the config.
5. PANEL LOOP HELPERS: _bar_timedelta and the paper_exit_positions
   symbol filter (one symbol's bar must never close another symbol's
   positions).
"""

from __future__ import annotations

import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import strategy_bollinger_donchian_union as union
import strategy_bollinger_trend_p20 as bol
import strategy_donchian_turtle as don
from config_strategy import (
    BOLLINGER_DONCHIAN_UNION_STRATEGY,
    CRYPTO30_SYMBOLS,
)
import paper_forward_runner as runner

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "fwd002")
WARMUP = 260

SIDE_OF = {"LONG": "BUY", "SHORT": "SELL"}


def _load(name: str) -> pd.DataFrame:
    df = pd.read_csv(os.path.join(FIXTURES, name), index_col=0, parse_dates=True)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    return df


# ---------------------------------------------------------------------------
# 1. Union semantics — pure rule + bar-by-bar vs the members
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bol_side,don_side,expected",
    [
        ("BUY", None, "BUY"),
        (None, "BUY", "BUY"),
        ("BUY", "BUY", "BUY"),
        ("SELL", None, "SELL"),
        (None, "SELL", "SELL"),
        ("SELL", "SELL", "SELL"),
        ("BUY", "SELL", None),   # conflict — fail closed
        ("SELL", "BUY", None),   # conflict — fail closed
        (None, None, None),
    ],
)
def test_union_side_truth_table(bol_side, don_side, expected):
    assert union.union_side(bol_side, don_side) == expected


@pytest.mark.parametrize("fixture", ["BTCUSDT_1d.csv", "SOLUSDT_1d.csv"])
def test_combo_matches_members_on_entry_bars(fixture):
    df = _load(fixture)
    bol_entries = dict(bol.entries_for_frame(df))
    don_entries = dict(don.entries_for_frame(df))
    assert len(bol_entries) >= 5 and len(don_entries) >= 5
    checked = 0
    for i in sorted(set(bol_entries) | set(don_entries)):
        frame = df.iloc[: i + 1]
        sig = union.get_signal(frame)
        expected = union.union_side(
            SIDE_OF.get(bol_entries.get(i)), SIDE_OF.get(don_entries.get(i))
        )
        assert sig.side == expected, f"bar {i}: combo {sig.side} != union {expected}"
        checked += 1
    assert checked == len(set(bol_entries) | set(don_entries))


@pytest.mark.parametrize("fixture", ["BTCUSDT_1d.csv", "SOLUSDT_1d.csv"])
def test_combo_no_signal_where_neither_member_fires(fixture):
    df = _load(fixture)
    bol_entries = set(bol.entries_for_frame(df))
    don_entries = set(don.entries_for_frame(df))
    quiet = [i for i in range(WARMUP, len(df)) if i not in bol_entries and i not in don_entries]
    assert len(quiet) >= 10
    for i in quiet[:10]:
        assert union.get_signal(df.iloc[: i + 1]).side is None, f"bar {i} fired with no member entry"


# ---------------------------------------------------------------------------
# 2. Bracket preservation + price anchoring
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fixture", ["BTCUSDT_1d.csv", "SOLUSDT_1d.csv"])
def test_combo_bracket_preserved_single_member(fixture):
    df = _load(fixture)
    bol_entries = dict(bol.entries_for_frame(df))
    don_entries = dict(don.entries_for_frame(df))
    # Bollinger-only bars -> BR24 distances; donchian-only -> BR26.
    for entries, other, module in (
        (bol_entries, don_entries, bol),
        (don_entries, bol_entries, don),
    ):
        for i in sorted(set(entries) - set(other))[:3]:
            frame = df.iloc[: i + 1]
            sig = union.get_signal(frame)
            member = module.get_signal(frame)
            assert sig.side == member["side"]
            entry = float(frame["close"].iloc[-1])
            if sig.side == "BUY":
                assert sig.sl == pytest.approx(entry - member["sl_dist"])
                assert sig.tp == pytest.approx(entry + member["tp_dist"])
                assert sig.sl < entry < sig.tp
            else:
                assert sig.sl == pytest.approx(entry + member["sl_dist"])
                assert sig.tp == pytest.approx(entry - member["tp_dist"])
                assert sig.tp < entry < sig.sl


@pytest.mark.parametrize("fixture", ["BTCUSDT_1d.csv", "SOLUSDT_1d.csv"])
def test_combo_both_agree_uses_donchian_bracket(fixture):
    df = _load(fixture)
    bol_entries = dict(bol.entries_for_frame(df))
    don_entries = dict(don.entries_for_frame(df))
    both = [i for i in bol_entries if i in don_entries and bol_entries[i] == don_entries[i]]
    assert both, "fixture must contain a both-agree bar"
    for i in both[:3]:
        frame = df.iloc[: i + 1]
        sig = union.get_signal(frame)
        don_sig = don.get_signal(frame)
        assert sig.side == don_sig["side"]
        assert sig.bracket_member == "donchian"
        assert "donchian" in sig.members and "bollinger" in sig.members
        entry = float(frame["close"].iloc[-1])
        if sig.side == "BUY":
            assert sig.sl == pytest.approx(entry - don_sig["sl_dist"])
            assert sig.tp == pytest.approx(entry + don_sig["tp_dist"])
        else:
            assert sig.sl == pytest.approx(entry + don_sig["sl_dist"])
            assert sig.tp == pytest.approx(entry - don_sig["tp_dist"])


# ---------------------------------------------------------------------------
# 3. Runner consumption shape + _get_active_signal
# ---------------------------------------------------------------------------

def test_combo_signal_shape_for_runner():
    df = _load("BTCUSDT_1d.csv")
    i = sorted(set(dict(bol.entries_for_frame(df))))[0]
    sig = union.get_signal(df.iloc[: i + 1])
    assert sig.side in ("BUY", "SELL")
    assert sig.sl is not None and sig.tp is not None
    assert sig.confidence is None  # unknown — never fabricated
    assert sig.strategy_type == "RULE_BASED"
    assert sig.win_rate_prior == pytest.approx(0.351613)
    # The runner's first consumption branch reads .side/.sl/.tp directly.
    assert hasattr(sig, "side") and hasattr(sig, "sl") and hasattr(sig, "tp")


def test_get_active_signal_loads_combo_by_constant():
    df = _load("BTCUSDT_1d.csv")
    sig, name = runner._get_active_signal(df)
    assert name == "strategy_bollinger_donchian_union"
    assert name == runner.FROZEN_STRATEGY
    assert sig.side in ("BUY", "SELL", None)


# ---------------------------------------------------------------------------
# 4. Frozen constants + config record
# ---------------------------------------------------------------------------

def test_frozen_constants():
    assert runner.FROZEN_STRATEGY == "strategy_bollinger_donchian_union"
    assert runner.FROZEN_TIMEFRAME == "1d"
    assert list(runner.FROZEN_SYMBOLS) == list(CRYPTO30_SYMBOLS)
    assert len(runner.FROZEN_SYMBOLS) == 30
    assert runner.FROZEN_PARAMS["declaration"] == "decl_0044_823c2f7c91"
    assert runner.FROZEN_PARAMS["trial"] == 4023
    assert runner.FROZEN_PARAMS["bollinger"]["bracket"] == "BR24"
    assert runner.FROZEN_PARAMS["donchian"]["bracket"] == "BR26"
    assert runner.FROZEN_PARAMS["win_rate_prior"] == pytest.approx(0.351613)


def test_union_config_record():
    cfg = BOLLINGER_DONCHIAN_UNION_STRATEGY
    assert cfg["DECLARATION"] == "decl_0044_823c2f7c91"
    assert cfg["TRIAL"] == 4023
    assert cfg["TIMEFRAME"] == "1d"
    assert cfg["OOS_TRADES"] == 930
    assert cfg["OOS_WIN_RATE"] == pytest.approx(0.351613)
    assert cfg["OOS_PROFIT_FACTOR"] == pytest.approx(1.3092)
    assert cfg["OOS_EXPECTANCY_PCT"] == pytest.approx(2.6586)
    assert cfg["HOLDOUT_TRADES"] == 317
    # Forward-runner only: the union is NOT a daemon lane.
    from config_strategy import PRODUCTION_STRATEGY_REGISTRY
    assert "bollinger_donchian_union" not in PRODUCTION_STRATEGY_REGISTRY


# ---------------------------------------------------------------------------
# 5. Panel loop helpers
# ---------------------------------------------------------------------------

def test_bar_timedelta():
    assert runner._bar_timedelta("1d") == pd.Timedelta(hours=24)
    assert runner._bar_timedelta("1h") == pd.Timedelta(hours=1)
    assert runner._bar_timedelta("4h") == pd.Timedelta(hours=4)
    assert runner._bar_timedelta("bogus") == pd.Timedelta(hours=1)


def test_paper_exit_positions_symbol_filter(tmp_path):
    from paper_engine.portfolio import PaperPortfolio

    pf = PaperPortfolio(filename=str(tmp_path / "paper_portfolio.json"))
    pf.add_position("p-btc", "BTCUSDT", "LONG", 100.0, 1.0,
                    metadata={"sl": 95.0, "tp": 110.0})
    pf.add_position("p-sol", "SOLUSDT", "LONG", 50.0, 1.0,
                    metadata={"sl": 45.0, "tp": 60.0})
    # BTCUSDT bar breaches BOTH stops (low 44 < 45 and < 95).
    btc = pd.DataFrame([{"open": 100.0, "high": 101.0, "low": 44.0, "close": 96.0}])
    runner.paper_exit_positions(pf, {"BTCUSDT": 96.0}, btc, symbol="BTCUSDT")
    assert pf.positions["p-btc"]["status"] == "CLOSED"
    assert pf.positions["p-sol"]["status"] == "OPEN"  # never compared to BTC's bar
    # Legacy unfiltered call would have closed SOL too — pin the old hazard:
    pf2 = PaperPortfolio(filename=str(tmp_path / "paper_portfolio2.json"))
    pf2.add_position("p-sol", "SOLUSDT", "LONG", 50.0, 1.0,
                     metadata={"sl": 45.0, "tp": 60.0})
    runner.paper_exit_positions(pf2, {"BTCUSDT": 96.0}, btc)
    assert pf2.positions["p-sol"]["status"] == "CLOSED"
