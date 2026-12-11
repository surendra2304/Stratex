"""TASK-STR-EXP-001 slice 2: the decl_0044 ensemble book module tests.

Slice 1 (the self-experiment loop) admitted the decl_0044 combination
— bollinger_trend p20_sd2.0 + donchian_turtle n55_b26 @ crypto30 1d —
to the FORWARD_TEST lane, but an admitted combination has no
executable ensemble module, so the daemon's governance fail-closed
it (admissions.py's honest limit, execution PENDING_ENSEMBLE_MODULE).
This slice is the daemon-side executable registration of that book,
following the TASK-STR-EXP-002 pattern exactly: a canonical Book in
strategies/ensemble_books.py, a FORWARD_TEST entry in
config_strategy.py, and the thin module
strategy_ensemble_book_4023.py.

Covers, in order:
  1. Book construction from the decl_0044 judged record (pinned
     literals from self_experiments_data/experiments.jsonl,
     declaration decl_0044_823c2f7c91, loop trial 4023 — the same
     figures strategy_bollinger_donchian_union.py carries for the
     paper forward runner's rebind of the same declaration).
  2. The pooled figures derive from the members' own governed
     records (632 bollinger trades @ +1.2651%, 298 donchian trades
     @ +5.614% -> 930 trades @ +2.6586%).
  3. Governance classification: FORWARD_TEST via the daemon's own
     governance_status_for, lane priors intact; the config entry
     agrees with the canonical BOOKS dict.
  4. The loop admission for decl_0044 maps onto this book
     (book_from_admission over its two stream ids), and the loop's
     admission key differs from the daemon-side key (no collision —
     the two records coexist, the ensemble_book_3900 precedent).
  5. Evaluation: the real book evaluates (both member modules are on
     main and governed FORWARD_TEST) — NO_SIGNAL on a flat frame, no
     refusal; the two-member netting arithmetic on fake members.
  6. Registry + daemon wiring: the registry discovers the module as a
     context-aware FORWARD_TEST book on the CRYPTO30 lane universe,
     execute_strategy is demo-venue gated, and the daemon's forward
     protocol entries / lane tag cover it.
  7. Stop-cap: the book's 0.50 override covers both members' measured
     maximum judged stops (FWD-012, capcheck_books.json).
  8. Correlation controls (independent review of decl_0044,
     2026-12-03): same-bar double-fire collapses to ONE bounded
     entry (never two entries, never 2x size); the ensemble owns
     ONE unified exit bracket; the config entry's risk terms are
     the frozen lane constants from self_experiments/bounds.py,
     applied at book level.

No test touches the network, the bridge, or a live venue.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from strategies.ensemble_book import (  # noqa: E402
    BookState,
    book_from_admission,
    book_from_registry_entry,
    evaluate_book,
)
from strategies.ensemble_books import BOOKS  # noqa: E402

KEY = "ensemble_book_4023"
MODULE = "strategy_ensemble_book_4023"
MEMBER_STREAMS = (
    "bollinger_trend__p20_sd2.0__at__crypto30__1d",
    "donchian_turtle__n55_b26__at__crypto30__1d",
)


def _frame(n=300, close=100.0, start="2024-01-01"):
    idx = pd.date_range(start, periods=n, freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1.0,
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# 1. Book construction from the decl_0044 judged record
# ---------------------------------------------------------------------------

def test_book_figures_match_decl0044_record():
    book = BOOKS[KEY]
    assert book.trial == 4023
    # The loop's verdict was FORWARD_TEST (second tier) — NOT the
    # "PROVEN" the 8 EXP-002 books carry: folds 3/5 < 4/5 and
    # Bonferroni FAIL on the decl_0044 record.
    assert book.verdict == "FORWARD_TEST"
    assert book.source == "LOOP"
    assert book.trades == 930
    assert book.expectancy == pytest.approx(0.026586, abs=1e-6)
    assert book.pf == pytest.approx(1.3092, abs=1e-4)
    assert book.win_rate == pytest.approx(0.3516, abs=1e-4)
    assert book.edge_bps == pytest.approx(265.9, abs=0.05)
    assert book.folds == "3/5"
    assert tuple(m.key for m in book.members) == (
        "bollinger_trend", "donchian_turtle")
    assert tuple(m.cell for m in book.members) == ("p20_sd2.0", "n55_b26")
    assert tuple(m.module for m in book.members) == (
        "strategy_bollinger_trend_p20", "strategy_donchian_turtle")
    assert all(m.panel == "crypto30" and m.timeframe == "1d"
               for m in book.members)
    assert all(m.venue == "binance_futures" for m in book.members)
    assert tuple(m.stream_id for m in book.members) == MEMBER_STREAMS


def test_module_level_priors():
    import strategy_ensemble_book_4023 as mod

    assert mod.BOOK is BOOKS[KEY]
    assert mod._STRATEGY_TYPE == "ENSEMBLE_BOOK"
    assert mod._OOS_WIN_RATE_PRIOR == pytest.approx(0.3516)
    # Mean of the members' judged RR (bollinger BR24 4.0/2.0,
    # donchian BR26 6.0/2.0).
    assert mod._RR_RATIO == pytest.approx(2.5)


# ---------------------------------------------------------------------------
# 2. Pooled figures derive from the members' governed records
# ---------------------------------------------------------------------------

def test_pooled_figures_derive_from_member_records():
    from config_strategy import PRODUCTION_STRATEGY_REGISTRY

    # Member trade counts are the RD-002 pooled OOS records (632
    # bollinger p20, 298 donchian n55_b26 — the figures in the member
    # modules' docstrings and the decl_0044 record itself).
    bol = PRODUCTION_STRATEGY_REGISTRY["bollinger_trend_p20"]
    don = PRODUCTION_STRATEGY_REGISTRY["donchian_turtle"]
    n_bol, n_don = 632, 298
    book = BOOKS[KEY]
    assert n_bol + n_don == book.trades == 930
    pooled_edge = (
        n_bol * bol["expected_net_edge_bps"]
        + n_don * don["expected_net_edge_bps"]
    ) / (n_bol + n_don)
    assert pooled_edge == pytest.approx(265.86, abs=0.01)
    assert book.edge_bps == pytest.approx(pooled_edge, abs=0.05)
    pooled_wr = (
        n_bol * bol["oos_win_rate_prior"] + n_don * don["oos_win_rate_prior"]
    ) / (n_bol + n_don)
    assert book.win_rate == pytest.approx(pooled_wr, abs=1e-4)
    # 327 pooled wins on the decl_0044 record.
    assert round(pooled_wr * 930) == 327


# ---------------------------------------------------------------------------
# 3. Governance classification + config/canonical agreement
# ---------------------------------------------------------------------------

def test_governance_classification_is_forward_test():
    from config_strategy import PRODUCTION_STRATEGY_REGISTRY
    from strategies.strategy_registry import governance_status_for

    assert governance_status_for(MODULE) == "FORWARD_TEST"
    entry = PRODUCTION_STRATEGY_REGISTRY[KEY]
    assert entry["status"] == "FORWARD_TEST"
    assert entry["forward_protocol"] is True
    assert entry["forward_lane"] == "FORWARD_TEST"
    assert entry["runtime_priors_nulled"] is False
    assert entry["oos_win_rate_prior"] == pytest.approx(
        BOOKS[KEY].win_rate, abs=1e-4)
    assert entry["expected_net_edge_bps"] == pytest.approx(
        BOOKS[KEY].edge_bps, abs=0.05)
    assert entry["max_stop_pct"] == pytest.approx(BOOKS[KEY].max_stop_pct)
    assert entry["execution"] == BOOKS[KEY].execution
    assert entry["declaration_id"] == "decl_0044_823c2f7c91"
    assert not entry.get("validated_assets")


def test_config_entry_agrees_with_canonical_book():
    from config_strategy import PRODUCTION_STRATEGY_REGISTRY

    entry = PRODUCTION_STRATEGY_REGISTRY[KEY]
    rebuilt = book_from_registry_entry(KEY, entry)
    canonical = BOOKS[KEY]
    assert rebuilt.trial == canonical.trial == 4023
    assert rebuilt.verdict == canonical.verdict == "FORWARD_TEST"
    assert rebuilt.source == canonical.source == "LOOP"
    assert rebuilt.trades == canonical.trades
    assert rebuilt.pf == pytest.approx(canonical.pf, abs=1e-4)
    assert rebuilt.win_rate == pytest.approx(canonical.win_rate, abs=1e-4)
    assert rebuilt.folds == canonical.folds == "3/5"
    assert rebuilt.max_stop_pct == pytest.approx(canonical.max_stop_pct)
    assert len(rebuilt.members) == len(canonical.members)
    for got, want in zip(rebuilt.members, canonical.members):
        assert got.module == want.module
        assert got.key == want.key
        assert got.cell == want.cell
        assert got.panel == want.panel
        assert got.timeframe == want.timeframe
        assert got.venue == want.venue
        assert got.sl_atr == want.sl_atr
        assert got.tp_atr == want.tp_atr


# ---------------------------------------------------------------------------
# 4. The loop admission maps onto this book; keys coexist
# ---------------------------------------------------------------------------

def _loop_admission_decl0044():
    """A loop admission entry in exactly the shape admit() produces
    (TASK-STR-EXP-001), for decl_0044."""
    return {
        "status": "FORWARD_TEST",
        "version": "v1.0.0 (TASK-STR-EXP-001)",
        "timeframe": "1d",
        "execution_model": "RULE_BASED",
        "oos_win_rate_prior": 0.3516,
        "total_friction_bps": 16.0,
        "expected_net_edge_bps": 265.9,
        "minimum_required_edge": 0.0005,
        "lane_assets": ["BTCUSDT"],
        "validated_assets": [],
        "forward_protocol": True,
        "risk_per_trade_pct": 0.001,
        "max_heat_pct": 0.02,
        "forward_lane": "FORWARD_TEST",
        "self_experiment": True,
        "self_experiment_verdict": "FORWARD_TEST",
        "declaration_id": "decl_0044_823c2f7c91",
        "members": list(MEMBER_STREAMS),
        "execution": "PENDING_ENSEMBLE_MODULE",
        "reason": (
            "TASK-STR-EXP-001 SELF-EXPERIMENT admission "
            "(FORWARD_TEST): combination of "
            "bollinger_trend__p20_sd2.0__at__crypto30__1d, "
            "donchian_turtle__n55_b26__at__crypto30__1d @ crypto30 1d "
            "judged pooled on stored OOS trades (declaration "
            "decl_0044_823c2f7c91, global trial N=4023): expectancy "
            "+2.6586%/trade, PF 1.3092, 930 OOS trades, 3/5 positive "
            "folds."
        ),
    }


def test_book_from_loop_admission_matches_canonical():
    metrics = {"trades": 930, "expectancy": 0.026586, "pf": 1.3092,
               "win_rate": 0.3516, "folds": "3/5"}
    book = book_from_admission(
        _loop_admission_decl0044(), "selfexp_combo_c63c22931f3a",
        metrics=metrics)
    canonical = BOOKS[KEY]
    assert book.trial == 4023
    assert book.verdict == "FORWARD_TEST"
    assert book.source == "LOOP"
    assert book.trades == canonical.trades
    assert book.pf == pytest.approx(canonical.pf, abs=1e-4)
    assert book.win_rate == pytest.approx(canonical.win_rate, abs=1e-4)
    assert len(book.members) == len(canonical.members)
    for got, want in zip(book.members, canonical.members):
        assert got.module == want.module
        assert got.key == want.key
        assert got.cell == want.cell
        assert got.panel == want.panel
        assert got.timeframe == want.timeframe
        assert got.venue == want.venue
        assert got.sl_atr == want.sl_atr
        assert got.tp_atr == want.tp_atr


def test_admission_key_differs_from_daemon_key():
    # Direct import, NOT pytest.importorskip (PR #3344 review fix):
    # this test guards the admission-key / daemon-key coexistence —
    # a silent skip would leave the merged_registry collision
    # protection unverified. self_experiments is an in-repo package,
    # not an optional dependency.
    from self_experiments.admissions import key_for

    admission_key = key_for(tuple(sorted(MEMBER_STREAMS)))
    # The loop's own key for this combination (sha over the sorted
    # member stream ids) — pinned so the coexistence is on record:
    # merged_registry() raises on a key collision with a governed
    # entry, so the daemon-side key MUST differ from it.
    assert admission_key == "selfexp_combo_c63c22931f3a"
    assert admission_key != KEY


# ---------------------------------------------------------------------------
# 5. Evaluation
# ---------------------------------------------------------------------------

def test_real_book_evaluates_no_refusal():
    # Both member modules are on main and governed FORWARD_TEST, so
    # the book evaluates: on the flat fixture no member signals, the
    # outcome is None (NO_SIGNAL) on both calls and NO refusal is
    # recorded — the exact opposite of the PENDING_ENSEMBLE_MODULE
    # state this slice removes.
    book = BOOKS[KEY]
    state = BookState()
    assert evaluate_book(book, _frame(), symbol="BTCUSDT",
                         timeframe="1d", venue="binance_futures",
                         state=state) is None
    assert state.refusal_reason(KEY) is None
    assert evaluate_book(book, _frame(), symbol="BTCUSDT",
                         timeframe="1d", venue="binance_futures",
                         state=state) is None


def _fake_module(signal):
    def _get_signal(df):
        return dict(signal) if isinstance(signal, dict) else signal

    return SimpleNamespace(get_signal=_get_signal)


def _install_fakes(monkeypatch, bol_signal, don_signal):
    monkeypatch.setitem(
        sys.modules, "strategy_bollinger_trend_p20",
        _fake_module(bol_signal))
    monkeypatch.setitem(
        sys.modules, "strategy_donchian_turtle",
        _fake_module(don_signal))
    monkeypatch.setattr(
        "strategies.ensemble_book._governance_status",
        lambda _module_name: "FORWARD_TEST",
    )


def test_two_longs_combine_with_mean_bracket(monkeypatch):
    _install_fakes(monkeypatch,
                   {"side": "BUY", "sl_dist": 10.0, "tp_dist": 30.0},
                   {"side": "BUY", "sl_dist": 20.0, "tp_dist": 40.0})
    out = evaluate_book(BOOKS[KEY], _frame(), symbol="BTCUSDT",
                        timeframe="1d", venue="binance_futures",
                        state=BookState())
    assert out is not None
    assert out["side"] == "BUY"
    assert out["sl_dist"] == pytest.approx(15.0)
    assert out["tp_dist"] == pytest.approx(35.0)
    assert out["net"] == 2
    assert out["book"] == KEY
    assert out["strategy_type"] == "ENSEMBLE_BOOK"
    assert out["win_rate_prior"] == pytest.approx(0.3516)


def test_conflicting_members_cancel(monkeypatch):
    # CONFLICT RULE (review requirement): opposite-direction signals
    # on the same symbol/bar ABSTAIN — no trade, never
    # last-writer-wins, never a subset trade.
    _install_fakes(monkeypatch,
                   {"side": "BUY", "sl_dist": 10.0, "tp_dist": 30.0},
                   {"side": "SELL", "sl_dist": 20.0, "tp_dist": 40.0})
    out = evaluate_book(BOOKS[KEY], _frame(), symbol="BTCUSDT",
                        timeframe="1d", venue="binance_futures",
                        state=BookState())
    assert out is None


def test_double_fire_same_bar_is_one_bounded_entry(monkeypatch):
    # DOUBLE-FIRE DEDUPE (review requirement, critical): both
    # breakout members fire the same symbol+direction on the same
    # bar. The judged union counted that as two trades; the live
    # book must take exactly ONE entry — a single signal dict, not
    # two — and its bracket is the members' MEAN (bounded), never
    # the SUM (which would double the stop distance and fake a 2x
    # position under risk-based sizing).
    _install_fakes(monkeypatch,
                   {"side": "BUY", "sl_dist": 10.0, "tp_dist": 30.0},
                   {"side": "BUY", "sl_dist": 20.0, "tp_dist": 40.0})
    out = evaluate_book(BOOKS[KEY], _frame(), symbol="BTCUSDT",
                        timeframe="1d", venue="binance_futures",
                        state=BookState())
    assert isinstance(out, dict), "one entry object, not a list of two"
    assert out["side"] == "BUY"
    # Both members are recorded as having signalled (audit), but the
    # entry is single: net direction +2 collapses to one position.
    assert sorted(k for k, _s in out["members_signalled"]) == [
        "bollinger_trend", "donchian_turtle"]
    assert out["net"] == 2
    # Bounded bracket: the mean, strictly below the 2x sum and at
    # most the larger member's own bracket legs scaled by the
    # review's 1.25x cap on a single member's distance.
    assert out["sl_dist"] == pytest.approx(15.0)
    assert out["tp_dist"] == pytest.approx(35.0)
    assert out["sl_dist"] < 10.0 + 20.0
    assert out["tp_dist"] < 30.0 + 40.0
    assert out["sl_dist"] <= 1.25 * 20.0
    assert out["tp_dist"] <= 1.25 * 40.0


def test_exit_ownership_is_the_ensembles_unified_bracket(monkeypatch):
    # EXIT OWNERSHIP (review requirement): the ensemble owns ONE
    # unified exit for the net position — the equal-weight mean of
    # the signalling members' judged brackets — not one exit per
    # originating member. On a both-agree bar neither member's own
    # bracket survives as the position's bracket; on a single-member
    # bar the unified bracket is that member's (the mean of the
    # signalling set of one).
    _install_fakes(monkeypatch,
                   {"side": "BUY", "sl_dist": 10.0, "tp_dist": 30.0},
                   {"side": "BUY", "sl_dist": 20.0, "tp_dist": 40.0})
    out = evaluate_book(BOOKS[KEY], _frame(), symbol="BTCUSDT",
                        timeframe="1d", venue="binance_futures",
                        state=BookState())
    assert out is not None
    assert (out["sl_dist"], out["tp_dist"]) not in (
        (10.0, 30.0), (20.0, 40.0)), "no member's own bracket owns the exit"
    assert out["sl_dist"] == pytest.approx(15.0)
    assert out["tp_dist"] == pytest.approx(35.0)
    # The unified bracket is what the signal carries as prices too
    # (close 100.0 at the signal bar).
    assert out["sl"] == pytest.approx(85.0)
    assert out["tp"] == pytest.approx(135.0)


def test_single_member_signal_uses_its_own_bracket(monkeypatch):
    _install_fakes(monkeypatch,
                   {"side": None},
                   {"side": "SELL", "sl_dist": 20.0, "tp_dist": 40.0})
    out = evaluate_book(BOOKS[KEY], _frame(), symbol="BTCUSDT",
                        timeframe="1d", venue="binance_futures",
                        state=BookState())
    assert out is not None
    assert out["side"] == "SELL"
    assert out["sl_dist"] == pytest.approx(20.0)
    assert out["tp_dist"] == pytest.approx(40.0)
    assert out["net"] == -1


# ---------------------------------------------------------------------------
# 6. Registry + daemon wiring
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def registry():
    from strategies.strategy_registry import UnifiedStrategyRegistry

    return UnifiedStrategyRegistry()


def test_registry_discovers_book_as_forward_test(registry):
    assert registry._accepts_context.get(MODULE) is True
    spec = registry.get(MODULE)
    assert spec is not None
    assert spec.status == "FORWARD_TEST"
    from config_strategy import CRYPTO30_SYMBOLS

    assert tuple(spec.symbols) == tuple(CRYPTO30_SYMBOLS)
    assert spec.timeframes == ("1d",)


def test_execute_strategy_is_demo_venue_gated(registry):
    # No venue named: the FORWARD_TEST lane hard-blocks (FWD-003).
    out = registry.execute_strategy(MODULE, _frame(), "1d", "BTCUSDT")
    assert out["status"] == "BLOCKED"
    assert out["reason"] == "FORWARD_TEST_REQUIRES_VENUE"
    # Attested demo venue: the book evaluates (NO_SIGNAL on the flat
    # fixture) and the result is tagged as a forward-test evaluation.
    registry.set_demo_venues({"binance_futures", "oanda"})
    try:
        out = registry.execute_strategy(
            MODULE, _frame(), "1d", "BTCUSDT", venue="binance_futures")
        assert out["status"] == "NO_SIGNAL", out
        assert out["forward_test"] is True
    finally:
        registry.set_demo_venues(set())


def test_daemon_wiring_covers_book():
    from autonomy.run_daemon import StratexTradingEngine

    daemon = StratexTradingEngine.__new__(StratexTradingEngine)
    entries = daemon._forward_protocol_entries()
    assert MODULE in entries
    assert daemon._lane_for_strategy(MODULE) == "FORWARD_TEST"


# ---------------------------------------------------------------------------
# 7. Stop-cap
# ---------------------------------------------------------------------------

def test_stop_override_covers_measured_maxima():
    # FWD-012 measured maximum judged stops (fraction of price) for
    # the two member cells, capcheck_books.json — the same table
    # test_exp002 pins.
    measured = {
        ("bollinger_trend", "p20_sd2.0"): 0.3624,
        ("donchian_turtle", "n55_b26"): 0.3624,
    }
    book = BOOKS[KEY]
    for m in book.members:
        assert book.max_stop_pct > measured[(m.key, m.cell)], m.key
    assert book.max_stop_pct == pytest.approx(0.50)


# ---------------------------------------------------------------------------
# 8. Correlation controls: the frozen lane risk ceiling, at book level
# ---------------------------------------------------------------------------

def test_lane_risk_terms_are_the_frozen_ceiling():
    # Review requirement: the fleet's standing risk params are the
    # ceiling and are NOT loosened by this registration — the config
    # entry carries exactly the frozen constants the loop's bounds.py
    # stamps on every admission (0.1% per-trade risk, 2% heat cap,
    # the lane minimum edge), applied to the book as ONE strategy
    # (the registry key is the book; there is no per-member risk
    # field anywhere in the entry).
    # Direct import, NOT pytest.importorskip (PR #3344 review fix):
    # this test is the guard on the frozen risk ceiling — if
    # self_experiments is not importable in CI, the guard must fail
    # loud, never silently skip and look green. self_experiments is
    # an in-repo package (Stratex/ is on sys.path above), not an
    # optional dependency.
    from self_experiments import bounds
    from config_strategy import PRODUCTION_STRATEGY_REGISTRY

    # The frozen constants themselves, asserted directly.
    assert bounds.LANE_RISK_PER_TRADE_PCT == 0.001
    assert bounds.LANE_MAX_HEAT_PCT == 0.02
    assert bounds.LANE_MINIMUM_REQUIRED_EDGE == 0.0005

    entry = PRODUCTION_STRATEGY_REGISTRY[KEY]
    assert entry["risk_per_trade_pct"] == bounds.LANE_RISK_PER_TRADE_PCT == 0.001
    assert entry["max_heat_pct"] == bounds.LANE_MAX_HEAT_PCT == 0.02
    assert entry["minimum_required_edge"] == (
        bounds.LANE_MINIMUM_REQUIRED_EDGE) == 0.0005
    # Kill criteria ride the lane terms in the reason (expectancy /
    # PF kill after >= 50 closed trades), as on every lane entry.
    assert "kill at expectancy < 0 or PF < 1.0 after >= 50 closed trades" \
        in entry["reason"]
    # No member-level risk overrides exist to loosen the ceiling.
    for member in entry["members"]:
        assert "risk_per_trade_pct" not in member
        assert "max_heat_pct" not in member
