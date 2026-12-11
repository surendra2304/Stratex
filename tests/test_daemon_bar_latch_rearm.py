"""Bar-latch re-arm on external flat (2026-12-11 account-reset incident).

The owner reset the demo account; the venue book went flat outside the
daemon, but _last_signal_bar had already consumed the current closed
bars' signals while the old positions were open, so nothing re-entered
until the next bar close. These tests pin the fix:

1. Tracked positions + live book confirmed empty -> latch keys for that
   venue only are cleared (other venues untouched).
2. Non-empty -> flat transition across scans re-arms even when tracking
   was already popped.
3. Unknown venue state (read returns None / raises) is never flat.
4. A venue still tracked non-flat after reconciliation is not re-armed.
5. Re-arm is once per flat transition: a second flat scan with no
   intervening non-empty book does not clear newly latched bars
   (bounded duplicate-entry risk; re-fired signals re-latch).
"""

from types import SimpleNamespace

from autonomy.run_daemon import StratexTradingEngine

VENUE = "binance_futures"
OTHER = "oanda"
BAR = "2026-12-11 12:00:00+00:00"


class FakeAdapter:
    def __init__(self, live):
        self.live = live  # list, None (unknown), or Exception

    def get_positions_or_none(self):
        if isinstance(self.live, Exception):
            raise self.live
        return self.live


def _engine(adapters, tracked=None, latch=None):
    eng = object.__new__(StratexTradingEngine)
    eng.engine = SimpleNamespace(
        venues=adapters,
        positions=dict(tracked or {}),
    )
    eng._last_signal_bar = dict(latch or {})
    eng._venue_book_nonempty = {}
    eng._pending_latch_rearm_venues = set()
    return eng


def _latch(venue=VENUE):
    return {
        ("strat_a", venue, "BTCUSDT", "4h", BAR): True,
        ("strat_b", venue, "ETHUSDT", "1d", BAR): True,
        ("strat_a", OTHER, "EURUSD", "1d", BAR): True,
    }


def test_vanished_tracked_positions_rearm_venue_latch_only():
    eng = _engine(
        {VENUE: FakeAdapter([]), OTHER: FakeAdapter([])},
        tracked={f"{VENUE}:BTCUSDT": object()},
        latch=_latch(),
    )
    eng._observe_venue_book_flat()
    # Reconciliation books/pops the vanished position.
    eng.engine.positions.clear()
    cleared = eng._rearm_signal_latch_after_reconcile()
    assert cleared == 2
    assert list(eng._last_signal_bar) == [("strat_a", OTHER, "EURUSD", "1d", BAR)]


def test_nonempty_to_flat_transition_rearms():
    adapter = FakeAdapter([SimpleNamespace(symbol="BTCUSDT")])
    eng = _engine({VENUE: adapter}, latch=_latch())
    eng._observe_venue_book_flat()
    assert eng._rearm_signal_latch_after_reconcile() == 0
    assert len(eng._last_signal_bar) == 3
    adapter.live = []
    eng._observe_venue_book_flat()
    assert eng._rearm_signal_latch_after_reconcile() == 2


def test_unknown_venue_state_is_never_flat():
    for live in (None, RuntimeError("api down")):
        eng = _engine(
            {VENUE: FakeAdapter(live)},
            tracked={f"{VENUE}:BTCUSDT": object()},
            latch=_latch(),
        )
        eng._observe_venue_book_flat()
        eng.engine.positions.clear()
        assert eng._rearm_signal_latch_after_reconcile() == 0
        assert len(eng._last_signal_bar) == 3


def test_still_tracked_after_reconcile_not_rearmed():
    eng = _engine(
        {VENUE: FakeAdapter([])},
        tracked={f"{VENUE}:BTCUSDT": object()},
        latch=_latch(),
    )
    eng._observe_venue_book_flat()
    # Reconciliation failed to pop it: book not proven flat.
    assert eng._rearm_signal_latch_after_reconcile() == 0
    assert len(eng._last_signal_bar) == 3


def test_rearm_once_per_flat_transition():
    eng = _engine(
        {VENUE: FakeAdapter([])},
        tracked={f"{VENUE}:BTCUSDT": object()},
        latch=_latch(),
    )
    eng._observe_venue_book_flat()
    eng.engine.positions.clear()
    assert eng._rearm_signal_latch_after_reconcile() == 2
    # Signals re-fire and re-latch; book stays flat (entries gated).
    eng._last_signal_bar[("strat_a", VENUE, "BTCUSDT", "4h", BAR)] = True
    eng._observe_venue_book_flat()
    assert eng._rearm_signal_latch_after_reconcile() == 0
    assert ("strat_a", VENUE, "BTCUSDT", "4h", BAR) in eng._last_signal_bar


def test_flat_from_startup_does_not_clear():
    eng = _engine({VENUE: FakeAdapter([])}, latch=_latch())
    eng._observe_venue_book_flat()
    assert eng._rearm_signal_latch_after_reconcile() == 0
    assert len(eng._last_signal_bar) == 3
