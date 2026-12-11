"""
paper_forward_runner.py

Genuine 30-day PAPER Forward Validation Experiment Runner.

CLASSIFICATION RULE (IMMUTABLE):
  Final classification requires BOTH conditions satisfied simultaneously:
    1. Wall-clock duration >= 30 complete calendar days
    2. Closed trades >= 30

  30 trades before 30 days → CONTINUE RUNNING — do NOT classify early.
  30 days with < 30 trades  → INCONCLUSIVE — INSUFFICIENT SAMPLE.
  30 days AND >= 30 trades  → perform full statistical evaluation.

EXPERIMENT: forward_exp_decl0044_union (rebind 2026-12-02: decl_0044 trial 4023)
STRATEGY: Bollinger p20 + Donchian n55 union (crypto30, 1d)
MODE: PAPER ONLY — zero Binance orders placed

FROZEN CONFIGURATION — DO NOT MODIFY DURING EXPERIMENT:
  - Strategy: strategy_bollinger_donchian_union.py (equal-standing union
    of bollinger_trend/p20_sd2.0 and donchian_turtle/n55_b26, each with
    its own judged exit bracket: BR24 SL 2.0 / TP 4.0 and BR26 SL 2.0 /
    TP 6.0 x ATR(14); conflict -> no signal, fail-closed)
  - Features: features.py (add_features)
  - Symbols: CRYPTO30 (30 symbols, frozen list — see FROZEN_SYMBOLS)
  - Timeframe: 1d
  - CostEngine: Binance Taker (entry_fee=0.001, exit_fee=0.001,
                               entry_slip=0.0005, exit_slip=0.0005,
                               spread=0.0001)
  - Starting capital: $10,000
  - Max simultaneous positions: 3
  - Max daily loss: $500
  - Max drawdown: 20%

ARCHITECTURE:
  1. MarketDataClient (read-only, no credentials) fetches 1d candles
     for every CRYPTO30 symbol each cycle (fetch limit 300: the member
     strategies need 260 warmup bars + margin)
  2. features.add_features() computes indicators
  3. strategy_bollinger_donchian_union.get_signal() generates
     BUY/SELL/None — ONLY on past data, one signal per symbol per cycle
  4. PaperPortfolio handles all accounting
  5. SignalLogger (append-only, deduplicated) logs every signal
  6. paper_trade_ledger.jsonl is the durable trade record
  7. paper_equity_curve.jsonl tracks equity
  8. Heartbeat, reconciliation, and daily reports run every cycle
  9. Crash recovery: on restart, reads existing experiment config and ledger

CRASH RECOVERY:
  - The experiment config is persisted in experiments/<id>.json
  - The portfolio is persisted in paper_portfolio.json (atomic writes)
  - The ledger and equity curve are append-only JSONL files
  - On restart, the runner detects the existing running experiment and resumes

DO NOT:
  - Change parameters, thresholds, features, or strategy mid-experiment
  - Add symbols not in the frozen config
  - Disable cost accounting
  - Skip signal logging for losing or rejected signals
  - Stop early because results look bad
"""
import datetime
import json
import os
import sys
import time
import uuid

import pandas as pd

# ── Configuration ──────────────────────────────────────────────────────────

EXPERIMENT_ID_FILE = "experiments/active_forward_experiment_id.txt"
EXPERIMENT_DIR = "experiments"
SIGNAL_LOG_FILE = "forward_signal_log.jsonl"
LEDGER_FILE = "paper_trade_ledger.jsonl"
EQUITY_CURVE_FILE = "paper_equity_curve.jsonl"
DAILY_REPORT_DIR = "forward_daily_reports"
HEALTH_FILE = "forward_health.json"
RECONCILIATION_LOG = "forward_reconciliation.jsonl"

# Frozen strategy parameters — DO NOT CHANGE
# Rebind 2026-12-02 (decl_0044, trial 4023, WATCH510 §2 APPROVE):
# the frozen strategy_swing (deleted TASK-STR-CLEANUP-001, OOS PF 0.94)
# is replaced by the equal-standing union of the two judged
# FORWARD_TEST members. Panel is the canonical CRYPTO30 list
# (config_strategy.CRYPTO30_SYMBOLS — pinned equal by test, never
# edited here independently); timeframe 1d (the members' judged
# timeframe). Each member keeps its own judged exit bracket, carried
# by the combo module as distances and re-anchored to the entry price.
FROZEN_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT",
    "ADAUSDT", "LTCUSDT", "LINKUSDT", "DOTUSDT", "TRXUSDT", "AVAXUSDT",
    "NEARUSDT", "ATOMUSDT", "UNIUSDT", "ETCUSDT", "BCHUSDT", "FILUSDT",
    "APTUSDT", "ARBUSDT", "OPUSDT", "INJUSDT", "SUIUSDT", "XLMUSDT",
    "HBARUSDT", "ALGOUSDT", "VETUSDT", "SANDUSDT", "MANAUSDT", "AAVEUSDT",
]
FROZEN_TIMEFRAME = "1d"
FROZEN_STRATEGY = "strategy_bollinger_donchian_union"
FROZEN_STRATEGY_VERSION = "1.0.0"
FROZEN_FEATURE_VERSION = "features.py@e090903"
FROZEN_PARAMS = {
    "declaration": "decl_0044_823c2f7c91",
    "trial": 4023,
    "bollinger": {"member": "bollinger_trend/p20_sd2.0@crypto30/1d",
                  "period": 20, "sd": 2.0, "bracket": "BR24",
                  "sl_atr": 2.0, "tp_atr": 4.0},
    "donchian": {"member": "donchian_turtle/n55_b26@crypto30/1d",
                 "n": 55, "b": 26, "bracket": "BR26",
                 "sl_atr": 2.0, "tp_atr": 6.0},
    "union": ("LONG if either longs and neither shorts; "
              "SHORT if either shorts and neither longs; "
              "conflict -> no signal; "
              "both-agree -> donchian bracket (judged PF 1.6502 vs 1.1474)"),
    "win_rate_prior": 0.351613,
}
FROZEN_STARTING_CAPITAL = 10000.0
FROZEN_PLANNED_DAYS = 30
FROZEN_MIN_TRADES = 30

# ── Imports ────────────────────────────────────────────────────────────────

