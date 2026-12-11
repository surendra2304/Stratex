"""strategy_ensemble_book_4023 — BOL20+DON ensemble book (TASK-STR-EXP-001 slice 2).

Thin daemon-facing module for the self-experiment loop's decl_0044
book (loop trial 4023): equal-weight combination of bollinger_trend
p20_sd2.0 and donchian_turtle n55_b26, both @ crypto30 1d. The
execution engine lives in strategies/ensemble_book.py; the canonical
book definition lives in strategies/ensemble_books.py. This module
only binds the book to the daemon's signal interface (get_signal) and
carries the module-level priors the registry reads.

Judged record (self_experiments_data/experiments.jsonl, declaration
decl_0044_823c2f7c91, admission FORWARD_TEST): pooled 930 OOS trades
(632 bollinger + 298 donchian), 327 wins, win rate 0.351613,
expectancy +2.6586%/trade, PF 1.3092, folds 3/5 positive (W1 +2.70%,
W2 +2.81%, W3 +8.44%, W4 -1.41%, W5 -1.10%), holdout 317 trades at
+2.7252%/trade, p 0.000393 one-sided. The loop's verdict was
FORWARD_TEST — the second tier cleared (expectancy>0, PF>=1.2,
>=200 trades, holdout>0) but the full frozen bar was NOT met
(folds 3/5 < 4/5, Bonferroni FAIL) — not a promotion, not VALIDATED;
demo forward evidence decides it.

The loop admitted this book to its own data-dir registry under
selfexp_combo_c63c22931f3a with execution PENDING_ENSEMBLE_MODULE
(admissions.py's honest limit: the daemon fail-closes an admitted
combination until the slice-2 ensemble module lands). This module +
the config_strategy entry are that slice-2 registration — the
daemon-side executable record of the same book; the two records
coexist (different keys, no collision — the ensemble_book_3900
precedent).

DISTINCT from strategy_bollinger_donchian_union, the paper forward
runner's rebind module for the same declaration: that module applies
its own union rule (one signal per bar, the donchian bracket on
both-agree bars) inside the preregistered paper experiment
(forward_exp_decl0044_union). This book runs the EXP-002 engine
semantics — per-symbol netting with the equal-weight mean bracket of
the same-direction signalling members. Different execution objects
on the same judged record; their forward records are never blended.

CORRELATION CONTROLS (independent review of decl_0044, 2026-12-03 —
both members are breakout/momentum streams, so they fire together in
trends and fail together in chop; the judged union counted those
overlaps as independent trades, the live book must not):
  * DOUBLE-FIRE DEDUPE: when both members signal the same
    symbol+direction on the same bar, the book takes ONE entry — the
    engine nets the members into a single position per
    (strategy, symbol), sized once at the lane's 0.1% risk/trade.
    Never two entries, never 2x size (the review's 1.25x cap is met
    with margin: the net position is 1.0x).
  * CONFLICT RULE: opposite-direction signals on the same
    symbol/bar net to zero -> NO TRADE (abstain). Never
    last-writer-wins, never a subset trade.
  * EXIT OWNERSHIP: the ENSEMBLE owns the exit. The live position is
    one net position attributed to this book, so it carries ONE
    unified bracket — the equal-weight mean of the same-direction
    signalling members' judged brackets (the EXP-002 engine pattern
    every book uses; when only one member signals, the unified
    bracket is that member's). Per-member exits are impossible on a
    netted position and are NOT silently mixed: this deliberately
    differs from the admission text's per-member-bracket wording and
    from the paper-runner union module's chosen-member bracket, and
    the difference is disclosed here and in the config entry's
    reason, not buried.
  * RISK CEILING: the fleet's frozen lane terms bind at the
    BOOK/account level, never per member — 0.1% risk per trade on
    venue equity, 2% aggregate heat cap for the book as one strategy,
    3% daily breaker, kill at expectancy < 0 or PF < 1.0 after >= 50
    closed trades (config entry + measurement/forward_guard.py).
    This module loosens none of them.

Execution state: EVALUATING — both member modules are on main and
governed FORWARD_TEST. The book still needs the allowlist append at
deploy (STRATEX_STRATEGY_ALLOWLIST) to be scanned by the daemon.
"""

from strategies.ensemble_book import BookState, evaluate_book
from strategies.ensemble_books import BOOKS

BOOK = BOOKS["ensemble_book_4023"]

_STRATEGY_TYPE = "ENSEMBLE_BOOK"
_OOS_WIN_RATE_PRIOR = BOOK.win_rate
_RR_RATIO = round(
    sum(m.rr_ratio for m in BOOK.members) / len(BOOK.members), 4
)

_STATE = BookState()


def get_signal(df, symbol=None, timeframe=None, venue=None):
    """Daemon signal interface (context-aware: symbol/timeframe/venue).

    The registry detects the extended signature and passes context;
    without it the engine refuses mixed-panel/mixed-timeframe books.
    """
    return evaluate_book(
        BOOK, df, symbol=symbol, timeframe=timeframe, venue=venue, state=_STATE
    )
