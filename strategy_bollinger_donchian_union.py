"""strategy_bollinger_donchian_union — Stratex forward-runner rebind for
declaration decl_0044 (trial 4023).

Judged record (self_experiments_data/experiments.jsonl, declaration
``decl_0044_823c2f7c91``, trial 4023, admission FORWARD_TEST):
  members bollinger_trend/p20_sd2.0@crypto30/1d + donchian_turtle/n55_b26
  @crypto30/1d, panel crypto30, timeframe 1d. Hypothesis: "Combining
  bollinger_trend/p20_sd2.0@crypto30/1d + donchian_turtle/n55_b26@crypto30/1d
  (@ crypto30 1d) as an equal-standing union of their judged OOS trade
  streams will clear the frozen bar better than the members' individual
  records suggest, because the member mechanisms differ (2-stream
  combination). Judged pooled, pre-declared, on RD-002 OOS folds W1-W5
  (2024-07-01..2026-07-01)."
  Pooled OOS: 930 trades (632 bollinger + 298 donchian), wins 327,
  win rate 0.351613, expectancy +2.6586%/trade, PF 1.3092, gross
  profit 104.6919 / gross loss 79.9671; folds 3/5 positive
  (W1 +2.70%, W2 +2.81%, W3 +8.44%, W4 -1.41%, W5 -1.10%);
  holdout 317 trades, expectancy +2.7252%; t 3.3577, p 0.000393.
  Admission checks: expectancy>0 PASS, PF>=1.2 PASS, trades>=200 PASS,
  folds>=4/5 FAIL, Bonferroni FAIL, holdout expectancy>0 PASS —
  "second tier cleared ... full bar not met on: folds_gte_4_of_5,
  bonferroni — demo forward evidence decides it".

Union semantics (live operationalisation of the judged pooled streams):
  LONG  if either member longs and neither shorts;
  SHORT if either member shorts and neither longs;
  conflict (one longs, one shorts) -> no signal (fail-closed);
  neither -> no signal.
  Each member keeps its OWN judged exit bracket, carried as distances
  and re-anchored to the entry price here: bollinger BR24 (SL 2.0 x
  ATR(14), TP 4.0 x ATR(14)), donchian BR26 (SL 2.0 x ATR(14),
  TP 6.0 x ATR(14)). There is no single combo bracket in the judged
  record, so none is invented.

Deviation from the judged object, disclosed: the judged union counted
the two members' trade streams independently, so a bar where BOTH
members fire the same direction produced TWO judged trades. The
forward runner takes one signal per symbol per cycle, so the combo
emits ONE signal for that bar, using the donchian bracket (higher
judged PF 1.6502 vs bollinger 1.1474). The paired verifier and the
coordinator may rule otherwise before merge.

Return contract (paper_forward_runner): get_signal(df) returns a
``ComboSignal`` object — NOT the members' dict shape — because the
runner consumes ``.side`` / ``.sl`` / ``.tp`` / ``.confidence`` and
the profitability gate reads ``.strategy_type`` / ``.win_rate_prior``
via getattr (a dict would read as UNKNOWN and be rejected). ``sl`` /
``tp`` are ABSOLUTE PRICES anchored at the last closed bar's close
(the runner's paper_execute and paper_exit_positions compare against
absolute prices); the members' ``sl_dist`` / ``tp_dist`` are
distances and are converted here. ``confidence`` is None (the members
report no calibrated confidence — the runner records
UNKNOWN_NOT_ESTIMATED). ``win_rate_prior`` is the decl_0044 pooled
OOS win rate 0.351613.

Governance: FORWARD_TEST, demo only. This module is forward-runner
only — it is NOT in PRODUCTION_STRATEGY_REGISTRY and the daemon
never evaluates it. The preregistered experiment is
forward_exp_decl0044_union (see paper_forward_runner).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import strategy_bollinger_trend_p20 as _bollinger
import strategy_donchian_turtle as _donchian
from strategy_donchian_turtle import _closed_frame as _closed_frame_1d

try:
    from config_strategy import BOLLINGER_DONCHIAN_UNION_STRATEGY as _CFG
except Exception:  # pragma: no cover - standalone fallback
    _CFG = {}

TIMEFRAME = str(_CFG.get("TIMEFRAME", "1d"))
WIN_RATE_PRIOR = float(_CFG.get("OOS_WIN_RATE", 0.351613))

_STRATEGY_TYPE = "RULE_BASED"


@dataclass(frozen=True)
class ComboSignal:
    """Runner signal: side BUY/SELL/None, sl/tp absolute prices."""

    side: Optional[str]  # "BUY" | "SELL" | None
    sl: Optional[float]  # absolute stop price (None when no signal)
    tp: Optional[float]  # absolute take-profit price (None when no signal)
    confidence: Optional[float] = None
    strategy_type: str = _STRATEGY_TYPE
    win_rate_prior: float = WIN_RATE_PRIOR
    # Which member(s) fired, and whose bracket the prices use.
    members: Tuple[str, ...] = ()
    bracket_member: Optional[str] = None


def union_side(bol_side: Optional[str], don_side: Optional[str]) -> Optional[str]:
    """Pure union rule over the members' sides (BUY/SELL/None).

    LONG (BUY) if either longs and neither shorts; SHORT (SELL) if
    either shorts and neither longs; conflict or neither -> None.
    """
    longs = (bol_side == "BUY") or (don_side == "BUY")
    shorts = (bol_side == "SELL") or (don_side == "SELL")
    if longs and shorts:
        return None  # conflict — fail closed
    if longs:
        return "BUY"
    if shorts:
        return "SELL"
    return None


def _member_signal(module: Any, frame) -> Dict[str, Any]:
    """Call a member's get_signal; any failure is a no-signal, never an
    exception (the runner logs STRATEGY_ERROR only when the combo itself
    cannot produce a signal object)."""
    try:
        sig = module.get_signal(frame)
    except Exception:
        return {"side": None}
    return sig if isinstance(sig, dict) else {"side": None}


def get_signal(df) -> ComboSignal:
    """Evaluate the last closed 1d bar under both members; union result."""
    none_signal = ComboSignal(side=None, sl=None, tp=None)
    try:
        if df is None or len(df) == 0:
            return none_signal
        frame = _closed_frame_1d(df)
        if len(frame) == 0:
            return none_signal
        bol = _member_signal(_bollinger, frame)
        don = _member_signal(_donchian, frame)
        side = union_side(bol.get("side"), don.get("side"))
        if side is None:
            return none_signal
        fired = tuple(
            name
            for name, sig in (("bollinger", bol), ("donchian", don))
            if sig.get("side") == side
        )
        if not fired:
            return none_signal
        # Both-agree bar: one signal per symbol per cycle, so use the
        # donchian bracket (higher judged PF 1.6502 vs 1.1474). Disclosed
        # deviation from the judged two-stream count — see docstring.
        if "donchian" in fired:
            chosen, bracket_member = don, "donchian"
        else:
            chosen, bracket_member = bol, "bollinger"
        sl_dist = chosen.get("sl_dist")
        tp_dist = chosen.get("tp_dist")
        if sl_dist is None or tp_dist is None:
            return none_signal
        entry = float(frame["close"].iloc[-1])
        if not (entry > 0 and sl_dist > 0 and tp_dist > 0):
            return none_signal
        # NOTE: tp may compute to a non-positive price on a crashed symbol
        # (ATR-based distance larger than the entry price — e.g. SOLUSDT
        # at $11.70 with a 6x ATR take-profit distance of $25.02). That is
        # the judged bracket's honest level, so it is returned as computed,
        # NOT clamped or dropped: the profitability gate rejects
        # non-positive levels with INVALID_PRICE_NUMERICS (verified in the
        # rebind dry-run), so such signals fail closed there and are never
        # traded. Clamping would invent a level the harness never judged;
        # dropping the signal here would under-sample the judged stream
        # silently. The gate's rejection is the honest, logged outcome.
        if side == "BUY":
            sl = entry - float(sl_dist)
            tp = entry + float(tp_dist)
        else:
            sl = entry + float(sl_dist)
            tp = entry - float(tp_dist)
        return ComboSignal(
            side=side,
            sl=sl,
            tp=tp,
            confidence=None,
            strategy_type=_STRATEGY_TYPE,
            win_rate_prior=WIN_RATE_PRIOR,
            members=fired,
            bracket_member=bracket_member,
        )
    except Exception:
        return none_signal