from data_client import MarketDataClient
from features import add_features
from atomic_io import atomic_write_json, load_json_state, locked_path, read_jsonl
from logger import get_logger
from market_data_quality import UNUSABLE, sanitize_ohlcv
from paper_engine.experiment_config import (
    FrozenExperimentConfig,
    register_experiment,
)
from paper_engine.kill_switch import is_kill_switch_active
from paper_engine.portfolio import PaperPortfolio
from paper_engine.reconciliation import PaperReconciliation
from paper_engine.signal_logger import SignalLogger
from paper_engine.statistical_report import can_classify
from research_phase9.cost_engine import CostEngine
import importlib
import config
from stratex_upgrade.decay import SignalDecaySmoother
from testnet_engine.profitability_gate import ProfitabilityGate

logger = get_logger("paper_forward_runner")

COST_ENGINE = CostEngine.get_binance_taker_config()
_decay_smoother = SignalDecaySmoother(decay_steps=4)
_profitability_gate = ProfitabilityGate(cost_engine=COST_ENGINE)


def _get_active_signal(df_feat):
    # The forward experiment is preregistered and immutable. Never let the
    # dashboard's globally selected strategy silently alter this experiment.
    # Rebind 2026-12-02 (decl_0044): the bound strategy is the
    # bollinger+donchian union module, imported by the FROZEN_STRATEGY
    # constant — the import is constant-driven, not a second hardcoded name.
    strat = FROZEN_STRATEGY
    try:
        mod = importlib.import_module(strat)
        if hasattr(mod, "get_signal"):
            return mod.get_signal(df_feat), strat
    except Exception as e:
        logger.warning(f"Could not load active strategy {strat}: {e}")
    # No bound strategy: signal generation fails closed here; the rest of
    # this module (health, reconciliation, candle fetching) is
    # strategy-agnostic and remains for a future rebind decision.
    raise RuntimeError(
        f"frozen strategy {strat} could not be loaded; "
        "the forward paper experiment has no bound strategy"
    )


def evaluate_forward_paper_candidate(
    strategy_name, signal_result, symbol, side, entry_price, sl_price, tp_price,
):
    """Evaluate a candidate for this isolated, no-exchange paper experiment.

    Missing OOS evidence is never treated as a probability. The frozen swing
    candidate may collect an explicitly unvalidated sample in this dedicated
    simulator regardless of the exchange engine's global TRADING_MODE. This
    runner has no order client; exchange execution uses the separate
    testnet_engine gate, which rejects rule-based signals without a verified
    prior.
    """
    strategy_type = getattr(signal_result, "strategy_type", None)
    prior = getattr(signal_result, "win_rate_prior", None)
    if strategy_name == FROZEN_STRATEGY and strategy_type == "RULE_BASED" and (
        prior is None or not isinstance(prior, (int, float)) or not 0.0 < prior < 1.0
    ):
        return True, {
            "decision": "PAPER_SAMPLE_ONLY",
            "reason": "UNVERIFIED_RULE_BASED_PRIOR",
            "evidence_status": "UNVALIDATED_PAPER_EXPERIMENT",
        }
    accepted, metrics = _profitability_gate.evaluate_signal(
        symbol=symbol,
        side=side,
        entry_price=entry_price,
        sl_price=sl_price,
        tp_price=tp_price,
        signal_result=signal_result,
    )
    metrics.setdefault("evidence_status", "UNVALIDATED_PAPER_EXPERIMENT")
    return accepted, metrics


def smooth_paper_signal(symbol, timeframe, side, confidence):
    """Smooth a paper candidate without treating unknown confidence as a prior."""
    result = _decay_smoother.update(
        symbol, timeframe, FROZEN_STRATEGY, side, confidence=confidence
    )
    if result.confidence_status == "UNKNOWN_NOT_ESTIMATED":
        logger.info(
            "[PAPER_SIGNAL] strategy confidence is unknown; using categorical direction only "
            "for smoothing (not a probability or profitability estimate)"
        )
    return (result.action if result.is_confirmed else None), result.confidence_status


# ══════════════════════════════════════════════════════════════════════════════
# EXPERIMENT LIFECYCLE
# ══════════════════════════════════════════════════════════════════════════════

def _get_git_sha() -> str:
    try:
        import subprocess
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def load_or_create_experiment() -> FrozenExperimentConfig:
    """
    Load existing running experiment, or create and start a new one.
    The experiment ID is persisted so crash restarts resume the same experiment.
    """
    os.makedirs(EXPERIMENT_DIR, exist_ok=True)
    git_sha = _get_git_sha()

    # ── Resume existing experiment ─────────────────────────────────────────
    if os.path.exists(EXPERIMENT_ID_FILE):
        with open(EXPERIMENT_ID_FILE) as f:
            exp_id = f.read().strip()
        exp_path = os.path.join(EXPERIMENT_DIR, f"{exp_id}.json")
        if os.path.exists(exp_path):
            cfg = FrozenExperimentConfig.load(exp_id, EXPERIMENT_DIR)
            if cfg.status == "RUNNING":
                if cfg.git_sha == git_sha:
                    logger.info(f"RESUMED experiment: {cfg.experiment_id[:8]} (started {cfg.started_at})")
                    return cfg
                # The strategy/evidence gates are code too. Never combine
                # samples collected under different revisions in one OOS run.
                cfg.mark_aborted(
                    f"CODE_REVISION_CHANGED:{cfg.git_sha}->{git_sha}; "
                    "new revision requires a separate paper experiment"
                )
                cfg.save(EXPERIMENT_DIR)
                _update_experiment_registry_status(cfg.experiment_id, cfg.status)
                logger.warning(
                    f"ABORTED experiment {cfg.experiment_id[:8]} after code revision "
                    f"change {cfg.git_sha[:8]}->{git_sha[:8]}; prior records preserved."
                )
            else:
                logger.info(f"Experiment {exp_id[:8]} is {cfg.status} — creating fresh experiment.")
        else:
            logger.warning(f"Experiment ID file found but config missing: {exp_path}")

    # ── Create new experiment ──────────────────────────────────────────────
    cfg = FrozenExperimentConfig(
        experiment_name="forward_exp_decl0044_union",
        strategy_name=FROZEN_STRATEGY,
        strategy_version=FROZEN_STRATEGY_VERSION,
        symbols=list(FROZEN_SYMBOLS),
        timeframe=FROZEN_TIMEFRAME,
        strategy_params=FROZEN_PARAMS,
        cost_config=COST_ENGINE.get_report_dict(),
        starting_capital=FROZEN_STARTING_CAPITAL,
        max_position_pct=0.10,
        max_simultaneous_positions=3,
        max_daily_loss=500.0,
        max_drawdown_pct=0.20,
        leverage=1.0,
        typical_hold_bars=1,        # 1d bars: ~1 day hold (was 24 x 1h bars)
        benchmark_hold_bars=1,      # same unit change as typical_hold_bars
        benchmark_n_trades=15,
        benchmark_iterations=1000,
        benchmark_random_seed=42,
        min_required_trades=FROZEN_MIN_TRADES,
        planned_duration_days=FROZEN_PLANNED_DAYS,
        required_profit_factor=1.20,
        required_expectancy_per_trade=0.0,
        required_win_rate=0.0,
        required_sharpe=0.5,
        max_acceptable_drawdown_pct=0.20,
        git_sha=git_sha,
    )
    cfg.mark_started()
    cfg.save(EXPERIMENT_DIR)
    register_experiment(cfg, os.path.join(EXPERIMENT_DIR, "registry.json"))

    # Persist experiment ID for crash recovery
    with open(EXPERIMENT_ID_FILE, "w") as f:
        f.write(cfg.experiment_id)

    logger.info(
        f"NEW experiment started: {cfg.experiment_id[:8]} "
        f"git_sha={git_sha[:8]} "
        f"at {datetime.datetime.utcfromtimestamp(cfg.started_at).isoformat()}Z"
    )
    return cfg


def _update_experiment_registry_status(experiment_id: str, status: str):
    """Keep the summary registry aligned when an experiment is superseded."""
    path = os.path.join(EXPERIMENT_DIR, "registry.json")
    with locked_path(path):
        result = load_json_state(path, expected_type=dict, quarantine=False)
        if result.status == "missing":
            return
        if result.status != "ok":
            # Never rewrite (and thereby erase) a registry we cannot read.
            logger.error(f"Experiment registry {path} is unreadable ({result.error}); status of {experiment_id} not updated")
            return
        registry = result.data
        experiments = registry.get("experiments", [])
        if not isinstance(experiments, list):
            logger.error(f"Experiment registry {path} has a malformed 'experiments' field; not updated")
            return
        changed = False
        for record in experiments:
            if isinstance(record, dict) and record.get("experiment_id") == experiment_id:
                record["status"] = status
                changed = True
        if not changed:
            return
        atomic_write_json(path, registry, indent=4, allow_nan=False)


# ══════════════════════════════════════════════════════════════════════════════
# MARKET DATA
# ══════════════════════════════════════════════════════════════════════════════

def fetch_candles(symbol: str, interval: str, limit: int = 250) -> pd.DataFrame | None:
    """
    Fetches completed OHLCV candles from Binance via MarketDataClient (read-only).
    Returns None on failure — DO NOT substitute synthetic data.

    Binance includes the currently forming candle in klines. The frozen
    experiment is defined on 1d bars, so exposing that partial bar here would
    let the runner evaluate the same bar every minute and count repeated
    intrabar changes as independent observations.
    """
    try:
        mdc = MarketDataClient()
        raw = mdc.get_klines(symbol=symbol, interval=interval, limit=limit)
        if not raw:
            return None
        df = pd.DataFrame(raw, columns=[
            "timestamp", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "n_trades",
            "taker_buy_base", "taker_buy_quote", "ignore"
        ])
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df["timestamp"] = pd.to_datetime(pd.to_numeric(df["timestamp"], errors="coerce"), unit="ms")
        df = filter_closed_candles(df)
        # NaN/zero prices, high<low, negative volume and conflicting duplicate
        # bars are dropped (never repaired); an invalid newest bar means the
        # forward sample would silently evaluate an older bar — refuse instead.
        df, quality = sanitize_ohlcv(df, interval=interval)
        if quality.status == UNUSABLE:
            logger.warning(f"fetch_candles {symbol}/{interval}: unusable candles ({quality.summary()})")
            return None
        if quality.reasons:
            logger.warning(f"fetch_candles {symbol}/{interval}: {quality.summary()}")
        return df
    except Exception as e:
        logger.error(f"fetch_candles failed for {symbol}/{interval}: {e}")
        return None


def filter_closed_candles(df: pd.DataFrame, now_ms: float | None = None) -> pd.DataFrame:
    """Return only exchange candles whose close time has passed.

    A missing or malformed close-time column is treated as unusable input:
    guessing whether a bar is complete would contaminate the forward sample.
    """
    if df is None or df.empty or "close_time" not in df.columns:
        return pd.DataFrame(columns=[] if df is None else df.columns)

    close_times = pd.to_numeric(df["close_time"], errors="coerce")
    cutoff = time.time() * 1000 if now_ms is None else float(now_ms)
    closed = df.loc[close_times.notna() & (close_times < cutoff)].copy()
    return closed.reset_index(drop=True)


def _bar_timedelta(timeframe: str) -> pd.Timedelta:
    """Bar duration for a frozen timeframe string (gap detection)."""
    return {
        "15m": pd.Timedelta(minutes=15),
        "1h": pd.Timedelta(hours=1),
        "4h": pd.Timedelta(hours=4),
        "1d": pd.Timedelta(hours=24),
        "1w": pd.Timedelta(days=7),
    }.get(timeframe, pd.Timedelta(hours=1))


def is_new_completed_bar(timestamp, last_processed_timestamp) -> bool:
    """Accept each completed bar once and reject repeats or out-of-order bars."""
    return last_processed_timestamp is None or timestamp > last_processed_timestamp


# ══════════════════════════════════════════════════════════════════════════════
# SIGNAL LOGGING
# ══════════════════════════════════════════════════════════════════════════════

def log_signal_record(
    signal_logger: SignalLogger,
    timestamp: float,
    strategy: str,
    symbol: str,
    side: str | None,
    confidence: float | None,
    entry_price: float,
    sl: float | None,
    tp: float | None,
    decision: str,
    rejection_reason: str = "",
    data_source: str = "BINANCE_REST",
    evidence_status: str = "UNVALIDATED_PAPER_EXPERIMENT",
    signal_id: str | None = None,
    confidence_status: str | None = None,
):
    record = {
        "signal_id": signal_id or str(uuid.uuid4()),
        "timestamp": timestamp,
        "strategy": strategy,
        "symbol": symbol,
        "side": side,
        "confidence": confidence,
        "confidence_status": confidence_status or (
            "UNKNOWN_NOT_ESTIMATED" if confidence is None else "STRATEGY_REPORTED_UNCALIBRATED"
        ),
        "entry_price": entry_price,
        "sl": sl,
        "tp": tp,
        "decision": decision,        # TRADED | REJECTED | NO_SIGNAL
        "rejection_reason": rejection_reason,
        "data_source": data_source,
        "timeframe": FROZEN_TIMEFRAME,
        "evidence_status": evidence_status,
    }
    signal_logger.log_signal(record)


# ══════════════════════════════════════════════════════════════════════════════
# PAPER EXECUTION
# ══════════════════════════════════════════════════════════════════════════════

def paper_execute(
    portfolio: PaperPortfolio,
    signal: str,
    symbol: str,
    candle_close: float,
    sl: float,
    tp: float,
    current_prices: dict,
    ledger_file: str,
    signal_id: str | None = None,
    strategy_name: str = FROZEN_STRATEGY,
    evidence_status: str = "UNVALIDATED_PAPER_EXPERIMENT",
):
    """
    Simulates paper execution with full CostEngine cost attribution.
    Returns a dict describing the simulated fill or rejection.
    """
    direction = "LONG" if signal == "BUY" else "SHORT"

    # Position sizing: risk 1% of equity per trade
    equity = portfolio.get_equity(current_prices)
    max_loss_per_trade = equity * 0.01
    atr_distance = abs(candle_close - sl)
    if atr_distance <= 0:
        return {"status": "REJECTED", "reason": "ZERO_ATR_DISTANCE"}

    qty = max_loss_per_trade / atr_distance
    notional = candle_close * qty

    # Apply entry slippage
    if signal == "BUY":
        eff_entry = candle_close * (1 + COST_ENGINE.entry_slip)
    else:
        eff_entry = candle_close * (1 - COST_ENGINE.entry_slip)

    entry_fee = notional * COST_ENGINE.entry_fee
    spread_cost = notional * COST_ENGINE.spread

    margin = notional  # 1x leverage

    # Risk gate
    try:
        portfolio.check_risk_limits(equity, notional)
    except ValueError as e:
        return {"status": "REJECTED", "reason": f"RISK_LIMIT: {e}"}

    try:
        ev_open = str(uuid.uuid4())
        portfolio.allocate_margin(margin, ev_open)
        pos_id = str(uuid.uuid4())
        portfolio.add_position(
            pos_id, symbol, direction, eff_entry, qty,
            metadata={
                "strategy": strategy_name,
                "strategy_version": FROZEN_STRATEGY_VERSION,
                "signal_id": signal_id,
                "evidence_status": evidence_status,
                # Persist exit levels and the allocated margin with the position
                # itself: after a restart the in-memory SL/TP map is gone, and
                # close_position() releases exactly this margin back to cash.
                "sl": sl,
                "tp": tp,
                "margin": margin,
            },
        )

        # Deduct entry fee
        fee_ev = str(uuid.uuid4())
        portfolio.add_realized_pnl(-entry_fee - spread_cost, fee_ev)

        logger.info(
            f"PAPER ENTRY: {direction} {symbol} @ {eff_entry:.4f} qty={qty:.6f} "
            f"entry_fee={entry_fee:.4f} spread={spread_cost:.4f}"
        )
        return {
            "status": "FILLED",
            "pos_id": pos_id,
            "direction": direction,
            "eff_entry": eff_entry,
            "qty": qty,
            "notional": notional,
            "entry_fee": entry_fee,
            "spread_cost": spread_cost,
            "sl": sl,
            "tp": tp,
        }
    except Exception as e:
        return {"status": "REJECTED", "reason": f"PORTFOLIO_ERROR: {e}"}


def paper_exit_positions(
    portfolio: PaperPortfolio,
    current_prices: dict,
    df: pd.DataFrame,
    symbol: str | None = None,
):
    """
    Check all open positions for SL/TP hits or exit signal.
    Uses current candle high/low to detect intrabar hits.
    When ``symbol`` is given (panel mode), only that symbol's positions
    are checked against this frame — without the filter, one symbol's
    bar would be compared against every other symbol's SL/TP levels.
    """
    if df is None or df.empty:
        return

    last = df.iloc[-1]
    high = last["high"]
    low = last["low"]
    last["close"]

    for pos_id, pos in list(portfolio.positions.items()):
        if pos["status"] != "OPEN":
            continue

        sym = pos["symbol"]
        if symbol is not None and sym != symbol:
            continue
        direction = pos["direction"]
        qty = pos["quantity"]
        entry_price = pos["entry_price"]

        # Retrieve SL/TP from position metadata (stored separately)
        sl_price = pos.get("sl")
        tp_price = pos.get("tp")
        if sl_price is None or tp_price is None:
            continue

        exit_price = None
        exit_reason = None

        if direction in ("LONG", "BUY"):
            if low <= sl_price:
                exit_price = sl_price
                exit_reason = "SL_HIT"
            elif high >= tp_price:
                exit_price = tp_price
                exit_reason = "TP_HIT"
        else:
            if high >= sl_price:
                exit_price = sl_price
                exit_reason = "SL_HIT"
            elif low <= tp_price:
                exit_price = tp_price
                exit_reason = "TP_HIT"

        if exit_price is None:
            continue

        # Apply exit slippage
        if direction in ("LONG", "BUY"):
            eff_exit = exit_price * (1 - COST_ENGINE.exit_slip)
        else:
            eff_exit = exit_price * (1 + COST_ENGINE.exit_slip)

        notional = eff_exit * qty
        exit_fee = notional * COST_ENGINE.exit_fee
        spread_cost = notional * COST_ENGINE.spread

        if direction in ("LONG", "BUY"):
            gross_pnl = (eff_exit - entry_price) * qty
        else:
            gross_pnl = (entry_price - eff_exit) * qty

        net_pnl = gross_pnl - exit_fee - spread_cost

        portfolio.close_position(pos_id, eff_exit, exit_fee=exit_fee)
        pnl_ev = str(uuid.uuid4())
        portfolio.add_realized_pnl(net_pnl, pnl_ev)

        logger.info(
            f"PAPER EXIT [{exit_reason}]: {direction} {sym} "
            f"entry={entry_price:.4f} exit={eff_exit:.4f} "
            f"gross={gross_pnl:.4f} net={net_pnl:.4f} "
            f"exit_fee={exit_fee:.4f}"
        )


# ══════════════════════════════════════════════════════════════════════════════
# HEALTH MONITORING
# ══════════════════════════════════════════════════════════════════════════════

class ForwardHealth:
    def __init__(self, experiment_started_at=None):
        self.market_data = "OK"
        self.strategy = "OK"
        self.portfolio = "MISSING"
        self.persistence = "LOCAL_EPHEMERAL_ONLY"
        self.reconciliation = "OK"
        self.storage_scope = "HOST_LOCAL_UNREPLICATED"
        self.cloud_persistence_status = "NOT_CONFIGURED"
        self.portfolio_file_status = "MISSING"
        self.ledger_file_status = "MISSING"
        self.signal_log_file_status = "UNKNOWN"
        self.local_write_status = "UNKNOWN"
        self.persistence_failure_latched = False
        self.experiment_started_at = experiment_started_at
        self.last_update = time.time()
        self._cloud_mirror = None
        self._cloud_mirror_misconfigured = False
        self._cloud_retry_after = 0.0
        try:
            from stratex_agents.forward_mysql_persistence import ForwardMySQLMirror

            self._cloud_mirror = ForwardMySQLMirror.from_env()
        except ValueError as exc:
            self._cloud_mirror_misconfigured = True
            self.cloud_persistence_status = "MISCONFIGURED"
            logger.error("Forward MySQL persistence configuration invalid: %s", exc)

    def set(self, component: str, state: str):
        setattr(self, component, state)
        self.last_update = time.time()
        return self._persist()

    def refresh_local_storage_status(self, portfolio_path, ledger_path, signal_path):
        """Verify local artifacts and mirror them to HeatWave when configured."""
        self.portfolio_file_status = _verify_json_file(portfolio_path)
        self.ledger_file_status = _verify_jsonl_file(ledger_path)
        self.signal_log_file_status = _verify_jsonl_file(signal_path)
        parent_dirs = [os.path.dirname(os.path.abspath(path)) for path in (
            portfolio_path, ledger_path, signal_path, HEALTH_FILE,
        )]
        self.local_write_status = "WRITABLE" if all(_probe_directory_write(path) for path in parent_dirs) else "WRITE_FAILED"
        if self.local_write_status == "WRITE_FAILED":
            self.persistence = "WRITE_FAILED"
            self.portfolio = "WRITE_FAILED"
        else:
            self.persistence = "LOCAL_EPHEMERAL_ONLY"
            self.portfolio = "OK" if self.portfolio_file_status == "VALID" else self.portfolio_file_status
        self.last_update = time.time()
        if self.persistence_failure_latched:
            self.persistence = "WRITE_FAILED"
            self.portfolio = "WRITE_FAILED"
        if self._cloud_mirror is not None and time.monotonic() >= self._cloud_retry_after:
            previous = (self.persistence, self.storage_scope, self.cloud_persistence_status)
            self.persistence = "OK" if not self.persistence_failure_latched else "WRITE_FAILED"
            self.storage_scope = "MYSQL_HEATWAVE_AND_HOST_LOCAL_RECOVERY"
            self.cloud_persistence_status = "OK"
            try:
                result = self._cloud_mirror.sync(
                    ledger_path=ledger_path,
                    signal_path=signal_path,
                    equity_path=EQUITY_CURVE_FILE,
                    portfolio_path=portfolio_path,
                    health=self._health_snapshot(),
                )
                logger.info(
                    "Forward artifacts mirrored to MySQL HeatWave: events=%d states=%d",
                    result["events_synced"],
                    result["states_synced"],
                )
                self._cloud_retry_after = 0.0
            except Exception as exc:
                _, self.storage_scope, _ = previous
                self.persistence = (
                    "WRITE_FAILED" if self.persistence_failure_latched
                    else "CLOUD_UNAVAILABLE"
                )
                self.cloud_persistence_status = "UNAVAILABLE"
                self._cloud_retry_after = time.monotonic() + 15.0
                logger.warning(
                    "Forward MySQL persistence unavailable (%s); local evidence retained",
                    type(exc).__name__,
                )
        elif self._cloud_mirror_misconfigured:
            self.cloud_persistence_status = "MISCONFIGURED"
        if not self._persist():
            self.portfolio = "WRITE_FAILED"
            return False
        return True

    def _health_snapshot(self):
        return {
            "market_data": self.market_data,
            "strategy": self.strategy,
            "portfolio": self.portfolio,
            "persistence": self.persistence,
            "reconciliation": self.reconciliation,
            "storage_scope": self.storage_scope,
            "cloud_persistence_status": self.cloud_persistence_status,
            "portfolio_file_status": self.portfolio_file_status,
            "ledger_file_status": self.ledger_file_status,
            "signal_log_file_status": self.signal_log_file_status,
            "local_write_status": self.local_write_status,
            "experiment_started_at": self.experiment_started_at,
            "last_update": self.last_update,
        }

    def mark_persistence_failure(self):
        self.persistence_failure_latched = True
        self.persistence = "WRITE_FAILED"
        self.portfolio = "WRITE_FAILED"
        self.local_write_status = "WRITE_FAILED"
        self.last_update = time.time()
        return self._persist()

    def is_safe_to_trade(self) -> bool:
        components_ok = all(
            s in ("OK", "DEGRADED")
            for s in [self.market_data, self.strategy, self.portfolio]
        )
        # Local-only simulation remains operational, but is never described as
        # durable. Actual write failure blocks further entries.
        persistence_ok = self.persistence in ("OK", "DEGRADED", "LOCAL_EPHEMERAL_ONLY")
        return components_ok and persistence_ok

    def _persist(self):
        try:
            data = {
                "market_data": self.market_data,
                "strategy": self.strategy,
                "portfolio": self.portfolio,
                "persistence": self.persistence,
                "reconciliation": self.reconciliation,
                "storage_scope": self.storage_scope,
                "cloud_persistence_status": self.cloud_persistence_status,
                "portfolio_file_status": self.portfolio_file_status,
                "ledger_file_status": self.ledger_file_status,
                "signal_log_file_status": self.signal_log_file_status,
                "local_write_status": self.local_write_status,
                "experiment_started_at": self.experiment_started_at,
                "last_update": self.last_update,
            }
            atomic_write_json(HEALTH_FILE, data, indent=4, default=str)

            # Persist heartbeat.json
            hb_data = {
                "last_process_heartbeat": self.last_update,
                "last_market_data": self.last_update if self.market_data == "OK" else 0.0,
            }
            atomic_write_json("heartbeat.json", hb_data, indent=None)
            return True
        except Exception as exc:
            logger.error("Forward health persistence failed: %s", type(exc).__name__)
            self.persistence = "WRITE_FAILED"
            self.local_write_status = "WRITE_FAILED"
            self.persistence_failure_latched = True
            return False


# ══════════════════════════════════════════════════════════════════════════════
# DAILY REPORT
# ══════════════════════════════════════════════════════════════════════════════

def generate_daily_report(
    portfolio: PaperPortfolio,
    cfg: FrozenExperimentConfig,
    current_prices: dict,
    date_str: str,
    n_signals: int,
    n_trades_today: int,
    data_events: dict,
):
    """Generate and persist a daily forward validation report."""
    os.makedirs(DAILY_REPORT_DIR, exist_ok=True)

    equity = portfolio.get_equity(current_prices)
    max_dd = portfolio.get_max_drawdown()

    report = {
        "date": date_str,
        "experiment_id": cfg.experiment_id,
        "git_sha": cfg.git_sha,
        "equity": equity,
        "cash": portfolio.cash,
        "realized_pnl": portfolio.realized_pnl,
        "unrealized_pnl": portfolio.get_unrealized_pnl(current_prices),
        "cumulative_fees": portfolio.cumulative_fees,
        "cumulative_funding": portfolio.cumulative_funding,
        "daily_loss": portfolio.daily_loss,
        "max_drawdown": max_dd,
        "open_positions": len([p for p in portfolio.positions.values() if p["status"] == "OPEN"]),
        "n_signals_today": n_signals,
        "n_trades_today": n_trades_today,
        "data_events": data_events,
        "generated_at": time.time(),
    }

    path = os.path.join(DAILY_REPORT_DIR, f"daily_report_{date_str}.json")
    with open(path, "w") as f:
        json.dump(report, f, indent=4)

    logger.info(
        f"DAILY REPORT [{date_str}]: equity={equity:.2f} "
        f"realized_pnl={portfolio.realized_pnl:.2f} "
        f"signals={n_signals} trades={n_trades_today}"
    )
    return report


# ══════════════════════════════════════════════════════════════════════════════
# RECONCILIATION
# ══════════════════════════════════════════════════════════════════════════════

def run_reconciliation(portfolio: PaperPortfolio, health: ForwardHealth) -> bool:
    """
    Verify ledger ↔ portfolio consistency.
    Returns True if reconciled. Sets health.reconciliation = RECONCILIATION_ERROR if not.
    """
    try:
        rec = PaperReconciliation(portfolio.ledger_file)
        ok = rec.run()
        if not ok:
            health.set("reconciliation", "RECONCILIATION_ERROR")
            logger.error("RECONCILIATION FAILED — stopping new trades until investigated")
            return False
        health.set("reconciliation", "OK")
        return True
    except Exception as e:
        health.set("reconciliation", "RECONCILIATION_ERROR")
        logger.error(f"Reconciliation exception: {e}")
        return False


def _verify_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return "VALID" if isinstance(value, dict) else "INVALID"
    except FileNotFoundError:
        return "MISSING"
    except (OSError, ValueError):
        return "INVALID"


def _verify_jsonl_file(path):
    """VALID / MISSING / TORN_TAIL (only the last line is an interrupted
    append) / INVALID (any other unreadable, non-object or non-finite line)."""
    if not os.path.exists(path):
        return "MISSING"
    try:
        result = read_jsonl(path, expected_type=dict)
    except OSError:
        return "INVALID"
    if result.clean:
        return "VALID"
    if result.truncated_tail and result.skipped == 1:
        return "TORN_TAIL"
    return "INVALID"


def _probe_directory_write(path):
    """Verify write access with a unique temporary file, without clobbering data."""
    if not os.path.isdir(path):
        return False
    probe_path = os.path.join(path, f".stratex-write-probe-{uuid.uuid4().hex}.tmp")
    try:
        with open(probe_path, "x", encoding="utf-8") as handle:
            handle.write("ok")
        os.remove(probe_path)
        return True
    except OSError:
        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
        except OSError:
            pass
        return False


# ══════════════════════════════════════════════════════════════════════════════
# MAIN LOOP
# ══════════════════════════════════════════════════════════════════════════════

def run():
    logger.info("=" * 70)
    logger.info("PAPER FORWARD VALIDATION RUNNER — STARTING")
    logger.info("TRADING_MODE: PAPER | TESTNET ORDERS: 0 | LIVE ORDERS: 0")
    logger.info("=" * 70)

    # Safety gate
    if getattr(config, "LIVE_TRADING_ENABLED", False):
        logger.critical("SAFETY FAILURE: LIVE trading is enabled — aborting paper runner")
        sys.exit(1)

    if is_kill_switch_active():
        logger.critical("KILL SWITCH IS ACTIVE — cannot start runner")
        sys.exit(1)

    cfg = load_or_create_experiment()
    portfolio = PaperPortfolio(filename="paper_portfolio.json")
    margin_check = portfolio.reconcile_margin(apply=True)
    if margin_check["repaired"]:
        logger.warning(
            "Released orphaned paper margin left by closed positions: "
            f"{margin_check['orphaned_margin']:.4f} (used_margin "
            f"{margin_check['used_margin']:.4f} -> {margin_check['expected_margin']:.4f}); equity unchanged"
        )
    elif margin_check["under_allocated_margin"]:
        logger.warning(f"Paper margin under-allocated vs open positions: {margin_check}")
    portfolio.ledger_file = LEDGER_FILE
    portfolio.equity_file = EQUITY_CURVE_FILE

    # Materialize and validate the empty initial state as well. A runner with
    # no signals must not report a healthy portfolio that has never been saved.
    try:
        portfolio._save()
    except Exception:
        logger.exception("Initial paper portfolio persistence failed")
        initial_portfolio_persisted = False
    else:
        initial_portfolio_persisted = True

    signal_logger = SignalLogger(SIGNAL_LOG_FILE)
    health = ForwardHealth(experiment_started_at=cfg.started_at)
    health.refresh_local_storage_status(portfolio.filename, LEDGER_FILE, SIGNAL_LOG_FILE)
    if not initial_portfolio_persisted:
        health.mark_persistence_failure()

    last_day_str = None
    daily_signals = 0
    daily_trades = 0
    data_events = {"gaps": 0, "stale": 0, "unavailable": 0}
    # Panel state: one entry per symbol (the loop is single-cycle,
    # multi-symbol — see the fetch pass below).
    last_candle_ts = {}          # symbol -> last fetched candle timestamp
    last_processed_candle_ts = {}  # symbol -> last evaluated completed bar
    open_positions_meta = {}   # pos_id -> {sl, tp}
    last_known_prices = {}     # symbol -> last close; guards daily report

    # Reconcile on startup
    run_reconciliation(portfolio, health)

    logger.info(
        f"Experiment '{cfg.experiment_name}' | "
        f"id={cfg.experiment_id[:8]} | "
        f"started={datetime.datetime.utcfromtimestamp(cfg.started_at).isoformat()}Z | "
        f"capital={cfg.starting_capital}"
    )

    # Start AI-Universe Advisory background scheduler (Shadow/Live Mode)
    try:
        from advisory_scheduler import start_advisory_scheduler_if_enabled
        start_advisory_scheduler_if_enabled()
    except Exception as e:
        logger.error(f"[PAPER_RUNNER] Failed to start advisory scheduler (non-fatal): {e}")

    POLL_INTERVAL_SECS = 60  # check every 60 seconds; 1d candles change daily

    while True:
        try:
            if is_kill_switch_active():
                logger.critical("Kill switch detected — halting runner")
                health.set("strategy", "OFFLINE")
                break

            time.time()
            today_str = datetime.datetime.utcnow().strftime("%Y-%m-%d")

            # ── Daily rollover ───────────────────────────────────────────
            if today_str != last_day_str:
                if last_day_str is not None:
                    generate_daily_report(
                        portfolio, cfg, dict(last_known_prices),
                        last_day_str, daily_signals, daily_trades, data_events,
                    )
                    run_reconciliation(portfolio, health)

                    # ── Classification gate (dual condition check) ────────
                    elapsed_days = (time.time() - cfg.started_at) / 86400.0
                    n_closed = len([p for p in portfolio.positions.values()
                                    if p.get("status") == "CLOSED"])
                    gate = can_classify(cfg, elapsed_days, n_closed)
                    if gate["verdict"] == "BLOCKED_DURATION":
                        # Trade count met but duration not — CONTINUE RUNNING
                        logger.info(
                            f"CLASSIFICATION GATE: {gate['message']} "
                            "CONTINUE RUNNING — early classification PROHIBITED."
                        )
                    elif gate["verdict"] == "BLOCKED_BOTH":
                        remaining_days = cfg.planned_duration_days - elapsed_days
                        remaining_trades = cfg.min_required_trades - n_closed
                        logger.info(
                            f"CLASSIFICATION GATE: BLOCKED — "
                            f"{remaining_days:.1f} days and {remaining_trades} trades remaining."
                        )
                    elif gate["verdict"] == "BLOCKED_TRADES":
                        # 30 days passed but < 30 trades — experiment ends, INCONCLUSIVE
                        logger.warning(
                            f"EXPERIMENT DURATION REACHED: {elapsed_days:.1f} days. "
                            f"Only {n_closed} closed trades (< {cfg.min_required_trades}). "
                            "Final result: INCONCLUSIVE — INSUFFICIENT SAMPLE. "
                            "Runner will continue logging but experiment is concluded."
                        )
                    elif gate["verdict"] == "ALLOWED":
                        logger.info(
                            f"CLASSIFICATION GATE: ALLOWED — "
                            f"{elapsed_days:.1f} days AND {n_closed} trades. "
                            "Awaiting human operator to trigger final evaluation."
                        )

                last_day_str = today_str
                daily_signals = 0
                daily_trades = 0
                data_events = {"gaps": 0, "stale": 0, "unavailable": 0}
                last_known_prices = {}  # reset for the new day

            # ── Fetch market data: the whole panel ───────────────────────
            # Rebind 2026-12-02: the judged panel is crypto30 (30 symbols,
            # 1d bars). Every symbol is fetched each cycle; each symbol is
            # evaluated at most once per completed daily bar (per-symbol
            # last_processed_candle_ts below). Fetch limit 300: the member
            # strategies need 260 warmup bars, and sanitize_ohlcv may drop
            # rows — the old limit of 250 would starve them to NO_SIGNAL.
            active_tf = cfg.timeframe
            frames = {}           # symbol -> raw candles (closed bars only)
            current_prices = {}   # symbol -> last close
            for active_symbol in cfg.symbols:
                df = fetch_candles(active_symbol, active_tf, limit=300)
                if df is None or df.empty:
                    data_events["unavailable"] += 1
                    logger.warning(f"DATA_UNAVAILABLE {active_symbol} — skipping symbol this cycle")
                    continue
                frames[active_symbol] = df

                # Detect data gaps (per symbol)
                if last_candle_ts.get(active_symbol) is not None:
                    new_ts = df["timestamp"].iloc[-1]
                    expected_gap = _bar_timedelta(active_tf)
                    actual_gap = new_ts - pd.Timestamp(last_candle_ts[active_symbol])
                    if actual_gap > expected_gap * 1.5:
                        data_events["gaps"] += 1
                        logger.warning(f"DATA GAP detected {active_symbol}: {actual_gap}")
                last_candle_ts[active_symbol] = df["timestamp"].iloc[-1]
                last_known_prices[active_symbol] = float(df["close"].iloc[-1])
                current_prices[active_symbol] = last_known_prices[active_symbol]

            if not frames:
                health.set("market_data", "CRITICAL")
                logger.warning("DATA_UNAVAILABLE — no symbol fetched; skipping cycle")
                time.sleep(POLL_INTERVAL_SECS)
                continue
            health.set("market_data", "OK")

            # ── Check exits for existing positions ───────────────────────
            # One pass per symbol on its own latest closed bar. The symbol
            # filter is load-bearing: without it, one symbol's bar would be
            # compared against every other symbol's SL/TP levels.
            for active_symbol, df in frames.items():
                paper_exit_positions(portfolio, current_prices, df, symbol=active_symbol)

            # Attach SL/TP metadata to positions from open_positions_meta
            for pos_id, meta in open_positions_meta.items():
                if pos_id in portfolio.positions:
                    portfolio.positions[pos_id].setdefault("sl", meta.get("sl"))
                    portfolio.positions[pos_id].setdefault("tp", meta.get("tp"))

            # ── Generate signals: one pass per symbol ────────────────────
            for active_symbol, df in frames.items():
                new_candle_ts = df["timestamp"].iloc[-1]
                # Polling is more frequent than the strategy timeframe. Process
                # a completed 1d bar once per symbol; otherwise one bar could
                # be counted dozens of times and drive the decay smoother
                # with repeated observations.
                if not is_new_completed_bar(new_candle_ts, last_processed_candle_ts.get(active_symbol)):
                    continue
                last_processed_candle_ts[active_symbol] = new_candle_ts
                last_known_price = last_known_prices[active_symbol]
                current_ts = df["timestamp"].iloc[-1].timestamp()
                bar_identity = (
                    f"{FROZEN_STRATEGY}:{active_symbol}:{active_tf}:"
                    f"{pd.Timestamp(new_candle_ts).isoformat()}"
                )
                bar_signal_id = str(uuid.uuid5(uuid.NAMESPACE_URL, bar_identity))
                if signal_logger.has_signal_id(bar_signal_id) or any(
                    pos.get("signal_id") == bar_signal_id
                    for pos in portfolio.positions.values()
                ):
                    # The signal log and portfolio are persisted independently.
                    # Check both so a restart after a fill but before its log write
                    # cannot simulate the same completed bar a second time.
                    logger.info("[PAPER_SIGNAL] completed bar already recorded; skipping replay")
                    continue

                # ── Compute features (no lookahead) ──────────────────────
                try:
                    df_feat = add_features(df)
                except Exception as e:
                    health.set("strategy", "DEGRADED")
                    logger.error(f"Feature computation failed {active_symbol}: {e}")
                    continue

                # ── Generate signal ──────────────────────────────────────────
                if not health.is_safe_to_trade():
                    log_signal_record(
                        signal_logger, current_ts, FROZEN_STRATEGY, active_symbol,
                        None, None, last_known_price, None, None,
                        decision="REJECTED", rejection_reason=f"HEALTH_{health.market_data}",
                        signal_id=bar_signal_id,
                    )
                    daily_signals += 1
                    continue

                try:
                    sig_res, strat_name = _get_active_signal(df_feat)
                    if hasattr(sig_res, "side"):
                        sig = sig_res.side
                        sl = sig_res.sl
                        tp = sig_res.tp
                        raw_conf = getattr(sig_res, "confidence", 1.0)
                    elif isinstance(sig_res, (tuple, list)):
                        sig = sig_res[0]
                        sl = sig_res[1] if len(sig_res) > 1 else None
                        tp = sig_res[2] if len(sig_res) > 2 else None
                        raw_conf = 1.0
                    else:
                        sig, sl, tp = None, None, None
                        raw_conf = 0.0
                except Exception as e:
                    health.set("strategy", "DEGRADED")
                    logger.error(f"Signal generation failed: {e}")
                    log_signal_record(
                        signal_logger, current_ts, FROZEN_STRATEGY, active_symbol,
                        None, None, last_known_price, None, None,
                        decision="REJECTED", rejection_reason=f"STRATEGY_ERROR:{e}",
                        signal_id=bar_signal_id,
                    )
                    daily_signals += 1
                    continue

                # ── Strategy recovered ───────────────────────────────────
                # A completed evaluation clears the sticky DEGRADED flag
                # (P22-112: feature/signal failures set strategy DEGRADED,
                # but no code path ever set it back to OK, so a single
                # transient error latched the component DEGRADED forever).
                if health.strategy != "OK":
                    health.set("strategy", "OK")

                daily_signals += 1

                # Qanat Linear Decay Smoothing filter. Missing OOS confidence stays
                # unknown; the smoother uses categorical direction and reports that
                # distinction rather than receiving a fabricated confidence value.
                confidence_status = "UNKNOWN_NOT_ESTIMATED" if raw_conf is None else "STRATEGY_REPORTED_UNCALIBRATED"
                if sig is not None:
                    raw_side = sig
                    sig, confidence_status = smooth_paper_signal(
                        active_symbol, active_tf, sig, raw_conf
                    )
                    if sig is None:
                        logger.info(f"[QANAT DECAY] Candidate filtered on {active_symbol} {active_tf}")
                        log_signal_record(
                            signal_logger, current_ts, strat_name, active_symbol,
                            raw_side, raw_conf, last_known_price, sl, tp,
                            decision="REJECTED", rejection_reason="SIGNAL_DECAY_FILTERED",
                            confidence_status=confidence_status,
                            signal_id=bar_signal_id,
                        )
                        portfolio.record_equity_snapshot(current_ts, current_prices)
                        health.refresh_local_storage_status(portfolio.filename, LEDGER_FILE, SIGNAL_LOG_FILE)
                        continue

                if sig is None:
                    log_signal_record(
                        signal_logger, current_ts, strat_name, active_symbol,
                        None, None, last_known_price, None, None,
                        decision="NO_SIGNAL",
                        signal_id=bar_signal_id,
                    )
                    # Record equity snapshot every bar regardless
                    portfolio.record_equity_snapshot(current_ts, current_prices)
                    health.refresh_local_storage_status(portfolio.filename, LEDGER_FILE, SIGNAL_LOG_FILE)
                    continue

                # The paper experiment can sample this frozen candidate without
                # pretending its missing prior is evidence. Exchange modes remain
                # blocked by the independent testnet engine governance gate.
                signal_id = bar_signal_id
                accepted, gate_metrics = evaluate_forward_paper_candidate(
                    strategy_name=strat_name,
                    signal_result=sig_res,
                    symbol=active_symbol,
                    side=sig,
                    entry_price=last_known_price,
                    sl_price=sl,
                    tp_price=tp,
                )
                if not accepted:
                    log_signal_record(
                        signal_logger, current_ts, strat_name, active_symbol,
                        sig, raw_conf, last_known_price, sl, tp,
                        decision="REJECTED",
                        rejection_reason=gate_metrics.get("reason", "NEGATIVE_EXPECTED_NET_RETURN"),
                        evidence_status=gate_metrics.get(
                            "evidence_status", "UNVALIDATED_PAPER_EXPERIMENT"
                        ),
                        signal_id=signal_id,
                        confidence_status=confidence_status,
                    )
                    portfolio.record_equity_snapshot(current_ts, current_prices)
                    continue

                # ── Execute paper trade ───────────────────────────────────────
                fill = paper_execute(
                    portfolio, sig, active_symbol,
                    last_known_price, sl, tp, current_prices, LEDGER_FILE,
                    signal_id=signal_id,
                    strategy_name=strat_name,
                    evidence_status=gate_metrics.get(
                        "evidence_status", "UNVALIDATED_PAPER_EXPERIMENT"
                    ),
                )

                if fill["status"] == "FILLED":
                    daily_trades += 1
                    open_positions_meta[fill["pos_id"]] = {"sl": sl, "tp": tp}
                    log_signal_record(
                        signal_logger, current_ts, strat_name, active_symbol,
                        sig, raw_conf, last_known_price, sl, tp, decision="TRADED",
                        evidence_status=gate_metrics.get(
                            "evidence_status", "UNVALIDATED_PAPER_EXPERIMENT"
                        ),
                        signal_id=signal_id,
                        confidence_status=confidence_status,
                    )
                else:
                    log_signal_record(
                        signal_logger, current_ts, strat_name, active_symbol,
                        sig, raw_conf, last_known_price, sl, tp,
                        decision="REJECTED", rejection_reason=fill["reason"],
                        evidence_status=gate_metrics.get(
                            "evidence_status", "UNVALIDATED_PAPER_EXPERIMENT"
                        ),
                        signal_id=signal_id,
                        confidence_status=confidence_status,
                    )

                portfolio.record_equity_snapshot(current_ts, current_prices)
                health.set("portfolio", "OK")
                health.refresh_local_storage_status(portfolio.filename, LEDGER_FILE, SIGNAL_LOG_FILE)

        except KeyboardInterrupt:
            logger.info("Runner interrupted by operator.")
            break
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {e}", exc_info=True)
            health.mark_persistence_failure()
            health.set("strategy", "DEGRADED")

        time.sleep(POLL_INTERVAL_SECS)

    logger.info("Forward validation runner stopped.")


if __name__ == "__main__":
    run()
